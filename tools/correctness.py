#!/usr/bin/env python3
"""Figures that show the engines' numbers are right, and the data behind them.

Each data step runs on the board (or on the bit-accurate simulator with --port sim)
and writes a JSON file to docs/correctness/; `plot` draws every figure from those
files and lsv/docs/products_validation.txt, without a board.

    python3 -s tools/correctness.py pde --port tcp:hft-c5g.local   # the Bates build on the board
    python3 -s tools/correctness.py lsv --port tcp:hft-c5g.local   # the LSV build
    python3 -s tools/correctness.py rb --port tcp:hft-c5g.local    # the rough Bergomi build
    python3 -s tools/correctness.py plot                           # docs/correctness/*.png

pde  The PDE engine's Heston and Bates prices of one chain from 1 day to 1 year
     (model/exp_grid_choice.py's expiries and parameter sets; strikes from -2.5 to
     +2.5 standard deviations, |ln(F/K)| <= 1), on both grids, one march each.  The
     same solves on the bit-accurate simulator, in float64 (model/bates_float.py) on
     the same schedule, and in closed form (model/heston_cf.py).
lsv  The saved BTC and ETH chains of 11 October priced by the LSV engine
     (lsvfpga.chain.price_surface, the stochastic part lsv_float.SURFACES'): every
     quote with the market's bid and ask and the desk's mark, each march's final
     marginal as the engine read it back, and the checks that need no reference.
rb   Rough Bergomi on the 9 October BTC chain at the fit of rbergomi/README.md
     (H 0.01, eta 2.37, rho -0.46), the solve repeated with independent seeds:
     E[F_T/F_0] - 1 per expiry with its standard error, every price's standard
     error, static arbitrage of the prices.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "correctness")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def save(name: str, data: dict):
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, name)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)
    print(f"wrote {os.path.relpath(path, ROOT)}")


def floats(a) -> list:
    """A JSON list of floats (None for nan), rounded to what a double holds."""
    return [None if not np.isfinite(v) else float(v) for v in np.asarray(a, dtype=np.float64).ravel()]


# ----------------------------------------------------------------------------------------------------------------
# pde: the Bates build

MONEYS = np.arange(-10, 11) / 4.0           # strikes at -2.5 ... +2.5 standard deviations
TABLE_MONEYS = (-2.0, -1.0, 0.0, 1.0, 2.0)  # the error tables' (docs/design.md, README Numbers)


def cmd_pde(a):
    sys.path.insert(0, os.path.join(ROOT, "host"))
    from hestonfpga import pde, session         # puts model/ on the path
    import adi_float as af
    import bates_float as bj
    import exp_grid_choice as eg
    from grid import Grid, interp2
    from heston_cf import implied_vol, put_bates, puts_bates

    L, info = session.connect(a.port)
    if info["simulated"] and a.port != "sim":
        sys.exit(f"no board at {a.port}: {info['note']}")
    if not info.get("jump_lanes") or info.get("grids", 1) < 2:
        sys.exit("the board is not the Bates build (jump unit and both grids): program bates_c5g.sof")
    S, sinfo = session.connect("sim", build="bates")
    where = "the bit-accurate simulator" if info["simulated"] else f"the board on {info['port']}"
    print(f"PDE engine: {where}, {info['clk_hz'] / 1e6:.0f} MHz; against the simulator, float64 and the closed form")
    T = np.array(eg.DAYS, dtype=float) / 365.0
    runs = []
    for name, (par, v0, jp) in eg.SETS.items():
        for model in ("heston", "bates"):
            jumps = jp if model == "bates" else None
            lam, mu, de = (jp.lam, jp.mu, jp.delta) if jumps else (0.0, 0.0, 0.1)
            atm = [implied_vol(put_bates(0.0, t, v0, lam=lam, mu_j=mu, delta=de, **par), 0.0, t) for t in T]
            q = [(k, float(m), float(m * atm[k] * math.sqrt(T[k]))) for k in range(len(T)) for m in MONEYS
                 if abs(m * atm[k] * math.sqrt(T[k])) <= 1.0]
            idx = np.array([k for k, _, _ in q])
            xs = np.array([x for _, _, x in q])
            cf = np.empty(len(q))
            for k, t in enumerate(T):
                sel = idx == k
                cf[sel] = puts_bates(xs[sel], t, v0, lam=lam, mu_j=mu, delta=de, **par)
            for grid in ("short", "wide"):
                got = {}
                for tag, link in (("board", L), ("sim", S)):
                    cl = pde.PdeClient(link, grid=grid, total_steps=50)
                    cl.load_chain(T, xs, idx, lam_max=eg.LAM_MAX if jumps else 0.0)
                    t0 = time.time()
                    p, _ = cl.solve(par["kappa"], par["theta"], par["sigma"], par["rho"], v0,
                                    lam=lam, mu_j=mu, delta=de)
                    got[tag] = (np.array(p, dtype=np.float64), cl.last_status, cl.last_cycles, time.time() - t0)
                    sched = cl.schedule
                g = Grid.profile(grid)
                _, snaps = bj.solve(g, af.Params(**par), sched, jumps)
                fl = np.array([interp2(g, snaps[k + 1], x - (float(jumps.shift(T[k])) if jumps else 0.0), v0)
                               for k, _, x in q])
                pb, status, cycles, secs = got["board"]
                ps = got["sim"][0]
                ivb = np.array([implied_vol(p, x, T[k]) for p, (k, _, x) in zip(pb, q)])
                ivc = np.array([implied_vol(p, x, T[k]) for p, (k, _, x) in zip(cf, q)])
                same = int(np.sum(pb == ps))
                tab = np.isin(np.array([m for _, m, _ in q]), TABLE_MONEYS)
                worst = np.max(np.abs(ivb - ivc)[tab]) * 100.0
                print(f"  {name:7s} {model:6s} {grid:5s}: {len(q)} quotes, {same} identical to the simulator, "
                      f"|board - float64| <= {np.max(np.abs(pb - fl)):.1e}, worst against the closed form "
                      f"{worst:.2f} vol pts (0, +-1, +-2 sd); status {status}, {cycles} clocks, {secs:.2f} s",
                      flush=True)
                runs.append(dict(set=name, model=model, grid=grid, params=dict(par, v0=v0, lam=lam, mu_j=mu, delta=de),
                                 T=floats(T), k=[int(k) for k in idx], m=[m for _, m, _ in q], x=floats(xs),
                                 board=floats(pb), sim=floats(ps), float64=floats(fl), closed=floats(cf),
                                 iv_board=floats(ivb), iv_closed=floats(ivc), status=int(status), cycles=int(cycles),
                                 identical=same))
    save("pde.json", dict(device=info_text(info), when=utc_now(), runs=runs,
                          note="p: undiscounted put in units of the strike at x = ln(F/K); 50 time steps; "
                               "model/exp_grid_choice.py's chain and parameter sets"))


def info_text(info: dict) -> str:
    if info.get("simulated"):
        return "the bit-accurate simulator"
    return f"the board on {info.get('port')}, id 0x{info['id']:08x}, {info.get('clk_hz', 0) / 1e6:.0f} MHz"


# ----------------------------------------------------------------------------------------------------------------
# lsv: the LSV build

LSV_CHAINS = ("surface_btc_2026-10-11.json", "surface_eth_2026-10-11.json")


def cmd_lsv(a):
    sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
    from lsvfpga import session as lsession     # puts lsv/model on the path
    from lsvfpga.chain import price_surface
    from lsvfpga.client import LsvClient
    import lsv_fixed as fx
    import lsv_float as lf
    import smiles

    L, info = lsession.connect(a.port)
    if info["simulated"] and a.port != "sim":
        sys.exit(f"no board at {a.port}: {info['note']}")
    print(f"LSV engine: {info_text(info)}")
    cl = LsvClient(L, info)
    chains = []
    for name in LSV_CHAINS:
        surf = smiles.load(os.path.join(ROOT, "lsv", "data", name))
        t0 = time.time()
        res = price_surface(cl, surf, lf.SURFACES[name])
        rf = res.reference_free()
        arb = rf["arbitrage"]
        marg = []
        for (profile, T_end, S0), d in zip(res.marginals, rf["marginals"]):
            x = lf.make_grid(profile).x
            marg.append(dict(profile=profile, T_days=float(T_end * 365.0), x=floats(x),
                             density=floats(S0.astype(np.float64) / float(1 << fx.DF)),
                             mass_bits=int(d["mass_bits"]), mass=float(d["mass"]), forward=float(d["forward"]),
                             negative=float(d.get("negative", 0.0))))
        checks = {n: dict(worst=float(getattr(arb, n).worst), count=int(getattr(arb, n).count),
                          checked=int(getattr(arb, n).checked)) for n in ("bounds", "monotone", "convex", "parity",
                                                                          "calendar")}
        print(f"  {name}: {sum(len(k) for k in res.k)} quotes in {len(res.T)} expiries, {len(res.runs)} marches, "
              f"{time.time() - t0:.1f} s; {arb.summary()}")
        for d in marg:
            print(f"    march to {d['T_days']:.2f} d ({d['profile']}): mass {d['mass_bits']:+d} bits, "
                  f"E[e^x] - 1 = {d['forward']:+.1e}")
        chains.append(dict(name=name, source=surf.source if hasattr(surf, "source") else name,
                           T=floats(res.T), k=[floats(v) for v in res.k], call=[[bool(c) for c in v] for v in res.call],
                           price=[floats(v) for v in res.price], iv=[floats(v) for v in res.iv],
                           desk=[floats(v) for v in res.desk], bid=[floats(v) for v in res.bid],
                           ask=[floats(v) for v in res.ask], unpriced=[int(n) for n in res.unpriced],
                           marches=[dict(steps=int(r.steps), cycles=int(r.cycles), flags=str(r.flags)) for r in res.runs],
                           marginals=marg, arbitrage=dict(checks, quotes=int(arb.quotes), expiries=int(arb.expiries),
                                                          tol=float(arb.tol))))
    save("lsv.json", dict(device=info_text(info), when=utc_now(), chains=chains,
                          note="prices in units of the forward; implied vols as fractions; k = ln(K/F)"))


# ----------------------------------------------------------------------------------------------------------------
# rb: the rough Bergomi build

RB_CHAIN = os.path.join("rbergomi", "data", "deribit_btc_options_2026-10-09.csv")
RB_PARAMS = (0.01, 2.37, -0.46)             # rbergomi/README.md: seven of eight fits at 262 144 paths
RB_SEED = 0x5EED1234


def cmd_rb(a):
    sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
    from rbfpga import calib, chain, client, session as rsession
    from rb_float import RbParams

    L, info = rsession.connect(a.port)
    if info["simulated"] and a.port != "sim":
        sys.exit(f"no board at {a.port}: {info.get('note')}")
    rows, now = chain.read_snapshot(os.path.join(ROOT, RB_CHAIN))
    q = chain.build_quotes(rows, now, min_days=0.25, max_days=400.0)
    cl = client.RbClient(L, info)
    sch = cl.schedule(q.expiries, per_expiry=32)
    npaths = a.paths or ((1 << 14) if info["simulated"] else (1 << 18))
    H, eta, rho = RB_PARAMS
    p = RbParams(H=H, eta=eta, rho=rho, xi0=calib.bootstrap_xi0(q), lg=0.0)
    print(f"rough Bergomi engine: {info_text(info)}; {len(q)} quotes in {len(q.expiries)} expiries, {npaths} paths, "
          f"{a.replicates} seeds")
    t0 = time.time()
    first = cl.solve(sch, p, npaths, k=q.k, seg=q.ei, call=q.is_call, seed=RB_SEED, lev=1.0)
    free = client.reference_free(cl, sch, p, npaths, q.k, q.ei, q.is_call, seed=RB_SEED, replicates=a.replicates,
                                 lev=1.0)
    arb = free["arbitrage"]
    print(f"  {time.time() - t0:.1f} s; {arb.summary()}")
    print("  E[F_T/F_0] - 1: " + ", ".join(f"{t * 365:.1f} d {v:+.1e} ({z:+.1f} se)"
                                            for t, v, z in zip(q.expiries, free["forward"], free["z"])))
    save("rb.json", dict(device=info_text(info), when=utc_now(), chain=RB_CHAIN, params=dict(H=H, eta=eta, rho=rho),
                         npaths=int(npaths), replicates=int(free["replicates"]), T=floats(q.expiries),
                         forward=floats(free["forward"]), forward_se=floats(free["forward_se"]), z=floats(free["z"]),
                         k=floats(q.k), seg=[int(s) for s in q.ei], call=[bool(c) for c in q.is_call],
                         price=floats(first.price), price_se=floats(free["price_se"]), iv=floats(first.iv),
                         market_iv=floats(q.iv), half_spread=floats(q.half_spread),
                         arbitrage={n: dict(worst=float(getattr(arb, n).worst), count=int(getattr(arb, n).count),
                                            checked=int(getattr(arb, n).checked))
                                    for n in ("bounds", "monotone", "convex", "parity", "calendar")},
                         cycles=int(first.cycles)))


# ----------------------------------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("pde", "lsv", "rb", "pde-more", "lsv-more", "rb-more"):
        s = sub.add_parser(name, help="tools/correctness_more.py" if name.endswith("-more") else None)
        s.add_argument("--port", default="auto", help="auto, a serial port, tcp:HOST[:PORT], or sim")
        if name == "rb":
            s.add_argument("--paths", type=int, default=0, help="paths per solve (default 262 144 on the board)")
            s.add_argument("--replicates", type=int, default=6)
        if name in ("pde-more", "rb-more"):
            s.add_argument("--only", default="", help="variance: redo only that part, into the saved JSON")
    s = sub.add_parser("plot")
    s.add_argument("--only", default="", help="comma-separated figure names")
    a = ap.parse_args()
    if a.cmd == "plot":
        import correctness_plots
        return correctness_plots.main(a.only.split(",") if a.only else None)
    if a.cmd.endswith("-more"):
        import correctness_more
        return getattr(correctness_more, "cmd_" + a.cmd.replace("-more", "_more"))(a)
    {"pde": cmd_pde, "lsv": cmd_lsv, "rb": cmd_rb}[a.cmd](a)


if __name__ == "__main__":
    main()
