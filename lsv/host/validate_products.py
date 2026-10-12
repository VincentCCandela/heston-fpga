#!/usr/bin/env python3
"""The engine's products (lsvfpga/products.py) against a Monte Carlo of the same model, written to
lsv/docs/products_validation.txt.

    python3 tools/spread.py -- python3 -s lsv/host/validate_products.py [--paths 300000] [--seeds 2]

The products' procedure (lsvfpga.products: the plan, the bracketing rows and their weights, the Black-Scholes
control variate) is run with the float64 march (lsv/model/products.py march_pair) in place of the engine: the
engine equals the float64 march to 2e-7 in price (lsv/model/lsv_fixed.py check_second), so this measures the
method, not the arithmetic.  The Monte Carlo (lsv/model/mc_lsv.py) uses the leverage the march fitted, step by
step, with the barriers monitored continuously by the Brownian bridge (or daily); the greeks by bumping its start
with common random numbers.  BTC 11 Oct, maturities between listed expiries (28 and 90 days), spot barriers moving
with the carry.  CPU-heavy: one process per case.
"""
from __future__ import annotations

import argparse
import datetime
import math
import os
import sys
import time
from multiprocessing import Pool

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import products as prd  # noqa: E402

import lsv_float as lf  # noqa: E402
import mc_lsv as mc  # noqa: E402
import products as pm  # noqa: E402
import smiles  # noqa: E402

SURF = os.environ.get("LSV_VALIDATE_SURFACE") or os.path.normpath(os.path.join(HERE, "..", "data",
                                                                              "surface_btc_2026-10-11.json"))
OUT = os.path.normpath(os.path.join(HERE, "..", "docs", "products_validation.txt"))

BARRIERS = [
    ("28 d up-and-out calls, H 1.10", dict(T=28, hi=1.10, strikes=[0.95, 1.0, 1.05], calls=[True] * 3)),
    ("28 d down-and-out puts, H 0.90", dict(T=28, lo=0.90, strikes=[1.05, 1.0, 0.95], calls=[False] * 3)),
    ("28 d double 0.88 / 1.12, call and put at the money", dict(T=28, lo=0.88, hi=1.12, strikes=[1.0, 1.0],
                                                               calls=[True, False])),
    ("28 d down-and-out puts, H 0.90, daily", dict(T=28, lo=0.90, strikes=[1.05, 1.0, 0.95], calls=[False] * 3,
                                                   monitor="daily", first_look=1 / 365.0)),
    ("90 d down-and-out calls, H 0.80", dict(T=90, lo=0.80, strikes=[0.9, 1.0, 1.1], calls=[True] * 3)),
    ("90 d up-and-out puts, H 1.25", dict(T=90, hi=1.25, strikes=[1.1, 1.0, 0.9], calls=[False] * 3)),
]
GREEKS = [("19.33 d (the fine march)", 19.33 / 365.0), ("47.33 d (the coarse march)", 47.33 / 365.0)]
SM_GREEKS = ("28 d down-and-out puts, H 0.90", dict(T=28, lo=0.90, strikes=[1.05, 1.0, 0.95], calls=[False] * 3))


def _surface():
    sv = lf.SvParams(*[float(v) for v in HESTON.split(",")]) if HESTON else lf.SURFACES[os.path.basename(SURF)]
    return smiles.load(SURF), sv


HESTON = os.environ.get("LSV_VALIDATE_HESTON", "")


