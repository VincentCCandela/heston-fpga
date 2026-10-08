"""Nasdaq TotalView-ITCH 5.0: the trades of one symbol out of a day file.

Nasdaq publishes full-day sample files (tens of millions of messages; look
for "NASDAQ_ITCH50" on emi.nasdaq.com).  In those files every message is
preceded by a two-byte big-endian length, and every message starts with

    type (1)   stock locate (2)   tracking number (2)   timestamp (6, ns since midnight)

A trade print is one of
    'E'  order executed            price = the resting order's price (needs the order book)
    'C'  order executed with price own price; counted only if printable = 'Y'
    'P'  trade against a hidden order

so the reader keeps the open orders of the chosen symbol ('A', 'F' add;
'X' cancel; 'D' delete; 'U' replace).  Other symbols are skipped on the
stock-locate field without being decoded.

STATUS: written from the published specification and tested only against
files made by `encode()` below - never against a real Nasdaq file, which
the machine this was written on could not download.  Treat the first run on
a real file as part of the test.
"""
from __future__ import annotations

import gzip
import struct
from typing import BinaryIO, Dict, Iterator, List, Optional, Tuple

HEADER = 11          # type + locate + tracking + timestamp


def _ts(msg: bytes) -> int:
    return int.from_bytes(msg[5:11], "big")


def open_file(path: str) -> BinaryIO:
    return gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb")


def messages(f: BinaryIO, chunk: int = 1 << 22) -> Iterator[bytes]:
    """Split the length-prefixed stream into messages."""
    buf = b""
    pos = 0
    while True:
        if len(buf) - pos < 2:
            more = f.read(chunk)
            if not more:
                return
            buf = buf[pos:] + more
            pos = 0
            continue
        n = (buf[pos] << 8) | buf[pos + 1]
        if len(buf) - pos < 2 + n:
            more = f.read(chunk)
            if not more:
                return                      # truncated last message
            buf = buf[pos:] + more
            pos = 0
            continue
        yield buf[pos + 2:pos + 2 + n]
        pos += 2 + n


def trades(path: str, symbol: str, max_messages: Optional[int] = None) -> Iterator[Tuple[float, float, int]]:
    """Yields (seconds since midnight, price, shares) for every print of `symbol`."""
    want = symbol.upper().ljust(8).encode("ascii")
    locate: Optional[bytes] = None
    book: Dict[int, List[int]] = {}          # order reference -> [price (1e-4 $), shares left]
    u32 = struct.Struct(">I").unpack_from
    u64 = struct.Struct(">Q").unpack_from
    n = 0
    with open_file(path) as f:
        for m in messages(f):
            n += 1
            if max_messages is not None and n > max_messages:
                return
            t = m[0]
            if locate is None:
                if t == 0x52 and m[11:19] == want:          # 'R' stock directory
                    locate = m[1:3]
                continue
            if m[1:3] != locate:
                continue
            if t == 0x41 or t == 0x46:                      # 'A', 'F' add order
                book[u64(m, 11)[0]] = [u32(m, 32)[0], u32(m, 20)[0]]
            elif t == 0x45:                                 # 'E' executed
                ref = u64(m, 11)[0]
                sh = u32(m, 19)[0]
                o = book.get(ref)
                if o is not None:
                    yield _ts(m) * 1e-9, o[0] * 1e-4, sh
                    o[1] -= sh
                    if o[1] <= 0:
                        del book[ref]
            elif t == 0x43:                                 # 'C' executed with price
                ref = u64(m, 11)[0]
                sh = u32(m, 19)[0]
                if m[31:32] == b"Y":
                    yield _ts(m) * 1e-9, u32(m, 32)[0] * 1e-4, sh
                o = book.get(ref)
                if o is not None:
                    o[1] -= sh
                    if o[1] <= 0:
                        del book[ref]
            elif t == 0x58:                                 # 'X' cancel
                ref = u64(m, 11)[0]
                o = book.get(ref)
                if o is not None:
                    o[1] -= u32(m, 19)[0]
                    if o[1] <= 0:
                        del book[ref]
            elif t == 0x44:                                 # 'D' delete
                book.pop(u64(m, 11)[0], None)
            elif t == 0x55:                                 # 'U' replace
                book.pop(u64(m, 11)[0], None)
                book[u64(m, 19)[0]] = [u32(m, 31)[0], u32(m, 27)[0]]
            elif t == 0x50:                                 # 'P' trade (non-cross)
                yield _ts(m) * 1e-9, u32(m, 32)[0] * 1e-4, u32(m, 20)[0]


# ----------------------------------------------------------------------
# encoder (for tests and for making small synthetic files)
# ----------------------------------------------------------------------
def encode(kind: str, locate: int, ts_ns: int, **k) -> bytes:
    """One length-prefixed message.  Prices in dollars, symbols as text."""
    head = kind.encode() + struct.pack(">HH", locate, 0) + ts_ns.to_bytes(6, "big")

    def px(v: float) -> int:
        return int(round(v * 10000))

    def sym(s: str) -> bytes:
        return s.upper().ljust(8).encode("ascii")

    if kind == "R":
        body = sym(k["stock"]) + b"Q" + b"N" + struct.pack(">I", 100) + b"N" + b"C" + b"Z " + b"P" + b"N" + b"N" \
            + b"1" + b"N" + struct.pack(">I", 0) + b"N"
    elif kind == "A":
        body = struct.pack(">Q", k["ref"]) + k.get("side", "B").encode() + struct.pack(">I", k["shares"]) \
            + sym(k["stock"]) + struct.pack(">I", px(k["price"]))
    elif kind == "F":
        body = struct.pack(">Q", k["ref"]) + k.get("side", "B").encode() + struct.pack(">I", k["shares"]) \
            + sym(k["stock"]) + struct.pack(">I", px(k["price"])) + b"MPID"
    elif kind == "E":
        body = struct.pack(">QIQ", k["ref"], k["shares"], k.get("match", 0))
    elif kind == "C":
        body = struct.pack(">QIQ", k["ref"], k["shares"], k.get("match", 0)) + k.get("printable", "Y").encode() \
            + struct.pack(">I", px(k["price"]))
    elif kind == "X":
        body = struct.pack(">QI", k["ref"], k["shares"])
    elif kind == "D":
        body = struct.pack(">Q", k["ref"])
    elif kind == "U":
        body = struct.pack(">QQII", k["ref"], k["new_ref"], k["shares"], px(k["price"]))
    elif kind == "P":
        body = struct.pack(">Q", k.get("ref", 0)) + k.get("side", "B").encode() + struct.pack(">I", k["shares"]) \
            + sym(k["stock"]) + struct.pack(">I", px(k["price"])) + struct.pack(">Q", k.get("match", 0))
    elif kind == "S":
        body = k.get("event", "O").encode()
    else:
        raise ValueError(kind)
    msg = head + body
    return struct.pack(">H", len(msg)) + msg


LENGTHS = {"S": 12, "R": 39, "A": 36, "F": 40, "E": 31, "C": 36, "X": 23, "D": 19, "U": 35, "P": 44}
