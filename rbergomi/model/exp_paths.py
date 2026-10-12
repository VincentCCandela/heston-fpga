"""Path statistics of the engine (rb_fixed.py) against float64 and against Black-Scholes.

    python3 rbergomi/model/exp_paths.py            # everything (a few seconds; run_all.py runs this)
    python3 rbergomi/model/exp_paths.py --quick    # parts 1 and 2 with fewer paths

1. Integer against float64 with the same Gaussians: the engine's own draws
   through rb_float's scheme, path by path, for every statistic (the
   forward, the running maximum and minimum, the Asian average, with and
   without windows) and every knock-out decision.
2. eta = 0, where the engine is Black-Scholes on its grid: forward-start
   options against the Black formula (exact), the discretely monitored
   products against an independent float64 simulation of the same dates
   (z-scores: a date too many or too few shows), and a one-touch against
   the continuous formula with the Broadie-Glasserman-Kou shift of the
   barrier (an approximation: a check of the monitoring convention).
3. Rough Bergomi: the engine's scheme (rb_float.simulate_soe) against the
   exact simulation of the variance process (Cholesky) for path products,
   statistically, as rb_float.py does for European ones.
"""
from __future__ import annotations

import argparse
import math
import sys
import time

import numpy as np

import rb_fixed as rf
from kernel import Schedule, make_schedule
from rb_float import (RbParams, exact_factor, gaussians, norm_cdf, path_statistics, put_black, simulate_exact,
                      simulate_soe)

PS = rf.PathSpec
LN2 = math.log(2.0)


def engine_R(out: rf.EngineOutput, plan: rf.HostPlan, exact: bool = False) -> (np.ndarray, np.ndarray):
    """Every path's statistic as a ratio to F_w, as the histograms value it (f = 2^key from the 2^x
    table, or the Asian key itself) or, with exact, 2^key; and its knock-out flag.  (npaths, nseg)."""
    K = out.state["paths_key"]
    R = np.zeros(K.shape)
    for s in range(K.shape[0]):
        if plan.key[s] == rf.KEY_AVG:
            R[s] = (np.maximum(K[s], 0) >> (rf.XF - rf.FF)).astype(float) * plan.f_scale(s)
        elif exact:
            R[s] = 2.0 ** (K[s] / float(1 << rf.XF))
        else:
            R[s] = rf.pow2_f(K[s])[0].astype(float) / float(1 << rf.FF)
    return R.T, out.state["paths_knocked"].T


def pair_mean_se(v: np.ndarray, anti: bool = True):
    """Mean and standard error of per-path values (antithetic pairs averaged first)."""
    if anti:
        v = v.reshape(-1, 2).mean(axis=1)
    return float(v.mean()), float(v.std(ddof=1) / math.sqrt(len(v)))


