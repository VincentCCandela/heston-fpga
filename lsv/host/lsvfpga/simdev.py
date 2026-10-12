"""Register-level stand-in for the LSV build: the address map of lsv/rtl/lsv_top.v, executed by the
bit-accurate model (lsv/model/lsv_fixed.py run_program).

Everything the host does can be developed and tested without a board.  A start decodes the stored words as the
RTL decodes them (registers keep their widths), runs the march, and leaves the prices, the final marginal and
the status where the engine leaves them; the cycle counter is the engine's (engine_cycles).  The stores keep
their contents between marches.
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

ID_TOP = pg.ENGINE_ID                # "LSV2" at 0xC000 and at the engine's 0x0012
CONFIG = (9 << 24) | (6 << 20) | (4 << 16) | (8 << 8) | 5


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


# ---- the engine's clock count (lsv_engine.v's sequencer and pass machine) -----------------------------------
NDN, NUP = 257 * 32, 256 * 32
T_INIT, T_DN, T_UP = NUP + 12, NDN + 60, NUP + 84
C_INIT = T_INIT + 3                          # the init pass (the builder's phase V runs under it)
C_UNIT = lfp.clocks("UNIT") + 2              # the processor, once, for the unit coefficients (leverage off)
C_SEG = 15 + 9666 + 1                        # a segment's words, the builder's tables, the segment's end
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


class LsvSimDevice:
    def __init__(self, clk_hz: int = 50_000_000):
        self.clk_hz = clk_hz
        self.reg = dict(mode=0, nseg=1, s2=0, kth=0, kap=0, rx=0, j0=0, nexp=0)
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
            r = a & 0x1F
            if r == 0:
                if data & 1:
                    self._run()
            elif r == 1:
                self.reg["mode"] = data & 7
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
            elif r >= 0x18:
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
        if (a >> 9) == 16:
            return int(self.prices[a & 0x1FF]) & 0xFFFFFFFF
        if (a >> 9) == 18:
            v = int(self.S0[(a >> 1) & 0xFF])
            return (v & 0xFFFFFFFF) if not a & 1 else ((v >> 32) & 0xFFFFFFFF)
        if (a >> 10) != 0:
            return 0
        r = a & 0x1F
        m = self.reg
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
                          j0=m["j0"], m4=m4, segs=segs, slices=sl, quotes=quotes, smiles=words, second=second)

    def _run(self):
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


