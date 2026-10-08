"""Floating-point references for the particle filter.

  * simulate_heston   exact-in-distribution enough for testing: Euler on a
                      fine sub-grid with full truncation, returns over bars
  * simulate_bates    the same with lognormal jumps in the price
  * FloatPF           one population, textbook bootstrap filter with
                      systematic resampling and exact Gaussian draws - the
                      yardstick the fixed-point distributed filter is
                      compared against.  With jumps = (lam, mu, delta) the
                      likelihood is the diffusion/jump mixture, each
                      particle's jump component with its own variance.
"""
from __future__ import annotations

import numpy as np


def simulate_heston(n_bars: int, dt: float, v0: float, kappa: float, theta: float, sigma: float,
                    rho: float, seed: int = 1, substeps: int = 4):
    """Returns (r, v): bar log-returns and the variance at the start of each bar."""
    rng = np.random.default_rng(seed)
    h = dt / substeps
    v = v0
    r = np.zeros(n_bars)
    vs = np.zeros(n_bars)
    sq = np.sqrt(1.0 - rho * rho)
    for k in range(n_bars):
        vs[k] = v
        x = 0.0
        z1 = rng.standard_normal(substeps)
        z2 = rng.standard_normal(substeps)
        for s in range(substeps):
            vp = max(v, 0.0)
            x += -0.5 * vp * h + np.sqrt(vp * h) * z1[s]
            v += kappa * (theta - vp) * h + sigma * np.sqrt(vp * h) * (rho * z1[s] + sq * z2[s])
        r[k] = x
        v = max(v, 1e-8)
    return r, vs


def simulate_bates(n_bars: int, dt: float, v0: float, kappa: float, theta: float, sigma: float,
                   rho: float, lam: float, mu: float, delta: float, seed: int = 1, substeps: int = 4):
    """Returns (r, v, jumped): bar log-returns, the variance at the start of
    each bar, and whether a jump fell into the bar."""
    r, vs = simulate_heston(n_bars, dt, v0, kappa, theta, sigma, rho, seed, substeps)
    rng = np.random.default_rng(seed + 7919)
    n = rng.poisson(lam * dt, n_bars)
    kbar = np.expm1(mu + 0.5 * delta * delta)
    jumps = np.array([rng.normal(mu, delta, k).sum() if k else 0.0 for k in n])
    return r + jumps - lam * kbar * dt, vs, n > 0


class FloatPF:
    """State h = ln v, Euler proposal with leverage, weights N(y; 0, v);
    with jumps the mixture (1 - pJ) N(r; 0, v dt) + pJ N(r; mu, v dt + delta^2)."""
    def __init__(self, n: int, kappa: float, theta: float, sigma: float, rho: float, seed: int = 2,
                 jumps=None):
        self.n = n
        self.p = (kappa, theta, sigma, rho)
        self.jumps = jumps
        self.rng = np.random.default_rng(seed)
        self.h = np.zeros(n)

    def init(self, v_mean: float, spread: float):
        self.h = np.log(v_mean) + spread * self.rng.standard_normal(self.n)

    def step(self, r: float, dt: float):
        kappa, theta, sigma, rho = self.p
        y = r / np.sqrt(dt)
        v = np.exp(self.h)
        logw = -0.5 * self.h - 0.5 * y * y / v
        pjump = np.zeros(self.n)
        if self.jumps is not None:
            lam, mu, delta = self.jumps
            pj = -np.expm1(-lam * dt)
            s2 = v * dt + delta * delta
            logj = np.log(pj) - np.log1p(-pj) + 0.5 * np.log(dt / s2) - 0.5 * (r - mu) ** 2 / s2
            tot = np.logaddexp(logw, logj)
            pjump = np.exp(logj - tot)                 # posterior probability that the bar held a jump
            logw = tot
        w = np.exp(logw - logw.max())
        w /= w.sum()
        est_l = float(np.sum(w * (-0.5 * self.h / np.log(2.0))))       # posterior mean of l
        c = np.cumsum(w)
        u = (np.arange(self.n) + self.rng.random()) / self.n
        anc = np.minimum(np.searchsorted(c, u, side="left"), self.n - 1)
        hp = self.h[anc]
        vp = np.exp(hp)
        jb = self.rng.random(self.n) < pjump[anc]      # jump branch: the return says nothing about dW
        eps = np.where(jb, 0.0, y / np.sqrt(vp))
        scale = np.where(jb, 1.0, np.sqrt(1.0 - rho * rho))
        dW = np.sqrt(dt) * (rho * eps + scale * self.rng.standard_normal(self.n))
        hn = hp + ((kappa * theta - 0.5 * sigma * sigma) / vp - kappa) * dt + sigma / np.sqrt(vp) * dW
        self.h = np.clip(hn, np.log(2.0 ** -16), np.log(16.0))
        return est_l
