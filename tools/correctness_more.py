"""More checks of the engines' numbers, most of them needing no reference at all
(tools/correctness.py lsv-more, pde-more, rb-more; README *Correctness*).

lsv-more (the LSV build)
    refinement   the saved BTC, ETH and SPY chains priced with the default steps and twice them: the gap
                 estimates each price's time-step error
    variance     each march's final marginal gives E[-2 ln(S/F)], the expected total variance; the desk
                 surface gives the same by replication (its out-of-the-money prices over all strikes)
    american     American and European prices of SPY options under three carries: American >= European,
                 >= the exercise value; no early exercise of a call without dividends (Merton), nor of
                 anything at zero rates
    greeks       BTC 11 Oct's delta and gamma with the forward bumped by 0.5, 1 and 2 %
    hedging      every cycle the service recorded on 12 and 13 October (~/lsv_runs): the engine's delta
                 and Black-Scholes's for every quote, Deribit's mark and the forward, for the hedged P&L
                 from one cycle to the next; and the service's held and refitted Heston rms
pde-more (the Bates build)
    refinement   model/exp_grid_choice.py's chain at 50 and 100 steps on both grids, against the closed form
    symmetry     every quote also from the mirrored solve (the model in the share measure), through parity
    variance     out-of-the-money prices over a dense strike grid against the model's expected variance
    greeks       vega from the engine against two solves; gamma against the bump size, board and float64
    arbitrage    Heston and Bates fitted on the board to saved BTC and ETH chains: static arbitrage
    holdout      the fit at the service's first recorded cycle, priced at later cycles, against fits there
    filter       the particle filter on the recorded 4 October bars: PIT, standardised returns, degeneracy
rb-more (the rough Bergomi build)
    refinement   the 9 October chain at 32 and 64 steps per expiry
    paths        the standard error against the number of paths, from independent seeds
    skew         the at-the-money skew at seven expiries, H 0.05, 0.1 and 0.3: its slope in log-log
    variance     out-of-the-money prices over a dense strike grid against the forward variance curve
    rng          the engine's normal draws (the bit-accurate model's, the board's bit for bit): moments,
                 correlations; the rough driver's variance against t^(2H)
"""
from __future__ import annotations

import csv
import datetime as dt
import glob
import json
import math
import os
import sys
import time

import numpy as np

from correctness import OUT, ROOT, floats, info_text, save, utc_now

RUNS = os.path.expanduser("~/lsv_runs")


def _connect_lsv(port):
    sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
    from lsvfpga import session as lsession
    from lsvfpga.client import LsvClient
    L, info = lsession.connect(port)
    if info["simulated"] and port != "sim":
        sys.exit(f"no board at {port}: {info['note']}")
    if info["id"] != 0x4C535633:
        sys.exit(f"the board is not the LSV build (id 0x{info['id']:08x}): program lsv_c5g.sof")
    return LsvClient(L, info), info


# ----------------------------------------------------------------------------------------------------------------
# lsv-more

LSV_REFINE = ("surface_btc_2026-10-11.json", "surface_eth_2026-10-11.json", "surface_spy_2026-10-16.json")
AM_CARRIES = ((0.0, 0.0), (0.04, 0.0), (0.0, 0.04), (0.04, 0.015))
AM_STRIKES = (0.85, 0.90, 0.95, 1.00, 1.05, 1.10, 1.15)       # K / F(T)
GREEK_BUMPS = (0.005, 0.01, 0.02)
HEDGE_DYNAMICS = ("model", "sticky_moneyness", "sticky_strike")


def _replicated_variance(surf, n: int) -> float:
    """E[-2 ln(S_T/F)] from the desk surface at expiry n: twice its out-of-the-money prices (units of the forward)
    over k = ln(K/F), weighted e^-k."""
    sys.path.insert(0, os.path.join(ROOT, "model"))
    from scipy.stats import norm
    T = float(surf.T[n])
    k = np.linspace(-4.0, 4.0, 8001)
    s = np.asarray(surf.iv(n, k), dtype=np.float64) * math.sqrt(T)
    d1 = -k / s + 0.5 * s
    d2 = d1 - s
    call = norm.cdf(d1) - np.exp(k) * norm.cdf(d2)
    put = call - 1.0 + np.exp(k)
    otm = np.where(k < 0.0, put, call)
    return float(2.0 * np.trapz(otm * np.exp(-k), k))


def _window_variances(surf, n: int, x: np.ndarray, m: np.ndarray, windows=(1.0, 2.0)):
    """The expected variance over |ln(K/F)| <= w only, from a final marginal (masses m at x = ln(S/F)) and from the
    desk surface at expiry n: twice the out-of-the-money prices over those strikes, weighted e^-k.  Beyond the
    quotes the surface's wings are its extrapolation, so the windows near the quotes are the fair comparison."""
    from scipy.stats import norm
    T = float(surf.T[n])
    S = np.exp(x)
    out = []
    for w in windows:
        k = np.linspace(-w, w, 4001)
        put = np.array([np.sum(m * np.maximum(np.exp(kk) - S, 0.0)) for kk in k])
        call = np.array([np.sum(m * np.maximum(S - np.exp(kk), 0.0)) for kk in k])
        vm = float(2.0 * np.trapz(np.where(k < 0.0, put, call) * np.exp(-k), k))
        s_ = np.asarray(surf.iv(n, k), dtype=np.float64) * math.sqrt(T)
        d1 = -k / s_ + 0.5 * s_
        c = norm.cdf(d1) - np.exp(k) * norm.cdf(d1 - s_)
        vs = float(2.0 * np.trapz(np.where(k < 0.0, c - 1.0 + np.exp(k), c) * np.exp(-k), k))
        out.append(dict(window=w, marginal=vm, surface=vs))
    return out


