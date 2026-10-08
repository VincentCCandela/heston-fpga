"""PDE engine client: one object per option chain snapshot.

    cl = PdeClient(link)                       # grid="auto" | "wide" | "short"
    cl.load_chain(expiries_years, x = ln(F/K) per quote, expiry index per quote)
    prices, dprices_dv0 = cl.solve(kappa, theta, sigma, rho, v0)              # Heston
    prices, dprices_dv0 = cl.solve(kappa, theta, sigma, rho, v0,
                                   lam=8.0, mu_j=-0.04, delta=0.08)           # Bates

`solve` is one serial round trip.  Prices are normalised undiscounted puts
p = E[(K - F_T)^+]/K; use `put_to_call` for calls.

Bates needs a bitstream with the jump unit (`cl.jump_lanes` > 0) and a chain
loaded with `lam_max`, the largest jump intensity that will be asked for:
the explicit jump term limits lam*dt, so the time steps are laid out for it
once - and stay the same for every solve, which keeps a calibration's
objective smooth.  With lam = 0 the solve is the Heston solve, bit for bit.

Grids.  "wide" resolves a week to a year and more, "short" a few hours to
about two months (five times finer around the strike).  "auto" takes
"short" when the chain's first expiry is closer than SHORT_BELOW_DAYS.

Sharing the link.  A solve is normally one transfer that ends with "wait
until the engine is done" - and for those 35 to 100 ms nothing else gets
through to the board.  `PdeClient(link, polite=True)` is for a program
whose particle filter must not wait that long: transfers are cut into pieces
of at most PIECE bytes, the engine is started and left alone, and the client
sleeps for the solve's known duration before it asks for the results.  The
words that come back are the same.
"""
from __future__ import annotations

import time
from typing import List, Optional, Sequence

import numpy as np

from . import link as lk

import bates_float as bj
import builder_fixed as bf
import engine_model as em
import jump_fixed as jf
from grid import PROFILE_NAMES, Grid

REG_CTRL, REG_S2, REG_NSEG, REG_NQ, REG_J0, REG_WV = 0x000, 0x001, 0x005, 0x006, 0x007, 0x008
REG_CYCLES, REG_MODE, REG_JMU, REG_CAPS = 0x010, 0x012, 0x013, 0x017
SCHED, QUOTE, RESULT = 0x100, 0x400, 0x1000
FLAGS = 0b11100                 # STATUS: datapath overflow, builder clamp, jump kernel clamp

PIECE = 512                     # polite mode: bytes per transfer, each way (about 5 ms at 1 Mbaud)
PIECE_WORDS = 120               # ... and words per command, so that every command fits a piece

SHORT_BELOW_DAYS = 10.0         # grid="auto": first expiry closer than this -> the short grid
LAMDT_MAX = 1.0                 # largest lam*dt of the explicit jump term (it holds to about 3)
SHIFT_MAX = 0.5                 # largest |lam*kbar*T|: how far the moving frame may carry a quote.  At 0.5 the
                                # error at the last expiry has grown to 0.2 - 0.4 vol points, at 1.0 to 1 - 2


