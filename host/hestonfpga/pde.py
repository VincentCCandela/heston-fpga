"""PDE engine client: one object per option chain snapshot.

    cl = PdeClient(link)                       # grid="auto" | "wide" | "short"
    cl.load_chain(expiries_years, x = ln(F/K) per quote, expiry index per quote)
    prices, dprices_dv0 = cl.solve(kappa, theta, sigma, rho, v0)              # Heston
    prices, dprices_dv0 = cl.solve(kappa, theta, sigma, rho, v0,
                                   lam=8.0, mu_j=-0.04, delta=0.08)           # Bates

`solve` is one serial round trip.  Prices are normalised undiscounted puts
p = E[(K - F_T)^+]/K; use `put_to_call` for calls.

Out-of-the-money sides.  The engine solves for the put; a call comes from
parity, c = p + e^x - 1, and far above the forward that is the small
difference of two numbers near 1-e^x: the put's error there, small for the
put, is a large part of a cheap call (1.8 vol points on a one-year call at
2.5 times the forward, design notes section 8).  `PdeClient(..., otm=True)`
prices those calls from a second solve instead: by put-call symmetry the
call is e^x times the put at -x of the same model seen in the share measure,

    kappa' = kappa - rho sigma,  theta' = kappa theta / kappa',  rho' = -rho,
    lam' = lam (1 + kbar),  mu_j' = -mu_j - delta^2           (sigma, delta, v0 unchanged)

so every quote is priced on its out-of-the-money side.  Both solves read
one quote table (each quote sits where the solve that prices it samples),
so a call to `solve` costs two engine solves and no extra table writes.

A jump term structure.  lam, mu_j and delta may also be arrays, one value
per expiry interval: interval k (from expiry k-1 to expiry k) has its own
jump intensity and, on a bitstream that has it (CAPS bit 8), its own jump law.
Jumps are independent of the variance, so a European price at expiry k
depends on the laws only through the sum of the jumps up to it, and the
engine's single march - which meets the intervals in the order it marches,
from each expiry backwards - prices every expiry exactly.  One law for all
intervals with an intensity per interval needs nothing new: each segment
already has its own lam*dt word.  A law per interval needs the engine's
MODE bit 2: the jump kernel is built again at the start of every segment,
from that segment's words (0x200 + 4k).  The frame moves with the sum of
lam kbar dt over the intervals before a quote's expiry.

A clock.  `solve(..., clock=B)` prices expiry k at business time B[k]
instead of its calendar time: the model runs on a deterministic clock
(docs/design.md, section 8).  The engine does not know - only the time
steps change.  A chain loaded with `clock=True` keeps its step counts and
stretches the steps to each new clock, so prices stay smooth functions of
it, and lays out its damping steps for a first interval running up to
CLOCK_DAMP times faster than the calendar.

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

import adi_float as af
import bates_float as bj
import builder_fixed as bf
import engine_model as em
import jump_fixed as jf
from grid import PROFILE_NAMES, Grid

REG_CTRL, REG_S2, REG_NSEG, REG_NQ, REG_J0, REG_WV = 0x000, 0x001, 0x005, 0x006, 0x007, 0x008
REG_CYCLES, REG_MODE, REG_JMU, REG_CAPS = 0x010, 0x012, 0x013, 0x017
SCHED, JLAW, QUOTE, RESULT = 0x100, 0x200, 0x400, 0x1000
FLAGS = 0b11100                 # STATUS: datapath overflow, builder clamp, jump kernel clamp

PIECE = 512                     # polite mode: bytes per transfer, each way (about 5 ms at 1 Mbaud)
PIECE_WORDS = 120               # ... and words per command, so that every command fits a piece

SHORT_BELOW_DAYS = 10.0         # grid="auto": first expiry closer than this -> the short grid
LAMDT_MAX = 1.0                 # largest lam*dt of the explicit jump term (it holds to about 3)
SHIFT_MAX = 0.5                 # largest |lam*kbar*T|: how far the moving frame may carry a quote.  At 0.5 the
                                # error at the last expiry has grown to 0.2 - 0.4 vol points, at 1.0 to 1 - 2
CLOCK_DAMP = 4.0                # a chain loaded for clocks: damping steps short enough for a first interval
                                # this many times faster than the calendar
BOX_KAPPA = (0.05, 31.9)        # kappa the engine takes (register format Q5.21) - for the mirrored model
LAMDT_CLOCK = 2.0               # with a clock, the steps of a segment that runs faster than the calendar grow:
                                # lam*dt up to this is accepted (the explicit jump term holds to about 3)
SHIFT_SEARCH = 1.5              # a jump term structure (a law per expiry interval): how far the frame may drift
LAMDT_SEARCH = 3.0              # ... and lam*dt, while a calibration searches.  Prices there are less accurate
                                # (1 - 2 vol points at a drift of 1); a fit that ends beyond SHIFT_MAX is flagged


class PdeClient:
    def __init__(self, link: lk.Link, grid: str = "auto", total_steps: int = 50, polite: bool = False,
                 otm: bool = False):
        if grid != "auto" and grid not in PROFILE_NAMES:
            raise ValueError(f"grid must be 'auto' or one of {PROFILE_NAMES}")
        self.link = link
        self.grid_choice = grid
        self.total_steps = total_steps
        self.polite = polite
        self.otm = otm                              # calls above the forward from the mirrored solve
        self.clk_hz = link.read(0xC001, 1)[0] if polite else 0     # to turn cycle counts into waiting times
        self._duration = {}                         # jumps on/off -> seconds a solve of this chain takes
        self.polls = 0                              # status reads that found the engine still busy
        caps = link.read(REG_CAPS, 1)[0]            # zero on a bitstream of the first version
        self.jump_lanes = (1 << (caps & 0xF)) if caps & 0xF else 0
        self.profiles = max((caps >> 4) & 0xF, 1)
        self.seg_laws = bool((caps >> 8) & 1)        # a jump law per segment (MODE bit 2)
        if grid == "short" and self.profiles < 2:
            raise ValueError("this bitstream has only the wide grid")
        self.g = Grid.profile("wide")
        self.order = np.zeros(0, dtype=int)
        self.nq = 0
        self.lam_max = 0.0
        self.last_status = 0
        self.last_cycles = 0
        self._jump_state = None                     # (lam, mu_j, delta) the device is loaded for
        self._iv = None                             # what a solve with a jump term structure left on the device

    # ------------------------------------------------------------------
    def load_chain(self, expiries: Sequence[float], x: Sequence[float], expiry_index: Sequence[int],
                   lam_max: float = 0.0, clock: bool = False):
        """Schedule and quote table for a chain.  expiries in years (ascending,
        at most 15), x = ln(F/K) per quote, expiry_index = which expiry.
        lam_max > 0 prepares the chain for Bates solves with lam <= lam_max.
        clock: prepare it for business-time clocks (solve's clock argument) -
        the damping steps are made short enough for a first interval running
        up to CLOCK_DAMP times faster than the calendar."""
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
        self._side = np.where(self.otm & (self.x < 0.0), -1.0, 1.0)     # -1: priced by the mirrored solve
        self.schedule = bj.schedule_for(T, total_steps=self.total_steps,
                                        max_dt=LAMDT_MAX / lam_max if lam_max > 0.0 else None,
                                        damp_dt_max=em.damping_cap(g) / (CLOCK_DAMP if clock else 1.0),
                                        min_dt=em.DT_MIN)
        if max(s.nsteps for s in self.schedule) > 255:
            raise ValueError("a segment needs more than 255 time steps: lower lam_max or split the chain")
        self.hs = bf.host_schedule(self.schedule)
        self._calendar = (self.schedule, self.hs)
        self._damp_share = self.schedule[0].dt * self.schedule[0].nsteps / T[0]   # of the first expiry
        self.B = T.copy()                                    # the clock the device is loaded for
        self._z = self._side * self.x                        # where the device samples each quote
        quotes, order = em.make_quotes(g, self._z, self.seg_of)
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
        self._iv = None

    def _clocked(self, clock):
        """(B, schedule, host words) for a clock: business time B[k] for expiry k (None: the calendar).
        The step counts are the loaded schedule's, the steps stretched to the clock, so prices are a
        smooth function of it.  ValueError if a step leaves what the engine can take."""
        sched, hs = self._calendar
        if clock is None:
            return self.T, sched, hs
        B = np.asarray(clock, dtype=float)
        if B.shape != self.T.shape or not (B[0] > 0.0 and (np.diff(B) > 0.0).all()):
            raise ValueError("a clock gives every expiry of the chain a business time, positive and increasing")
        if np.array_equal(B, self.B):
            return B, self.schedule, self.hs
        if np.array_equal(B, self.T):
            return B, sched, hs
        spans = np.concatenate([[self._damp_share * B[0], (1.0 - self._damp_share) * B[0]], np.diff(B)])
        out = [af.Segment(dt=float(sp / s.nsteps), nsteps=s.nsteps, mode=s.mode, theta=s.theta)
               for sp, s in zip(spans, sched)]
        dts = np.array([s.dt for s in out])
        if dts.min() < em.DT_MIN or dts.max() >= 1.0:
            raise ValueError("the clock makes a time step the engine cannot take (8 minutes to a year)")
        if out[0].dt > em.damping_cap(self.g):
            raise ValueError("the clock runs too fast in the first interval for the damping steps")
        return B, out, bf.host_schedule(out)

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

    def _set_jumps(self, b: lk.Batch, lam: float, mu_j: float, delta: float, jw=None, shift: float = 0.0):
        """Queue whatever the device needs to go from its current jump state to (lam, mu_j, delta)
        (jw: their words) and to sample the quotes in the frame that moves with the jumps' drift
        (shift = lam*kbar per year of the clock)."""
        g = self.g
        new = (lam, mu_j, delta) if lam > 0.0 else None
        if new != self._jump_state:
            old_lam = self._jump_state[0] if self._jump_state and self._jump_state[0] != "dirty" else -1.0
            if new is None:
                b.write(REG_MODE, [g.index])                     # the lam*dt words may stay: MODE gates them
            else:
                b.write(REG_MODE, [g.index | 2])
                b.write(REG_JMU, [jw.mu, jw.idl, jw.dl, jw.jsh])
                if lam != old_lam:                                # (-1: after a term-structure solve)
                    for k, (h, s) in enumerate(zip(self.hs, self.schedule)):
                        b.write(SCHED + 4 * k + 3, [jf.lmd_word(lam, s.dt, h.e)])
            self._jump_state = new
        # the moving frame, z = x - lam*kbar*T; a quote of the mirrored solve sits at -z, where that
        # solve's frame (shift -lam*kbar) puts its -x
        z = self._side * (self.x - shift * self.B[np.array(self.seg_of) - 1])
        if not np.array_equal(z, self._z):
            quotes, order = em.make_quotes(g, z, self.seg_of)
            assert np.array_equal(order, self.order)
            self._write_quotes(b, quotes)
            self._z = z

    def _set_clock(self, b: lk.Batch, B, sched, hs) -> bool:
        """Queue the schedule words of a new clock (B, sched, hs from _clocked).  True if it wrote them."""
        if np.array_equal(B, self.B) and sched is self.schedule:
            return False
        lam = self._jump_state[0] if self._jump_state and self._jump_state[0] != "dirty" else 0.0
        words: List[int] = []
        for h, s in zip(hs, sched):
            words += [(int(h.hv) << 12) | (h.nsteps << 4) | h.e, h.mdt, h.thm,
                      jf.lmd_word(lam, s.dt, h.e) if lam > 0.0 else 0]
        b.write(SCHED, words)
        self.B, self.schedule, self.hs = np.array(B, dtype=float), sched, hs
        return True

    def solve(self, kappa: float, theta: float, sigma: float, rho: float, v0: float,
              lam: float = 0.0, mu_j: float = 0.0, delta: float = 0.1, dv_rel: float = 1e-3, clock=None):
        """Returns (p, dp/dv0) per quote, in the order the quotes were given.
        lam > 0: Bates with jump intensity lam (per year) and log jump sizes N(mu_j, delta^2).
        clock: business time of every expiry (years, ascending; None: the calendar).
        With otm, two engine solves (the model and its mirror image); last_status and
        last_cycles then cover both."""
        if np.ndim(lam) or np.ndim(mu_j) or np.ndim(delta):
            return self._solve_terms(kappa, theta, sigma, rho, v0, lam, mu_j, delta, dv_rel, clock)
        if self._iv is not None:                     # leaving a term-structure solve: rewrite the jump state
            self._iv = None
            self._jump_state = ("dirty",)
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
        # every check before anything is queued: a refused solve leaves the device as it was
        B, sched, hs = self._clocked(clock)
        jw, shift = None, 0.0
        if lam > 0.0:
            jw = jf.JumpWords.from_model(mu_j, delta)            # range checks are in there
            shift = float(bj.Jumps(lam, mu_j, delta).shift(1.0))
            if abs(shift) * B[-1] > SHIFT_MAX:
                raise ValueError(f"lam*kbar*T = {shift * B[-1]:+.2f}: the jumps drift the chain off the grid")
        runs = [(kappa, theta, sigma, rho, lam, mu_j, jw)]
        if self.otm and (self._side < 0.0).any():
            km = kappa - rho * sigma                                 # the share measure's mean reversion
            if not BOX_KAPPA[0] <= km < BOX_KAPPA[1]:
                raise ValueError(f"kappa - rho*sigma = {km:.3f}: the mirrored model is outside the engine's range")
            lm, mm = 0.0, 0.0
            if lam > 0.0:
                lm, mm = lam * (1.0 + float(bj.Jumps(lam, mu_j, delta).kbar)), -mu_j - delta * delta
            runs.append((km, kappa * theta / km, sigma, -rho, lm, mm,
                         jf.JumpWords.from_model(mm, delta) if lam > 0.0 else None))
        hps = []
        for k_, th_, s_, r_, l_, _, _ in runs:
            hps.append(bf.HostParams.from_model(k_, th_, s_, r_))
            if l_ > 0.0 and l_ * max(st.dt for st in sched) > LAMDT_CLOCK * (1.0 + 1e-12):
                raise ValueError(f"lam*dt = {l_ * max(st.dt for st in sched):.2f}: the steps are too long for "
                                 "the jump term")
        dv = dv_rel * max(v0, 0.02)
        j0, wv = em.v_weights(g, v0, dv)
        out, status, cycles = [], 0, 0
        for (k_, th_, s_, r_, l_, m_, jw_), hp in zip(runs, hps):
            p, dp = self._solve_once(B, sched, hs, hp, l_, m_, delta, jw_, shift, j0, wv, dv)
            out.append((p, dp))
            status |= self.last_status
            cycles += self.last_cycles
        self.last_status, self.last_cycles = status, cycles
        p, dp = out[0]
        if len(out) > 1:
            c = self._side < 0.0
            ex = np.exp(self.x[c])
            p[c] = ex * out[1][0][c] - ex + 1.0                      # c(x) = e^x p'(-x), back to the put by parity
            dp[c] = ex * out[1][1][c]
        return p, dp

    def _solve_terms(self, kappa, theta, sigma, rho, v0, lam, mu_j, delta, dv_rel, clock):
        """solve() with a jump term structure: lam, mu_j, delta per expiry interval (a scalar repeats)."""
        g = self.g
        E = len(self.T)
        lam_i, mu_i, de_i = (np.broadcast_to(np.asarray(v, dtype=float), (E,)).copy() for v in (lam, mu_j, delta))
        if not (g.v[1] < v0 < 0.6 * g.v[-1]):
            raise ValueError(f"v0 = {v0} is outside the usable part of the variance grid")
        if (lam_i < 0.0).any():
            raise ValueError("the jump intensity must not be negative")
        on = lam_i > 0.0
        if on.any():
            if not self.jump_lanes:
                raise ValueError("this bitstream has no jump unit: it prices Heston only (load the Bates build)")
            if (lam_i > self.lam_max * (1.0 + 1e-12)).any():
                raise ValueError(f"lam = {lam_i.max()} exceeds the lam_max = {self.lam_max} this chain was loaded for")
        one_law = (not on.any()) or bool(np.all(mu_i[on] == mu_i[on][0]) and np.all(de_i[on] == de_i[on][0]))
        if not one_law and not self.seg_laws:
            raise ValueError("this bitstream builds one jump law per solve (CAPS bit 8 clear): a law per expiry "
                             "interval needs the newer Bates build")
        # every check before anything is queued: a refused solve leaves the device as it was
        B, sched, hs = self._clocked(clock)
        dB = np.diff(np.concatenate([[0.0], B]))
        kbar = np.expm1(mu_i + 0.5 * de_i * de_i)
        drift = np.cumsum(np.where(on, lam_i * kbar * dB, 0.0))          # the frame at every expiry
        if np.abs(drift).max() > SHIFT_SEARCH:
            raise ValueError(f"the jumps drift the frame by {np.abs(drift).max():.2f} across the grid")
        runs = [(kappa, theta, sigma, rho, lam_i, mu_i)]
        if self.otm and (self._side < 0.0).any():
            km = kappa - rho * sigma                                       # the share measure's mean reversion
            if not BOX_KAPPA[0] <= km < BOX_KAPPA[1]:
                raise ValueError(f"kappa - rho*sigma = {km:.3f}: the mirrored model is outside the engine's range")
            runs.append((km, kappa * theta / km, sigma, -rho, np.where(on, lam_i * (1.0 + kbar), 0.0),
                         -mu_i - de_i * de_i))
        seg_iv = [0] + list(range(E))                     # segment 0 (damping) and 1 belong to interval 0
        plans, hps = [], []
        for k_, th_, s_, r_, l_, m_ in runs:
            hps.append(bf.HostParams.from_model(k_, th_, s_, r_))
            lam_seg = np.array([l_[i] for i in seg_iv])
            if (lam_seg * np.array([st.dt for st in sched])).max() > LAMDT_SEARCH * (1.0 + 1e-12):
                raise ValueError("lam*dt: the steps are too long for the jump term")
            words = [jf.JumpWords.from_model(m_[i], de_i[i]) if on[i] else None for i in range(E)]
            first = next((w for w in words if w is not None), None)
            plans.append(dict(
                mode=g.index | (2 if on.any() else 0) | (0 if one_law else 4),
                jmu=(first.mu, first.idl, first.dl, first.jsh) if (one_law and first is not None) else None,
                laws=None if one_law else tuple((words[i].mu, words[i].idl, words[i].dl, words[i].jsh)
                                                if words[i] is not None else None for i in seg_iv),
                lmd=tuple(jf.lmd_word(lam_seg[k], st.dt, h.e) if lam_seg[k] > 0.0 else 0
                          for k, (st, h) in enumerate(zip(sched, hs)))))
        dv = dv_rel * max(v0, 0.02)
        j0, wv = em.v_weights(g, v0, dv)
        out, status, cycles = [], 0, 0
        for plan, hp in zip(plans, hps):
            b = self._batch()
            self._set_terms(b, B, sched, hs, plan, drift)
            out.append(self._start_and_read(b, hp, j0, wv, dv, ("terms", plan["mode"])))
            status |= self.last_status
            cycles += self.last_cycles
        self.last_status, self.last_cycles = status, cycles
        p, dp = out[0]
        if len(out) > 1:
            c = self._side < 0.0
            ex = np.exp(self.x[c])
            p[c] = ex * out[1][0][c] - ex + 1.0                      # c(x) = e^x p'(-x), back to the put by parity
            dp[c] = ex * out[1][1][c]
        return p, dp

    def _set_terms(self, b: lk.Batch, B, sched, hs, plan: dict, drift):
        """Queue what a term-structure solve needs beyond what the device holds (self._iv)."""
        g = self.g
        self._jump_state = None                       # the one-law bookkeeping is void from here on
        rewrote = self._set_clock(b, B, sched, hs)    # (writes lam*dt = 0 when it rewrites the schedule)
        cur = self._iv or dict(mode=None, jmu=None, laws=None, lmd=None)
        if rewrote:
            lmd_dev = tuple(0 for _ in hs)            # what _set_clock just wrote
        elif cur["lmd"] is None:                      # after a one-law solve: unknown, so every word is written
            lmd_dev = tuple(None for _ in hs)
        else:
            lmd_dev = cur["lmd"]
        if plan["mode"] != cur["mode"]:
            b.write(REG_MODE, [plan["mode"]])
        if plan["jmu"] is not None and plan["jmu"] != cur["jmu"]:
            b.write(REG_JMU, list(plan["jmu"]))
        if plan["laws"] is not None:
            old = cur["laws"] or (None,) * len(plan["laws"])
            for k, (w, w0) in enumerate(zip(plan["laws"], old)):
                if w is not None and w != w0:
                    b.write(JLAW + 4 * k, list(w))
        for k, (l1, l0) in enumerate(zip(plan["lmd"], lmd_dev)):
            if l1 != l0:
                b.write(SCHED + 4 * k + 3, [l1])
        self._iv = dict(mode=plan["mode"], jmu=plan["jmu"] if plan["jmu"] is not None else cur["jmu"],
                        laws=plan["laws"] if plan["laws"] is not None else cur["laws"], lmd=plan["lmd"])
        z = self._side * (self.x - drift[np.array(self.seg_of) - 1])
        if not np.array_equal(z, self._z):
            quotes, order = em.make_quotes(g, z, self.seg_of)
            assert np.array_equal(order, self.order)
            self._write_quotes(b, quotes)
            self._z = z

    def _solve_once(self, B, sched, hs, hp, lam, mu_j, delta, jw, shift, j0, wv, dv):
        b = self._batch()
        self._set_clock(b, B, sched, hs)
        self._set_jumps(b, float(lam), float(mu_j), float(delta), jw, shift)
        return self._start_and_read(b, hp, j0, wv, dv, lam > 0.0)

    def _start_and_read(self, b: lk.Batch, hp, j0, wv, dv, key):
        """Parameters, start, wait (or step aside), results.  key: what the solve's duration is cached under."""
        b.write(REG_S2, [hp.s2, hp.kth, hp.kap, hp.rs])
        b.write(REG_J0, [j0] + list(wv[0]) + list(wv[1]))
        b.write(REG_CTRL, [1])
        if self.polite:                             # start it, step aside, come back for the results
            self._run(b)
            self._wait_done(key)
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
            self._duration[key] = self.last_cycles / self.clk_hz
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

    def _wait_done(self, jumps, limit: float = 60.0):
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

    def frame_use(self, lam: float, mu_j: float, delta: float, t_last: Optional[float] = None) -> float:
        """How much of the allowed frame shift a set of jumps uses on the
        loaded chain: |lam*kbar*T_last| / SHIFT_MAX, T_last the last expiry's
        time (default: on the clock of the last solve).  Above 1 the solve is
        refused."""
        t = float(self.B[-1]) if t_last is None else float(t_last)
        return abs(float(bj.Jumps(lam, mu_j, delta).shift(1.0))) * t / SHIFT_MAX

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
