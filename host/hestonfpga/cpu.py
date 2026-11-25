"""The board's own processor (rtl/soc/soc.v, docs/all_on_board.md), over the link the host already has (USB):
load a program into the board's SRAM, start and stop it, follow its progress, take its orders out of the ring.

The registers are in the host's window of the register bus (rtl/soc/soc.v):

    0x8000  control: bit 0 runs the processor (0 holds it in reset; the loader works only then)
    0x8001  status: bit 0 running, bit 1 trapped; bits 31:16 the progress word's low half
    0x8002  the loader's base (an SRAM word address)
    0x8003  the orders ring's write pointer (the processor's); 0x8004 its read pointer (the host's)
    0x8005  progress: a word the program sets; sw/crt0.S sets bit 31 when main returns, with its value below
    0x8008  the module's receive buffer: the bytes it holds, of 1024
    0x9000  the loader's window, 4096 words from the base; reads answer one read behind
    0xA000  the orders ring, 512 words (a strategy writes them as two ring buffers, sw/lib/outq.h, which
            tools/board_listen.c reads: nothing waits for it; the other programs' words come through orders())
    0xB000  into the module's receive buffer: each word written, four bytes (feed: a recorded cycle replayed)

Programs come from sw/build.py: OUT.words, one 32-bit word per line in hex, loaded at address 0.
"""
from __future__ import annotations

import time
from typing import List, Sequence

from .link import Batch, Link

CTRL, STATUS, BASE, RING_W, RING_R, PROGRESS = 0x8000, 0x8001, 0x8002, 0x8003, 0x8004, 0x8005
WINDOW, WINDOW_WORDS = 0x9000, 0x1000
RING, RING_WORDS = 0xA000, 512
RING_MAGIC = 0x31515242                        # its first word when a strategy writes it (sw/lib/outq.h)
SRAM_WORDS = 1 << 17
DONE = 1 << 31


def read_words(path: str) -> List[int]:
    with open(path) as f:
        return [int(line, 16) for line in f if line.strip()]


def load_batches(words: Sequence[int], verify: bool = True) -> List[Batch]:
    """Stop the processor and write the program from SRAM word 0, one batch per window of 4096 words: its base,
    its words and - verify - their read-back.  Each batch must go after the replies of the one before: the
    interpreter takes no bytes while it sends a read's reply, and the next window's words would overflow its
    512-byte receive buffer.  The window answers one read behind, so a window is read once from its first word
    and once more: one word more than the window, the first dropped (check_load)."""
    if len(words) > SRAM_WORDS:
        raise ValueError(f"{len(words)} words do not fit the SRAM's {SRAM_WORDS}")
    out = []
    for base in range(0, len(words), WINDOW_WORDS):
        chunk = list(words[base:base + WINDOW_WORDS])
        b = Batch()
        if base == 0:
            b.write(CTRL, [0])
        b.write(BASE, [base])
        b.write(WINDOW, chunk)
        if verify:
            b.read(WINDOW, len(chunk))
            b.read(WINDOW, 1)
        out.append(b)
    return out


def check_load(words: Sequence[int], replies: List[List[List[int]]]) -> List[int]:
    """The SRAM word addresses whose read-back differs from the program (the replies of load_batches' batches
    with verify, one list per batch)."""
    bad = []
    for r, base in zip(replies, range(0, len(words), WINDOW_WORDS)):
        chunk = list(words[base:base + WINDOW_WORDS])
        got = r[0][1:] + r[1]
        bad += [base + i for i, (a, b) in enumerate(zip(chunk, got)) if a != b]
    return bad


FEED, FEED_WORDS, LEVEL, BUFFER = 0xB000, 0x1000, 0x8008, 1024


def feed_batches(data: bytes, room: int = 1024) -> List[Batch]:
    """The bytes into the module's receive buffer (as if the ESP-01S had sent them), in batches of at most `room`
    bytes (the buffer's free space: a caller that does not know it sends one batch, reads LEVEL, and so on)."""
    data = bytes(data) + b"\0" * (-len(data) % 4)
    words = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
    step = max(room // 4, 1)
    return [Batch().write(FEED, words[i:i + step]) for i in range(0, len(words), step)]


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
        replies = [self.link.run(b) for b in load_batches(words, verify)]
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

    def feed(self, data: bytes, poll: float = 0.002):
        """The bytes into the module's receive buffer, never more than it has room for (the processor drains it)."""
        data = bytes(data) + b"\0" * (-len(data) % 4)
        pos = 0
        while pos < len(data):
            free = BUFFER - self.link.read(LEVEL, 1)[0] - 16
            if free < 64:
                time.sleep(poll)
                continue
            n = min(free // 4 * 4, len(data) - pos)
            self.link.run(feed_batches(data[pos:pos + n], n)[0])
            pos += n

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
