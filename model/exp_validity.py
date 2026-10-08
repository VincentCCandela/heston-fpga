"""Where the default grid is good enough: error of the float ADI solve in
implied-vol points as a function of spot variance and expiry.

The x grid has its finest spacing (0.0087 in log-moneyness) at the money, so
what matters is how many cells one standard deviation sqrt(v0 * T) spans.
"""
import warnings
warnings.filterwarnings("ignore")
import numpy as np
from scipy.stats import norm

import adi_float as af
from grid import Grid, interp2
from heston_cf import put_lewis, implied_vol

SETS = {
    "btc-mid": dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20),
    "mkt-fit": dict(kappa=18.3, theta=0.183, sigma=4.85, rho=-0.12),
}
DAYS = [1, 2, 3, 5, 7, 14, 30, 90]
V0S = [0.01, 0.025, 0.05, 0.09, 0.25, 0.64]


def main():
    g = Grid()
    dx = float(np.diff(g.x).min())
    T = np.array(DAYS) / 365.0
    sched = af.schedule_for(T)
    for name, pd in SETS.items():
        _, snaps = af.solve(g, af.Params(**pd), sched)
        print(f"\n{name}: max implied-vol error (vol points) over x = 0, +-1 sd, +-2 sd;  "
              f"in brackets: cells per standard deviation, sqrt(v0 T) / {dx:.4f}")
        print("   v0 (vol)   " + "".join(f"{d:>4d} d       " for d in DAYS))
        for v0 in V0S:
            row = []
            for k, tau in enumerate(T):
                # the smile's own width: the at-the-money implied vol
                iv0 = implied_vol(put_lewis(0.0, tau, v0, **pd), 0.0, tau)
                sd = iv0 * np.sqrt(tau)
                worst = 0.0
                for m in (-2, -1, 0, 1, 2):
                    x = m * sd
                    ref = put_lewis(x, tau, v0, **pd)
                    iv = implied_vol(ref, x, tau)
                    s = iv * np.sqrt(tau)
                    vega = np.exp(x) * norm.pdf(x / s + 0.5 * s) * np.sqrt(tau)
                    worst = max(worst, abs(interp2(g, snaps[k + 1], x, v0) - ref) / vega * 100)
                row.append(f"{worst:6.2f} [{sd / dx:4.1f}]")
            print(f"  {v0:5.3f} ({np.sqrt(v0) * 100:3.0f}%) " + " ".join(row))


if __name__ == "__main__":
    main()
