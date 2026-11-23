"""A march's words for the engine (lsv_fixed.Program or BackwardProg -> bus writes) and the addresses to read back.

The register map is lsv/rtl/lsv_engine.v's: the march's parameters, the segments, the quotes and the smiles of
the desk surface (SVI and cubic pieces: the engine evaluates them at its rows) go in; the prices and the final
marginal come out, and after a backward march the value at the nodes (M_BASE + 2 node + h).
"""
from __future__ import annotations

from typing import List, Tuple

from . import _MODEL  # noqa: F401  (model path)
import lfloat as lfl  # noqa: E402
import lsv_float as lf  # noqa: E402

REG_CTRL, REG_MODE, REG_NSEG, REG_S2, REG_KTH, REG_KAP, REG_RX, REG_J0, REG_M = 0, 1, 2, 3, 4, 5, 6, 7, 8
REG_STATUS = 0
REG_CYCLES, REG_STEPS, REG_ID, REG_NEXP = 0x10, 0x11, 0x12, 0x13
REG_M2POS, REG_M2 = 0x14, 0x18                 # the second density's start nodes and masses
REG_LUNIT, REG_TERMA, REG_TERMB, REG_BROW, REG_BH, REG_NSNAP = 0x20, 0x21, 0x22, 0x23, 0x24, 0x28
SEG_BASE, QUOTE_BASE, PRICE_BASE, ROWS_BASE, SMILE_BASE, M_BASE = 0x400, 0x1000, 0x2000, 0x2400, 0x4000, 0x4000
MAX_SEG, MAX_QUOTES, MAX_SLICES = 64, 512, 16
ENGINE_ID = 0x4C535633                         # "LSV3", with the backward march ("LSV2", "LSV1" before: refused)
ENGINE_ID_FWD = 0x4C535646                     # "LSVF": the board-only build's, forward marches alone
MODE_SECOND, MODE_BWD, MODE_SNAP, MODE_EX = 4, 8, 16, 32
ST_BUSY, ST_DONE, ST_SAT, ST_BERR, ST_LEV, ST_PSAT = 1, 2, 4, 8, 16, 32


def tw(v, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def program_words(prog) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]]]:
    """(writes, quote ranges): every (address, word) of the march, and per priced segment the range (qs, qn) of
    its quotes' price addresses (PRICE_BASE + q)."""
    if len(prog.segs) > MAX_SEG:
        raise ValueError(f"{len(prog.segs)} segments: the engine holds {MAX_SEG}")
    w: List[Tuple[int, int]] = []
    s2 = prog.second
    w.append((REG_MODE, (MODE_SECOND if s2 is not None else 0) | (MODE_SNAP if prog.snap else 0)
              | (int(prog.leverage) << 1) | lf.PROFILE_NAMES.index(prog.profile)))
    w.append((REG_NSEG, len(prog.segs)))
    w.append((REG_LUNIT, lfl.host_word(prog.lam_unit)))
    hp = prog.hp
    w += [(REG_S2, tw(hp.s2, 27)), (REG_KTH, tw(hp.kth, 27)), (REG_KAP, tw(hp.kap, 27)), (REG_RX, tw(hp.rx, 27))]
    w.append((REG_J0, int(prog.j0)))
    for q in range(4):
        m = tw(prog.m4[q], 42)
        w += [(REG_M + 2 * q, m & 0xFFFFFFFF), (REG_M + 2 * q + 1, m >> 32)]
    if s2 is not None:
        w.append((REG_M2POS, (int(s2.j0) << 8) | int(s2.i0)))
        for q in range(4):
            m = tw(s2.m4[q], 42)
            w += [(REG_M2 + 2 * q, m & 0xFFFFFFFF), (REG_M2 + 2 * q + 1, m >> 32)]
    ranges = []
    nq = 0
    r = 0
    for s, sp in enumerate(prog.segs):
        hs = sp.hs
        qs, qn = nq, 0
        if sp.price:
            if r < len(prog.quotes):
                qn = len(prog.quotes[r])
                for k, qf in enumerate(prog.quotes[r]):
                    a = QUOTE_BASE + 8 * (qs + k)
                    w.append((a, (int(qf.mass) << 9) | (int(qf.call) << 8) | int(qf.i0)))
                    for t in range(4):
                        w.append((a + 1 + t, tw(qf.w[t], 27)))
            ranges.append((qs, qn))
            nq += qn
            r += 1
        if nq > MAX_QUOTES:
            raise ValueError(f"{nq} quotes: the engine holds {MAX_QUOTES}")
        b = SEG_BASE + 16 * s
        H = lfl.host_word
        w += [(b + 0, (int(sp.price) << 31) | (int(hs.hv) << 30) | (int(hs.e) << 16) | int(hs.nsteps)),
              (b + 1, tw(hs.mdt, 27)), (b + 2, tw(hs.thm, 27)), (b + 3, int(sp.k)),
              (b + 4, H(sp.a0)), (b + 5, H(sp.da)), (b + 6, H(sp.invdT)),
              (b + 7, H(sp.f[0])), (b + 8, H(sp.f[1])), (b + 9, H(sp.f[2])), (b + 10, (qn << 16) | qs),
              (b + 11, barrier_word(sp.down, sp.up)),
              (b + 12, ((int(sp.absorb_every) - 1) << 16) | (int(sp.absorb_first) - 1))]
    if prog.smiles is not None:
        if len(prog.smiles) > MAX_SLICES:
            raise ValueError(f"{len(prog.smiles)} smiles: the engine holds {MAX_SLICES}")
        w.append((REG_NEXP, len(prog.smiles)))
        for e, words in enumerate(prog.smiles):
            n = int(words[5])
            for k in list(range(6)) + list(range(8, 8 + 5 * n)):       # the words the engine reads
                w.append((SMILE_BASE + 256 * e + k, int(words[k]) & 0xFFFFFFFF))
    else:
        w.append((REG_NEXP, 0))
    return w, ranges


