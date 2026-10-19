"""Register-level stand-in for the LSV build: the address map of lsv/rtl/lsv_top.v, executed by the
bit-accurate model (lsv/model/lsv_fixed.py run_program).

Everything the host does can be developed and tested without a board.  A start decodes the stored words as the
RTL decodes them (registers keep their widths), runs the march, and leaves the prices, the final marginal and
the status where the engine leaves them; the cycle counter is the engine's (engine_cycles).  The stores keep
their contents between marches; so does M2 a forward march's snapshots (MODE bit 4), which the next backward march
(MODE bit 3) reads, and any other forward march's init pass overwrites.
"""
from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from . import program as pg
from hestonfpga import link as lk

import lfloat as lfl
import lfp
import lsv_builder as bl
import lsv_fixed as fx
import lsv_float as lf

ID_TOP = pg.ENGINE_ID                # "LSV3" at 0xC000 and at the engine's 0x0012
CONFIG = (9 << 24) | (6 << 20) | (4 << 16) | (8 << 8) | 5


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


# ---- the engine's clock count (lsv_engine.v's sequencer and pass machine) -----------------------------------
NDN, NUP = 257 * 32, 256 * 32
T_INIT, T_DN, T_UP = NUP + 12, NDN + 60, NUP + 84
C_INIT = T_INIT + 3                          # the init pass (the builder's phase V runs under it)
C_UNIT = lfp.clocks("UNIT") + 2              # the processor, once, for the unit coefficients (leverage off)
C_SEG = 16 + 9666 + 1                        # a segment's words (0 .. 13), the builder's tables, the segment's end
C_STEP = 2                                   # a step's first and last state
C_DOUGLAS = 6 + T_DN + T_UP                  # passes A, B
C_HV = 12 + 2 * (T_DN + T_UP)                # passes A, B, C, D
C_PRICE, C_QUOTE = 266, 10                   # the pricer: the nodes, then each quote
C_CMB = lfp.clocks("CMB") + 2                # the combiner's program (leverage on), without the trend ...
C_CMB_F = lfp.clocks("CMB_F") + 2            # ... and with it; the Dupire's program runs under the passes


C_SMILE = lfp.clocks("SMILE") + 2            # an expiry's smile: the processor's program ...


def gather_clocks(words, xh) -> int:
    """... after the walk to the rows' pieces (lsv_gather.v), whose length depends on the pieces."""
    a = lfp.gather_moves(words, xh)
    return 2 + 7 * (1 + a) + 2 * (256 + a) + 2


def engine_cycles(prog) -> int:
    """The engine's clock count for a march (the CYCLES register): every state of its sequencer has a fixed
    length, so the count follows from the program (lsv/docs/design.md)."""
    n = C_INIT + (0 if prog.leverage else C_UNIT)
    if prog.leverage and prog.smiles:
        xh = fx.Rom.build(prog.profile).xh
        n += sum(gather_clocks(w, xh) + C_SMILE for w in prog.smiles)
    r = 0
    for sp in prog.segs:
        hs = sp.hs
        n += C_SEG
        for k in range(hs.nsteps):
            n += C_STEP + (C_HV if hs.hv else C_DOUGLAS) * (2 if prog.second is not None else 1)
            if prog.leverage:
                n += C_CMB_F if int(sp.f[min(k, 2)][0]) != 0 else C_CMB
        if sp.price:
            n += C_PRICE + C_QUOTE * (len(prog.quotes[r]) if r < len(prog.quotes) else 0)
            r += 1
    return n


C_TERM = lfp.clocks("PAY") + 2               # the backward march's payoff at the maturity (the PAY program) ...
C_CMB_B = lfp.clocks("CMB_B") + 2            # ... its combiner from the snapshots, and each step's exercise value
C_PAY = lfp.clocks("PAY") + 2


def engine_cycles_backward(bp) -> int:
    """The clock count of a backward march (lsv_fixed.BackwardProg): the payoff at the maturity, the init pass,
    the smiles or the unit coefficients, and per step the combiner, the exercise value and the passes."""
    n = C_TERM + C_INIT + (0 if bp.leverage else C_UNIT)
    if bp.leverage and bp.smiles:
        xh = fx.Rom.build(bp.profile).xh
        n += sum(gather_clocks(w, xh) + C_SMILE for w in bp.smiles)
    for sp in bp.segs:
        hs = sp.hs
        n += C_SEG
        n += hs.nsteps * (C_STEP + (C_HV if hs.hv else C_DOUGLAS) + (C_CMB_B if bp.leverage else 0)
                          + (C_PAY if bp.exercise else 0))
    return n


