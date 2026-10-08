"""Experiment: how accurate is the float ADI on the hardware-sized grid?

Compares against the closed form on a strike/expiry/v0 lattice for several
parameter sets (BTC-like and equity-like) and reports price and implied-vol
errors.  Used to pick grid constants; not part of the shipped flow.
"""
import sys
import time

import numpy as np

from adi_float import Params, schedule_for, solve
from grid import Grid, interp2
from heston_cf import implied_vol, put_lewis

EXPIRIES_D = [1, 2, 3, 7, 14, 28, 56, 91, 182, 273, 364]

SETS = {
    "btc-mid":   (dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20), [0.20, 0.36, 0.60]),
    "btc-wild":  (dict(kappa=6.0, theta=0.80, sigma=3.0, rho=0.15),  [0.30, 0.64, 1.20]),
    "btc-calm":  (dict(kappa=1.5, theta=0.25, sigma=0.8, rho=-0.35), [0.10, 0.20, 0.35]),
    "equity":    (dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70), [0.02, 0.04, 0.09]),
}


def run(g: Grid, total_steps=50, verbose=True):
    T = np.array(EXPIRIES_D) / 365.0
    sched = schedule_for(T, total_steps=total_steps)
    out = {}
    for name, (pd, v0s) in SETS.items():
        p = Params(**pd)
        t0 = time.time()
        taus, snaps = solve(g, p, sched)
        el = time.time() - t0
        worst_p = 0.0
        worst_iv = 0.0
        rows = []
        for k, tau in enumerate(T):
            U = snaps[k + 1]
            assert abs(taus[k + 1] - tau) < 1e-12
            for v0 in v0s:
                sd = np.sqrt(max(v0, pd["theta"]) * tau)
                for m in (-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0):   # moneyness in std devs
                    x = m * sd
                    ref = put_lewis(x, tau, v0, **pd)
                    num = interp2(g, U, x, v0)
                    ep = abs(num - ref)
                    iv_ref = implied_vol(ref, x, tau)
                    iv_num = implied_vol(max(num, 0.0), x, tau)
                    eiv = abs(iv_num - iv_ref)
                    rows.append((tau * 365, v0, m, ref, num, ep, eiv))
                    worst_p = max(worst_p, ep)
                    worst_iv = max(worst_iv, eiv)
        out[name] = (worst_p, worst_iv, rows)
        if verbose:
            print(f"{name:10s} max|dp|={worst_p:.2e}  max|dIV|={worst_iv*100:.3f} vol pts   ({el:.1f}s float solve)")
    return out


if __name__ == "__main__":
    g = Grid()
    print(f"grid {g.NX}x{g.NV}: dx min/max = {np.diff(g.x).min():.4f}/{np.diff(g.x).max():.4f}, "
          f"dv min/max = {np.diff(g.v).min():.4f}/{np.diff(g.v).max():.4f}")
    res = run(g)
    if "-v" in sys.argv:
        for name, (_, _, rows) in res.items():
            print(name)
            for r in sorted(rows, key=lambda r: -r[5])[:8]:
                print("   tau=%6.1fd v0=%.2f m=%+.1f ref=%.6f num=%.6f dp=%.2e dIV=%.4f%%" % (r[0], r[1], r[2], r[3], r[4], r[5], r[6] * 100))
