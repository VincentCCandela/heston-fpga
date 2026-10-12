"""Register-level stand-in for the rough Bergomi build: the address map of
rbergomi/rtl/rb_top.v, executed by the bit-accurate model.

Everything the host does can be developed and tested without a board, and
the byte streams it produces are the ones the RTL top level is checked
against (rbergomi/tb/run_rb_top.py) - including the cycle counter, which
the model predicts exactly.  Registers keep their widths as in the RTL (a
value read back is what the hardware would have kept), the segment and
step stores keep their contents between solves, and histogram entries of
segments a solve does not use keep whatever an earlier solve left there.
"""
from __future__ import annotations

from typing import Dict, List

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from hestonfpga import link as lk

import rb_fixed as rf

# the bitstream (rbergomi/quartus/rbergomi_c5g.qsf): parameters of rb_c5g_top
BUILD = dict(P=6, NF=8, LNM=5)
ID_TOP = 0x52424732                  # "RBG2" at 0xC000: the engine with path statistics
ID_TOP_V1 = 0x52424731               # "RBG1": the first build, European payoffs only
ID_ENGINE = 0x52425247               # "RBRG" at 0x0008


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


class RbSimDevice:
    def __init__(self, cfg: rf.RbConfig | None = None, clk_hz: int = 50_000_000):
        self.cfg = cfg if cfg is not None else rf.RbConfig(**BUILD)
        self.clk_hz = clk_hz
        self.reg = dict(nseg=1, nbatch=1, seed=0x1234ABCD, anti=0, ki=0, r1=0, r3=0)
        self.seg: Dict[int, Dict[int, int]] = {}            # segment -> word index -> 32-bit word
        self.step: Dict[int, int] = {}
        self.cnt = np.zeros(rf.NSEG_MAX * rf.NB, dtype=np.int64)
        self.s1 = np.zeros(rf.NSEG_MAX * rf.NB, dtype=np.int64)
        self.status = 0                                       # bits 1..4 (busy is never seen)
        self.cycles = 0
        self.solves = 0
        self.last = None                                      # EngineOutput of the last solve

    # ------------------------------------------------------------------
    def bus_write(self, addr: int, data: int):
        data &= 0xFFFFFFFF
        if addr >= 0x8000:
            return                                            # the top registers are read-only
        a = addr & 0x7FFF
        region = (a >> 10) & 0x1F
        if a & 0x4000:
            return                                            # histogram: read-only
        if region == 0:
            r = a & 0xF
            if r == 0:
                if data & 1:
                    self._run()
            elif r == 1:
                self.reg["nseg"] = data & ((2 << rf.LNSEG) - 1)
            elif r == 2:
                self.reg["nbatch"] = data & 0xFFFFFF
            elif r == 3:
                self.reg["seed"] = data
            elif r == 4:
                self.reg["anti"] = data & 1
                self.reg["ki"] = (data >> 1) & 1
            elif r == 5:
                self.reg["r1"] = sx(data, rf.RW)
            elif r == 6:
                self.reg["r3"] = sx(data, rf.RW)
        elif region == 1:
            s, w = (a >> 6) & (rf.NSEG_MAX - 1), a & 0x3F
            nf = self.cfg.NF
            if w < 9 or 16 <= w < 16 + nf or 32 <= w < 32 + nf:          # words the build keeps
                self.seg.setdefault(s, {})[w] = data
        elif region == 2:
            self.step[a & (rf.NSTEP_MAX - 1)] = data

    def bus_read(self, addr: int) -> int:
        if addr >= 0xC000:
            c = self.cfg
            conf = (rf.LNSTEP << 28) | (rf.LNSEG << 24) | (rf.LNB << 20) | (c.LNM << 16) | (c.NF << 8) | c.P
            return [ID_TOP, self.clk_hz, conf, 0][addr & 3]
        if addr >= 0x8000:
            return 0
        a = addr & 0x7FFF
        if a & 0x4000:
            e, w = (a >> 2) & (rf.NSEG_MAX * rf.NB - 1), a & 3
            if w == 0:
                return int(self.cnt[e]) & 0xFFFFFFFF
            if w == 1:
                return int(self.s1[e]) & 0xFFFFFFFF
            if w == 2:
                return (int(self.s1[e]) >> 32) & ((1 << (rf.S1W - 32)) - 1)
            return 0
        if (a >> 10) & 0x1F:
            return 0                                          # the stores are write-only
        r = a & 0xF
        c = self.cfg
        return {0: self.status, 1: self.reg["nseg"], 2: self.reg["nbatch"], 3: self.reg["seed"],
                4: self.reg["anti"] | (self.reg["ki"] << 1), 5: lk.u32(self.reg["r1"]), 6: lk.u32(self.reg["r3"]),
                7: self.cycles,
                8: ID_ENGINE,
                9: (rf.LNSTEP << 28) | (rf.LNSEG << 24) | (rf.LNB << 20) | (c.LNM << 16) | (c.NF << 8) | c.P
                }.get(r, 0)

    # ------------------------------------------------------------------
    def engine_input(self) -> rf.EngineInput:
        """The words the engine would run with now, decoded as the RTL decodes them."""
        nf = self.cfg.NF
        segs = []
        for s in range(self.reg["nseg"]):
            w = self.seg.get(s, {})
            cfgw = w.get(0, 0)
            pw = w.get(6, 0)
            segs.append(rf.SegWords(nsteps=cfgw & 0x3FF, sh=(cfgw >> 16) & 0xF, x0=sx(w.get(1, 0), 32),
                                    c1=sx(w.get(2, 0), rf.CW), c2=sx(w.get(3, 0), rf.CW),
                                    d=[sx(w.get(16 + l, 0), rf.CW) for l in range(nf)],
                                    a=[sx(w.get(32 + l, 0), rf.CW) for l in range(nf)],
                                    mb=sx(w.get(4, 0), rf.MBW), cqs=sx(w.get(5, 0), rf.CQSW),
                                    key=pw & 3, win=bool(pw >> 2 & 1), up=bool(pw >> 3 & 1), dn=bool(pw >> 4 & 1),
                                    ms=(pw >> 8) & 0xF, bu=sx(w.get(7, 0), 32), bd=sx(w.get(8, 0), 32)))
        nstep = sum(s.nsteps for s in segs)
        B = [sx(self.step.get(i, 0), rf.BW) for i in range(nstep)]
        return rf.EngineInput(segs=segs, B=B, r1=self.reg["r1"], r3=self.reg["r3"], nbatch=self.reg["nbatch"],
                              seed=self.reg["seed"], anti=bool(self.reg["anti"]), ki=bool(self.reg["ki"]))

    def _run(self):
        inp = self.engine_input()
        if not (1 <= len(inp.segs) <= rf.NSEG_MAX) or inp.nstep == 0 or inp.nstep > rf.NSTEP_MAX \
                or inp.nbatch == 0 or any(s.nsteps == 0 for s in inp.segs) or (inp.ki and len(inp.segs) > 8):
            raise ValueError("the simulated engine was started with a schedule the hardware cannot run "
                             "(no segment, an empty segment, too many steps, no batch, or knocked-path "
                             "histograms for more than 8 segments)")
        out = rf.RbEngine(self.cfg).run(inp)
        n = inp.nslot * rf.NB
        if not out.flags.overrun:
            self.cnt[:n] = out.cnt.reshape(-1)
            self.s1[:n] = out.s1.reshape(-1)
        self.status = out.status & 0x3E
        self.cycles = out.cycles & 0xFFFFFFFF
        self.solves += 1
        self.last = out