class LsvSimDevice:
    def __init__(self, clk_hz: int = 50_000_000):
        self.clk_hz = clk_hz
        self.reg = dict(mode=0, nseg=1, s2=0, kth=0, kap=0, rx=0, j0=0, nexp=0, lunit=0, terma=0, termb=0, brow=0)
        self.bh = [0, 0, 0, 0]                        # BH1 lo, hi, BH2 lo, hi
        self.snaps: Optional[List[tuple]] = None      # what M2 holds of the last forward march's snapshots
        self.nsnap = 0
        self.M = np.zeros((256, 32), dtype=np.int64)  # M after a backward march (the value)
        self.mlo = [0] * 4
        self.mhi = [0] * 4
        self.m2pos = 0                                # the second density's start nodes and masses
        self.nlo = [0] * 4
        self.nhi = [0] * 4
        self.seg: Dict[int, int] = {}                 # address offset 16 s + w -> word
        self.quote: Dict[int, int] = {}               # 8 q + w -> word
        self.smile: Dict[int, int] = {}               # {e, w} -> word (lfp.smile_words)
        self.prices = np.zeros(pg.MAX_QUOTES, dtype=np.int64)
        self.S0 = np.zeros(256, dtype=np.int64)
        self.status = 0
        self.cycles = 0
        self.steps = 0
        self.last: Optional[fx.MarchOut] = None

    # ------------------------------------------------------------------
    def bus_write(self, addr: int, data: int):
        data &= 0xFFFFFFFF
        if addr >= 0x8000:
            return
        a = addr & 0x7FFF
        if a & 0x4000:
            if (a & 0x3000) == 0:
                self.smile[a & 0xFFF] = data
        elif (a >> 10) == 0:
            r = a & 0x3F
            if r == 0:
                if data & 1:
                    self._run()
            elif r == 1:
                self.reg["mode"] = data & 0x3F
            elif r == 0x20:
                self.reg["lunit"] = data
            elif r == 0x21:
                self.reg["terma"] = data
            elif r == 0x22:
                self.reg["termb"] = data
            elif r == 0x23:
                self.reg["brow"] = data & 0xFF
            elif 0x24 <= r <= 0x27:
                self.bh[r - 0x24] = data & (0x3FF if r & 1 else 0xFFFFFFFF)
            elif r == 2:
                self.reg["nseg"] = data & 0x7F
            elif 3 <= r <= 6:
                self.reg[("s2", "kth", "kap", "rx")[r - 3]] = sx(data, 27)
            elif r == 7:
                self.reg["j0"] = data & 0x1F
            elif 8 <= r <= 15:
                q, h = (r - 8) >> 1, (r - 8) & 1
                if h:
                    self.mhi[q] = data & 0x3FF
                else:
                    self.mlo[q] = data
            elif r == 0x13:
                self.reg["nexp"] = data & 0x1F
            elif r == 0x14:
                self.m2pos = data & 0x1FFF
            elif 0x18 <= r < 0x20:
                q, h = (r - 0x18) >> 1, (r - 0x18) & 1
                if h:
                    self.nhi[q] = data & 0x3FF
                else:
                    self.nlo[q] = data
        elif (a >> 10) == 1:
            self.seg[a & 0x3FF] = data
        elif (a >> 12) == 1:
            self.quote[a & 0xFFF] = data

    def bus_read(self, addr: int) -> int:
        if addr >= 0xC000:
            return [ID_TOP, self.clk_hz, CONFIG, 0][addr & 3]
        if addr >= 0x8000:
            return 0
        a = addr & 0x7FFF
        if a & 0x4000:                                # M, node {row, line} = (a >> 1) & 0x1FFF (idle)
            n = (a >> 1) & 0x1FFF
            v = int(self.M[n >> 5, n & 31]) & ((1 << 42) - 1)
            return (v & 0xFFFFFFFF) if not a & 1 else (sx(v >> 32, 10) & 0xFFFFFFFF)
        if (a >> 9) == 16:
            return int(self.prices[a & 0x1FF]) & 0xFFFFFFFF
        if (a >> 9) == 18:
            v = int(self.S0[(a >> 1) & 0xFF])
            return (v & 0xFFFFFFFF) if not a & 1 else ((v >> 32) & 0xFFFFFFFF)
        if (a >> 10) != 0:
            return 0
        r = a & 0x3F
        m = self.reg
        if r >= 0x20:
            return {0x20: m["lunit"], 0x21: m["terma"], 0x22: m["termb"], 0x23: m["brow"], 0x24: self.bh[0],
                    0x25: self.bh[1], 0x26: self.bh[2], 0x27: self.bh[3], 0x28: self.nsnap}.get(r, 0)
        return {0: self.status, 1: m["mode"], 2: m["nseg"], 3: lk.u32(m["s2"]), 4: lk.u32(m["kth"]),
                5: lk.u32(m["kap"]), 6: lk.u32(m["rx"]), 7: m["j0"],
                8: self.mlo[0], 9: self.mhi[0], 10: self.mlo[1], 11: self.mhi[1], 12: self.mlo[2], 13: self.mhi[2],
                14: self.mlo[3], 15: self.mhi[3], 16: self.cycles, 17: self.steps, 18: ID_TOP,
                19: m["nexp"], 20: self.m2pos, 24: self.nlo[0], 25: self.nhi[0], 26: self.nlo[1], 27: self.nhi[1],
                28: self.nlo[2], 29: self.nhi[2], 30: self.nlo[3], 31: self.nhi[3]}.get(r, 0)

    # ------------------------------------------------------------------
    def program(self) -> fx.Program:
        """The march the engine would run now, decoded as the RTL decodes the stored words."""
        m = self.reg
        prof = lf.PROFILE_NAMES[m["mode"] & 1]
        lev = bool(m["mode"] >> 1 & 1)
        H = lfl.from_host_word
        segs: List[fx.SegProg] = []
        quotes: List[List[fx.QuoteFix]] = []
        for s in range(m["nseg"]):
            w = [self.seg.get(16 * s + k, 0) for k in range(13)]
            hs = bl.HostSegment(nsteps=w[0] & 0x7FF, hv=bool(w[0] >> 30 & 1), e=(w[0] >> 16) & 0x1F,
                                mdt=sx(w[1], 27), thm=sx(w[2], 27))
            price = bool(w[0] >> 31 & 1)
            segs.append(fx.SegProg(hs=hs, k=w[3] & 0xF, a0=H(w[4]), da=H(w[5]), invdT=H(w[6]),
                                   f=(H(w[7]), H(w[8]), H(w[9])), price=price,
                                   down=(w[11] & 0xFF) if w[11] >> 15 & 1 else None,
                                   up=(w[11] >> 16 & 0xFF) if w[11] >> 31 & 1 else None,
                                   absorb_first=(w[12] & 0xFFFF) + 1, absorb_every=(w[12] >> 16 & 0xFFFF) + 1))
            if price:
                qs, qn = w[10] & 0x3FF, (w[10] >> 16) & 0x3FF
                qq = []
                for q in range(qs, qs + qn):
                    q &= 0x1FF
                    w0 = self.quote.get(8 * q, 0)
                    wts = np.array([sx(self.quote.get(8 * q + 1 + t, 0), 27) for t in range(4)], dtype=np.int64)
                    qq.append(fx.QuoteFix(i0=w0 & 0xFF, w=wts, call=bool(w0 >> 8 & 1), mass=bool(w0 >> 9 & 1)))
                quotes.append(qq)
        sl = words = None
        if lev:
            words = [[self.smile.get(256 * e + k, 0) for k in range(256)] for e in range(m["nexp"])]
        m4 = [sx((self.mhi[q] << 32) | self.mlo[q], 42) for q in range(4)]
        second = None
        if m["mode"] >> 2 & 1:
            second = fx.SecondProg(i0=self.m2pos & 0xFF, j0=self.m2pos >> 8 & 0x1F,
                                   m4=[sx((self.nhi[q] << 32) | self.nlo[q], 42) for q in range(4)])
        return fx.Program(profile=prof, leverage=lev, hp=bl.HostParams(s2=m["s2"], kth=m["kth"], kap=m["kap"],
                                                                        rx=m["rx"]),
                          j0=m["j0"], m4=m4, segs=segs, slices=sl, quotes=quotes, smiles=words, second=second,
                          snap=bool(m["mode"] >> 4 & 1), lam_unit=H(m["lunit"]))

    def backward_program(self) -> fx.BackwardProg:
        """The backward march the engine would run now (MODE bit 3), decoded as the RTL decodes the words."""
        m = self.reg
        H = lfl.from_host_word
        segs = []
        for s in range(m["nseg"]):
            w = [self.seg.get(16 * s + k, 0) for k in range(14)]
            hs = bl.HostSegment(nsteps=w[0] & 0x7FF, hv=bool(w[0] >> 30 & 1), e=(w[0] >> 16) & 0x1F,
                                mdt=sx(w[1], 27), thm=sx(w[2], 27))
            segs.append(fx.BSegProg(hs=hs, k=w[3] & 0xF, a0=H(w[4]), da=H(w[5]), invdT=H(w[6]), w0=H(w[7]),
                                    dw=H(w[8]), sa=w[9] & 0x1F, sb=(w[9] >> 8) & 0x1F, A0=H(w[10]), dA=H(w[11]),
                                    B0=H(w[12]), dB=H(w[13])))
        lev = bool(m["mode"] >> 1 & 1)
        words = [[self.smile.get(256 * e + k, 0) for k in range(256)] for e in range(m["nexp"])] if lev else None
        m4 = [sx((self.mhi[q] << 32) | self.mlo[q], 42) for q in range(4)]
        h = (sx((self.bh[1] << 32) | self.bh[0], 42), sx((self.bh[3] << 32) | self.bh[2], 42))
        return fx.BackwardProg(profile=lf.PROFILE_NAMES[m["mode"] & 1], leverage=lev,
                               hp=bl.HostParams(s2=m["s2"], kth=m["kth"], kap=m["kap"], rx=m["rx"]), j0=m["j0"],
                               m4=m4, segs=segs, term=(H(m["terma"]), H(m["termb"])), brow=m["brow"], h=h,
                               exercise=bool(m["mode"] >> 5 & 1), smiles=words, lam_unit=H(m["lunit"]))

    def _run(self):
        if self.reg["mode"] >> 3 & 1:
            return self._run_backward()
        prog = self.program()
        if not 1 <= len(prog.segs) <= pg.MAX_SEG or any(sp.hs.nsteps == 0 for sp in prog.segs):
            raise ValueError("the simulated engine was started with a program the hardware cannot run "
                             "(no segment, more than 64, or an empty one)")
        out = fx.run_program(prog)
        self.last = out
        r = 0
        for s in range(len(prog.segs)):
            w10 = self.seg.get(16 * s + 10, 0)
            if prog.segs[s].price:
                qs = w10 & 0x3FF
                for k, v in enumerate(out.prices[r] if r < len(out.prices) else []):
                    self.prices[(qs + k) & 0x1FF] = v
                r += 1
        self.S0 = np.array(out.S0_end, dtype=np.int64)
        sat = out.sat
        self.status = (pg.ST_DONE | (pg.ST_SAT if (sat.data + sat.coef + sat.piv + sat.prod) else 0)
                       | (pg.ST_BERR if out.builder_err else 0) | (pg.ST_LEV if sat.lev else 0)
                       | (pg.ST_PSAT if out.price_sat else 0))
        self.steps = sum(sp.hs.nsteps for sp in prog.segs)
        self.cycles = engine_cycles(prog)
        # M2: the init pass wrote it; a march with snapshots then put them there
        self.snaps = out.snaps if prog.snap and prog.leverage and prog.second is None else None
        self.nsnap = len(out.snaps) if out.snaps is not None else 0

    def _run_backward(self):
        bp = self.backward_program()
        if not 1 <= len(bp.segs) <= pg.MAX_SEG or any(sp.hs.nsteps == 0 for sp in bp.segs):
            raise ValueError("the simulated engine was started with a backward program the hardware cannot run")
        if bp.leverage and (self.snaps is None or max(max(sp.sa, sp.sb) for sp in bp.segs) >= len(self.snaps)):
            raise ValueError("the simulated engine's M2 holds no (or too few) snapshots for this backward march: "
                             "run the forward march with them (Program.snap) just before it")
        out = fx.run_backward(bp, self.snaps or [])
        self.M = np.array(out.u, dtype=np.int64)
        sat = out.sat
        self.status = (pg.ST_DONE | (pg.ST_SAT if (sat.data + sat.coef + sat.piv + sat.prod) else 0)
                       | (pg.ST_BERR if out.builder_err else 0))
        self.steps = sum(sp.hs.nsteps for sp in bp.segs)
        self.cycles = engine_cycles_backward(bp)


