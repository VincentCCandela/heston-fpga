"""What the jump-aware particle filter buys: the same simulated Bates path
(one-minute bars, a jump every few hours on average) through

    1. the Heston filter            fixed point, 4 x 1024, jumps off
    2. the Bates filter             fixed point, 4 x 1024, jumps on
    3. the Bates filter, 2 x 1024   the configuration of the Bates build
    4. a float64 Bates filter       one population of 4096, exact jump variance per particle

Error measure: rms of ln(v_estimate / v_true) over the path, and over the
30 minutes after each jump, where a filter that cannot explain a jump
overshoots.

    python3 model/exp_pf_jumps.py
"""
from __future__ import annotations

import numpy as np

import pf_fixed as pf
from pf_float import FloatPF, simulate_bates

YEAR = 365.25 * 86400.0


def run_fixed(r, dt, par, jumps, P):
    cfg = pf.PfConfig(P=P, LNP=10, LNM=7, seed=0x5EED0001, JUMPS=True)
    eng = pf.PfEngine(cfg)
    eng.jumps = jumps is not None
    eng.init(pf.to_l(0.3), int(0.25 * (1 << 32)))
    out = np.zeros(len(r))
    for k, x in enumerate(r):
        o = eng.step(pf.make_obs(float(x), dt, jumps=jumps, **par))
        out[k] = pf.l_to_v(o.mean)
    return out, eng


def run_float(r, dt, par, jumps):
    f = FloatPF(4096, seed=3, jumps=jumps, **par)
    f.init(0.3, 0.35)
    return np.array([2.0 ** (-2.0 * f.step(float(x), dt)) for x in r])


def main():
    par = dict(kappa=6.0, theta=0.30, sigma=1.5, rho=-0.3)
    jumps = (1500.0, -0.002, 0.012)                 # about four jumps a day, 1.2 % typical size
    dt = 60.0 / YEAR
    n = 3 * 1440                                    # three days of minutes
    r, v, jumped = simulate_bates(n, dt, 0.25, seed=11, lam=jumps[0], mu=jumps[1], delta=jumps[2], **par)
    after = np.zeros(n, dtype=bool)
    for k in np.flatnonzero(jumped):
        after[k + 1:k + 31] = True
    print(f"{n} one-minute bars, {int(jumped.sum())} with a jump; realised vol of the diffusion "
          f"{np.sqrt(v.mean()):.1%}, largest |return| {np.abs(r).max():.2%} "
          f"({np.abs(r).max() / np.sqrt(v.mean() * dt):.0f} diffusive standard deviations)")

    def score(name, est, extra=""):
        e = np.log(est[1:] / v[1:])                 # the estimate at k is for the bar's start
        m = after[1:]
        print(f"  {name:34s} rms ln(v_est/v) {np.sqrt((e ** 2).mean()):.3f}   after jumps {np.sqrt((e[m] ** 2).mean()):.3f}"
              f"   mean ratio after jumps {np.exp(e[m].mean()):.2f}{extra}")

    h4, e1 = run_fixed(r, dt, par, None, 4)
    score("Heston filter, 4 x 1024", h4)
    b4, e2 = run_fixed(r, dt, par, jumps, 4)
    score("Bates filter, 4 x 1024", b4, f"   ({e2.njump} offspring on the jump branch)")
    b2, _ = run_fixed(r, dt, par, jumps, 2)
    score("Bates filter, 2 x 1024", b2)
    fl = run_float(r, dt, par, jumps)
    score("float64 Bates filter, 4096", fl)
    d = np.log(b4[1:] / fl[1:])
    print(f"  fixed point against float64 (both Bates): rms ln ratio {np.sqrt((d ** 2).mean()):.3f}, "
          f"mean {d.mean():+.3f}")
    print(f"  degenerate steps: Heston filter {e1.degenerate}, Bates filter {e2.degenerate}")


if __name__ == "__main__":
    main()
