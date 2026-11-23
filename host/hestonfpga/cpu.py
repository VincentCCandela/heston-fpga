"""The board's own processor (rtl/soc/soc.v, docs/all_on_board.md), over the link the host already has (USB):
load a program into the board's SRAM, start and stop it, follow its progress, take its orders out of the ring.

The registers are in the host's window of the register bus (rtl/soc/soc.v):

    0x8000  control: bit 0 runs the processor (0 holds it in reset; the loader works only then)
    0x8001  status: bit 0 running, bit 1 trapped; bits 31:16 the progress word's low half
    0x8002  the loader's base (an SRAM word address)
    0x8003  the orders ring's write pointer (the processor's); 0x8004 its read pointer (the host's)
    0x8005  progress: a word the program sets; sw/crt0.S sets bit 31 when main returns, with its value below
    0x9000  the loader's window, 4096 words from the base; reads answer one read behind
    0xA000  the orders ring, 512 words

Programs come from sw/build.py: OUT.words, one 32-bit word per line in hex, loaded at address 0.
"""
from __future__ import annotations

import time
from typing import List, Sequence

from .link import Batch, Link

CTRL, STATUS, BASE, RING_W, RING_R, PROGRESS = 0x8000, 0x8001, 0x8002, 0x8003, 0x8004, 0x8005
WINDOW, WINDOW_WORDS = 0x9000, 0x1000
RING, RING_WORDS = 0xA000, 512
SRAM_WORDS = 1 << 17
DONE = 1 << 31


def read_words(path: str) -> List[int]:
    with open(path) as f:
        return [int(line, 16) for line in f if line.strip()]


def load_batch(words: Sequence[int], verify: bool = True) -> Batch:
    """Stop the processor and write the program from SRAM word 0; with verify, read every word back (the window
    answers one read behind, so each chunk is read again from its first word and the reply shifted: one word
    more than the chunk, the first one dropped).  Replies: one list per chunk, of len(chunk) + 1 words."""
    if len(words) > SRAM_WORDS:
        raise ValueError(f"{len(words)} words do not fit the SRAM's {SRAM_WORDS}")
    b = Batch()
    b.write(CTRL, [0])
    for base in range(0, len(words), WINDOW_WORDS):
        chunk = list(words[base:base + WINDOW_WORDS])
        b.write(BASE, [base])
        b.write(WINDOW, chunk)
        if verify:
            b.read(WINDOW, len(chunk))
            b.read(WINDOW, 1)
    return b


def check_load(words: Sequence[int], replies: List[List[int]]) -> List[int]:
    """The SRAM word addresses whose read-back differs from the program (replies of load_batch with verify)."""
    bad = []
    for k, base in enumerate(range(0, len(words), WINDOW_WORDS)):
        chunk = list(words[base:base + WINDOW_WORDS])
        got = replies[2 * k][1:] + replies[2 * k + 1]
        bad += [base + i for i, (a, b) in enumerate(zip(chunk, got)) if a != b]
    return bad


def start_batch() -> Batch:
    return Batch().write(RING_R, [0]).write(CTRL, [1])


def report_batch(n_ring: int = 0) -> Batch:
    """status, progress, the ring's write and read pointers, and the ring's first n_ring words."""
    b = Batch().read(STATUS, 1).read(PROGRESS, 1).read(RING_W, 2)
    if n_ring:
        b.read(RING, n_ring)
    return b


class Cpu:
    def __init__(self, link: Link):
        self.link = link

    def stop(self):
        self.link.write(CTRL, [0])

    def load(self, words: Sequence[int], verify: bool = True):
        replies = self.link.run(load_batch(words, verify))
        if verify:
            bad = check_load(words, replies)
            if bad:
                raise IOError(f"the SRAM holds {len(bad)} words other than the program's, the first at word "
                              f"{bad[0]}: 0x{words[bad[0]]:08x} written")

    def start(self):
        self.link.run(start_batch())

    def status(self) -> dict:
        st, prog, (rw, rr) = self.link.run(report_batch())
        st, prog = st[0], prog[0]
        return dict(running=bool(st & 1), trapped=bool(st & 2), progress=prog, done=bool(prog & DONE),
                    result=prog & ~DONE if prog & DONE else None, ring_w=rw, ring_r=rr)

    def wait(self, timeout: float = 10.0, poll: float = 0.01) -> dict:
        """Until main returns or the processor traps, at most timeout seconds; -> status()."""
        t_end = time.monotonic() + timeout
        while True:
            s = self.status()
            if s["done"] or s["trapped"] or time.monotonic() > t_end:
                return s
            time.sleep(poll)

    def orders(self) -> List[int]:
        """The words the processor has put into the ring since the last call (the read pointer follows)."""
        (rw, rr), = self.link.run(Batch().read(RING_W, 2))
        n = (rw - rr) % RING_WORDS
        if not n:
            return []
        first = min(n, RING_WORDS - rr)
        b = Batch().read(RING + rr, first)
        if n > first:
            b.read(RING, n - first)
        got = [w for r in self.link.run(b) for w in r]
        self.link.write(RING_R, [rw])
        return got