def barrier_word(down, up) -> int:
    """A segment's word 11: the second density's barrier rows {up_on, up, down_on, down} (None: none)."""
    return ((0 if up is None else (1 << 31) | (int(up) << 16))
            | (0 if down is None else (1 << 15) | int(down)))


def s0_of(lo: int, hi: int) -> int:
    """Row i's mass from its two words (47 bits, signed)."""
    v = ((hi & 0x7FFF) << 32) | (lo & 0xFFFFFFFF)
    return v - (1 << 47) if v >> 46 else v


def backward_words(bp) -> List[Tuple[int, int]]:
    """Every (address, word) of a backward march (lsv_fixed.BackwardProg): the snapshots it reads are what the
    forward march before it left in M2 (Program.snap)."""
    if len(bp.segs) > MAX_SEG:
        raise ValueError(f"{len(bp.segs)} segments: the engine holds {MAX_SEG}")
    H = lfl.host_word
    w: List[Tuple[int, int]] = [
        (REG_MODE, MODE_BWD | (MODE_EX if bp.exercise else 0) | (int(bp.leverage) << 1)
         | lf.PROFILE_NAMES.index(bp.profile)),
        (REG_NSEG, len(bp.segs)), (REG_LUNIT, H(bp.lam_unit)), (REG_TERMA, H(bp.term[0])), (REG_TERMB, H(bp.term[1])),
        (REG_BROW, int(bp.brow))]
    hp = bp.hp
    w += [(REG_S2, tw(hp.s2, 27)), (REG_KTH, tw(hp.kth, 27)), (REG_KAP, tw(hp.kap, 27)), (REG_RX, tw(hp.rx, 27))]
    for q, h in enumerate(bp.h):
        v = tw(h, 42)
        w += [(REG_BH + 2 * q, v & 0xFFFFFFFF), (REG_BH + 2 * q + 1, v >> 32)]
    for s, sp in enumerate(bp.segs):
        hs = sp.hs
        b = SEG_BASE + 16 * s
        w += [(b + 0, (int(hs.hv) << 30) | (int(hs.e) << 16) | int(hs.nsteps)),
              (b + 1, tw(hs.mdt, 27)), (b + 2, tw(hs.thm, 27)), (b + 3, int(sp.k)),
              (b + 4, H(sp.a0)), (b + 5, H(sp.da)), (b + 6, H(sp.invdT)),
              (b + 7, H(sp.w0)), (b + 8, H(sp.dw)), (b + 9, (int(sp.sb) << 8) | int(sp.sa)),
              (b + 10, H(sp.A0)), (b + 11, H(sp.dA)), (b + 12, H(sp.B0)), (b + 13, H(sp.dB))]
    if bp.smiles is not None and bp.leverage:
        if len(bp.smiles) > MAX_SLICES:
            raise ValueError(f"{len(bp.smiles)} smiles: the engine holds {MAX_SLICES}")
        w.append((REG_NEXP, len(bp.smiles)))
        for e, words in enumerate(bp.smiles):
            n = int(words[5])
            for k in list(range(6)) + list(range(8, 8 + 5 * n)):
                w.append((SMILE_BASE + 256 * e + k, int(words[k]) & 0xFFFFFFFF))
    else:
        w.append((REG_NEXP, 0))
    return w


def node_of(lo: int, hi: int) -> int:
    """A node's value of M from its two words (42 bits, signed)."""
    v = ((hi & 0x3FF) << 32) | (lo & 0xFFFFFFFF)
    return v - (1 << 42) if v >> 41 else v
