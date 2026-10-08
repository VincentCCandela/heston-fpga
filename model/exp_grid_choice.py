"""Which x grid for a chain that runs from one day to one year?

The engine marches through all expiries of a chain in one solve, on one of
its two grid profiles.  The short grid is five times finer around the
strike, the wide one is finer in the wings.  This experiment prices such a
chain on each (float64 solver, the schedule the host builds) and prints the
error against the closed form in implied-vol points, worst over strikes at
0, +-1 and +-2 standard deviations (not beyond |ln(F/K)| = 1).

    python3 model/exp_grid_choice.py

Reading of the result: the short grid costs a few tenths of a point at six
months and a year and gains one to two points at one to three days.  The
host therefore takes the short grid whenever a chain has an expiry closer
than ten days (pde.SHORT_BELOW_DAYS).
"""
from __future__ import annotations

import warnings

import numpy as np
from scipy.stats import norm

import adi_float as af
import bates_float as bj
import engine_model as em
from grid import Grid, interp2
from heston_cf import implied_vol, put_bates

warnings.filterwarnings("ignore")

SETS = {
    "btc":    (dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2), 0.25, bj.Jumps(10.0, -0.03, 0.06)),
    "fitted": (dict(kappa=18.0, theta=0.18, sigma=4.8, rho=-0.12), 0.09, bj.Jumps(6.4, -0.013, 0.086)),
    "equity": (dict(kappa=2.0, theta=0.04, sigma=0.5, rho=-0.7), 0.04, bj.Jumps(1.0, -0.10, 0.15)),
}
DAYS = [1, 2, 3, 7, 14, 30, 60, 91, 182, 273, 364]
LAM_MAX = 100.0                 # what the host's calibration loads a chain for


def errors(g, par, v0, jp, days=DAYS, steps=50, moneys=(-2, -1, 0, 1, 2)):
    T = np.array(days) / 365.0
    sched = bj.schedule_for(T, total_steps=steps, damp_dt_max=em.damping_cap(g), min_dt=em.DT_MIN,
                            max_dt=(1.0 / LAM_MAX) if jp else None)
    _, snaps = bj.solve(g, af.Params(**par), sched, jp)
    lam, mu, delta = (jp.lam, jp.mu, jp.delta) if jp else (0.0, 0.0, 0.1)
    out = []
    for k, tau in enumerate(T):
        atm = implied_vol(put_bates(0.0, tau, v0, lam=lam, mu_j=mu, delta=delta, **par), 0.0, tau)
        worst = 0.0
        for m in moneys:
            x = m * atm * np.sqrt(tau)
            if abs(x) > 1.0:
                continue
            ref = put_bates(x, tau, v0, lam=lam, mu_j=mu, delta=delta, **par)
            s = implied_vol(ref, x, tau) * np.sqrt(tau)
            vega = np.exp(x) * norm.pdf(x / s + 0.5 * s) * np.sqrt(tau)
            z = x - (jp.shift(tau) if jp else 0.0)
            worst = max(worst, abs(interp2(g, snaps[k + 1], z, v0) - ref) / vega * 100.0)
        out.append(worst)
    return out, sum(s.nsteps for s in sched)


def main():
    print("error against the closed form, implied-vol points, one march through all eleven expiries")
    print(f"{'':30s}" + "".join(f"{d:>7}d" for d in DAYS))
    worst = {"wide": np.zeros(len(DAYS)), "short": np.zeros(len(DAYS))}
    for name, (par, v0, jp) in SETS.items():
        for model, j in (("Heston", None), ("Bates", jp)):
            for prof in ("wide", "short"):
                e, n = errors(Grid.profile(prof), par, v0, j)
                worst[prof] = np.maximum(worst[prof], e)
                print(f"{name:7s}{model:7s}{prof:6s}{n:4d} steps " + "".join(f"{x:8.2f}" for x in e), flush=True)
    for prof in ("wide", "short"):
        print(f"{'worst, ' + prof + ' grid':30s}" + "".join(f"{x:8.2f}" for x in worst[prof]))


if __name__ == "__main__":
    main()
