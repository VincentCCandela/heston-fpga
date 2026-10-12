"""Register-level stand-in for the FPGA: the same address map as
rtl/top/heston_top.v, executed by the bit-accurate models.

Everything the host software does can therefore be developed and tested
without a board, and the byte streams it produces are the ones the RTL top
level is checked against (tb/run_top.py) - including the cycle counters,
which the models predict exactly.

Like the bitstream, the simulator comes in builds (BUILDS): "heston" is the
PDE engine without the jump unit next to a 4 x 1024 filter, "bates" the
engine with a 32-lane jump unit next to a jump-aware 2 x 1024 filter.
"""
from __future__ import annotations

from typing import Dict, List

from . import link  # noqa: F401  (also puts model/ on the path)

import builder_fixed as bf
import engine_model as em
import jump_fixed as jf
import pf_fixed as pf
from grid import PROFILE_NAMES, Grid

# the two bitstreams (rtl/top/c5g_top.v): parameters of heston_top
BUILDS = {
    "heston": dict(jump_lnl=0, pf_p=4, pf_jumps=False),
    "bates": dict(jump_lnl=5, pf_p=2, pf_jumps=True),
}


class SimDevice:
    def __init__(self, build: str | None = None, jump_lnl: int | None = None, pf_cfg: pf.PfConfig | None = None,
                 pf_lnb: int = 10, clk_hz: int = 50_000_000):
        """build: "heston" (default) or "bates"; jump_lnl and pf_cfg override
        single parameters of it (pf_cfg.JUMPS says whether the filter knows jumps)."""
        b = BUILDS[build or "heston"]
        self.grids = [Grid.profile(n) for n in PROFILE_NAMES]
        self.jump_lnl = b["jump_lnl"] if jump_lnl is None else jump_lnl
        self.pf_cfg = pf_cfg if pf_cfg is not None else pf.PfConfig(P=b["pf_p"], JUMPS=b["pf_jumps"])
        self.pf_lnb = pf_lnb
        self.clk_hz = clk_hz
        # PDE engine state
        self.reg: Dict[int, int] = {}
        self.sched: Dict[int, List[int]] = {}
        self.jlaw: Dict[int, List[int]] = {}           # a jump law per segment (0x200 + 4k), MODE bit 2
        self.quote: Dict[int, List[int]] = {}
        self.res: Dict[int, int] = {}
        self.pde_status = 0
        self.pde_cycles = 0
        # particle filter state
        self.pf_reg = {1: 0, 2: 0, 3: 0, 4: 0x1234ABCD, 8: 0}
        self.pf_obs: Dict[int, List[int]] = {}
        self.pf_obj: Dict[int, List[int]] = {}
        self.pf_log: Dict[int, int] = {}
        self.pf_status = 0
        self.pf_cycles = 0
        self.pf_degen = 0
        self.pf_eng = pf.PfEngine(self.pf_cfg)

    # ------------------------------------------------------------------
    def bus_write(self, addr: int, data: int):
        if addr < 0x4000:
            self._pde_write(addr, data)
        elif addr < 0x8000:
            self._pf_write(addr - 0x4000, data)

    def bus_read(self, addr: int) -> int:
        if addr < 0x4000:
            return self._pde_read(addr)
        if addr < 0x8000:
            return self._pf_read(addr - 0x4000)
        if addr >= 0xC000:
            c = self.pf_cfg
            g = self.grids[0]
            lnx = g.NX.bit_length() - 1
            lnv = g.NV.bit_length() - 1
            cfg = ((len(self.grids) - 1) << 29) | (int(c.JUMPS) << 28) | (self.pf_lnb << 24) | (c.LNM << 20) \
                | (c.LNP << 16) | (c.P << 12) | (self.jump_lnl << 8) | (lnv << 4) | lnx
            return [0x48535431, self.clk_hz, cfg, 0][addr & 3]
        return 0

    # ---- PDE engine ----------------------------------------------------
    def _pde_write(self, a: int, d: int):
        if a < 0x100:
            if a == 0:
                if d & 2:
                    self.pde_status &= ~0b11100
                if d & 1:
                    self._pde_run()
            elif a == 0x12:
                self.reg[a] = (d & 1) | ((d & 6) if self.jump_lnl else 0)
            elif 0x13 <= a <= 0x16 and not self.jump_lnl:
                pass                                   # these registers do not exist without the jump unit
            else:
                self.reg[a] = d
        elif a < 0x200:
            if (a & 3) == 3 and not self.jump_lnl:
                return
            self.sched.setdefault((a - 0x100) >> 2, [0, 0, 0, 0])[(a - 0x100) & 3] = d
        elif a < 0x300:
            if self.jump_lnl:
                self.jlaw.setdefault(((a - 0x200) >> 2) & 0xF, [0, 0, 0, 0])[a & 3] = d
        elif 0x400 <= a < 0xC00:
            self.quote.setdefault((a - 0x400) >> 3, [0] * 8)[(a - 0x400) & 7] = d

    def _pde_read(self, a: int) -> int:
        if 0x1000 <= a < 0x2000:
            return self.res.get(a - 0x1000, 0)
        if a == 0x00:
            return self.pde_status
        if a == 0x10:
            return self.pde_cycles
        if a == 0x11:
            return 0x48455354
        if a in (1, 2, 3, 4):
            return link.u32(sx(self.reg.get(a, 0), 27))
        if a == 5:
            return self.reg.get(5, 0) & 0x1F
        if a == 6:
            return self.reg.get(6, 0) & 0x1FF
        if a == 7:
            return self.reg.get(7, 0) & 0x3F
        if a == 0x12:
            return self.reg.get(0x12, 0) & 7
        if a in (0x13, 0x14, 0x15):
            return link.u32(sx(self.reg.get(a, 0), 27))
        if a == 0x16:
            return self.reg.get(0x16, 0) & 0xF
        if a == 0x17:
            return ((1 << 8) if self.jump_lnl else 0) | (len(self.grids) << 4) | self.jump_lnl
        return 0

    def _pde_run(self):
        r = self.reg
        nseg = r.get(5, 0) & 0x1F
        nq = r.get(6, 0) & 0x1FF
        params = bf.HostParams(s2=sx(r.get(1, 0), 27), kth=sx(r.get(2, 0), 27),
                               kap=sx(r.get(3, 0), 27), rs=sx(r.get(4, 0), 27))
        sched = []
        mode = r.get(0x12, 0)
        g = self.grids[mode & 1]
        jump = None
        seg_jump = None
        if mode & 6 == 6:                              # a jump law per segment, from the table at 0x200
            seg_jump = []
            for k in range(nseg):
                w = self.jlaw.get(k, [0, 0, 0, 0])
                seg_jump.append(jf.JumpWords(mu=sx(w[0], 27), idl=sx(w[1], 27), dl=sx(w[2], 27), jsh=w[3] & 0xF))
        elif mode & 2:                                 # only ever set in a build with the jump unit
            jump = jf.JumpWords(mu=sx(r.get(0x13, 0), 27), idl=sx(r.get(0x14, 0), 27), dl=sx(r.get(0x15, 0), 27),
                                jsh=r.get(0x16, 0) & 0xF)
        for k in range(nseg):
            c, mdt, thm, lmd = self.sched.get(k, [0, 0, 0, 0])
            sched.append(bf.HostSegment(nsteps=(c >> 4) & 0xFF, hv=bool((c >> 12) & 1), e=c & 0xF,
                                        mdt=sx(mdt, 27), thm=sx(thm, 27), lmd=sx(lmd, 27)))
        quotes = []
        for q in range(nq):
            w = self.quote.get(q, [0] * 8)
            quotes.append(em.Quote(seg=(w[0] >> 8) & 0xF, i0=w[0] & 0x7F,
                                   wx=(sx(w[1], 27), sx(w[2], 27), sx(w[3], 27), sx(w[4], 27))))
        wv = [tuple(sx(r.get(0x08 + 4 * s + k, 0), 27) for k in range(4)) for s in range(em.NVS)]
        inp = em.EngineInput(params, sched, quotes, r.get(7, 0) & 0x3F, wv, jump=jump, seg_jump=seg_jump)
        out = em.run_engine(g, inp, jump_unit=self.jump_lnl > 0)
        for q, rr in enumerate(out.results):
            for s in range(em.NVS):
                self.res[2 * q + s] = link.u32(rr[s])
        self.pde_status = (self.pde_status & 0b11100) | 0b0010 | (4 if out.datapath_sat else 0) \
            | (8 if out.builder_err else 0) | (16 if out.jump_err else 0)
        self.pde_cycles = em.engine_cycles(g, inp, self.jump_lnl)

    # ---- particle filter -------------------------------------------------
    def _pf_write(self, a: int, d: int):
        if a < 0x1000:
            a &= 0xF
            if a == 0:
                if d & 1:
                    self._pf_init()
                elif d & 2:
                    self._pf_run()
            elif a in (1, 2, 3, 4):
                self.pf_reg[a] = d
            elif a == 8:
                self.pf_reg[8] = d & 1 if self.pf_cfg.JUMPS else 0
        elif a >= 0x3000 and self.pf_cfg.JUMPS:
            if (a & 3) < 3:
                self.pf_obj.setdefault((a - 0x3000) >> 2, [0, 0, 0])[a & 3] = d
        elif a >= 0x2000:
            self.pf_obs.setdefault((a - 0x2000) >> 2, [0, 0, 0, 0])[(a - 0x2000) & 3] = d

    def _pf_read(self, a: int) -> int:
        if 0x1000 <= a < 0x2000:
            return self.pf_log.get(a - 0x1000, 0)
        a &= 0xF
        if a == 0:
            return self.pf_status
        if a in (1, 2, 4):
            return self.pf_reg[a]
        if a == 3:
            return self.pf_reg[3] & ((2 << self.pf_lnb) - 1)
        if a == 5:
            return self.pf_cycles
        if a == 6:
            return 0x50464C54
        if a == 7:
            return self.pf_degen
        if a == 8:
            return self.pf_reg[8]
        return 0

    def _pf_init(self):
        cfg = pf.PfConfig(P=self.pf_cfg.P, LNP=self.pf_cfg.LNP, LNM=self.pf_cfg.LNM, seed=self.pf_reg[4],
                          JUMPS=self.pf_cfg.JUMPS)
        self.pf_eng = pf.PfEngine(cfg)
        self.pf_eng.init(link.s32(self.pf_reg[1]) << 4, self.pf_reg[2])
        self.pf_status = 0b10
        self.pf_cycles = self.pf_eng.cycles

    def _pf_run(self):
        n = self.pf_reg[3] & ((2 << self.pf_lnb) - 1)
        self.pf_eng.degenerate = 0
        self.pf_eng.cycles = 0 if n else 1
        self.pf_eng.jumps = bool(self.pf_reg[8])
        for k in range(n):
            w = self.pf_obs.get(k, [0, 0, 0, 0])
            j = self.pf_obj.get(k, [0, 0, 0])
            o = self.pf_eng.step(pf.Obs(ly=link.s32(w[0]), b=link.s32(w[1]), c0=link.s32(w[2]), c3=w[3],
                                        lj=link.s32(j[0]), bj=link.s32(j[1]), c3j=j[2]))
            self.pf_log[2 * k] = link.u32(o.mean)
            self.pf_log[2 * k + 1] = link.u32(o.m2)
        self.pf_status = 0b10
        self.pf_degen = self.pf_eng.degenerate
        self.pf_cycles = self.pf_eng.cycles


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v