def float_barrier(surf, sv, opt, steps):
    """lsvfpga.products.price_barrier's procedure with the float64 march for the engine; and the march's
    leverage (for the Monte Carlo)."""
    pl = prd.barrier_plan(surf, sv, opt, steps)
    g, sched = pl["g"], pl["sched"]
    sl = surf.slices(g.x)
    kap = pl["kap"]
    run = lf.march(g, sv, sched, sl, keep_lam=True)

    def corners(p, slices):
        ko, surv = np.zeros(len(kap)), 0.0
        for wt, rr in prd._corners(pl["rows"]):
            pair = pm.march_pair(g, p, sched, slices, prd.float_second(pl, rr, p.v0))
            C, P = lf.node_prices(g, pair.snaps2[-1])
            ko += wt * lf.quote_prices(g, C, P, np.log(kap), opt.calls)
            surv += wt * float(pair.snaps2[-1].sum())
        return ko, surv
    raw, sraw = corners(sv, sl)
    bm, sbm = corners(pl["pbs"], None)
    scv = math.sqrt(pl["pbs"].theta)
    if opt.monitor == "daily":
        ex, sex = pm.bs_barrier_discrete(kap, opt.calls, pl["ends"][-1], scv, pl["lv"].get("lo"), pl["lv"].get("hi"),
                                         pl["drift"], every=1.0 / 365.0, first=opt.first_look)
    else:
        ex, sex = pm.bs_barrier(kap, opt.calls, pl["ends"][-1], scv, pl["lv"].get("lo"), pl["lv"].get("hi"),
                                pl["drift"])
    C, P = lf.node_prices(g, run.snaps[-1])
    van = lf.quote_prices(g, C, P, np.log(kap), opt.calls)
    return pl, run, van, raw, sraw, raw + (ex - bm), sraw + (sex - sbm)


def barrier_job(args):
    name, spec, steps, paths, seed = args
    surf, sv = _surface()
    spec = dict(spec)
    T = spec.pop("T") / 365.0
    opt = prd.BarrierOption(T=T, **spec)
    t0 = time.time()
    pl, run, van, raw, sraw, cv, scv = float_barrier(surf, sv, opt, steps)
    tm = time.time() - t0
    lev = mc.MarchLeverage(pl["g"], run)
    every = 48 if opt.monitor == "daily" else 0
    res = mc.simulate(sv, lev, T, pl["kap"], opt.calls, lo=pl["lv"].get("lo"), hi=pl["lv"].get("hi"),
                      carry=pl["drift"], steps_per_day=48, paths=paths, seed=seed, monitor_every=every)
    return dict(name=name, steps=steps, van=van, raw=raw, sraw=sraw, cv=cv, scv=scv, mc=res, tm=tm,
                tmc=time.time() - t0 - tm, cvvol=math.sqrt(pl["pbs"].theta), sig=pl["sig"])


def sm_greeks_job(args):
    """lsvfpga.products.barrier_greeks (sticky moneyness) with the float64 march, and the Monte Carlo of the same
    bumps (common random numbers)."""
    from dataclasses import replace
    name, spec, steps, paths, seed = args
    surf, sv = _surface()
    spec = dict(spec)
    T = spec.pop("T") / 365.0
    opt = prd.BarrierOption(T=T, **spec)
    h = prd.BUMP
    out = {}
    for sgn in (0, 1, -1):
        f = 1.0 + sgn * h
        o2 = replace(opt, lo=None if opt.lo is None else opt.lo / f, hi=None if opt.hi is None else opt.hi / f,
                     strikes=[K / f for K in opt.strikes])
        pl, run, van, raw, sraw, cv, scv = float_barrier(surf, sv, o2, steps)
        lev = mc.MarchLeverage(pl["g"], run)
        m = mc.simulate(sv, lev, T, pl["kap"], o2.calls, lo=pl["lv"].get("lo"), hi=pl["lv"].get("hi"),
                        carry=pl["drift"], steps_per_day=48, paths=paths, seed=seed)
        out[sgn] = (cv * f, scv, m.ko * f, m.survival)
    res = {}
    for k, idx in (("march", 0), ("mc", 2)):
        u, b, d = out[1][idx], out[0][idx], out[-1][idx]
        res[k + "_delta"], res[k + "_gamma"] = (u - d) / (2 * h), (u - 2 * b + d) / (h * h)
        u, b, d = out[1][idx + 1], out[0][idx + 1], out[-1][idx + 1]
        res[k + "_nt"] = ((u - d) / (2 * h), (u - 2 * b + d) / (h * h))
    return dict(name=name, seed=seed, **res)


