"""The board's records (sw/lib/records.h in, sw/lib/cycle.c out): a cycle's inputs as the ESP-01S streams them to
the board's processor (or the computer feeds a recorded cycle: cpu.Cpu.feed), and the strategy's records the board
sends back in its orders ring.

    data = encode_cycle(now, is_open, curve_yields, symbols)     # symbols: [SymbolInput]
    for rec in decode_out(words): ...                             # dicts, one per record

Prices become exact integers of ten-thousandths of a dollar from their shortest decimal (the text the feed gave),
so that the board's n / 10000.0 is the very double Python's float() made of it.
"""
from __future__ import annotations

import datetime as dt
import struct
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from . import equity as eq

REC_CYCLE, REC_CHAIN, REC_QUOTES, REC_STOCK, REC_CLOSES, REC_DIVS, REC_CURVE, REC_CLOCK, REC_EVENT, REC_END = \
    1, 2, 3, 5, 6, 7, 8, 9, 10, 15
REC_CHAIN_END = 4
REC_NONE = -(1 << 31)
REC_STREAMED = 0xFFFFFFFF                      # REC_CHAIN's nquotes: the quotes follow until REC_CHAIN_END
TENOR_NAMES = list(eq.TENORS)                  # the board's REC_TENORS, in this order
EPOCH = dt.date(1970, 1, 1)
QUOTE = struct.Struct("<iiBBiiIIIIii")         # rec_quote: 42 bytes, packed


def fixed(x, scale: int) -> int:
    """A price as an exact integer of 1/scale, from its shortest decimal (repr)."""
    return int((Decimal(repr(float(x))) * scale).to_integral_value())


def day_of(d: dt.date) -> int:
    return (d - EPOCH).days


def rec(kind: int, payload: bytes) -> bytes:
    if len(payload) > 0xFFFF:
        raise ValueError("a record of more than 64 KB")
    return struct.pack("<BBH", kind, 0, len(payload)) + payload


def sym8(s: str) -> bytes:
    return s.encode()[:8].ljust(8, b"\0")


@dataclass
class SymbolInput:
    """One underlying's inputs of a cycle."""
    symbol: str
    chain: eq.EqChain
    stock_now: Optional[float] = None
    closes: Sequence[Tuple[dt.date, float]] = ()            # (day, close), oldest first
    dividends: Sequence[Tuple[dt.date, float]] = ()         # the history (ex-date, amount)
    events: Sequence[Tuple[dt.date, str]] = ()


def encode_symbol(s: SymbolInput, streamed: bool = False) -> bytes:
    """streamed: the chain as the ESP-01S sends it (esp01s/main/fetch.c): REC_CHAIN with nquotes REC_STREAMED and
    no stock, the quotes, then REC_CHAIN_END with the chain's moment and stock."""
    ch = s.chain
    out = rec(REC_STOCK, sym8(s.symbol) + struct.pack("<qq", fixed(s.stock_now, 10000) if s.stock_now else 0,
                                                       int(ch.now.timestamp())))
    out += rec(REC_CLOSES, sym8(s.symbol) + struct.pack("<H", len(s.closes))
               + b"".join(struct.pack("<iq", day_of(d), fixed(c, 10000)) for d, c in s.closes))
    out += rec(REC_DIVS, sym8(s.symbol) + struct.pack("<H", len(s.dividends))
               + b"".join(struct.pack("<iq", day_of(d), fixed(a, 1000000)) for d, a in s.dividends))
    for d, note in s.events:
        out += rec(REC_EVENT, sym8(s.symbol) + struct.pack("<i", day_of(d)) + note.encode()[:24].ljust(24, b"\0"))
    qs = []
    for q in ch.quotes:
        root, day, call, K = eq.parse_occ(q.symbol)
        last_dt = int((q.last_time - ch.now).total_seconds()) if q.last_time is not None else REC_NONE
        qs.append(QUOTE.pack(day_of(day), int(round(K * 1000)), int(call), int(root.upper() != s.symbol.upper()),
                             fixed(q.bid, 10000) if q.bid else 0, fixed(q.ask, 10000) if q.ask else 0,
                             int(q.bid_size), int(q.ask_size), int(q.open_interest), int(q.volume),
                             fixed(q.last, 10000) if q.last else REC_NONE, last_dt))
    stock = struct.pack("<qqqq", int(ch.now.timestamp()), fixed(ch.spot, 10000),
                        fixed(ch.stock_bid, 10000) if ch.stock_bid else 0,
                        fixed(ch.stock_ask, 10000) if ch.stock_ask else 0)
    if streamed:
        out += rec(REC_CHAIN, sym8(s.symbol) + struct.pack("<qqqqI", int(ch.now.timestamp()), 0, 0, 0, REC_STREAMED))
    else:
        out += rec(REC_CHAIN, sym8(s.symbol) + stock + struct.pack("<I", len(qs)))
    per = 0xFFFF // QUOTE.size
    for i in range(0, len(qs), per):
        out += rec(REC_QUOTES, b"".join(qs[i:i + per]))
    if streamed:
        out += rec(REC_CHAIN_END, sym8(s.symbol) + stock)
    return out


