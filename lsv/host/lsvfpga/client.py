"""One march of the LSV engine on a device (the board or its simulator).

    cl = LsvClient(link, info)
    res = cl.run(prog)              # prog: lsv_fixed.Program (lsv_fixed.make_program)
    res.prices                      # per priced segment, per quote: Q0.32 words (the model's run_program's)
    res.S0                          # the final marginal (row sums, DF fraction bits), if read back
    res.status, res.cycles, res.seconds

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
                           words=len(words))