def cmd_lsv_more(a):
    cl, info = _connect_lsv(a.port)
    from lsvfpga.chain import price_surface
    from lsvfpga import products as prd
    from lsvfpga.american import AmericanPricer, FlatCarry
    import lsv_fixed as fx
    import lsv_float as lf
    import smiles
    from hestonfpga import market
    print(f"LSV engine: {info_text(info)}", flush=True)
    out = dict(device=info_text(info), when=utc_now())

    # refinement, and the marginals' variance against the surface's
    out["refinement"], out["variance"] = [], []
    for name in LSV_REFINE:
        surf = smiles.load(os.path.join(ROOT, "lsv", "data", name))
        sv = lf.SURFACES[name]
        t0 = time.time()
        b = price_surface(cl, surf, sv)
        d = price_surface(cl, surf, sv, fine_steps=2 * lf.FINE_STEPS, coarse_steps=2 * lf.COARSE_STEPS)
        gap = np.concatenate([(d.iv[n] - b.iv[n]) for n in range(len(b.T))]) * 100
        ok = np.isfinite(gap)
        print(f"  refinement {name}: {int(ok.sum())} quotes, |iv(2x steps) - iv| median {np.median(np.abs(gap[ok])):.4f}"
              f", largest {np.max(np.abs(gap[ok])):.4f} vol pts ({time.time() - t0:.1f} s)", flush=True)
        out["refinement"].append(dict(name=name, T=floats(b.T), k=[floats(v) for v in b.k],
                                      call=[[bool(c) for c in v] for v in b.call],
                                      iv=[floats(v) for v in b.iv], iv2=[floats(v) for v in d.iv],
                                      price=[floats(v) for v in b.price], price2=[floats(v) for v in d.price],
                                      desk=[floats(v) for v in b.desk], bid=[floats(v) for v in b.bid],
                                      ask=[floats(v) for v in b.ask], unpriced=[int(n) for n in b.unpriced],
                                      steps=[lf.FINE_STEPS, lf.COARSE_STEPS]))
        for (profile, T_end, S0) in b.marginals:
            x = lf.make_grid(profile).x
            m = S0.astype(np.float64) / float(1 << fx.DF)
            n = int(np.argmin(np.abs(np.asarray(surf.T) - T_end)))
            vm = float(np.sum(m * (-2.0 * x)))
            vs = _replicated_variance(surf, n)
            print(f"    variance to {T_end * 365:.2f} d ({profile}): marginal {vm:.6f}, surface {vs:.6f} "
                  f"({(vm / vs - 1) * 100:+.3f} %)", flush=True)
            out["variance"].append(dict(name=name, profile=profile, T=float(T_end), marginal=vm, surface=vs,
                                        windows=_window_variances(surf, n, x, m)))

    # American bounds on SPY
    name = "surface_spy_2026-10-16.json"
    surf = smiles.load(os.path.join(ROOT, "lsv", "data", name))
    sv = lf.SURFACES[name]
    Ts = [float(surf.T[n]) for n in (4, 8, 11)]               # 7, 28 and 91 days
    out["american"] = []
    for r, q in AM_CARRIES:
        carry = FlatCarry(spot=1.0, r=r, q=q)
        pr = AmericanPricer(cl, surf, sv, carry)
        opts = [(T, kf * float(carry.F(T)), call) for T in Ts for kf in AM_STRIKES for call in (False, True)]
        t0 = time.time()
        res = pr.price_many(opts)
        rows = []
        for (T, K, call), rr in zip(opts, res):
            unit = float(carry.D(T) * carry.F(T))
            intrinsic = max(1.0 - K, 0.0) if call else max(K - 1.0, 0.0)
            rows.append(dict(T=T, K_over_F=K / float(carry.F(T)), call=bool(call), american=float(rr.american),
                             european_backward=float(rr.european_backward),
                             european_forward=None if rr.european_forward is None else float(rr.european_forward),
                             premium=float(rr.premium), intrinsic=intrinsic / unit, status=int(rr.status)))
        prem = np.array([x["premium"] for x in rows])
        callp = np.array([x["premium"] for x in rows if x["call"]])
        putp = np.array([x["premium"] for x in rows if not x["call"]])
        print(f"  American r {r} q {q}: {len(rows)} options, premium min {prem.min():+.2e}; calls' largest "
              f"{np.max(np.abs(callp)):.2e}, puts' largest {np.max(np.abs(putp)):.2e}; American - exercise value "
              f">= {min(x['american'] - x['intrinsic'] for x in rows):+.2e} ({time.time() - t0:.1f} s)", flush=True)
        out["american"].append(dict(r=r, q=q, rows=rows))

    # greeks at three bumps
    name = "surface_btc_2026-10-11.json"
    surf = smiles.load(os.path.join(ROOT, "lsv", "data", name))
    sv = lf.SURFACES[name]
    out["greeks"] = []
    for h in GREEK_BUMPS:
        t0 = time.time()
        g = prd.greeks(cl, surf, sv, h=h)
        out["greeks"].append(dict(h=h, T=floats(g.T), k=[floats(v) for v in g.k], call=[[bool(c) for c in v]
                                                                                        for v in g.call],
                                  delta=[floats(v) for v in g.delta], gamma=[floats(v) for v in g.gamma],
                                  bs_delta=[floats(v) for v in g.bs_delta], bs_gamma=[floats(v) for v in g.bs_gamma],
                                  h_used=floats(g.h_used)))
        print(f"  greeks with the forward bumped by {h:.3f}: {sum(len(v) for v in g.delta)} quotes "
              f"({time.time() - t0:.1f} s)", flush=True)

    # the service's records: hedging and the held Heston part
    out["hedging"] = []
    cyc = {}
    path = os.path.join(RUNS, "BTC_cycles.csv")
    if os.path.exists(path):
        with open(path) as f:
            for row in csv.DictReader(f):
                cyc[row["snapshot_utc"]] = row
    out["held"] = [dict(snapshot=s, action=r["heston_action"], held=r["heston_held_rms"],
                        refit=r["heston_refit_rms"], rms=r["rms"], inside=r["inside"], quotes=r["quotes"])
                   for s, r in sorted(cyc.items())]
    files = sorted(glob.glob(os.path.join(RUNS, "2026-*", "BTC", "*_surface.json")))
    t0 = time.time()
    for fs in files:
        fc = fs.replace("_surface.json", "_chain.csv")
        if not os.path.exists(fc):
            continue
        surf = smiles.load(fs)
        snap = dt.datetime.strptime(surf.now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        key = snap.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        if key not in cyc:
            continue
        r = cyc[key]
        try:
            sv = lf.SvParams(*[float(r[c]) for c in ("kappa", "theta", "xi", "rho", "v0")])
            g = prd.greeks(cl, surf, sv, dynamics=HEDGE_DYNAMICS)
        except Exception as e:                    # a cycle the engine could not price: left out, said why
            print(f"  {key}: left out ({e})", flush=True)
            continue
        rows, now = market.read_snapshot(fc)
        by = {x.name: x for x in rows}
        quotes = []
        for n in range(len(surf.T)):
            names = [q.name for q in surf.quotes if q.n == n]
            for j, nm in enumerate(names):
                x = by.get(nm)
                if x is None or not (x.mark_iv > 0.0):
                    continue
                quotes.append([nm, float(surf.T[n]), float(x.strike), float(x.forward), float(x.mark_iv),
                               bool(x.is_call), float(g.bs_delta[n][j])]
                              + [float(g.by_dynamics[dn][0][n][j]) for dn in HEDGE_DYNAMICS])
        out["hedging"].append(dict(snapshot=key, quotes=quotes,
                                   columns=["name", "T", "K", "F", "mark_iv", "call", "bs_desk"]
                                   + [f"lsv_{dn}" for dn in HEDGE_DYNAMICS]))
        if len(out["hedging"]) % 10 == 0:
            print(f"  hedging: {len(out['hedging'])} cycles ({time.time() - t0:.0f} s)", flush=True)
    print(f"  hedging: {len(out['hedging'])} cycles of {len(files)} recorded ({time.time() - t0:.0f} s)", flush=True)
    save_hedging(out.pop("hedging"), out)
    save("lsv_more.json", out)


def _r7(v):
    return float(f"{v:.7g}") if isinstance(v, float) else v


def save_hedging(cycles: list, meta: dict, name: str = "lsv_hedging.json.gz"):
    """The hedging inputs (every recorded cycle's quotes, forwards, marks and deltas) to 7 significant figures,
    gzipped: tens of thousands of rows."""
    import gzip
    data = dict(device=meta.get("device"), when=meta.get("when"),
                cycles=[dict(c, quotes=[[_r7(v) for v in q] for q in c["quotes"]]) for c in cycles])
    path = os.path.join(OUT, name)
    with gzip.open(path + ".tmp", "wt") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    print(f"wrote {os.path.relpath(path, ROOT)}")


# ----------------------------------------------------------------------------------------------------------------
# pde-more

PDE_STEPS = (50, 100)
VS_DAYS = (7, 30, 91, 182)
VS_XMAX, VS_N = 2.2, 61                         # strikes per expiry: out to |ln(F/K)| 2.2, sinh-spaced


def _sinh_grid(xmax: float, n: int, dx0: float) -> np.ndarray:
    """n points (odd: 0 among them) from -xmax to xmax, about dx0 apart at the money, wider out."""
    u = np.linspace(-1.0, 1.0, n)
    want = dx0 * (n - 1) / 2.0 / xmax             # = b / sinh(b)
    lo, hi = 1e-6, 30.0
    for _ in range(100):
        b = 0.5 * (lo + hi)
        if b / math.sinh(b) > want:
            lo = b
        else:
            hi = b
    b = 0.5 * (lo + hi)
    return xmax * np.sinh(b * u) / math.sinh(b)


def _sinh_integral(f: np.ndarray, x: np.ndarray) -> float:
    """int f dx over a _sinh_grid: Simpson's rule in u, where x(u) = xmax sinh(b u) / sinh(b) is smooth (the kink
    of an out-of-the-money price at x = 0 falls on a panel's edge)."""
    n = len(x)
    u = np.linspace(-1.0, 1.0, n)
    xmax = x[-1]
    lo, hi = 1e-6, 30.0                          # recover b from the grid itself: x[1] = xmax sinh(b u1) / sinh(b)
    for _ in range(200):
        bb = 0.5 * (lo + hi)
        if xmax * math.sinh(bb * u[-2]) / math.sinh(bb) > x[-2]:
            lo = bb                              # sinh(b u) / sinh(b) falls as b grows
        else:
            hi = bb
    bb = 0.5 * (lo + hi)
    dxdu = xmax * bb * np.cosh(bb * u) / math.sinh(bb)
    g = f * dxdu
    h = u[1] - u[0]
    return float(h / 3.0 * (g[0] + g[-1] + 4.0 * g[1:-1:2].sum() + 2.0 * g[2:-1:2].sum()))
GAMMA_H = np.logspace(-4.0, -1.0, 13)
ARB_CHAINS = ("deribit_btc_options_2026-10-11.csv", "deribit_eth_options_2026-10-11.csv")
HOLDOUT_HOURS = (0.0, 1.0 / 12.0, 0.5, 1.0, 2.0, 4.0, 8.0, 12.0, 18.0)
PF_SETS = (("the filter's default model", dict(kappa=10.0, theta=0.09, sigma=2.0, rho=-0.1)),
           ("a quarter of its vol of vol", dict(kappa=10.0, theta=0.09, sigma=0.5, rho=-0.1)))
PF_BARS = os.path.join("host", "data", "deribit_btc_perp_1m_2026-10-04.csv")


def _mirror(par: dict, lam: float, mu: float, de: float):
    """The model in the share measure (pde.PdeClient.solve's mirrored run): kappa - rho sigma, kappa theta over
    that, -rho; the jumps' intensity lam (1 + kbar), their mean -mu - delta^2."""
    km = par["kappa"] - par["rho"] * par["sigma"]
    kbar = math.expm1(mu + 0.5 * de * de)
    return dict(kappa=km, theta=par["kappa"] * par["theta"] / km, sigma=par["sigma"], rho=-par["rho"]), \
        lam * (1.0 + kbar), -mu - de * de


def cmd_pde_more(a):
    sys.path.insert(0, os.path.join(ROOT, "host"))
    from hestonfpga import bars, calib, feeds, market, pde, pricing, session
    from hestonfpga import pf as pfc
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
    print(f"PDE engine and filter: {info_text(info)}", flush=True)
    out = dict(device=info_text(info), when=utc_now())
    T = np.array(eg.DAYS, dtype=float) / 365.0

    def solve(cl, par, v0, lam, mu, de):
        p, dp = cl.solve(par["kappa"], par["theta"], par["sigma"], par["rho"], v0, lam=lam, mu_j=mu, delta=de)
        return np.array(p, dtype=np.float64), np.array(dp, dtype=np.float64)

    # refinement (time steps, the two grids) and put-call symmetry (the mirrored solve)
    only = getattr(a, "only", "")
    out["refine"] = [] if only != "variance" else None
    for name, (par, v0, jp) in (eg.SETS.items() if only != "variance" else ()):
        for model in ("heston", "bates"):
            jumps = jp if model == "bates" else None
            lam, mu, de = (jp.lam, jp.mu, jp.delta) if jumps else (0.0, 0.0, 0.1)
            lmx = eg.LAM_MAX if jumps else 0.0
            atm = [implied_vol(put_bates(0.0, t, v0, lam=lam, mu_j=mu, delta=de, **par), 0.0, t) for t in T]
            q = [(k, float(m), float(m * atm[k] * math.sqrt(T[k]))) for k in range(len(T))
                 for m in (-2.0, -1.0, 0.0, 1.0, 2.0) if abs(m * atm[k] * math.sqrt(T[k])) <= 1.0]
            idx = np.array([k for k, _, _ in q])
            xs = np.array([x for _, _, x in q])
            tau = T[idx]
            cf = np.empty(len(q))
            for k, t in enumerate(T):
                cf[idx == k] = puts_bates(xs[idx == k], t, v0, lam=lam, mu_j=mu, delta=de, **par)
            rec = dict(set=name, model=model, T=floats(T), k=[int(v) for v in idx], m=[m for _, m, _ in q],
                       x=floats(xs), closed=floats(cf), iv_closed=floats(pricing.implied_vols(cf, xs, tau)))
            for grid in ("short", "wide"):
                for steps in PDE_STEPS:
                    cl = pde.PdeClient(L, grid=grid, total_steps=steps)
                    cl.load_chain(T, xs, idx, lam_max=lmx)
                    p, _ = solve(cl, par, v0, lam, mu, de)
                    rec[f"{grid}_{steps}"] = floats(p)
                    rec[f"iv_{grid}_{steps}"] = floats(pricing.implied_vols(p, xs, tau))
                mp, lm, mm = _mirror(par, lam, mu, de)
                cl = pde.PdeClient(L, grid=grid, total_steps=50)
                cl.load_chain(T, -xs, idx, lam_max=lmx)
                try:
                    pm, _ = solve(cl, mp, v0, lm, mm, de)
                    ex = np.exp(xs)
                    pmx = ex * pm - ex + 1.0
                    rec[f"mirror_{grid}"] = floats(pmx)
                    rec[f"iv_mirror_{grid}"] = floats(pricing.implied_vols(pmx, xs, tau))
                except ValueError as e:
                    rec[f"mirror_{grid}"] = rec[f"iv_mirror_{grid}"] = None
                    print(f"    {name} {model} {grid}: no mirrored solve ({e})", flush=True)
            ivc = np.array(rec["iv_closed"])
            line = []
            for grid in ("short", "wide"):
                e50 = np.nanmax(np.abs(np.array(rec[f"iv_{grid}_50"]) - ivc)) * 100
                dt_ = np.nanmax(np.abs(np.array(rec[f"iv_{grid}_100"]) - np.array(rec[f"iv_{grid}_50"]))) * 100
                mg = (np.nanmax(np.abs(np.array(rec[f"iv_mirror_{grid}"]) - np.array(rec[f"iv_{grid}_50"]))) * 100
                      if rec[f"iv_mirror_{grid}"] is not None else float("nan"))
                line.append(f"{grid}: true {e50:.2f}, steps {dt_:.2f}, mirror {mg:.2f}")
            gg = np.nanmax(np.abs(np.array(rec["iv_short_50"]) - np.array(rec["iv_wide_50"]))) * 100
            print(f"  {name:7s} {model:6s} worst vol pts: " + "; ".join(line) + f"; short vs wide {gg:.2f}",
                  flush=True)
            out["refine"].append(rec)

    # variance swaps from the prices: E[-2 ln(F_T/F)] = 2 (int_{x>0} p dx + int_{x<0} c dx), p, c per unit strike
    def variance():
        res = []
        Tv = np.array(VS_DAYS, dtype=float) / 365.0
        for name, (par, v0, jp) in eg.SETS.items():
            for model in ("heston", "bates"):
                jumps = jp if model == "bates" else None
                lam, mu, de = (jp.lam, jp.mu, jp.delta) if jumps else (0.0, 0.0, 0.1)
                grids = []
                for t in Tv:                    # dense at the money, out to the engine's 2.2 (the jumps' tails)
                    sd = implied_vol(put_bates(0.0, t, v0, lam=lam, mu_j=mu, delta=de, **par), 0.0, t) * math.sqrt(t)
                    grids.append(_sinh_grid(VS_XMAX, VS_N, 0.25 * sd))
                xs_all = np.concatenate(grids)
                idx_all = np.repeat(np.arange(len(Tv)), VS_N)
                cl = pde.PdeClient(L, grid="short", total_steps=50)
                cl.load_chain(Tv, xs_all, idx_all, lam_max=eg.LAM_MAX if jumps else 0.0)
                p, _ = solve(cl, par, v0, lam, mu, de)
                kbar = math.expm1(mu + 0.5 * de * de)
                for n, t in enumerate(Tv):
                    x = grids[n]
                    pn = p[idx_all == n]
                    pc = puts_bates(x, t, v0, lam=lam, mu_j=mu, delta=de, **par)
                    otm_b = np.where(x > 0.0, pn, pn + np.exp(x) - 1.0)
                    otm_c = np.where(x > 0.0, pc, pc + np.exp(x) - 1.0)
                    k_, th = par["kappa"], par["theta"]
                    theory = th * t + (v0 - th) * (-math.expm1(-k_ * t)) / k_ + 2.0 * lam * t * (kbar - mu)
                    vb, vc = 2.0 * _sinh_integral(otm_b, x), 2.0 * _sinh_integral(otm_c, x)
                    res.append(dict(set=name, model=model, T=float(t), board=float(vb), closed=float(vc),
                                    theory=float(theory), strikes=VS_N, x_max=VS_XMAX))
                last = res[-len(Tv):]
                print(f"  variance {name:7s} {model:6s}: board / model - 1 " +
                      ", ".join(f"{r['T'] * 365:.0f} d {(r['board'] / r['theory'] - 1) * 100:+.3f} %" for r in last) +
                      "; closed-form prices on the same strikes " +
                      ", ".join(f"{(r['closed'] / r['theory'] - 1) * 100:+.3f} %" for r in last), flush=True)
        return res

    if getattr(a, "only", "") == "variance":
        with open(os.path.join(OUT, "pde_more.json")) as f:
            out = json.load(f)
        out["variance"] = variance()
        out["variance_when"] = utc_now()
        save("pde_more.json", out)
        return
    out["variance"] = variance()

    # greeks: vega two ways; delta and gamma against the bump, the board against float64
    par, v0, jp = eg.SETS["btc"]
    rr = next(r for r in out["refine"] if r["set"] == "btc" and r["model"] == "heston")
    xs, idx = np.array(rr["x"]), np.array(rr["k"])
    cl = pde.PdeClient(L, grid="short", total_steps=50)
    cl.load_chain(T, xs, idx)
    p0, dp = solve(cl, par, v0, 0.0, 0.0, 0.1)
    hv = 0.01 * v0
    pu, _ = solve(cl, par, v0 + hv, 0.0, 0.0, 0.1)
    pd, _ = solve(cl, par, v0 - hv, 0.0, 0.0, 0.1)
    out["vega"] = dict(set="btc", model="heston", grid="short", v0=v0, h=hv, T=floats(T), k=[int(v) for v in idx],
                       m=rr["m"], x=floats(xs), engine=floats(dp), bumped=floats((pu - pd) / (2.0 * hv)),
                       price=floats(p0))
    rel = np.abs((pu - pd) / (2.0 * hv) / dp - 1.0)
    print(f"  vega: the engine's dp/dv0 against two solves at v0 +- 1 %: median {np.median(rel):.1e}, largest "
          f"{np.max(rel):.1e} relative", flush=True)
    Tg = np.array([7.0, 91.0]) / 365.0
    atm = [implied_vol(put_bates(0.0, t, v0, **par), 0.0, t) for t in Tg]
    pts, keys = [], []
    for n, t in enumerate(Tg):
        for m in (-1.0, 0.0, 1.0):
            x0 = m * atm[n] * math.sqrt(t)
            keys.append((n, m, x0))
            pts.append((n, x0))
            for h in GAMMA_H:
                pts += [(n, x0 - h), (n, x0 + h)]
    cl = pde.PdeClient(L, grid="short", total_steps=50)
    cl.load_chain(Tg, [x for _, x in pts], [n for n, _ in pts])
    pb, _ = solve(cl, par, v0, 0.0, 0.0, 0.1)
    g = Grid.profile("short")
    _, snaps = bj.solve(g, af.Params(**par), cl.schedule, None)
    pf_ = np.array([interp2(g, snaps[n + 1], x, v0) for n, x in pts])
    gam = []
    per = 1 + 2 * len(GAMMA_H)
    for j, (n, m, x0) in enumerate(keys):
        b, f = pb[j * per:(j + 1) * per], pf_[j * per:(j + 1) * per]
        gam.append(dict(T=float(Tg[n]), m=m, x=x0, board=floats(b), float64=floats(f)))
    out["gamma"] = dict(set="btc", model="heston", grid="short", h=floats(GAMMA_H), points=gam)
    print(f"  gamma: {len(keys)} strikes x {len(GAMMA_H)} bumps, the board and float64", flush=True)

    # static arbitrage on chains fitted on the board
    out["arbitrage"] = []
    for fn in ARB_CHAINS:
        rows, now = market.read_snapshot(os.path.join(ROOT, "host", "data", fn))
        cs = market.build_calib_set(rows, now, min_days=0.5, max_days=400.0, max_abs_x=1.0)
        for model in ("heston", "bates"):
            t0 = time.time()
            cl = pde.PdeClient(L, grid="auto", total_steps=50, otm=True)
            res = calib.calibrate(cl, cs, None, model=model, clock=False)
            lam_max = calib.BOX["lam"][1] if model == "bates" else 0.0
            table = pricing.price_rows(cl, rows, now, res.params, cs.expiries, max_abs_x=1.0, fit_names=cs.names,
                                       lam_max=lam_max, clock=res.clock)
            chk = pricing.reference_free(table)
            out["arbitrage"].append(dict(
                chain=fn, model=model, grid=cl.g.name, params={k: float(v) for k, v in res.params.items()},
                rms=float(table.rms_vol()), rms_fit=float(table.rms_vol(only_fit=True)),
                checks={nm: dict(count=int(getattr(chk, nm).count), checked=int(getattr(chk, nm).checked),
                                 worst=float(getattr(chk, nm).worst))
                        for nm in ("bounds", "monotone", "convex", "parity", "calendar")},
                options=[[float(o.days), float(-o.x), float(o.model), bool(o.is_call), float(o.model_iv),
                          float(o.mark_iv)] for o in table.options]))
            print(f"  {fn} {model}: rms {table.rms_vol():.2f} vol pts; {chk.summary()} ({time.time() - t0:.0f} s)",
                  flush=True)

    # holdout: the fit at the service's first cycle, on later cycles, against fits made there
    files = sorted(glob.glob(os.path.join(RUNS, "2026-*", "BTC", "*_chain.csv")))
    snaps_ = []
    for fc in files:
        rows, now = market.read_snapshot(fc)
        snaps_.append((now, fc))
    snaps_.sort()
    out["holdout"] = []
    if snaps_:
        t_first = snaps_[0][0]
        picks = []
        for h in HOLDOUT_HOURS:
            best = min(snaps_, key=lambda s: abs((s[0] - t_first).total_seconds() / 3600.0 - h))
            if best not in picks:
                picks.append(best)
        for model in ("heston", "bates"):
            lam_max = calib.BOX["lam"][1] if model == "bates" else 0.0
            cl = pde.PdeClient(L, grid="auto", total_steps=50, otm=True)
            rows0, now0 = market.read_snapshot(picks[0][1])
            cs0 = market.build_calib_set(rows0, now0, min_days=0.5, max_days=400.0, max_abs_x=1.0)
            t0 = time.time()
            fit0 = calib.calibrate(cl, cs0, None, model=model, clock=False)
            res_rows = []
            for now, fc in picks:
                rows, now = market.read_snapshot(fc)
                cs = market.build_calib_set(rows, now, min_days=0.5, max_days=400.0, max_abs_x=1.0)
                held = pricing.price_rows(cl, rows, now, fit0.params, cs.expiries, max_abs_x=1.0,
                                          fit_names=cs.names, lam_max=lam_max).rms_vol(only_fit=True)
                fit = calib.calibrate(cl, cs, dict(fit0.params), model=model, clock=False)
                fresh = pricing.price_rows(cl, rows, now, fit.params, cs.expiries, max_abs_x=1.0,
                                           fit_names=cs.names, lam_max=lam_max).rms_vol(only_fit=True)
                hours = (now - t_first).total_seconds() / 3600.0
                res_rows.append(dict(hours=hours, snapshot=now.isoformat(timespec="seconds"), held=float(held),
                                     refit=float(fresh), quotes=len(cs)))
                print(f"  holdout {model}: {hours:5.2f} h, held {held:.2f}, refitted {fresh:.2f} vol pts", flush=True)
            out["holdout"].append(dict(model=model, first=picks[0][0].isoformat(timespec="seconds"),
                                       params={k: float(v) for k, v in fit0.params.items()}, rows=res_rows,
                                       seconds=time.time() - t0))

    # the particle filter on the recorded bars
    pc = pfc.PfClient(L, burst=min(1 << info["pf_lnb"], 1024))
    tb, cb = feeds.read_bars_csv(os.path.join(ROOT, PF_BARS))
    to, ro, do = bars.observations_from_bars(tb, cb, tb[1] - tb[0])
    to, ro, do = (np.asarray(v, dtype=np.float64) for v in (to, ro, do))
    out["filter"] = dict(bars=PF_BARS, times=floats(to), returns=floats(ro), dts=floats(do), runs=[])
    for label, par in PF_SETS:
        pc.set_model(**par)
        pc.init(0.09)
        v_hat, sd = pc.run(ro, do)
        out["filter"]["runs"].append(dict(label=label, params=par, prior=[0.09, 0.25], v_hat=floats(v_hat),
                                          sd_l=floats(sd), degenerate=int(pc.degenerate)))
        print(f"  filter, {label}: {len(ro)} observations, {pc.degenerate} degenerate steps", flush=True)
    save("pde_more.json", out)


# ----------------------------------------------------------------------------------------------------------------
# rb-more

RB_CHAIN = os.path.join("rbergomi", "data", "deribit_btc_options_2026-10-09.csv")
RB_PARAMS = (0.01, 2.37, -0.46)
RB_SEED = 0x5EED1234
RB_PATHS = 1 << 20
RB_SEEDS = 4
SE_PATHS = tuple(1 << n for n in range(14, 21))
SE_SEEDS = 8
SKEW_CASES = ((0.05, 0.4, -0.7, 0.04), (0.10, 0.4, -0.7, 0.04), (0.30, 0.4, -0.7, 0.04))
SKEW_DAYS = (1, 3, 7, 14, 30, 60, 120)
VS_RB = ((0.10, 1.0, -0.7, 0.04), (0.10, 1.9, -0.9, 0.235 ** 2))   # moderate; heavy tails
VS_RB_DAYS = (7, 30, 91)
VS_RB_K = np.linspace(-12.0, 12.0, 241)        # in standard deviations sqrt(xi0 T)
DRIVER_H = (0.05, 0.10, 0.30)


def _rb_model_checks():
    """No board: the engine's normal draws (rb_fixed.RbEngine, the board's bit for bit) and the rough driver they
    make through the engine's scheme (rb_float.simulate_soe with those draws, as rbergomi/model/exp_paths.py)."""
    sys.path.insert(0, os.path.join(ROOT, "rbergomi", "model"))
    import rb_fixed as rf
    from kernel import make_schedule, model_variance
    from rb_float import RbParams, simulate_soe
    cfg = rf.RbConfig(P=6, NF=8, LNM=5)
    out = dict(driver=[])
    xi_all = None
    for H in DRIVER_H:
        sch = make_schedule(np.array([7.0, 30.0, 91.0, 182.0]) / 365.0, per_expiry=32, min_steps=8)
        p = RbParams(H=H, eta=1.0, rho=-0.7, xi0=0.04)
        inp, plan = rf.make_words(sch, p, cfg, nbatch=128, anti=True)
        res = rf.RbEngine(cfg).run(inp, keep_gauss=True)
        xi = res.state["xi"] / float(1 << rf.GZF)
        _, Y, varY = simulate_soe(sch, p, xi[0], xi[1], xi[2], nf=cfg.NF, return_y=True)
        t = np.asarray(sch.times, dtype=np.float64)[1:]
        emp = Y[:, 1:].var(axis=0)
        out["driver"].append(dict(H=H, paths=int(Y.shape[0]), t=floats(t), empirical=floats(emp),
                                  scheme=floats(np.asarray(varY)[1:]), model=floats(model_variance(t, H))))
        sl = np.polyfit(np.log(t[t > t[-1] / 100]), np.log(emp[t > t[-1] / 100]), 1)[0]
        print(f"  driver H {H}: {Y.shape[0]} paths, {len(t)} steps; log-log slope of Var Y_t {sl:.3f} "
              f"(2H = {2 * H:.2f})", flush=True)
        if xi_all is None:
            xi_all = xi
    # the draws: 3 x paths x steps; antithetic pairs (path 2m + 1 = -path 2m): the even paths only
    z = xi_all[:, 0::2, :]
    flat = z.reshape(3, -1)
    v = flat.ravel()
    n = v.size
    mom = dict(n=int(n), mean=float(v.mean()), var=float(v.var()), skew=float(np.mean(v ** 3) / v.std() ** 3),
               kurt=float(np.mean(v ** 4) / v.var() ** 2))
    qs = np.linspace(0.0005, 0.9995, 400)
    from scipy.stats import norm
    lags = []
    for L_ in range(1, 11):                                     # along the steps of a path
        a_, b_ = z[:, :, :-L_].ravel(), z[:, :, L_:].ravel()
        lags.append(float(np.corrcoef(a_, b_)[0, 1]))
    cross = [float(np.corrcoef(flat[i], flat[j])[0, 1]) for i, j in ((0, 1), (0, 2), (1, 2))]
    pairs = z[0, 0::2, :].ravel(), z[0, 1::2, :].ravel()    # neighbouring (non-partner) paths
    m_ = min(len(pairs[0]), len(pairs[1]))
    cross.append(float(np.corrcoef(pairs[0][:m_], pairs[1][:m_])[0, 1]))
    vals, counts = np.unique(np.round(v, 6), return_counts=True)
    cdf = np.cumsum(counts) / n
    ks = float(np.max(np.abs(cdf - norm.cdf(vals + 0.5 / (1 << 12)))))
    out["rng"] = dict(moments=mom, quantile_p=floats(qs), quantile=floats(np.quantile(v, qs)),
                      normal=floats(norm.ppf(qs)), lag=lags, cross=cross,
                      cross_names=["xi1-xi2", "xi1-xi3", "xi2-xi3", "neighbouring paths"],
                      distinct=int(len(vals)), ks=ks)
    print(f"  draws: {n} normals, mean {mom['mean']:+.1e}, variance {mom['var']:.5f}, skew {mom['skew']:+.1e}, "
          f"kurtosis {mom['kurt']:.4f}; lag correlations within {max(abs(x) for x in lags):.1e}, across draws "
          f"{max(abs(x) for x in cross):.1e}; {len(vals)} distinct values", flush=True)
    return out


def cmd_rb_more(a):
    sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
    from rbfpga import calib, chain, client, session as rsession
    from rb_float import RbParams, skew_formula

    L, info = rsession.connect(a.port)
    if info["simulated"] and a.port != "sim":
        sys.exit(f"no board at {a.port}: {info.get('note')}")
    if info["id"] != 0x52424732:
        sys.exit(f"the board is not the rough Bergomi build (id 0x{info['id']:08x}): program rbergomi_c5g.sof")
    cl = client.RbClient(L, info)
    print(f"rough Bergomi engine: {info_text(info)}", flush=True)
    out = dict(device=info_text(info), when=utc_now())

    def seeds(sch, p, n, k, seg, call, reps, paths):
        rs = [cl.solve(sch, p, paths, k=k, seg=seg, call=call, seed=RB_SEED + 7919 * j) for j in range(reps)]
        return np.array([r.iv for r in rs]), np.array([r.price for r in rs]), np.array([r.mean_forward for r in rs])

    only = getattr(a, "only", "")
    if only == "variance":
        with open(os.path.join(OUT, "rb_more.json")) as f:
            saved = json.load(f)
    rows, now = chain.read_snapshot(os.path.join(ROOT, RB_CHAIN))
    q = chain.build_quotes(rows, now, min_days=0.25, max_days=400.0)
    H, eta, rho = RB_PARAMS
    p = RbParams(H=H, eta=eta, rho=rho, xi0=calib.bootstrap_xi0(q), lg=0.0)

    # refinement: 32 and 64 steps per expiry, four seeds each
    t0 = time.time()
    if only == "variance":
        out = saved
        return _rb_variance(seeds, out, cl, RbParams)
    ref = dict(T=floats(q.expiries), k=floats(q.k), seg=[int(s) for s in q.ei], paths=RB_PATHS, seeds=RB_SEEDS)
    for per in (32, 64):
        sch = cl.schedule(q.expiries, per_expiry=per)
        iv, _, _ = seeds(sch, p, None, q.k, q.ei, q.is_call, RB_SEEDS, RB_PATHS)
        ref[f"iv_{per}"] = [floats(r) for r in iv]
        ref[f"steps_{per}"] = int(sch.nstep)
    out["refine"] = ref
    i32, i64 = np.array(ref["iv_32"]), np.array(ref["iv_64"])
    gap = (i64.mean(0) - i32.mean(0)) * 100
    se = np.sqrt(i64.var(0, ddof=1) / RB_SEEDS + i32.var(0, ddof=1) / RB_SEEDS) * 100
    print(f"  refinement: 64 against 32 steps per expiry, median |gap| {np.nanmedian(np.abs(gap)):.3f} vol pts, "
          f"{int(np.nansum(np.abs(gap) > 2 * se))} of {len(gap)} beyond 2 se ({time.time() - t0:.0f} s)", flush=True)

    # standard error against the number of paths
    t0 = time.time()
    sch = cl.schedule(q.expiries, per_expiry=32)
    out["paths"] = []
    for n in SE_PATHS:
        iv, pr, mf = seeds(sch, p, None, q.k, q.ei, q.is_call, SE_SEEDS, n)
        out["paths"].append(dict(paths=int(n), price_se=floats(pr.std(0, ddof=1)), iv_se=floats(iv.std(0, ddof=1)),
                                 forward_se=floats(mf.std(0, ddof=1))))
    med = [float(np.nanmedian(r["price_se"])) for r in out["paths"]]
    sl = np.polyfit(np.log(SE_PATHS), np.log(med), 1)[0]
    print(f"  paths: median price se from {SE_SEEDS} seeds, 2^14 .. 2^20 paths: log-log slope {sl:.3f} "
          f"({time.time() - t0:.0f} s)", flush=True)

    # the skew's power law
    out["skew"] = []
    for H_, eta_, rho_, xi0 in SKEW_CASES:
        Tk = np.array(SKEW_DAYS, dtype=float) / 365.0
        schk = cl.schedule(Tk, per_expiry=32)
        k, seg = [], []
        for n, t in enumerate(Tk):
            sd = math.sqrt(xi0 * t)
            k += [-0.2 * sd, 0.2 * sd]
            seg += [n, n]
        k, seg = np.array(k), np.array(seg)
        pk = RbParams(H=H_, eta=eta_, rho=rho_, xi0=xi0)
        iv, _, _ = seeds(schk, pk, None, k, seg, k > 0.0, RB_SEEDS, RB_PATHS)
        sk = (iv[:, 1::2] - iv[:, 0::2]) / (k[1::2] - k[0::2])
        m_ = sk.mean(0)
        short = Tk <= 14.0 / 365.0 + 1e-9
        slope = float(np.polyfit(np.log(Tk[short]), np.log(np.abs(m_[short])), 1)[0])
        out["skew"].append(dict(H=H_, eta=eta_, rho=rho_, xi0=xi0, T=floats(Tk), skew=floats(m_),
                                skew_se=floats(sk.std(0, ddof=1) / math.sqrt(RB_SEEDS)),
                                first_order=floats(skew_formula(H_, eta_, rho_, Tk)), slope=slope))
        print(f"  skew H {H_}: log-log slope over 1 to 14 days {slope:+.3f} (H - 1/2 = {H_ - 0.5:+.2f})", flush=True)

    _rb_variance(seeds, out, cl, RbParams, save_it=False)
    out.update(_rb_model_checks())
    save("rb_more.json", out)


def _rb_variance(seeds, out, cl, RbParams, save_it: bool = True):
    """Variance swaps from the prices: E[-2 ln(F_T/F)] = 2 int OTM(k) dk with the engine's prices per unit strike
    (k = ln(K/F)), against xi0 T; strikes out to 12 standard deviations sqrt(xi0 T)."""
    out["variance"] = []
    Tv = np.array(VS_RB_DAYS, dtype=float) / 365.0
    schv = cl.schedule(Tv, per_expiry=32)
    for H_, eta_, rho_, xi0 in VS_RB:
        k = np.concatenate([VS_RB_K * math.sqrt(xi0 * t) for t in Tv])
        seg = np.repeat(np.arange(len(Tv)), len(VS_RB_K))
        pv = RbParams(H=H_, eta=eta_, rho=rho_, xi0=xi0)
        _, pr, mf = seeds(schv, pv, None, k, seg, k > 0.0, RB_SEEDS, RB_PATHS)
        vs = []
        for n, t in enumerate(Tv):
            kk = k[seg == n]
            each = [2.0 * np.trapz(pr[j][seg == n], kk) for j in range(RB_SEEDS)]     # prices per unit strike
            vs.append(dict(T=float(t), board=float(np.mean(each)),
                           se=float(np.std(each, ddof=1) / math.sqrt(RB_SEEDS)), theory=float(xi0 * t),
                           k_max=float(kk[-1]), forward=float(np.mean(mf[:, n]) - 1.0)))
        out["variance"].append(dict(H=H_, eta=eta_, rho=rho_, xi0=xi0, sd_max=float(VS_RB_K[-1]), rows=vs))
        print(f"  variance swaps, eta {eta_}: " + ", ".join(f"{r['T'] * 365:.0f} d {(r['board'] / r['theory'] - 1) * 100:+.2f} % "
                                                         f"(se {r['se'] / r['theory'] * 100:.2f} %)" for r in vs), flush=True)
    if save_it:
        save("rb_more.json", out)
