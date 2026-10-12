"""Monte Carlo of the LSV model with the leverage of a march: an independent check of what the engine's
densities price (lsv_float.march, products.march_pair), path by path instead of by the Fokker-Planck march.

    run = lf.march(g, p, sched, slices, keep_lam=True)        # the march and the leverage it fitted
    lev = MarchLeverage(g, run)                                 # L^2(x, t): the march's, step by step
    res = simulate(p, lev, T, kappas, calls, lo=..., hi=..., carry=..., steps_per_day=48, paths=200000)
    res.vanilla, res.ko, res.survival (and their standard errors)

The model: x = ln(S_t / F_0(t)), dx = -L^2 v / 2 dt + L sqrt(v) dW1, dv = kappa (theta - v) dt + xi sqrt(v) dW2,
d<W1, W2> = rho dt, with L^2(x, t) the leverage the march used in the step containing t (linear in x between
the grid's nodes): the model with its leverage frozen, which is what the second density sees.  Full truncation
Euler for v, log-Euler for x, antithetic pairs.  Barriers on the spot: alive while lo < ln(S_t / S_0) < hi, with
F_0(t) = S_0 e^(carry t), i.e. lo - carry t < x_t < hi - carry t; monitored continuously by the Brownian bridge
of each step (the crossing probability exp(-2 d0 d1 / (L^2 v dt)) with the distances d0, d1 to the barrier at the
step's ends), or at the steps' ends only (bridge=False), or every monitor_every steps (e.g. daily).

lsv/host/validate_products.py compares the engine's products (lsvfpga/products.py) with this simulation.
"""
from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np

import lsv_float as lf


class MarchLeverage:
    """L^2 at (x, t) from a march run with keep_lam=True: the leverage of the step containing t."""

    def __init__(self, g, run: lf.MarchResult):
        if run.lam_hist is None:
            raise ValueError("the march must be run with keep_lam=True")
        self.x = np.asarray(g.x)
        self.t = np.asarray(run.t_hist)          # each step's start
        self.lam = [np.asarray(l) for l in run.lam_hist]

    def __call__(self, x: np.ndarray, t: float) -> np.ndarray:
        k = int(np.searchsorted(self.t, t, side="right")) - 1
        k = min(max(k, 0), len(self.lam) - 1)
        return np.interp(x, self.x, self.lam[k])


class UnitLeverage:
    def __call__(self, x: np.ndarray, t: float) -> np.ndarray:
        return np.ones_like(x)


@dataclass
class McResult:
    vanilla: np.ndarray              # E[payoff] per strike, in units of F_0(T)
    vanilla_se: np.ndarray
    ko: np.ndarray                   # E[payoff, alive]
    ko_se: np.ndarray
    survival: float
    survival_se: float
    paths: int
    steps: int


