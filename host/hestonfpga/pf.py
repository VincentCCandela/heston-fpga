"""Particle-filter client.

    cl = PfClient(link)
    cl.set_model(kappa, theta, sigma, rho)                      # the Heston filter
    cl.set_model(kappa, theta, sigma, rho, jumps=(lam, mu_j, delta))   # the Bates filter
    cl.init(v_guess, spread=0.25)
    v_est, l_sd = cl.run(returns, dts)        # arrays, any length (sent in bursts)

The Bates filter needs a bitstream whose filter knows jumps (`cl.has_jumps`);
a return that the diffusion cannot explain is then put down to a jump
instead of to the variance.
"""
from __future__ import annotations

from typing import Sequence, Tuple

import numpy as np

from . import link as lk

import pf_fixed as pf

BASE = 0x4000
REG_CTRL, REG_L0, REG_S0, REG_NOBS, REG_SEED, REG_CYCLES, REG_DEGEN, REG_MODE = \
    (BASE + k for k in (0, 1, 2, 3, 4, 5, 7, 8))
LOG, OBS, OBS_JUMP = BASE + 0x1000, BASE + 0x2000, BASE + 0x3000


class PfClient:
    def __init__(self, link: lk.Link, burst: int = 1024):
        self.link = link
        self.burst = burst
        self.par = None
        self.jumps = None
        self.last_cycles = 0
        self.degenerate = 0
        self.has_jumps = bool((link.read(0xC002, 1)[0] >> 28) & 1)

    def set_model(self, kappa: float, theta: float, sigma: float, rho: float, jumps=None):
        """jumps = (lam, mu_j, delta): jump intensity per year and the mean and
        standard deviation of the log jump size; None for the Heston filter."""
        if jumps is not None:
            if not self.has_jumps:
                raise ValueError("the particle filter of this bitstream does not know jumps (load the Bates build)")
            lam, mu_j, delta = (float(v) for v in jumps)
            if lam <= 0.0 or delta <= 0.0:
                raise ValueError("jump intensity and jump size deviation must be positive")
            jumps = (lam, mu_j, delta)
        self.par = dict(kappa=kappa, theta=theta, sigma=sigma, rho=rho)
        self.jumps = jumps

    def init(self, v_guess: float, spread: float = 0.25, seed: int = 0x1234ABCD):
        """Prior: l ~ N(l(v_guess), spread^2), spread in units of l = -log2(v)/2."""
        if not 2.0 ** -15 < v_guess < 8.0:
            raise ValueError(f"prior variance {v_guess} is outside the filter's range (3e-5 .. 8)")
        if not 0.0 <= spread < 1.0:
            raise ValueError("the prior spread must be in [0, 1)")
        l0 = pf.to_l(v_guess) >> 4
        b = lk.Batch()
        b.write(REG_L0, [l0, int(spread * 2 ** 32), 0, seed])
        b.write(REG_CTRL, [1])
        b.wait(lk.BUSY_PF)
        self.link.run(b, urgent=True)

    def run(self, returns: Sequence[float], dts: Sequence[float]) -> Tuple[np.ndarray, np.ndarray]:
        """Feed log-returns r_k over dt_k years.  Returns (v_hat, sd_l): the
        variance implied by the posterior mean of l, and the posterior standard
        deviation of l, after each observation."""
        assert self.par is not None, "call set_model first"
        r = np.asarray(returns, dtype=float)
        dt = np.broadcast_to(np.asarray(dts, dtype=float), r.shape)
        if r.size and not (dt > 0.0).all():
            raise ValueError("every observation needs a positive time span")
        v_hat = np.zeros(len(r))
        sd = np.zeros(len(r))
        self.last_cycles = 0
        self.degenerate = 0
        for s in range(0, len(r), self.burst):
            e = min(s + self.burst, len(r))
            words, jwords = [], []
            for k in range(s, e):
                o = pf.make_obs(float(r[k]), float(dt[k]), jumps=self.jumps, **self.par)
                words += [o.ly, o.b, o.c0, o.c3]
                jwords += [o.lj, o.bj, o.c3j, 0]
            b = lk.Batch()
            b.write(OBS, words)
            if self.has_jumps:
                if self.jumps is not None:
                    b.write(OBS_JUMP, jwords)
                b.write(REG_MODE, [int(self.jumps is not None)])
            b.write(REG_NOBS, [e - s])
            b.write(REG_CTRL, [2])
            b.wait(lk.BUSY_PF)
            b.read(REG_CYCLES, 1)
            b.read(REG_DEGEN, 1)
            b.read(LOG, 2 * (e - s))
            out = self.link.run(b, urgent=True)         # the fast path: ahead of anything a calibration has queued
            self.last_cycles += out[0][0]
            self.degenerate += out[1][0]
            mean = np.array([lk.s32(w) for w in out[2][0::2]], dtype=np.float64) / float(1 << 26)
            m2 = np.array(out[2][1::2], dtype=np.float64) / float(1 << 22)
            v_hat[s:e] = 2.0 ** (-2.0 * mean)
            sd[s:e] = np.sqrt(np.maximum(m2 - mean * mean, 0.0))
        return v_hat, sd
