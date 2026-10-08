"""Does the fixed-point filter still track when every trade is an
observation - returns over irregular gaps of a fraction of a second?

A Heston path is sampled at random times (exponential gaps, none shorter
than the host's --min-dt) and run through the fixed-point filter and a
float64 reference.  Error measure: rms of ln(v_estimate / v_true).

    python3 model/exp_pf_ticks.py

What this does not show: real ticks.  A simulated path has no bid-ask
bounce and no price grid; on a real feed, spacings far below a tenth of a
second mostly measure those (that is why --min-dt exists).
"""
from __future__ import annotations

import math

import numpy as np

import pf_fixed as pf
from pf_float import FloatPF

YEAR = 365.0 * 86400.0
PAR = dict(kappa=6.0, theta=0.30, sigma=1.5, rho=-0.3)


def simulate(gaps_s, v0: float, seed: int):
    """Heston returns over the given gaps (Euler, 8 substeps per gap) and the variance at the start of each."""
    rng = np.random.default_rng(seed)
    k, th, sg, rho = PAR["kappa"], PAR["theta"], PAR["sigma"], PAR["rho"]
    v = v0
    r = np.zeros(len(gaps_s))
    vs = np.zeros(len(gaps_s))
    for i, g in enumerate(gaps_s):
        vs[i] = v
        h = g / YEAR / 8
        acc = 0.0
        for _ in range(8):
            z1, z2 = rng.standard_normal(2)
            zv = rho * z1 + math.sqrt(1.0 - rho * rho) * z2
            acc += math.sqrt(max(v, 1e-8) * h) * z1 - 0.5 * v * h
            v = abs(v + k * (th - v) * h + sg * math.sqrt(max(v, 1e-8) * h) * zv)
        r[i] = acc
    return r, vs


def main():
    burn = 500
    print("gaps between observations           filter              rms ln(v_est / v)    float64, 4096 particles")
    for mean_gap, min_gap, n in ((0.5, 0.2, 6000), (0.25, 0.1, 6000), (1.5, 1.0, 4000)):
        gaps = np.maximum(np.random.default_rng(1).exponential(mean_gap, n), min_gap)
        r, v = simulate(gaps, 0.25, 7)
        dts = gaps / YEAR
        fl = FloatPF(4096, seed=3, **PAR)
        fl.init(0.3, 0.25 * 2 * math.log(2))
        vf = np.array([2.0 ** (-2.0 * fl.step(float(x), float(d))) for x, d in zip(r, dts)])
        e_float = math.sqrt(np.mean((np.log(vf[burn:]) - np.log(v[burn:])) ** 2))
        for P in (4, 2):
            eng = pf.PfEngine(pf.PfConfig(P=P, LNP=10, LNM=7, seed=0x5EED0001))
            eng.init(pf.to_l(0.3), int(0.25 * (1 << 32)))
            est = np.array([pf.l_to_v(eng.step(pf.make_obs(float(x), float(d), **PAR)).mean) for x, d in zip(r, dts)])
            e_fix = math.sqrt(np.mean((np.log(est[burn:]) - np.log(v[burn:])) ** 2))
            print(f"mean {gaps.mean():4.2f} s, at least {min_gap:3.1f} s, {gaps.sum() / 60:4.0f} min   "
                  f"{P} x 1024 fixed point       {e_fix:.4f}              {e_float:.4f}"
                  + (f"   ({eng.degenerate} degenerate steps)" if eng.degenerate else ""), flush=True)


if __name__ == "__main__":
    main()