class PdeClient:
    def __init__(self, link: lk.Link, grid: str = "auto", total_steps: int = 50, polite: bool = False):
        if grid != "auto" and grid not in PROFILE_NAMES:
            raise ValueError(f"grid must be 'auto' or one of {PROFILE_NAMES}")
        self.link = link
        self.grid_choice = grid
        self.total_steps = total_steps
        self.polite = polite
        self.clk_hz = link.read(0xC001, 1)[0] if polite else 0     # to turn cycle counts into waiting times
        self._duration = {}                         # jumps on/off -> seconds a solve of this chain takes
        self.polls = 0                              # status reads that found the engine still busy
        caps = link.read(REG_CAPS, 1)[0]            # zero on a bitstream of the first version
        self.jump_lanes = (1 << (caps & 0xF)) if caps & 0xF else 0
        self.profiles = max((caps >> 4) & 0xF, 1)
        if grid == "short" and self.profiles < 2:
            raise ValueError("this bitstream has only the wide grid")
        self.g = Grid.profile("wide")
        self.order = np.zeros(0, dtype=int)
        self.nq = 0
        self.lam_max = 0.0
        self.last_status = 0
        self.last_cycles = 0
        self._jump_state = None                     # (lam, mu_j, delta) the device is loaded for

    # ------------------------------------------------------------------
    def load_chain(self, expiries: Sequence[float], x: Sequence[float], expiry_index: Sequence[int],
                   lam_max: float = 0.0):
        """Schedule and quote table for a chain.  expiries in years (ascending,
        at most 15), x = ln(F/K) per quote, expiry_index = which expiry.
        lam_max > 0 prepares the chain for Bates solves with lam <= lam_max."""
        T = np.asarray(expiries, dtype=float)
        if not (0 < len(T) <= em.NSEG_MAX - 1 and (np.diff(T) > 0).all() and T[0] > 0):
            raise ValueError(f"expiries must be positive, ascending and at most {em.NSEG_MAX - 1}")
        if len(x) > em.NQ_MAX:
            raise ValueError(f"at most {em.NQ_MAX} quotes")
        if self.total_steps < 2 * len(T) + 2 or self.total_steps > 255:
            raise ValueError("total_steps must leave at least two steps per expiry and fit a segment (<= 255)")
        if lam_max < 0.0:
            raise ValueError("lam_max must not be negative")
        if lam_max > 0.0 and not self.jump_lanes:
            raise ValueError("this bitstream has no jump unit: it prices Heston only (load the Bates build)")
        name = self.grid_choice
        if name == "auto":
            name = "short" if (T[0] * 365.0 < SHORT_BELOW_DAYS and self.profiles > 1) else "wide"
        g = self.g = Grid.profile(name)
        self.T = T
        self.x = np.asarray(x, dtype=float)
        self.seg_of = [int(k) + 1 for k in expiry_index]
        if (np.abs(self.x) > 0.75 * g.x[-1]).any():
            raise ValueError("a strike is too far from the forward for the grid")
        self.lam_max = float(lam_max)
        self.schedule = bj.schedule_for(T, total_steps=self.total_steps,
                                        max_dt=LAMDT_MAX / lam_max if lam_max > 0.0 else None,
                                        damp_dt_max=em.damping_cap(g), min_dt=em.DT_MIN)
        if max(s.nsteps for s in self.schedule) > 255:
            raise ValueError("a segment needs more than 255 time steps: lower lam_max or split the chain")
        self.hs = bf.host_schedule(self.schedule)
        quotes, order = em.make_quotes(g, self.x, self.seg_of)
        self.order = order
        self.nq = len(quotes)
        self._duration = {}
        b = self._batch()
        b.write(REG_NSEG, [len(self.hs), self.nq])
        if self.profiles > 1:
            b.write(REG_MODE, [g.index])                         # jumps off until a Bates solve asks
        words: List[int] = []
        for h in self.hs:
            words += [(int(h.hv) << 12) | (h.nsteps << 4) | h.e, h.mdt, h.thm, 0]
        b.write(SCHED, words)
        self._write_quotes(b, quotes)
        self._run(b)
        self._jump_state = None

    def _batch(self) -> lk.Batch:
        return lk.Batch(PIECE_WORDS) if self.polite else lk.Batch()

    def _run(self, b: lk.Batch):
        return self.link.run(b, piece=PIECE if self.polite else 0)

    @staticmethod
    def _write_quotes(b: lk.Batch, quotes):
        words: List[int] = []
        for q in quotes:
            words += [(q.seg << 8) | q.i0, q.wx[0], q.wx[1], q.wx[2], q.wx[3], 0, 0, 0]
        if words:
            b.write(QUOTE, words)

    def _set_jumps(self, b: lk.Batch, lam: float, mu_j: float, delta: float):
        """Queue whatever the device needs to go from its current jump state to (lam, mu_j, delta)."""
        g = self.g
        new = (lam, mu_j, delta) if lam > 0.0 else None
        if new == self._jump_state:
            return
        old_lam = self._jump_state[0] if self._jump_state else 0.0
        old_shift = bj.Jumps(*self._jump_state).shift(1.0) if self._jump_state else 0.0
        if new is None:
            b.write(REG_MODE, [g.index])                         # the lam*dt words may stay: MODE gates them
            shift = 0.0
        else:
            jp = bj.Jumps(lam, mu_j, delta)
            shift = float(jp.shift(1.0))
            if abs(shift) * self.T[-1] > SHIFT_MAX:
                raise ValueError(f"lam*kbar*T = {shift * self.T[-1]:+.2f}: the jumps drift the chain off the grid")
            w = jf.JumpWords.from_model(mu_j, delta)             # range checks are in there
            b.write(REG_MODE, [g.index | 2])
            b.write(REG_JMU, [w.mu, w.idl, w.dl, w.jsh])
            if lam != old_lam:
                for k, (h, s) in enumerate(zip(self.hs, self.schedule)):
                    b.write(SCHED + 4 * k + 3, [jf.lmd_word(lam, s.dt, h.e)])
        if shift != old_shift:                                   # the moving frame: z = x - lam*kbar*T
            z = self.x - shift * self.T[np.array(self.seg_of) - 1]
            quotes, order = em.make_quotes(g, z, self.seg_of)
            assert np.array_equal(order, self.order)
            self._write_quotes(b, quotes)
        self._jump_state = new

    def solve(self, kappa: float, theta: float, sigma: float, rho: float, v0: float,
              lam: float = 0.0, mu_j: float = 0.0, delta: float = 0.1, dv_rel: float = 1e-3):
        """Returns (p, dp/dv0) per quote, in the order the quotes were given.
        lam > 0: Bates with jump intensity lam (per year) and log jump sizes N(mu_j, delta^2)."""
        g = self.g
        if not (g.v[1] < v0 < 0.6 * g.v[-1]):
            raise ValueError(f"v0 = {v0} is outside the usable part of the variance grid")
        if lam < 0.0:
            raise ValueError("the jump intensity must not be negative")
        if lam > 0.0:
            if not self.jump_lanes:
                raise ValueError("this bitstream has no jump unit: it prices Heston only (load the Bates build)")
            if lam > self.lam_max * (1.0 + 1e-12):
                raise ValueError(f"lam = {lam} exceeds the lam_max = {self.lam_max} this chain was loaded for")
        hp = bf.HostParams.from_model(kappa, theta, sigma, rho)
        dv = dv_rel * max(v0, 0.02)
        j0, wv = em.v_weights(g, v0, dv)
        b = self._batch()
        self._set_jumps(b, float(lam), float(mu_j), float(delta))
        b.write(REG_S2, [hp.s2, hp.kth, hp.kap, hp.rs])
        b.write(REG_J0, [j0] + list(wv[0]) + list(wv[1]))
        b.write(REG_CTRL, [1])
        if self.polite:                             # start it, step aside, come back for the results
            self._run(b)
            self._wait_done(lam > 0.0)
            b = self._batch()
        else:
            b.wait(lk.BUSY_PDE)
        b.read(REG_CTRL, 1)
        b.read(REG_CYCLES, 1)
        if self.nq:
            b.read(RESULT, 2 * self.nq)
        r = self._run(b)
        self.last_status = r[0][0]
        self.last_cycles = r[1][0]
        if self.clk_hz:
            self._duration[lam > 0.0] = self.last_cycles / self.clk_hz
        if self.last_status & FLAGS:
            self.link.write(REG_CTRL, [2])          # clear the sticky flags for the next solve
        p = np.zeros(self.nq)
        dp = np.zeros(self.nq)
        if self.nq:
            raw = np.array([lk.s32(w) for w in r[2]], dtype=np.float64) / float(1 << em.RF)
            a, bb = raw[0::2], raw[1::2]
            p[self.order] = a
            dp[self.order] = (bb - a) / dv
        return p, dp

    def _wait_done(self, jumps: bool, limit: float = 60.0):
        """The engine has been started.  Every solve of one chain and model
        takes the same number of clock cycles whatever the parameters, so
        after the first one the wait is a sleep of known length and one look
        at the status word; before that, a look every few milliseconds."""
        time.sleep(self._duration.get(jumps, 0.0))
        t0 = time.monotonic()
        while self.link.read(REG_CTRL, 1)[0] & 1:   # bit 0: busy
            self.polls += 1
            if time.monotonic() - t0 > limit:
                raise TimeoutError("the PDE engine did not finish")
            time.sleep(0.003)

    def frame_use(self, lam: float, mu_j: float, delta: float) -> float:
        """How much of the allowed frame shift a set of jumps uses on the
        loaded chain: |lam*kbar*T_last| / SHIFT_MAX.  Above 1 the solve is refused."""
        return abs(float(bj.Jumps(lam, mu_j, delta).shift(1.0))) * float(self.T[-1]) / SHIFT_MAX

    @property
    def clamped(self) -> bool:
        """True if the last solve hit a fixed-point limit (parameters out of range)."""
        return bool(self.last_status & FLAGS)

    @property
    def steps(self) -> int:
        """Time steps of the loaded schedule."""
        return sum(s.nsteps for s in self.schedule)


def put_to_call(p, x):
    """Normalised undiscounted call from the normalised put (parity)."""
    return np.asarray(p) + np.exp(np.asarray(x)) - 1.0