def encode_cycle(now: dt.datetime, is_open: bool, curve_day: dt.date, yields: Dict[str, str],
                 symbols: Sequence[SymbolInput], next_open: Optional[dt.datetime] = None,
                 next_close: Optional[dt.datetime] = None, streamed: bool = False) -> bytes:
    """yields: the Treasury's row, tenor name -> per cent as text (equity.TENORS' names)."""
    out = rec(REC_CYCLE, struct.pack("<q", int(now.timestamp())))
    out += rec(REC_CLOCK, struct.pack("<Bqq", int(bool(is_open)), int(next_open.timestamp()) if next_open else 0,
                                      int(next_close.timestamp()) if next_close else 0))
    tn = [(TENOR_NAMES.index(k), fixed(v, 10000)) for k, v in yields.items() if k in TENOR_NAMES and v not in ("", None)]
    out += rec(REC_CURVE, struct.pack("<iH", day_of(curve_day), len(tn)) + b"".join(struct.pack("<Hi", i, y)
                                                                                       for i, y in tn))
    for s in symbols:
        out += encode_symbol(s, streamed)
    return out + rec(REC_END, b"")


# ---- the board's records ------------------------------------------------------------------------------------------
OUT_SAY, OUT_ORDER, OUT_CANCEL, OUT_OPENED, OUT_CLOSED, OUT_CANDIDATE, OUT_EQUITY, OUT_BOOK = 1, 2, 3, 5, 6, 7, 8, 9
KINDS = ("put", "call", "condor")


class _R:
    def __init__(self, b: bytes):
        self.b, self.p = b, 0

    def take(self, fmt):
        v = struct.unpack_from("<" + fmt, self.b, self.p)
        self.p += struct.calcsize("<" + fmt)
        return v if len(v) > 1 else v[0]

    def sym(self):
        s = self.b[self.p:self.p + 8].split(b"\0")[0].decode()
        self.p += 8
        return s


def _leg(r):
    side, day, sm, call = r.take("iiii")
    return dict(side=side, day=EPOCH + dt.timedelta(days=day), strike=sm / 1000.0, call=bool(call))


def decode_record(kind: int, payload: bytes) -> dict:
    r = _R(payload)
    if kind == OUT_SAY:
        code = r.take("i")
        return dict(type="say", code=code, symbol=r.sym(), a=r.take("d"), b=r.take("d"), now=r.take("q"))
    if kind == OUT_ORDER:
        o = dict(type="order", id=r.take("i"), opening=bool(r.take("i")), position=r.take("i"), symbol=r.sym(),
                 expiry=r.take("q"), kind=KINDS[r.take("i")])
        nl = r.take("i")
        legs = []
        for _ in range(nl):
            leg = _leg(r)
            leg["K"] = r.take("d")
            leg["target"] = r.take("d")
            legs.append(leg)
        o.update(legs=legs, qty=r.take("i"), limit=r.take("d"), width=r.take("d"), placed=r.take("q"),
                 life=r.take("q"), reason=r.take("i"), reason_a=r.take("d"))
        return o
    if kind == OUT_CANCEL:
        return dict(type="cancel", order=r.take("i"), now=r.take("q"))
    if kind == OUT_OPENED:
        return dict(type="opened", position=r.take("i"), order=r.take("i"), qty=r.take("i"), credit=r.take("d"),
                    fees=r.take("d"), how=r.take("i"), now=r.take("q"))
    if kind == OUT_CLOSED:
        return dict(type="closed", position=r.take("i"), qty=r.take("i"), debit=r.take("d"), fees=r.take("d"),
                    pnl=r.take("d"), reason=r.take("i"), a=r.take("d"), now=r.take("q"))
    if kind == OUT_CANDIDATE:
        c = dict(type="candidate", symbol=r.sym(), chain_now=r.take("q"), expiry=r.take("q"), kind=KINDS[r.take("i")])
        nl = r.take("i")
        c["legs"] = [dict(side=r.take("i"), call=bool(r.take("i")), strike=r.take("i") / 1000.0, model=bool(r.take("i")))
                     for _ in range(nl)]
        for k in ("mid0", "nat0", "fair0", "fair1", "width", "p_max", "p_loss", "p_full", "vrp"):
            c[k] = r.take("d")
        c.update(why=r.take("i"), qty=r.take("i"), decision=r.take("i"), limit=r.take("d"), room=r.take("d"))
        c["edge"] = c["mid0"] - c["fair0"]
        c["credit"] = c["fair1"] + c["edge"]
        c["natural"] = c["nat0"] + c["fair1"] - c["fair0"]
        c["max_loss"] = c["width"] - c["credit"]
        return c
    if kind == OUT_EQUITY:
        return dict(type="equity", now=r.take("q"), realized=r.take("d"), fees=r.take("d"), unrealized=r.take("d"),
                    open_risk=r.take("d"), positions=r.take("i"), orders=r.take("i"), new_today=r.take("i"),
                    capital=r.take("d"), board_mask=r.take("I"))
    if kind == OUT_BOOK:
        b = dict(type="book", symbol=r.sym(), chain_now=r.take("q"), spot=r.take("d"), S1=r.take("d"),
                 legs=r.take("i"), window=r.take("i"), board=bool(r.take("i")), fit_rms=r.take("d"),
                 fit_worst=r.take("d"), fit_inside=r.take("i"), fit_n=r.take("i"), fit_solves=r.take("i"),
                 rv=r.take("d"), events=r.take("i"))
        b["ms"] = dict(zip(("carry", "equivalents", "surface", "book", "symbol", "model"), r.take("8I")[:6]))
        return b
    return dict(type=f"unknown {kind}", payload=payload)


def decode_out(words: Sequence[int]) -> Tuple[List[dict], List[int]]:
    """The records in a run of the ring's words; (records, the words of an unfinished one at the end)."""
    out, i = [], 0
    words = list(words)
    while i < len(words):
        kind, n = words[i] & 0xFFFF, words[i] >> 16
        if i + 1 + n > len(words):
            break
        payload = b"".join(w.to_bytes(4, "little") for w in words[i + 1:i + 1 + n])
        out.append(decode_record(kind, payload))
        i += 1 + n
    return out, words[i:]
