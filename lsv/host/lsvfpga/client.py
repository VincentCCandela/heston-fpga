"""One march of the LSV engine on a device (the board or its simulator).

    cl = LsvClient(link, info)
    res = cl.run(prog)              # prog: lsv_fixed.Program (lsv_fixed.make_program)
    res.prices                      # per priced segment, per quote: Q0.32 words (the model's run_program's)
    res.S0                          # the final marginal (row sums, DF fraction bits), if read back
    res.status, res.cycles, res.seconds
    br = cl.run_backward(bp)        # bp: lsv_fixed.BackwardProg, after a march with its snapshots (Program.snap)
    br.price, br.rows               # the value at the start, and at the rows around it on its two v lines

A march is one batch on the link: the program words, start, wait, then the status, the clock count, the prices
and (rows=True) the marginal.  The reads behind the wait are at most four commands, far below what the board's
receive FIFO holds.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import List, Optional

import numpy as np

from . import program as pg
from hestonfpga import link as lk


@dataclass
class MarchResult:
    prices: List[List[int]]
    S0: Optional[np.ndarray]         # the final marginal, if read back
    status: int
    cycles: int
    steps: int
    seconds: float                   # wall time of the batch (upload, march, readback)
    words: int                       # words written
    nsnap: Optional[int] = None      # (a march with snapshots) how many the engine kept

    @property
    def flags(self) -> str:
        names = [(pg.ST_SAT, "datapath saturated"), (pg.ST_BERR, "builder clamped a table word"),
                 (pg.ST_LEV, "leverage at its bounds"), (pg.ST_PSAT, "pricer saturated")]
        return ", ".join(n for b, n in names if self.status & b) or "none"


def runs_of(words):
    """Consecutive addresses grouped: [(first address, [words])]."""
    out = []
    for a, d in sorted(words, key=lambda w: w[0]):
        if out and out[-1][0] + len(out[-1][1]) == a:
            out[-1][1].append(d)
        elif out and out[-1][0] + len(out[-1][1]) > a:
            out[-1][1][a - out[-1][0]] = d                      # the same address twice: the last word wins
        else:
            out.append((a, [d]))
    return out


# the registers read back after every march (S2 .. the start masses): the engine never resets them, so after a
# reset button they still hold this client's words; a new bitstream brings them up as zero
CHECKED = [(pg.REG_S2 + k, w) for k, w in enumerate((27, 27, 27, 27, 5, 32, 10, 32, 10, 32, 10, 32, 10))]


class LsvClient:
    def __init__(self, link: lk.Link, info: dict):
        self.L = link
        self.info = info
        self.sent: dict = {}                 # the words the device holds from this client (see run)
        self.resent = 0                      # marches run again because the device had lost the words

    def _kept(self, regs) -> bool:
        """The registers the device returns against the words this client wrote last."""
        for (a, w), got in zip(CHECKED, regs):
            want = self.sent.get(a)
            if want is not None and (got ^ want) & ((1 << w) - 1):
                return False
        return True

    def run(self, prog, rows: bool = True, reuse: bool = False) -> MarchResult:
        """rows: read the final marginal back (512 words).  reuse: leave out the words this client already
        wrote and the device still holds: every program word lands in a store the engine keeps between marches
        (registers, segment, quote and smile RAMs).  Within one pricing the two marches share their first
        expiries' smiles; within a fit only the Heston words and the schedule change.  reuse=False writes every
        word and starts the record afresh (after a reset or a new bitstream the record would be wrong)."""
        words_all, ranges = pg.program_words(prog)
        words = words_all
        if reuse:
            words = [(a, d) for a, d in words_all if self.sent.get(a) != d]
        else:
            self.sent = {}
        self.sent.update(words)
        b = lk.Batch()
        for a, ws in runs_of(words):
            b.write(a, ws)
        b.write(pg.REG_CTRL, [1])
        b.wait(1)
        b.read(pg.REG_STATUS, 1)
        b.read(pg.REG_CYCLES, 2)
        nq = sum(qn for _, qn in ranges)
        if nq:
            b.read(pg.PRICE_BASE, nq)
        if rows:
            b.read(pg.ROWS_BASE, 512)
        if prog.snap:
            b.read(pg.REG_NSNAP, 1)
        b.read(pg.REG_S2, len(CHECKED))           # did the device keep what this client wrote? (see check)
        t0 = time.time()
        rep = self.L.run(b)
        dt = time.time() - t0
        if not self._kept(rep[-1]):
            self.sent = {}
            if reuse:                             # reprogrammed since (power-up registers): all words again
                self.resent += 1
                return self.run(prog, rows=rows, reuse=False)
            raise IOError("the engine does not hold the words just written (another program on the link?)")
        nsnap = None
        if prog.snap:
            nsnap = rep[-2][0]
            rep = rep[:-1]
        if rows:
            rep = rep[:-1]
        status = rep[0][0]
        cycles, steps = rep[1]
        flat = rep[2] if nq else []
        prices = [list(flat[qs:qs + qn]) for qs, qn in ranges]
        S0 = None
        if rows:
            r = rep[-1]
            S0 = np.array([pg.s0_of(r[2 * i], r[2 * i + 1]) for i in range(256)], dtype=np.int64)
        if not status & pg.ST_DONE:
            raise IOError(f"the engine did not finish the march (status {status:#x})")
        return MarchResult(prices=prices, S0=S0, status=status, cycles=cycles, steps=steps, seconds=dt,
                           words=len(words), nsnap=nsnap)

    def run_backward(self, bp, rows: int = 4, reuse: bool = True, full: bool = False) -> "BackwardResult":
        """A backward march (lsv_fixed.BackwardProg) on the snapshots the device's last march kept (that march must
        have been the forward one with Program.snap: any other march overwrites them); the value read back at the
        rows i0 - rows + 1 .. i0 + rows on the start's two v lines (full: every node, BackwardResult.u).  reuse: as
        run()."""
        words_all = pg.backward_words(bp)
        words = [(a, d) for a, d in words_all if self.sent.get(a) != d] if reuse else words_all
        if not reuse:
            self.sent = {}
        self.sent.update(words)
        import lsv_fixed as fx
        i0 = fx.Rom.build(bp.profile).i0
        j0 = int(bp.j0)
        rr = list(range(i0 - rows + 1, i0 + rows + 1))
        b = lk.Batch()
        for a, ws in runs_of(words):
            b.write(a, ws)
        b.write(pg.REG_CTRL, [1])
        b.wait(1)
        b.read(pg.REG_STATUS, 1)
        b.read(pg.REG_CYCLES, 2)
        for i in rr:
            b.read(pg.M_BASE + 2 * (32 * i + j0), 4)
        if full:
            b.read(pg.M_BASE, 2 * 8192)
        b.read(pg.REG_S2, len(CHECKED))
        t0 = time.time()
        rep = self.L.run(b)
        dt = time.time() - t0
        if not self._kept(rep[-1]):
            self.sent = {}
            if reuse:
                self.resent += 1
                return self.run_backward(bp, rows=rows, reuse=False)
            raise IOError("the engine does not hold the words just written (another program on the link?)")
        status = rep[0][0]
        cycles, steps = rep[1]
        vals = {}
        for i, r in zip(rr, rep[2:2 + len(rr)]):
            vals[i] = (pg.node_of(r[0], r[1]), pg.node_of(r[2], r[3]))
        u = None
        if full:
            w = rep[2 + len(rr)]
            u = np.array([pg.node_of(w[2 * n], w[2 * n + 1]) for n in range(8192)], dtype=np.int64).reshape(256, 32)
        if not status & pg.ST_DONE:
            raise IOError(f"the engine did not finish the backward march (status {status:#x})")
        m = [int(v) for v in bp.m4]
        acc = m[0] * vals[i0][0] + m[1] * vals[i0][1] + m[2] * vals[i0 + 1][0] + m[3] * vals[i0 + 1][1]
        return BackwardResult(rows=vals, price=acc / float(1 << (2 * fx.DF)), status=status, cycles=cycles,
                              steps=steps, seconds=dt, words=len(words), j0=j0, i0=i0, u=u)


@dataclass
class BackwardResult:
    rows: dict                       # row -> (u at line j0, at j0 + 1), DF fraction bits (the program's scale)
    price: float                     # the start's weights times u at its four nodes, the program's scale
    status: int
    cycles: int
    steps: int
    seconds: float
    words: int
    j0: int = 0
    i0: int = 0
    u: Optional[np.ndarray] = None   # (full) every node's value
