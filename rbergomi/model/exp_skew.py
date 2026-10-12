"""The signature of rough volatility, on the engine's own arithmetic: the
at-the-money skew d sigma_BS / dk explodes like T^(H - 1/2) for short
expiries, where classical stochastic volatility gives a flat skew.

At first order in eta (Bergomi-Guyon 2012) the skew is

    rho eta sqrt(2H) / (2 (H + 1/2)(H + 3/2)) T^(H - 1/2)       (rb_float.skew_formula)

and the same expression is the T -> 0 limit for any eta (Bayer, Friz,
Gulisashvili, Horvath, Stemper 2019).  The bit-accurate model of the engine
(rb_fixed.RbEngine) prices seven expiries from a day to four months in one
solve; the skew is the slope of the implied vol between the edges nearest
k = -0.2 and +0.2 standard deviations (same paths on both sides).

    python3 rbergomi/model/exp_skew.py [--quick]
"""
from __future__ import annotations

import math
import sys

import numpy as np

import rb_fixed as rf
from kernel import make_schedule
from rb_float import RbParams, implied_vol, skew_formula

QUICK = "--quick" in sys.argv


def run(H, eta, rho, xi0=0.04, nbatch=None):
    days = np.array([1, 3, 7, 14, 30, 60, 120])
    T = days / 365.0
    sch = make_schedule(T, per_expiry=32, min_steps=8)
    cfg = rf.RbConfig(P=6, NF=8, LNM=5)
    nbatch = nbatch or (128 if QUICK else 512)
    p = RbParams(H=H, eta=eta, rho=rho, xi0=xi0)
    inp, plan = rf.make_words(sch, p, cfg, nbatch=nbatch, anti=True)
    out = rf.RbEngine(cfg).run(inp)
    sk = []
    for s, t in enumerate(T):
        k, put = rf.edge_prices(out, plan, s)
        sd = math.sqrt(xi0 * t)
        j1, j2 = np.argmin(np.abs(k + 0.2 * sd)), np.argmin(np.abs(k - 0.2 * sd))
        iv1 = implied_vol(put[j1], k[j1], t)
        iv2 = implied_vol(put[j2], k[j2], t)
        sk.append((iv2 - iv1) / (k[j2] - k[j1]))
    sk = np.array(sk)
    th = skew_formula(H, eta, rho, T)
    slope = np.polyfit(np.log(T[:4]), np.log(np.abs(sk[:4])), 1)[0]
    print(f"H {H}, eta {eta}, rho {rho}: {nbatch * cfg.batch} paths, {sch.nstep} steps")
    print("   days        " + "".join(f"{d:8d}" for d in days))
    print("   skew engine " + "".join(f"{v:8.3f}" for v in sk))
    print("   first order " + "".join(f"{v:8.3f}" for v in th))
    print(f"   log-log slope over 1 to 14 days: {slope:+.3f}   (H - 1/2 = {H - 0.5:+.3f})")
    return slope


if __name__ == "__main__":
    cases = [(0.10, 0.4, -0.7, 0.04), (0.05, 0.4, -0.7, 0.04), (0.30, 0.4, -0.7, 0.04), (0.10, 1.9, -0.9, 0.235 ** 2)]
    worst = max(abs(run(H, eta, rho, xi0) - (H - 0.5)) for H, eta, rho, xi0 in cases)
    print(f"worst |slope - (H - 1/2)| = {worst:.3f}")
    print("PASS" if worst < 0.07 else "FAIL")
    sys.exit(0 if worst < 0.07 else 1)