def simulate(p: lf.SvParams, lev, T: float, kappas: Sequence[float], calls: Sequence[bool],
             lo: Optional[float] = None, hi: Optional[float] = None, carry: float = 0.0,
             steps_per_day: int = 48, paths: int = 200000, seed: int = 1, bridge: bool = True,
             batches: int = 20, monitor_every: int = 0, x0: float = 0.0,
             looks: Optional[Sequence[float]] = None) -> McResult:
    """kappas: strikes / F_0(T).  lo, hi: the barriers as ln(H / S_0) (None: none).  monitor_every > 0: the
    barriers are looked at only at the end of every so many steps (discrete monitoring; no bridge).  looks: the
    times (years, in (0, T]) at which they are looked at instead; the steps then end on them.  x0: the start (the
    forward bumped by e^x0, the leverage a function of x as it is)."""
    rng = np.random.default_rng(seed)
    if looks is None:
        nsteps = max(1, int(round(T * 365.0 * steps_per_day)))
        ends = np.arange(1, nsteps + 1) * (T / nsteps)
        look = np.array([monitor_every <= 0 or (k + 1) % monitor_every == 0 for k in range(nsteps)])
    else:                                        # steps of at most 1 / steps_per_day days, ending on every look
        pts = sorted(set([0.0] + [float(t) for t in looks if 0.0 < t <= T] + [T]))
        ends, look = [], []
        for a, b in zip(pts[:-1], pts[1:]):
            n = max(1, int(math.ceil((b - a) * 365.0 * steps_per_day - 1e-9)))
            for j in range(1, n + 1):
                ends.append(a + (b - a) * j / n)
                look.append(j == n and any(abs(b - t) < 1e-12 for t in looks))
        ends, look = np.array(ends), np.array(look)
        monitor_every = 1                        # (no bridge: discrete monitoring)
    nsteps = len(ends)
    half = paths // 2
    n = 2 * half
    x = np.full(n, float(x0))
    v = np.full(n, p.v0)
    alive = np.ones(n)
    rc = math.sqrt(1.0 - p.rho * p.rho)
    for k in range(nsteps):
        t = 0.0 if k == 0 else float(ends[k - 1])
        dt = float(ends[k]) - t
        sq = math.sqrt(dt)
        z1h = rng.standard_normal(half)
        z2h = rng.standard_normal(half)
        z1 = np.concatenate([z1h, -z1h])
        z2 = p.rho * z1 + rc * np.concatenate([z2h, -z2h])
        vp = np.maximum(v, 0.0)
        var = lev(x, t) * vp
        xn = x - 0.5 * var * dt + np.sqrt(var) * sq * z1
        v = v + p.kappa * (p.theta - vp) * dt + p.xi * np.sqrt(vp) * sq * z2
        for b, up in ((hi, True), (lo, False)):
            if b is None or not look[k]:
                continue
            b0, b1 = b - carry * t, b - carry * (t + dt)
            d0 = (b0 - x) if up else (x - b0)
            d1 = (b1 - xn) if up else (xn - b1)
            out = d1 <= 0.0
            alive[out] = 0.0
            if bridge and monitor_every <= 0:
                ok = ~out & (d0 > 0.0)
                w = np.maximum(var[ok] * dt, 1e-300)
                alive[ok] *= 1.0 - np.exp(-2.0 * d0[ok] * d1[ok] / w)
        x = xn
    X = np.exp(x)

    def mean_se(a):
        # antithetic pairs averaged first, then batch means of the pairs
        pr_ = 0.5 * (a[:half] + a[half:])
        bm = np.array([b.mean() for b in np.array_split(pr_, batches)])
        return float(pr_.mean()), float(bm.std(ddof=1) / math.sqrt(batches))

    van, vse, ko, kse = [], [], [], []
    for kap, c in zip(kappas, calls):
        pay = np.maximum(X - kap, 0.0) if c else np.maximum(kap - X, 0.0)
        m, s = mean_se(pay)
        van.append(m)
        vse.append(s)
        m, s = mean_se(pay * alive)
        ko.append(m)
        kse.append(s)
    sv, sse = mean_se(alive)
    return McResult(np.array(van), np.array(vse), np.array(ko), np.array(kse), sv, sse, n, nsteps)


def combine(results: Sequence[McResult]) -> McResult:
    """Independent runs (different seeds) pooled."""
    w = np.array([r.paths for r in results], dtype=float)
    w /= w.sum()
    pool = (lambda f: sum(wi * f(r) for wi, r in zip(w, results)))
    pool_se = (lambda f: np.sqrt(sum((wi * f(r)) ** 2 for wi, r in zip(w, results))))
    return McResult(pool(lambda r: r.vanilla), pool_se(lambda r: r.vanilla_se), pool(lambda r: r.ko),
                    pool_se(lambda r: r.ko_se), float(pool(lambda r: r.survival)),
                    float(pool_se(lambda r: r.survival_se)), sum(r.paths for r in results), results[0].steps)