def part1(quick: bool) -> bool:
    print("1. integer engine against float64, the same Gaussians, path by path")
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    ok = True
    cases = [
        ("BTC-like", RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=[0.3, 0.25, 0.2, 0.22]), [3, 10, 30, 60],
         [PS("max", up=1.08), PS("min", down=0.9), PS("avg", window=True, up=1.2),
          PS("fwd", window=True, up=1.15, down=0.85)]),
        ("rough, H = 0.01", RbParams(H=0.01, eta=2.4, rho=-0.45, xi0=0.25), [1, 7, 28],
         [PS("avg"), PS("fwd", window=True, down=0.8), PS("max", up=1.3)]),
        ("equity-like", RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=[0.03, 0.04, 0.05]), [30, 91, 365],
         [PS("min", down=0.93), PS("avg", window=True), PS("max", window=True, up=1.2)]),
    ]
    for name, p, days, specs in cases:
        sch = make_schedule(np.array(days) / 365.0, per_expiry=16, min_steps=4)
        inp, plan = rf.make_words(sch, p, cfg, nbatch=32 if quick else 128, anti=True, path=specs, ki=True)
        out = rf.RbEngine(cfg).run(inp, keep_paths=True, keep_gauss=True)
        xi = out.state["xi"] / float(1 << rf.GZF)
        Xp = simulate_soe(sch, p, xi[0], xi[1], xi[2], nf=cfg.NF, path=True)
        Rf, knf = path_statistics(sch, Xp, specs)
        Rk, kni = engine_R(out, plan, exact=True)
        Rh, _ = engine_R(out, plan)
        print(f"   {name}: {Rk.shape[0]} paths, {sch.nstep} steps")
        for s, ps in enumerate(specs):
            d = np.log(Rk[:, s]) - np.log(Rf[:, s])         # the key's own error (the datapath)
            dh = np.log(Rh[:, s]) - np.log(Rf[:, s])        # and as the histogram values it
            flip = int(np.count_nonzero(kni[:, s] != knf[:, s]))
            good = np.sqrt(np.mean(d * d)) < 5e-5 and np.abs(d).max() < 3e-4 and abs(dh.mean()) < 3e-5 and \
                flip <= max(2, Rk.shape[0] // 500)
            ok &= good
            print(f"      {ps.stat:3s}{' (window)' if ps.window else '         '}: the key's ln R off by {np.sqrt(np.mean(d * d)):.1e} "
                  f"rms ({np.abs(d).max():.1e} worst); valued by the 2^x table {np.sqrt(np.mean(dh * dh)):.1e} rms, "
                  f"mean {dh.mean():+.1e}; knocked out {kni[:, s].mean():.3f} against {knf[:, s].mean():.3f} "
                  f"({flip} decided otherwise){'' if good else '   <-- FAIL'}")
    return ok


def gbm_paths(sch: Schedule, xi0: float, n: int, rng) -> np.ndarray:
    """ln(F/F_0) at every grid point for Black-Scholes with variance rate xi0: exact in law."""
    v = xi0 * sch.step_h
    Z = rng.standard_normal((n, sch.nstep))
    X = np.zeros((n, sch.nstep + 1))
    X[:, 1:] = np.cumsum(np.sqrt(v) * Z - 0.5 * v, axis=1)
    return X


def one_touch_bgk(B: float, sigma: float, T: float, dt: float) -> float:
    """P(max F >= B F_0) for continuous monitoring, zero rates, with the barrier moved up by
    exp(0.5826 sigma sqrt(dt)) (Broadie, Glasserman and Kou 1997) for monitoring every dt."""
    b = math.log(B) + 0.5826 * sigma * math.sqrt(dt)
    s = sigma * math.sqrt(T)
    return float(norm_cdf((-b - 0.5 * s * s) / s) + math.exp(-b) * norm_cdf((-b + 0.5 * s * s) / s))


def part2(quick: bool) -> bool:
    print("2. eta = 0: the engine is Black-Scholes on its grid")
    cfg = rf.RbConfig(P=6, NF=8, LNM=5)
    vol = 0.6
    p = RbParams(H=0.1, eta=0.0, rho=-0.7, xi0=vol * vol)
    sch = make_schedule(np.array([30, 60, 91, 182]) / 365.0, per_expiry=32, min_steps=cfg.P)
    specs = [PS("max"), PS("avg", window=True), PS("fwd", window=True, up=1.1, down=0.92), PS("min")]
    nb = 64 if quick else 512
    t0 = time.time()
    inp, plan = rf.make_words(sch, p, cfg, nbatch=nb, anti=True, path=specs, ki=True, seed=0x0BADC0DE)
    out = rf.RbEngine(cfg).run(inp, keep_paths=True)
    R, kn = engine_R(out, plan)
    te = time.time() - t0
    nref = 200_000 if quick else 1_000_000
    rng = np.random.default_rng(20261009)
    Rr, knr = [], []
    for _ in range(nref // 100_000):
        a, b = path_statistics(sch, gbm_paths(sch, vol * vol, 100_000, rng), specs)
        Rr.append(a)
        knr.append(b)
    Rr, knr = np.concatenate(Rr), np.concatenate(knr)
    T, dt = sch.expiries, sch.h
    w2 = vol * vol * (T[2] - T[1])
    products = [
        ("one-touch at 1.1, 30 days (the maximum)", lambda r, k: (r[:, 0] >= 1.1).astype(float)),
        ("lookback call, strike 1.05, 30 days", lambda r, k: np.maximum(r[:, 0] - 1.05, 0.0)),
        ("Asian call, 30 to 60 days (a window)", lambda r, k: np.maximum(r[:, 1] - 1.0, 0.0)),
        ("forward-start call 60 to 91 days, double knock-out 0.92 / 1.1",
         lambda r, k: np.where(k[:, 2], 0.0, np.maximum(r[:, 2] - 1.0, 0.0))),
        ("the same, knock-in", lambda r, k: np.where(k[:, 2], np.maximum(r[:, 2] - 1.0, 0.0), 0.0)),
        ("lookback put on the minimum 60 to 182 days, strike 0.95",
         lambda r, k: np.maximum(0.95 - r[:, 3], 0.0)),
    ]
    ok = True
    print(f"   {R.shape[0]} engine paths ({te:.0f} s), {Rr.shape[0]} float64 Black-Scholes paths on the same "
          f"{sch.nstep} dates; vol {vol:.0%}")
    for name, pay in products:
        m, se = pair_mean_se(pay(R, kn))
        mr, ser = pair_mean_se(pay(Rr, knr), anti=False)
        z = (m - mr) / math.hypot(se, ser)
        ok &= abs(z) < 4.0
        print(f"      {name:62s} engine {m:.5f} +- {se:.5f}, float64 {mr:.5f} +- {ser:.5f}: z = {z:+.2f}")
    # forward-start calls and puts against Black (exact: the return over a window is lognormal)
    worst = 0.0
    for K in (0.85, 0.95, 1.0, 1.05, 1.2):
        pay = np.maximum(R[:, 2] - K, 0.0) if K >= 1.0 else np.maximum(K - R[:, 2], 0.0)
        m, se = pair_mean_se(pay)
        k = math.log(K)
        ex = float(put_black(k, w2)) * K + (0.0 if K < 1.0 else 1.0 - K)      # Black, undiscounted, F_w = 1
        worst = max(worst, abs(m - ex) / se)
    ok &= worst < 4.0
    print(f"      forward-start calls and puts 60 to 91 days, strikes 0.85 .. 1.2, against Black: worst "
          f"{worst:.2f} standard errors")
    # one-touch: the continuous formula with the BGK shift (an approximation of the discrete dates)
    pt = float(np.mean(Rr[:, 0] >= 1.1))
    bgk = one_touch_bgk(1.1, vol, float(T[0]), float(dt[0]))
    cont = one_touch_bgk(1.1, vol, float(T[0]), 0.0)
    good = abs(bgk - pt) < 0.01 * pt + 3 * math.sqrt(pt * (1 - pt) / len(Rr))
    ok &= good
    print(f"      one-touch at 1.1, 30 days, {sch.nsteps[0]} dates: float64 {pt:.4f}; continuous formula {cont:.4f}, with "
          f"the BGK shift {bgk:.4f}{'' if good else '   <-- FAIL'}")
    return ok


def part3() -> bool:
    print("3. rough Bergomi: the engine's scheme against the exact variance process, path products")
    p = RbParams(H=0.1, eta=1.5, rho=-0.8, xi0=0.09)
    T, n = 0.5, 48
    sch = Schedule([T / 2, T], [n // 2, n // 2])
    specs = [PS("max", up=1.15), PS("avg", window=True)]
    Lf = exact_factor(sch.times, p.H)
    rng = np.random.default_rng(1009)
    res = {"exact": [], "soe": []}
    for rep in range(4):
        g = gaussians(40000, n, rng)
        for name, Xp in (("exact", simulate_exact(sch, p, *g, factor=Lf, path=True)),
                         ("soe", simulate_soe(sch, p, *g, nf=10, path=True))):
            R, kn = path_statistics(sch, Xp, specs)
            res[name].append([np.mean(R[:, 0] >= 1.1), np.mean(np.maximum(R[:, 0] - 1.05, 0.0)),
                              np.mean(np.where(kn[:, 0], 0.0, 1.0)), np.mean(np.maximum(R[:, 1] - 1.0, 0.0))])
    dif = np.array(res["soe"]) - np.array(res["exact"])
    m, se = dif.mean(axis=0), dif.std(axis=0, ddof=1) / 2.0
    names = ["one-touch 1.1, 3 months", "lookback call 1.05", "no-touch 1.15", "Asian call, months 3 to 6"]
    ok = True
    for nm, a, b, e in zip(names, m, se, np.array(res["exact"]).mean(axis=0)):
        print(f"      {nm:28s} exact {e:.4f}, scheme - exact {a:+.5f} +- {b:.5f}")
        ok &= abs(a) < max(4 * b, 0.02 * abs(e))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    ok = part1(args.quick)
    ok &= part2(args.quick)
    if not args.quick:
        ok &= part3()
    print(f"({time.time() - t0:.0f} s)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
