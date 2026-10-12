"""How many steps, how many factors?

1. Convergence in the number of steps: implied vols at -2..+2 standard
   deviations for one expiry, hybrid scheme with n uniform steps, against
   the finest n.  Same seed for every n, many paths (antithetic).
2. How few exponentials the engine can get by with: the SOE scheme with nf
   factors against the hybrid scheme, with the same Gaussians - the only
   difference is the kernel fit.
3. Steps per expiry on a whole chain: make_schedule(per_expiry=...) against
   a schedule four times as fine.

    python3 rbergomi/model/exp_schemes.py [--quick]
"""
from __future__ import annotations

import math
import sys

import numpy as np

from kernel import Schedule, make_schedule
from rb_float import RbParams, gaussians, mc_otm, implied_vol, simulate_hybrid, simulate_soe

QUICK = "--quick" in sys.argv
PAR = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)       # about the size of a BTC fit: 50 % vol


def vols(X, ks, T):
    p = mc_otm(X, ks)
    return np.array([implied_vol(pp, kk, T, call=kk > 0) for pp, kk in zip(p, ks)])


def steps_convergence():
    print("1. hybrid scheme, one expiry, implied vol (%) against the number of uniform steps")
    npaths = 1 << (15 if QUICK else 17)
    for T in (1 / 365, 7 / 365, 0.25):
        sd = math.sqrt(PAR.xi0 * T)
        ks = np.array([-2, -1, 0, 1, 2]) * sd
        ns = (4, 8, 16, 32, 64, 128) if not QUICK else (4, 8, 16, 32, 64)
        rows = []
        for n in ns:
            acc = []
            for rep in range(4):
                rng = np.random.default_rng(1000 + rep)
                g = gaussians(npaths // 4, n, rng, antithetic=True)
                acc.append(mc_otm(simulate_hybrid(T, n, PAR, *g)[:, 0], ks))
            p = np.mean(acc, axis=0)
            rows.append(np.array([implied_vol(pp, kk, T, call=kk > 0) for pp, kk in zip(p, ks)]))
        ref = rows[-1]
        print(f"   T = {T * 365:.0f} d, {npaths} paths; columns k = -2..+2 sd; error against n = {ns[-1]} in vol pts")
        for n, r in zip(ns, rows):
            print(f"     n = {n:4d}: " + " ".join(f"{v * 100:7.2f}" for v in r) + "   err " +
                  " ".join(f"{(v - w) * 100:+6.2f}" for v, w in zip(r, ref)))


def factors():
    print("\n2. SOE scheme with nf factors against the hybrid scheme, same Gaussians (uniform grid, 128 steps)")
    T, n = 0.5, 128
    sd = math.sqrt(PAR.xi0 * T)
    ks = np.array([-2, -1, 0, 1, 2]) * sd
    rng = np.random.default_rng(7)
    g = gaussians(1 << 14, n, rng)
    for H in (0.03, 0.1, 0.3):
        p = RbParams(H=H, eta=PAR.eta, rho=PAR.rho, xi0=PAR.xi0)
        vh = vols(simulate_hybrid(T, n, p, *g)[:, 0], ks, T)
        out = []
        for nf in (2, 3, 4, 6, 8, 10):
            vs = vols(simulate_soe(Schedule([T], [n]), p, *g, nf=nf)[:, 0], ks, T)
            out.append(np.abs(vs - vh).max() * 100)
        print(f"   H = {H:4.2f}: worst vol difference, nf = 2, 3, 4, 6, 8, 10: " + "  ".join(f"{x:.4f}" for x in out))


def chain():
    print("\n3. a chain of expiries from 1 day to 1 year: make_schedule(per_expiry) against 4x finer steps")
    T = np.array([1, 2, 3, 7, 14, 30, 60, 91, 182, 365]) / 365.0
    npaths = 1 << (14 if QUICK else 16)
    for per in (8, 16, 32):
        sch = make_schedule(T, per_expiry=per, min_steps=4)
        fine = Schedule(T, [4 * n for n in sch.nsteps])
        worst = []
        for s in (sch, fine):
            rng = np.random.default_rng(99)
            # the same Brownian path at both resolutions: fine increments summed in fours
            gf = gaussians(npaths, fine.nstep, rng, antithetic=True)
            if s is sch:
                g = [x.reshape(npaths, -1, 4).sum(axis=2) / 2.0 for x in gf]
                # xi2 (near field) cannot be shared exactly across resolutions; summed fine draws are
                # still standard normal and independent of xi1's increments only approximately - fine here
            else:
                g = list(gf)
            X = simulate_soe(s, PAR, *g, nf=10)
            v = []
            for j, Tj in enumerate(T):
                sd = math.sqrt(PAR.xi0 * Tj)
                v.append(vols(X[:, j], np.array([-2, -1, 0, 1, 2]) * sd, Tj))
            worst.append(np.array(v))
        err = np.abs(worst[0] - worst[1]).max(axis=1) * 100
        print(f"   per_expiry = {per:2d} ({sch.nstep:4d} steps): worst |error| in vol pts by expiry: "
              + " ".join(f"{e:.2f}" for e in err))


if __name__ == "__main__":
    steps_convergence()
    factors()
    chain()
