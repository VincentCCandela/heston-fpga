"""Accuracy of the float Bates solver against the closed form, in implied-vol
points, for both grid profiles; and how large lam*dt may get before the
explicit jump term spoils a solve.

    python3 model/exp_bates_accuracy.py            # tables 1 and 2
    python3 model/exp_bates_accuracy.py --lamdt    # table 3 (slow)

Errors are the worst over strikes at 0, +-1 and +-2 standard deviations.
"""
from __future__ import annotations

import sys
import warnings

import numpy as np
from scipy.stats import norm

import adi_float as af
import bates_float as bj
from grid import Grid, interp2
from heston_cf import implied_vol, put_bates

warnings.filterwarnings("ignore")

SETS = {
    "btc":    (dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2), 0.25, bj.Jumps(10.0, -0.03, 0.06)),
    "equity": (dict(kappa=2.0, theta=0.04, sigma=0.5, rho=-0.7), 0.04, bj.Jumps(1.0, -0.10, 0.15)),
    "busy":   (dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2), 0.25, bj.Jumps(40.0, -0.01, 0.03)),
}
SHORT_DAYS = [0.125, 0.25, 0.5, 1, 2, 3, 5, 7]
LONG_DAYS = [7, 14, 30, 60, 91, 182, 273, 364]


def vol_errors(g, par, v0, jp, days, steps=50, max_dt=None, moneys=(-2, -1, 0, 1, 2)):
    """Worst implied-vol error (in points) per expiry; jp = None for Heston."""
    T = np.array(days) / 365.0
    sched = bj.schedule_for(T, total_steps=steps, max_dt=max_dt)
    _, snaps = bj.solve(g, af.Params(**par), sched, jp)
    lam, mu, delta = (jp.lam, jp.mu, jp.delta) if jp else (0.0, 0.0, 0.1)
    out = []
    for k, tau in enumerate(T):
        atm = implied_vol(put_bates(0.0, tau, v0, lam=lam, mu_j=mu, delta=delta, **par), 0.0, tau)
        worst = 0.0
        for m in moneys:
            x = m * atm * np.sqrt(tau)
            ref = put_bates(x, tau, v0, lam=lam, mu_j=mu, delta=delta, **par)
            s = implied_vol(ref, x, tau) * np.sqrt(tau)
            vega = np.exp(x) * norm.pdf(x / s + 0.5 * s) * np.sqrt(tau)
            z = x - (jp.shift(tau) if jp else 0.0)
            worst = max(worst, abs(interp2(g, snaps[k + 1], z, v0) - ref) / vega * 100.0)
        out.append(worst)
    return out, sum(s.nsteps for s in sched)


def table(title, days, profiles):
    print(title)
    print(f"  {'':22s}" + "".join(f"{d:>7}d" for d in days))
    for name, (par, v0, jp) in SETS.items():
        for model, j in (("Heston", None), ("Bates", jp)):
            if model == "Heston" and name == "busy":
                continue                                   # same Heston parameters as "btc"
            for prof in profiles:
                err, _ = vol_errors(Grid.profile(prof), par, v0, j, days)
                print(f"  {name:7s}{model:7s}{prof:8s}" + "".join(f"{e:8.2f}" for e in err))


def lamdt_scan():
    print("3. Largest lam*dt in the schedule against the worst error over 30, 91 and 182 days (wide grid)")
    par, v0, _ = SETS["btc"]
    days = [30, 91, 182]
    g = Grid.profile("wide")
    for lam in (10.0, 40.0, 100.0, 200.0):
        jp = bj.Jumps(lam, -0.01, 0.03)
        row = []
        for cap in (None, 2.0, 1.0, 0.5, 0.25):
            max_dt = None if cap is None else cap / lam
            sched = bj.schedule_for(np.array(days) / 365.0, max_dt=max_dt)
            worst_ldt = max(lam * s.dt for s in sched)
            err, n = vol_errors(g, par, v0, jp, days, max_dt=max_dt)
            e = max(err)
            row.append(f"{worst_ldt:5.2f}:{'unstable' if not np.isfinite(e) or e > 99 else f'{e:5.2f}'} ({n:3d} steps)")
        print(f"  lam {lam:5.0f}   " + "   ".join(row))


if __name__ == "__main__":
    if "--lamdt" in sys.argv:
        lamdt_scan()
    else:
        table("1. Short chain (three hours to a week), 50 steps: worst error in vol points", SHORT_DAYS, ("wide", "short"))
        table("2. Long chain (a week to a year), 50 steps", LONG_DAYS, ("wide", "short"))