def greeks_job(args):
    name, T, paths, seed = args
    surf, sv = _surface()
    n = int(np.argmin(np.abs(surf.T - T)))
    h, hsh = prd.BUMP, prd.short_bump(surf)      # (greeks(): an expiry within hours is bumped less)
    mr = [m for m in lf.plan(surf.T, p=sv, surf=surf, x0s=prd.bumps(h), short_x0s=prd.bumps(hsh))
          if n in m.expiries][0]
    h = hsh if mr.name == "short" else h
    x0s = prd.bumps(h)
    g = lf.make_grid(mr.profile)
    sl = surf.slices(g.x)
    ks = np.array([-0.25, -0.1, 0.0, 0.1, 0.25]) * math.sqrt(T / (30 / 365.0))
    calls = ks >= 0
    r = n - mr.first                         # a march's segments end on every expiry from its first to its last
    sl = surf.after(mr.first).slices(g.x)
    pv = {}
    run = None
    for x0 in x0s[1:]:
        pair = pm.march_pair(g, sv, mr.sched, sl, pm.Second(start=lf.initial_masses(g, sv.v0, x0)))
        C, P = lf.node_prices(g, pair.snaps2[r])
        pv[x0] = lf.quote_prices(g, C, P, ks, calls)
        C, P = lf.node_prices(g, pair.snaps[r])
        pv[0.0] = lf.quote_prices(g, C, P, ks, calls)
    delta = (pv[x0s[1]] - pv[x0s[2]]) / (2 * h)
    gamma = (pv[x0s[1]] - 2 * pv[0.0] + pv[x0s[2]]) / (h * h)
    run = lf.march(g, sv, mr.sched, sl, keep_lam=True)
    lev = mc.MarchLeverage(g, run)
    kap = np.exp(ks)
    m = {x0: mc.simulate(sv, lev, float(surf.T[n]), kap, calls, steps_per_day=48, paths=paths, seed=seed, x0=x0)
         for x0 in x0s}
    md = (m[x0s[1]].vanilla - m[x0s[2]].vanilla) / (2 * h)
    mg = (m[x0s[1]].vanilla - 2 * m[0.0].vanilla + m[x0s[2]].vanilla) / (h * h)
    bsd, bsg = prd._black_greeks(ks, surf.w(n, ks), calls)
    return dict(name=name, ks=ks, calls=calls, delta=delta, gamma=gamma, md=md, mg=mg, bsd=bsd, bsg=bsg, seed=seed)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--paths", type=int, default=300000)
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--steps", default="120,400", help="the barrier marches' step counts to compare")
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--surface", default="", help="another saved surface (default BTC 11 Oct)")
    ap.add_argument("--heston", default="", help="kappa,theta,xi,rho,v0 for it (default lsv_float.SURFACES')")
    ap.add_argument("--only", default="", help="barriers, greeks or barrier-greeks (default all; the report then has "
                                              "only those)")
    a = ap.parse_args()
    if a.surface:                        # the worker processes read these at import
        os.environ["LSV_VALIDATE_SURFACE"] = os.path.abspath(a.surface)
        globals()["SURF"] = os.path.abspath(a.surface)
    if a.heston:
        os.environ["LSV_VALIDATE_HESTON"] = a.heston
        globals()["HESTON"] = a.heston
    t0 = time.time()
    steps = [int(s) for s in a.steps.split(",")]
    want = (lambda part: not a.only or a.only == part)
    jobs = [(nm, sp, st, a.paths, 1000 + 17 * i + s) for i, (nm, sp) in enumerate(BARRIERS) for st in steps
            for s in range(a.seeds)] if want("barriers") else []
    gjobs = [(nm, T, a.paths, 500 + s) for nm, T in GREEKS for s in range(a.seeds)] if want("greeks") else []
    sjobs = [(SM_GREEKS[0], SM_GREEKS[1], steps[-1], a.paths, 700 + s) for s in range(a.seeds)] \
        if want("barrier-greeks") else []
    with Pool(max(1, min(len(jobs) + len(gjobs) + len(sjobs), (os.cpu_count() or 2) - 2))) as pool:
        gres = pool.map_async(greeks_job, gjobs)
        sres = pool.map_async(sm_greeks_job, sjobs)
        bres = pool.map(barrier_job, jobs)
        gres = gres.get()
        sres = sres.get()
    lines = [f"lsv/host/validate_products.py, {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC: "
             f"{os.path.basename(SURF)}, the Monte Carlo with {a.paths * a.seeds} paths, 48 steps a day, the march's "
             "leverage",
             "", "Barrier options: prices in units of the forward to the maturity (undiscounted); spot barriers "
             "moving with the carry; continuous monitoring unless said.",
             "  raw: the bracketing absorbing marches (monitored at their steps); cv: with the Black-Scholes control "
             "variate (what lsvfpga.products returns)", ""]
    for nm, _ in (BARRIERS if jobs else []):
        for st in steps:
            rs = [r for r in bres if r["name"] == nm and r["steps"] == st]
            m = mc.combine([r["mc"] for r in rs])
            r = rs[0]
            lines.append(f"{nm}, {st} steps (barrier vol {r['sig']:.3f}, control variate at {r['cvvol']:.3f})")
            lines.append("    MC vanilla   " + "  ".join(f"{v:.5f}+-{e:.5f}" for v, e in zip(m.vanilla, m.vanilla_se))
                         + "     march - MC " + " ".join(f"{u - v:+.5f}" for u, v in zip(r["van"], m.vanilla)))
            lines.append("    MC KO        " + "  ".join(f"{v:.5f}+-{e:.5f}" for v, e in zip(m.ko, m.ko_se))
                         + f"     no-touch {m.survival:.4f}+-{m.survival_se:.4f}")
            for k in ("raw", "cv"):
                lines.append(f"    {k:4s} - MC    " + "  ".join(f"{u - v:+.5f}       " for u, v in zip(r[k], m.ko))
                             + f"     no-touch {r['s' + k] - m.survival:+.4f}")
        lines.append("")
    if sres:
        lines += [f"Barrier option greeks with the smile moving with the spot (sticky moneyness, "
                  f"lsvfpga.products.barrier_greeks, {steps[-1]} steps, bump {prd.BUMP:g}): the procedure with the "
                  "float64 march against the Monte Carlo of the same bumps (common random numbers); the knock-outs' "
                  "dV/dF and F d2V/dF2, the no-touch's change per unit relative move and its second derivative", ""]
        md = np.mean([r["mc_delta"] for r in sres], axis=0)
        mg = np.mean([r["mc_gamma"] for r in sres], axis=0)
        r = sres[0]
        lines.append(f"{SM_GREEKS[0]}, strikes {SM_GREEKS[1]['strikes']}")
        lines.append("    knock-out delta march " + " ".join(f"{v:+.4f}" for v in r["march_delta"]) + "   MC "
                     + " ".join(f"{v:+.4f}" for v in md))
        lines.append("    knock-out gamma march " + " ".join(f"{v:.3f}" for v in r["march_gamma"]) + "   MC "
                     + " ".join(f"{v:.3f}" for v in mg))
        nt = np.mean([rr["mc_nt"] for rr in sres], axis=0)
        lines.append(f"    no-touch delta march {r['march_nt'][0]:+.4f} MC {nt[0]:+.4f};  gamma march "
                     f"{r['march_nt'][1]:+.3f} MC {nt[1]:+.3f}")
        lines.append("")
    if gres:
        lines += ["Greeks (forward delta dV/dF and gamma F d2V/dF2, the leverage frozen as a function of the level): "
                  "the march's bumped second density against the Monte Carlo's bumped start (common random numbers), "
                  "and Black's at the desk's marks (sticky strike)", ""]
    for nm, _ in (GREEKS if gres else []):
        rs = [r for r in gres if r["name"] == nm]
        md = np.mean([r["md"] for r in rs], axis=0)
        mg = np.mean([r["mg"] for r in rs], axis=0)
        sd = np.std([r["md"] for r in rs], axis=0, ddof=1) / math.sqrt(len(rs)) if len(rs) > 1 else 0 * md
        r = rs[0]
        lines.append(f"{nm}")
        for j in range(len(r["ks"])):
            lines.append(f"    k {r['ks'][j]:+.3f} {'C' if r['calls'][j] else 'P'}: delta march {r['delta'][j]:+.4f} "
                         f"MC {md[j]:+.4f} (+-{sd[j]:.4f}) Black {r['bsd'][j]:+.4f};  gamma march {r['gamma'][j]:.3f} "
                         f"MC {mg[j]:.3f} Black {r['bsg'][j]:.3f}")
        lines.append("")
    lines.append(f"({time.time() - t0:.0f} s)")
    text = "\n".join(lines) + "\n"
    print(text)
    with open(a.out, "w") as f:
        f.write(text)


if __name__ == "__main__":
    main()
