"""How much of the discretisation error is the forward's time step, and what
fixes it?  (This experiment decided the forward update of the engine.)

The variance process is simulated once on a fine grid (the hybrid scheme,
2048 steps); every coarser scheme uses the same path sampled every r-th
point, with the increments of Z and Z_perp summed - the same Brownian
paths at every resolution, so the differences below are bias, not noise.
v = v_{i-1} = xi0 h exp(eta Y_{i-1} - ...), xi1 = dZ / sqrt(h), w = rho xi1 + rho' xi3:

    left      X += sqrt(v) w - v/2                                              the textbook (Ito) step
    raw       X += sqrt(v) (w + rho beta (xi1^2 - 1)) - v (1/2 + rho^2 beta^2)  leverage term, not normalised
    engine    X += sqrt(v / N) (w + rho beta (xi1^2 - 1)) - v/2,   N = 1 + 2 rho^2 beta^2   (what the engine does)
    full      X += sqrt(v / N') (w + beta (xi1 w - rho)) - v/2,     N' = 1 + beta^2 (1 + rho^2)
              beta = (eta/2) sqrt(2H) h^H / ((H + 1/2)(H + 3/2))                  (kernel.leverage_beta)

Why: over one cell the variance moves with the new part of Y, J_t =
int_{t_{i-1}}^t K(t - s) dZ_s, so int sqrt(V) dW = sqrt(V_{i-1}) (dW +
(eta/2) int J dW + ...).  The left-point step drops the iterated integral -
the leverage inside every cell - and its skew converges like h^(2H)
(Bayer, Fukasawa, Nakahara 2022 show 2H is the general weak rate), i.e.
hardly at all for H ~ 0.1.  The projection of int J dZ on xi1^2 - 1 is
beta sqrt(h) (beta is the short-time skew's constant), of int J dZ_perp on
xi1 xi3 the same.  The first-order expansion of sqrt(V) leaves out the
second-order term that keeps E[V] fixed, so "raw" adds beta^2 of variance
per step and converges to the wrong limit (about 0.4 vol points high at
the money, even at 2048 steps); dividing by sqrt(N) keeps every step's
variance at v exactly.  "full", which also moves the perpendicular part,
over-corrects at practical step counts; "engine" is the most accurate of
the four there and costs one table and one small multiply per lane.

    python3 rbergomi/model/exp_euler.py [--quick]
"""
from __future__ import annotations

import math
import sys

import numpy as np

from kernel import leverage_beta
from rb_float import RbParams, gaussians, implied_vol, mc_otm, simulate_hybrid

QUICK = "--quick" in sys.argv
SCHEMES = ("left", "raw", "engine", "full")


def run(p: RbParams, T: float, nfine: int, coarse, npaths: int, seed: int = 5):
    rng = np.random.default_rng(seed)
    rr = math.sqrt(1.0 - p.rho ** 2)
    sd = math.sqrt(p.xi0 * T)
    ks = np.array([-2, -1, 0, 1, 2]) * sd
    acc = {}
    done = 0
    while done < npaths:
        n = min(4096, npaths - done)
        x1, x2, x3 = gaussians(n, nfine, rng, antithetic=True)
        _, Y, var = simulate_hybrid(T, nfine, p, x1, x2, x3, return_y=True)
        for m in coarse:
            r = nfine // m
            h = T / m
            v = p.xi0 * h * np.exp(p.eta * Y[:, ::r][:, :-1] - 0.5 * p.eta ** 2 * var[::r][None, :-1])
            xi1 = x1.reshape(n, m, r).sum(axis=2) / math.sqrt(r)
            xi3 = x3.reshape(n, m, r).sum(axis=2) / math.sqrt(r)
            sv = np.sqrt(v)
            w = p.rho * xi1 + rr * xi3
            b = float(leverage_beta(h, p.H, p.eta))
            lev = p.rho * b * (xi1 ** 2 - 1.0)
            X = {"left": (sv * w - 0.5 * v).sum(axis=1),
                 "raw": (sv * (w + lev) - v * (0.5 + (p.rho * b) ** 2)).sum(axis=1),
                 "engine": (sv / math.sqrt(1.0 + 2.0 * (p.rho * b) ** 2) * (w + lev) - 0.5 * v).sum(axis=1),
                 "full": (sv / math.sqrt(1.0 + b * b * (1.0 + p.rho ** 2)) * (w + b * (xi1 * w - p.rho))
                          - 0.5 * v).sum(axis=1)}
            for name in SCHEMES:
                acc.setdefault((name, m), []).append(mc_otm(X[name], ks) * n)
        done += n
    iv = {}
    for key, lst in acc.items():
        pr = np.sum(lst, axis=0) / npaths
        iv[key] = np.array([implied_vol(pp, kk, T, call=kk > 0) for pp, kk in zip(pr, ks)])
    ref = iv[("engine", coarse[-1])]
    print(f"T = {T * 365:g} d, H = {p.H}, eta = {p.eta}, rho = {p.rho}, {npaths} paths, hybrid Y on {nfine} steps.")
    print("   reference (engine step, finest grid), implied vol % at k = -2..+2 sd: "
          + " ".join(f"{x * 100:6.2f}" for x in ref))
    print("   error against it in vol points:")
    for m in coarse:
        for name in SCHEMES:
            e = (iv[(name, m)] - ref) * 100
            print(f"   {m:5d} steps  {name:6s}: " + " ".join(f"{x:+6.2f}" for x in e)
                  + f"    worst {np.abs(e).max():5.2f}")


if __name__ == "__main__":
    nf = 512 if QUICK else 2048
    coarse = [m for m in (8, 16, 32, 64, 128, 256, 512, 1024, 2048) if m <= nf]
    npaths = 1 << (14 if QUICK else 16)
    run(RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), 7 / 365, nf, coarse, npaths)
    run(RbParams(H=0.1, eta=1.6, rho=-0.3, xi0=0.25), 7 / 365, nf, coarse, npaths)
    if not QUICK:
        run(RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=0.235 ** 2), 0.25, nf, coarse, npaths)
        run(RbParams(H=0.3, eta=1.2, rho=-0.7, xi0=0.04), 0.25, nf, coarse, npaths)
