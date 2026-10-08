"""The fixed-point distributed filter against a float64 single-population
filter on the recorded one-minute BTC bars (host/data), hour by hour."""
import os
import sys

import numpy as np

import pf_fixed as pf
from pf_float import FloatPF

HERE = os.path.dirname(os.path.abspath(__file__))
BARS = os.path.join(HERE, "..", "host", "data", "deribit_btc_perp_1m_2026-10-04.csv")
YEAR = 365.0 * 86400.0
PAR = dict(kappa=10.0, theta=0.09, sigma=2.0, rho=-0.1)       # the default of host/live.py


def main():
    rows = [l.strip().split(",") for l in open(BARS) if l[0].isdigit()]
    a = np.array(rows, dtype=float)
    t, c = a[:, 0] / 1000.0 + 60.0, a[:, 4]                    # bar end times, closes
    keep = np.concatenate([[True], c[1:] != c[:-1]])           # a flat bar had no trade: merge it into the next
    t, c = t[keep], c[keep]
    r = np.diff(np.log(c))
    dt = np.diff(t) / YEAR
    eng = pf.PfEngine(pf.PfConfig())
    eng.init((pf.to_l(0.09) >> 4) << 4, int(0.5 * 2 ** 32))
    vfix = np.array([pf.l_to_v(eng.step(pf.make_obs(float(x), float(d), **PAR)).mean) for x, d in zip(r, dt)])
    runs = []
    for seed in range(5):
        fl = FloatPF(4096, seed=seed, **PAR)
        fl.init(0.09, 0.5 * 2 * np.log(2))
        runs.append(np.array([2.0 ** (-2.0 * fl.step(float(x), float(d))) for x, d in zip(r, dt)]))
    runs = np.array(runs)
    hours = ((t[1:] - t[0]) // 3600).astype(int)
    print(f"{len(r)} observations; filtered volatility, mean per hour, in %")
    print("  hour   realised   fixed-point 4 x 1024   float64 4096 (5 seeds: mean, min..max)")
    worst = 0.0
    for h in range(hours.max() + 1):
        m = hours == h
        rv = np.sqrt((r[m] ** 2).sum() / dt[m].sum()) * 100
        f = np.sqrt(vfix[m].mean()) * 100
        g = np.sqrt(runs[:, m].mean(axis=1)) * 100
        worst = max(worst, abs(f / g.mean() - 1.0))
        print(f"  {h:4d}   {rv:8.2f}   {f:20.2f}   {g.mean():8.2f}  ({g.min():.2f} .. {g.max():.2f})")
    print(f"largest relative difference of the hourly means: {worst * 100:.1f} %")
    return worst


if __name__ == "__main__":
    sys.exit(0 if main() < 0.10 else 1)
