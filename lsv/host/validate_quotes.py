#!/usr/bin/env python3
"""Alpaca's option quotes against the market's at the same moment.  Alpaca's are current: without a market-data
subscription its free "indicative" feed (the quotes modified), with Algo Trader Plus OPRA's.  The market's are
Cboe's delayed chain, 15 minutes old: fetched 15 minutes after Alpaca's, it shows the same moment.

    python3 tools/spread.py -- python3 -s lsv/host/validate_quotes.py record [--symbols SPY,QQQ,IWM]
        [--follow GRAB:0.35,F:0.35,NIO:0.35]
    python3 tools/spread.py -- python3 -s lsv/host/validate_quotes.py report [--day 2026-10-19] [--marks]

record: the session now or next (Alpaca's clock; it waits for the open), a moment every --every minutes of the
clock from the open to a minute before the close.  At each, per underlying, Alpaca's quotes of the expiries within
--days and the strikes within --band of the stock (ln K/S), page by page, each page timed; every --full-every
minutes the whole chain instead, as the marks take it (equity.chain_from_alpaca).  15 minutes later Cboe's chain,
fetched every 5 s from just before it should show that moment (equity.cboe_time) until it does, the one nearest
kept.  Into ~/lsv_runs/quotes/<day>/, then the report with the marks.  One recorder for all the underlyings:
every request to Cboe goes through one gate (Gate: CBOE_SPACING apart, a pause after Cboe's "too many requests";
two recorders at once on 20 Oct 2026 drew 2,800 of them).  SYM:band in --symbols: that underlying's own band
(cheap stocks' strikes are far apart: GRAB's at $2.88 one within 10 %).  --follow: underlyings whose files Cboe
rewrites only every 5 to 20 minutes, paired the other way round (Recorder's docstring).

report: per underlying, expiry and delta, the options with two-sided quotes on both: Alpaca's mids inside the
market's spread, |Alpaca's mid - the market's| (cents), the spreads, Alpaca's quote age.  Alpaca's quotes are moved
to the market's moment by the change of the forward their put-call parity gives against the market's, per expiry:
the seconds between the two moments, and any offset of Alpaca's forward of its own ("raw": not moved).  --marks:
at the whole-chain moments, the desk's marks (equity_marks.EquityMarks) fitted to each chain against the market's
spread, for Cboe's two-sided quotes on its surface (as validate_equities.py tests them); the computer, about a
minute an underlying and moment.
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as dt
import gzip
import heapq
import json
import math
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy.special import ndtr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import alpaca as ap  # noqa: E402

from hestonfpga import equity as eq  # noqa: E402

UTC, NY = eq.UTC, eq.NY
SYMBOLS = "SPY,QQQ,IWM"
ROOT = "~/lsv_runs/quotes"
DAYS = 14                                   # the options compared: expiries within this many days ...
BAND = 0.10                                 # ... and strikes within this of the stock (ln K/S)
POLL = 10.0                                 # seconds between two fetches of an underlying's chain from Cboe
CBOE_SPACING = 1.5                          # seconds at least between any two requests to Cboe (all underlyings)
BACKOFF = (30.0, 300.0)                     # Cboe's "too many requests": no request for 30 s, doubling to 300
FOLLOW_EVERY = 30.0                         # a followed underlying: seconds between two of Alpaca's whole chains ...
FOLLOW_POLL = 30.0                          # ... and between two fetches of Cboe's (each new file paired)
FOLLOW_KEEP = 45.0                          # ... Alpaca's chains kept that many minutes for Cboe's to show them
EARLY = 10.0                                # the first that much before it should show the moment ...
LATE = 120.0                                # ... the last that long after (the nearest fetched kept)
MAX_GAP = 30.0                              # a moment's two chains further apart (s): left out of the report
ATM_PAIRS = 10                              # the strikes nearest the stock whose put-call parity gives the forward
EXPIRIES = ((0, 0, "0 d"), (1, 2, "1-2 d"), (3, 7, "3-7 d"), (8, 14, "8-14 d"), (15, 10 ** 6, "15+ d"))
DELTAS = ((0.9, 1.01, "0.9-1"), (0.65, 0.9, "0.65-0.9"), (0.35, 0.65, "0.35-0.65"), (0.1, 0.35, "0.1-0.35"),
          (0.02, 0.1, "0.02-0.1"), (0.0, 0.02, "0-0.02"))
COLS = ("days", "delta", "d", "d_raw", "inside", "inside_raw", "spread", "spread_a", "age")


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ts(s) -> dt.datetime:
    """Alpaca's times (RFC 3339, nanoseconds, Z) and iso()'s -> datetime."""
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def middle(a: dt.datetime, b: dt.datetime) -> dt.datetime:
    return a + (b - a) / 2


def write_bytes(path: str, data: bytes):
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)


def read_json_gz(path: str):
    with open(path, "rb") as f:
        return json.loads(gzip.decompress(f.read()))


def append_csv(path: str, header: str, row: list):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        if new:
            f.write(header + "\n")
        csv.writer(f).writerow(row)


# ----------------------------------------------------------------------------------------------------
# the moments and the two chains
# ----------------------------------------------------------------------------------------------------
def session(api) -> Tuple[dt.datetime, dt.datetime]:
    """The open and the close of the session now (now, its close) or next (Alpaca's clock)."""
    c = api.clock()
    close = dt.datetime.fromisoformat(c["next_close"]).astimezone(UTC)
    if c.get("is_open"):
        return utcnow(), close
    return dt.datetime.fromisoformat(c["next_open"]).astimezone(UTC), close


def moments(open_: dt.datetime, close: dt.datetime, every: int, full_every: int) -> List[Tuple[dt.datetime, bool]]:
    """[(moment, whole chain)]: every `every` minutes of the clock after the open to a minute before the close; the
    whole chain at those a whole number of full_every minutes into the day."""
    o = open_.astimezone(NY)
    day0 = o.replace(hour=0, minute=0, second=0, microsecond=0)
    m = int((o - day0).total_seconds() // 60 // every) * every + every
    out = []
    while True:
        T = day0 + dt.timedelta(minutes=m)
        if T > close.astimezone(NY) - dt.timedelta(minutes=1):
            return out
        out.append((T.astimezone(UTC), m % full_every == 0))
        m += every


def compact(sn: dict) -> dict:
    """An option's snapshot with what the check reads, in Alpaca's layout (equity.chain_from_alpaca reads it)."""
    q, t = sn.get("latestQuote") or {}, sn.get("latestTrade") or {}
    out = dict(latestQuote={k: q[k] for k in ("bp", "ap", "bs", "as", "t") if k in q})
    if t:
        out["latestTrade"] = {k: t[k] for k in ("p", "t") if k in t}
    if (sn.get("greeks") or {}).get("delta") is not None:
        out["greeks"] = dict(delta=sn["greeks"]["delta"])
    if sn.get("impliedVolatility") is not None:
        out["impliedVolatility"] = sn["impliedVolatility"]
    return out


def stock_compact(st: dict, at: dt.datetime) -> dict:
    return dict(at=iso(at), latestTrade={k: v for k, v in (st.get("latestTrade") or {}).items() if k in ("p", "t")},
                latestQuote={k: v for k, v in (st.get("latestQuote") or {}).items() if k in ("bp", "ap", "t")},
                dailyBar={k: v for k, v in (st.get("dailyBar") or {}).items() if k == "c"})


def take_alpaca(api, symbol: str, moment: dt.datetime, full: bool, days: int = DAYS, band: float = BAND,
                feed: Optional[str] = None) -> dict:
    """Alpaca's quotes of an underlying now (the module docstring): the stock (IEX) before and after, and the pages
    of option snapshots, each with the times it was asked for and came back."""
    t = utcnow()
    st0 = api.stock(symbol)
    S = float((st0.get("latestTrade") or {}).get("p") or (st0.get("dailyBar") or {}).get("c"))
    span, width = (eq.ALPACA_DAYS, eq.ALPACA_ABS_K) if full else (days, band)
    last = moment.astimezone(NY).date() + dt.timedelta(days=span)
    filters = dict(expiration_date_lte=last.isoformat(), strike_price_gte=round(S * math.exp(-width), 2),
                   strike_price_lte=round(S * math.exp(width), 2), feed=feed)
    pages, token = [], None
    while True:
        t0 = utcnow()
        js = api._req("GET", api.data + f"/v1beta1/options/snapshots/{symbol.upper()}",
                      dict(filters, limit=1000, page_token=token))
        t1 = utcnow()
        pages.append(dict(t0=iso(t0), t1=iso(t1),
                          snapshots={k: compact(v) for k, v in (js.get("snapshots") or {}).items()}))
        token = js.get("next_page_token")
        if not token:
            break
    t2 = utcnow()
    st1 = api.stock(symbol)
    return dict(symbol=symbol.upper(), moment=iso(moment), full=full, filters=filters,
                stock=[stock_compact(st0, t), stock_compact(st1, t2)], pages=pages)


def alpaca_time(rec: dict) -> dt.datetime:
    """The moment of an Alpaca record: the middle of its pages."""
    return middle(ts(rec["pages"][0]["t0"]), ts(rec["pages"][-1]["t1"]))


def fetch_cboe_raw(symbol: str, timeout: float = 30.0) -> Tuple[bytes, dict]:
    """Cboe's delayed chain: as it came (gzip) and read."""
    req = urllib.request.Request(eq.CBOE.format(sym=symbol.upper()),
                                 headers={"User-Agent": "Mozilla/5.0 (heston-fpga)", "Accept": "application/json",
                                          "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
        gz = raw if f.headers.get("Content-Encoding", "") == "gzip" else gzip.compress(raw)
    return gz, json.loads(gzip.decompress(gz))


class Gate:
    """Every request to Cboe through one gate (all threads): CBOE_SPACING seconds apart; after its "too many
    requests" (HTTP 429) none for its Retry-After or BACKOFF's pause, doubled at each 429 in a row."""

    def __init__(self, spacing: float = CBOE_SPACING, backoff: Tuple[float, float] = BACKOFF, clock=time.monotonic,
                 sleep=time.sleep):
        self.spacing, self.backoff, self.clock, self.sleep = spacing, backoff, clock, sleep
        self.lock = threading.Lock()
        self.next = 0.0
        self.pause = backoff[0]
        self.throttled = 0                          # the 429s

    def call(self, fn, *args):
        with self.lock:                             # (one request at a time: the next waits for this one)
            wait = self.next - self.clock()
            if wait > 0:
                self.sleep(wait)
            try:
                out = fn(*args)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self.throttled += 1
                    try:
                        p = float(e.headers.get("Retry-After") or "")
                    except (TypeError, ValueError):
                        p = self.pause
                    self.next = self.clock() + max(p, self.spacing)
                    self.pause = min(self.pause * 2.0, self.backoff[1])
                else:
                    self.next = self.clock() + self.spacing
                raise
            self.next = self.clock() + self.spacing
            self.pause = self.backoff[0]
            return out


def parse_symbols(spec: str, band: float) -> Tuple[List[str], Dict[str, float]]:
    """"SPY,QQQ,GRAB:0.35" -> the underlyings and each one's band (ln K/S; without one, `band`)."""
    syms, bands = [], {}
    for part in spec.split(","):
        part = part.strip().upper()
        if not part:
            continue
        sym, _, b = part.partition(":")
        syms.append(sym)
        bands[sym] = float(b) if b else band
    return syms, bands


@dataclasses.dataclass
class Want:
    """Cboe's chain wanted at Alpaca's moment of an underlying."""
    symbol: str
    name: str                                   # the moment's (HHMMSS New York): the files'
    moment: dt.datetime                         # Alpaca's (alpaca_time)
    deadline: dt.datetime
    at_once: bool = False                       # the first chain fetched (record --now)
    best: Optional[tuple] = None                # (|gap| s, its moment, fetched, gzip)
    polls: int = 0


def step(w: Want, seen: dt.datetime, fetched: dt.datetime, gz: bytes) -> Optional[dt.datetime]:
    """A chain of Cboe's fetched for w, showing the moment `seen`: kept if the nearest yet; the time of the next
    fetch, or None when w is done (the chain has reached Alpaca's moment, the deadline has passed, at once)."""
    w.polls += 1
    gap = abs((seen - w.moment).total_seconds())
    if w.best is None or gap < w.best[0]:
        w.best = (gap, seen, fetched, gz)
    if w.at_once or seen >= w.moment or fetched >= w.deadline:
        return None
    return fetched + dt.timedelta(seconds=POLL)


class Recorder:
    """record: Alpaca's quotes at each moment (the calling thread), Cboe's chains of them 15 minutes later (a
    thread of their own, while the next moments are taken).  The followed underlyings (follow): Cboe rewrites
    their files only every 5 to 20 minutes (GRAB, F, NIO on 20 Oct 2026), so a moment fixed in advance is rarely
    one Cboe shows: Alpaca's whole chain every FOLLOW_EVERY seconds instead, kept FOLLOW_KEEP minutes, and Cboe's
    file every FOLLOW_POLL; each new one paired with Alpaca's chain nearest the moment it shows (a thread)."""

    def __init__(self, api, out: str, symbols: List[str], days: int = DAYS, band: float = BAND,
                 feed: Optional[str] = None, at_once: bool = False, fetch=fetch_cboe_raw,
                 bands: Optional[Dict[str, float]] = None, follow: Sequence[str] = (), gate: Optional[Gate] = None):
        self.api, self.out, self.symbols = api, out, [s for s in symbols if s not in follow]
        self.days, self.band, self.feed, self.at_once, self.fetch = days, band, feed, at_once, fetch
        self.bands = dict(bands or {})
        self.follow = list(follow)
        self.gate = gate or Gate()
        self.stop = threading.Event()               # stopped (record: kill <pid>)
        self.finished = False
        self.cv = threading.Condition()
        self.heap: list = []
        self.seq = 0
        self.pending = 0
        self.delays: List[float] = []               # per fetch: seconds from the moment it showed to it
        self.loglock = threading.Lock()
        for sub in ("alpaca", "cboe"):
            os.makedirs(os.path.join(out, sub), exist_ok=True)

    def log(self, msg: str):
        line = f"{utcnow().astimezone(NY):%H:%M:%S} {msg}"
        with self.loglock:
            print(line, flush=True)
            with open(os.path.join(self.out, "record.log"), "a") as f:
                f.write(line + "\n")

    def due(self, moment: dt.datetime) -> dt.datetime:
        """When Cboe's chain should first show `moment`, less EARLY: the least delay of the last 100 fetches."""
        recent = self.delays[-100:]
        d = min(recent) if recent else eq.CBOE_DELAY.total_seconds()
        return moment + dt.timedelta(seconds=d - EARLY)

    def push(self, when: dt.datetime, w: Want):
        with self.cv:
            heapq.heappush(self.heap, (when, self.seq, w))
            self.seq += 1
            self.cv.notify()

    def run(self, plan: List[Tuple[dt.datetime, bool]], session: Optional[Tuple[dt.datetime, dt.datetime]] = None):
        """The moments of the plan; the followed underlyings through session (open, close)."""
        th = threading.Thread(target=self.cboe_loop, name="cboe", daemon=True)
        th.start()
        fth = None
        if self.follow and session:
            fth = threading.Thread(target=self.follow_loop, args=session, name="follow", daemon=True)
            fth.start()
        try:
            for T, full in plan:
                if self.stop.is_set():
                    break
                if T < utcnow() - dt.timedelta(seconds=30):
                    continue
                while not self.stop.is_set() and utcnow() < T:
                    self.stop.wait(min(max((T - utcnow()).total_seconds(), 0.0), 60.0))
                if not self.stop.is_set() and utcnow() < T + dt.timedelta(seconds=30):   # (not after a suspend)
                    self.take(T, full)
            while not self.stop.is_set():
                with self.cv:
                    if not self.pending:
                        break
                self.stop.wait(1.0)
            while fth is not None and fth.is_alive() and not self.stop.is_set():
                fth.join(1.0)
        finally:
            with self.cv:
                self.finished = True
                self.cv.notify_all()
            th.join(10.0)
            if fth is not None:
                fth.join(10.0)

    def take(self, T: dt.datetime, full: bool):
        name = T.astimezone(NY).strftime("%H%M%S")
        for sym in self.symbols:
            t0 = time.time()
            try:
                rec = take_alpaca(self.api, sym, T, full, self.days, self.bands.get(sym, self.band), self.feed)
            except Exception as e:                      # (network, Alpaca): the moment goes without it
                self.log(f"{sym} {name}: Alpaca's quotes: {type(e).__name__}: {e}")
                continue
            write_bytes(os.path.join(self.out, "alpaca", f"{sym}_{name}.json.gz"),
                        gzip.compress(json.dumps(rec, separators=(",", ":")).encode()))
            m = alpaca_time(rec)
            n = sum(len(p["snapshots"]) for p in rec["pages"])
            append_csv(os.path.join(self.out, "alpaca.csv"),
                       "symbol,moment,whole_chain,first_utc,last_utc,pages,options",
                       [sym, name, int(full), rec["pages"][0]["t0"], rec["pages"][-1]["t1"], len(rec["pages"]), n])
            self.log(f"{sym} {name}: Alpaca's quotes of {n} options, {len(rec['pages'])} page(s) in "
                     f"{time.time() - t0:.1f} s{' (the whole chain)' if full else ''}")
            due = utcnow() if self.at_once else self.due(m)
            w = Want(sym, name, m, due + dt.timedelta(seconds=EARLY + LATE), self.at_once)
            with self.cv:
                self.pending += 1
            self.push(due, w)

    def cboe_loop(self):
        while not self.stop.is_set():
            with self.cv:
                if self.finished:
                    return
                if not self.heap:
                    self.cv.wait(1.0)
                    continue
                when, _, w = self.heap[0]
                wait = (when - utcnow()).total_seconds()
                if wait > 0:
                    self.cv.wait(min(wait, 1.0))
                    continue
                heapq.heappop(self.heap)
            nxt = self.poll(w)
            if nxt is not None:
                self.push(nxt, w)
                continue
            try:
                self.save(w)
            except Exception as e:
                self.log(f"{w.symbol} {w.name}: Cboe's chain not saved: {type(e).__name__}: {e}")
            with self.cv:
                self.pending -= 1

    def fetch_cboe(self, symbol: str, name: str):
        """Cboe's chain through the gate: (gzip, the moment it shows, when fetched), a line of cboe_fetches.csv;
        None if it failed (logged)."""
        try:
            gz, js = self.gate.call(self.fetch, symbol)
            seen = eq.cboe_time(js)
        except Exception as e:                          # (network, too many requests, a bad file)
            self.log(f"{symbol} {name}: Cboe's chain: {type(e).__name__}: {e}")
            return None
        fetched = utcnow()
        append_csv(os.path.join(self.out, "cboe_fetches.csv"), "fetched_utc,symbol,stamp_utc,last_trade_ny,moment_utc,"
                   "delay_s,bytes", [iso(fetched), symbol, js.get("timestamp"),
                                     (js.get("data") or {}).get("last_trade_time"), iso(seen),
                                     f"{(fetched - seen).total_seconds():.1f}", len(gz)])
        return gz, seen, fetched

    def poll(self, w: Want) -> Optional[dt.datetime]:
        got = self.fetch_cboe(w.symbol, w.name)
        if got is None:                                 # again until the deadline
            now = utcnow()
            return None if now >= w.deadline else now + dt.timedelta(seconds=POLL)
        gz, seen, fetched = got
        self.delays.append((fetched - seen).total_seconds())
        return step(w, seen, fetched, gz)

    # ---- the followed underlyings ----
    def follow_loop(self, open_: dt.datetime, close: dt.datetime):
        """From the open to the close Alpaca's whole chain of each followed underlying every FOLLOW_EVERY s (the
        last FOLLOW_KEEP minutes kept); from 15 minutes after the open until Cboe's file has shown the close (its last
        minute; or 30 minutes after it), Cboe's every FOLLOW_POLL s, each new moment it shows paired (pair())."""
        keep = dt.timedelta(minutes=FOLLOW_KEEP)
        end = close + eq.CBOE_DELAY + dt.timedelta(minutes=15)
        last = close - dt.timedelta(minutes=1)                       # (after the close Cboe's shows 15:59:59)
        kept: Dict[str, list] = {s: [] for s in self.follow}         # [(Alpaca's moment, the record)]
        shown: Dict[str, Optional[dt.datetime]] = {s: None for s in self.follow}
        next_a = {s: open_ for s in self.follow}
        next_c = {s: open_ + eq.CBOE_DELAY for s in self.follow}
        self.log(f"following {', '.join(self.follow)}: Alpaca's whole chain every {FOLLOW_EVERY:g} s, Cboe's every "
                 f"{FOLLOW_POLL:g} s")
        while not self.stop.is_set() and utcnow() < end and any(v is None or v < last for v in shown.values()):
            for s in self.follow:
                if self.stop.is_set():
                    return
                now = utcnow()
                if open_ <= now <= close and now >= next_a[s]:
                    next_a[s] = now + dt.timedelta(seconds=FOLLOW_EVERY)
                    try:
                        rec = take_alpaca(self.api, s, now, True, self.days, self.bands.get(s, self.band), self.feed)
                        kept[s].append((alpaca_time(rec), rec))
                    except Exception as e:
                        self.log(f"{s} followed: Alpaca's quotes: {type(e).__name__}: {e}")
                    kept[s] = [x for x in kept[s] if x[0] >= now - keep]
                if now >= next_c[s] and (shown[s] is None or shown[s] < last):
                    next_c[s] = now + dt.timedelta(seconds=FOLLOW_POLL)
                    got = self.fetch_cboe(s, "followed")
                    if got is not None and got[1] != shown[s]:
                        shown[s] = got[1]
                        self.pair(s, got, kept[s])
            self.stop.wait(1.0)

    def pair(self, s: str, got, kept: list):
        """A new file of Cboe's for a followed underlying, with Alpaca's chain nearest the moment it shows: saved as
        that moment's (HHMMSS New York), a whole chain; nothing if none is within MAX_GAP."""
        gz, seen, fetched = got
        if not kept:
            return
        m, rec = min(kept, key=lambda x: abs((x[0] - seen).total_seconds()))
        gap = (seen - m).total_seconds()
        name = seen.astimezone(NY).strftime("%H%M%S")
        if abs(gap) > MAX_GAP:
            self.log(f"{s} {name}: Cboe's chain at {seen.astimezone(NY):%H:%M:%S}, Alpaca's nearest {gap:+.0f} s "
                     f"away: not paired")
            return
        rec = dict(rec, moment=iso(seen))
        write_bytes(os.path.join(self.out, "alpaca", f"{s}_{name}.json.gz"),
                    gzip.compress(json.dumps(rec, separators=(",", ":")).encode()))
        n = sum(len(p["snapshots"]) for p in rec["pages"])
        append_csv(os.path.join(self.out, "alpaca.csv"), "symbol,moment,whole_chain,first_utc,last_utc,pages,options",
                   [s, name, 1, rec["pages"][0]["t0"], rec["pages"][-1]["t1"], len(rec["pages"]), n])
        write_bytes(os.path.join(self.out, "cboe", f"{s}_{name}.json.gz"), gz)
        append_csv(os.path.join(self.out, "cboe.csv"), "symbol,moment,alpaca_utc,cboe_utc,gap_s,fetched_utc,fetches",
                   [s, name, iso(m), iso(seen), f"{gap:.1f}", iso(fetched), 1])
        self.log(f"{s} {name}: Cboe's chain at {seen.astimezone(NY):%H:%M:%S} with Alpaca's whole chain of {n} "
                 f"options ({gap:+.0f} s from it)")

    def save(self, w: Want):
        if w.best is None:
            self.log(f"{w.symbol} {w.name}: no chain from Cboe")
            return
        _, seen, fetched, gz = w.best
        write_bytes(os.path.join(self.out, "cboe", f"{w.symbol}_{w.name}.json.gz"), gz)
        gap = (seen - w.moment).total_seconds()
        append_csv(os.path.join(self.out, "cboe.csv"), "symbol,moment,alpaca_utc,cboe_utc,gap_s,fetched_utc,fetches",
                   [w.symbol, w.name, iso(w.moment), iso(seen), f"{gap:.1f}", iso(fetched), w.polls])
        self.log(f"{w.symbol} {w.name}: Cboe's chain at {seen.astimezone(NY):%H:%M:%S} ({gap:+.0f} s from "
                 f"Alpaca's), {w.polls} fetch{'es' if w.polls > 1 else ''}")


# ----------------------------------------------------------------------------------------------------
# the comparison
# ----------------------------------------------------------------------------------------------------
class Replay:
    """An Alpaca record as the API equity.chain_from_alpaca asks it: the stock before the pages, every page's
    snapshots (the record's filters, whatever is asked)."""

    def __init__(self, rec: dict):
        self.rec = rec

    def stock(self, symbol: str) -> dict:
        return self.rec["stock"][0]

    def snapshots(self, underlying: str, **filters) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for p in self.rec["pages"]:
            out.update(p["snapshots"])
        return out


def market(cjs: dict, days: int = DAYS, band: float = BAND):
    """Cboe's chain of a moment as compare_quotes reads it: the chain; its two-sided quotes within `days` and `band`
    by expiry; per expiry the forward of their put-call parity at the ATM_PAIRS strikes nearest the stock (the
    median; without three, the stock) and those strikes; each quote's delta, Black-Scholes at its mid (outside
    Black-Scholes's range 0 or 1)."""
    cb = eq.parse_cboe(cjs)
    tau, S = cb.now, cb.spot
    day = tau.astimezone(NY).date()
    by_e: Dict[dt.datetime, list] = {}
    for q in sorted(cb.quotes, key=lambda q: q.symbol):
        if q.bid and q.ask and q.ask >= q.bid and 0 <= (q.expiry.astimezone(NY).date() - day).days <= days \
                and abs(math.log(q.strike / S)) <= band and eq.years(tau, q.expiry) > 0:
            by_e.setdefault(q.expiry, []).append(q)
    fwd, delta = {}, {}
    for e, qs in by_e.items():
        calls = {q.strike: q for q in qs if q.call}
        puts = {q.strike: q for q in qs if not q.call}
        Ks = sorted(set(calls) & set(puts), key=lambda K: abs(K - S))[:ATM_PAIRS]
        F = (float(np.median([K + 0.5 * (calls[K].bid + calls[K].ask - puts[K].bid - puts[K].ask) for K in Ks]))
             if len(Ks) >= 3 else S)
        fwd[e] = (F, Ks)
        K = np.array([q.strike for q in qs])
        call = np.array([q.call for q in qs])
        w = eq.implied_w(np.array([0.5 * (q.bid + q.ask) for q in qs]) / F, K / F, call)
        ok = np.isfinite(w)
        w = np.where(ok, w, 1.0)
        d1 = np.where(ok, (np.log(F / K) + 0.5 * w) / np.sqrt(w), np.where(K < F, 50.0, -50.0))
        for q, v in zip(qs, np.where(call, ndtr(d1), ndtr(d1) - 1.0)):
            delta[q.symbol] = float(v)
    return cb, by_e, fwd, delta


def compare_quotes(rec: dict, cjs: dict, days: int = DAYS, band: float = BAND) -> Tuple[Dict[str, np.ndarray], dict]:
    """Alpaca's quotes of a moment (an Alpaca record) against Cboe's chain of it: per option with two-sided quotes on
    both within `days` and `band`, the columns COLS (cents and seconds aside, USD), and the moment's summary.  Per
    expiry the change of the forward (market()'s) on Alpaca's quotes: the median at its strikes where both are
    two-sided (an expiry without three: the median of the others)."""
    cb, by_e, fwd, delta = market(cjs, days, band)
    tau, S = cb.now, cb.spot
    day = tau.astimezone(NY).date()
    alp = {}
    for p in rec["pages"]:
        tm = middle(ts(p["t0"]), ts(p["t1"]))
        for sym, sn in p["snapshots"].items():
            q = sn.get("latestQuote") or {}
            b, a = eq._f(q.get("bp")), eq._f(q.get("ap"))
            if b and a and 0 < b <= a:
                age = (tm - ts(q["t"])).total_seconds() if q.get("t") else float("nan")
                alp[sym] = (b, a, age)

    def mid(q):
        return 0.5 * (q.bid + q.ask)

    def mid_a(q):
        return 0.5 * (alp[q.symbol][0] + alp[q.symbol][1])
    dfs = {}
    for e, qs in by_e.items():
        calls = {q.strike: q for q in qs if q.call and q.symbol in alp}
        puts = {q.strike: q for q in qs if not q.call and q.symbol in alp}
        Ks = [K for K in fwd[e][1] if K in calls and K in puts]
        if len(Ks) >= 3:
            dfs[e] = float(np.median([mid_a(calls[K]) - mid_a(puts[K]) - mid(calls[K]) + mid(puts[K]) for K in Ks]))
    pooled = float(np.median(list(dfs.values()))) if dfs else 0.0
    cols: Dict[str, list] = {k: [] for k in COLS}
    for e, qs in by_e.items():
        qs = [q for q in qs if q.symbol in alp]
        if not qs:
            continue
        dF = dfs.get(e, pooled)
        rb, ra = np.array([q.bid for q in qs]), np.array([q.ask for q in qs])
        ab, aa = np.array([alp[q.symbol][0] for q in qs]), np.array([alp[q.symbol][1] for q in qs])
        mc, ma = 0.5 * (rb + ra), 0.5 * (ab + aa)
        dl = np.array([delta[q.symbol] for q in qs])
        moved = ma - dl * dF
        cols["days"].append(np.full(len(qs), (e.astimezone(NY).date() - day).days))
        cols["delta"].append(np.abs(dl))
        cols["d"].append(moved - mc)
        cols["d_raw"].append(ma - mc)
        cols["inside"].append((rb - 1e-9 <= moved) & (moved <= ra + 1e-9))
        cols["inside_raw"].append((rb - 1e-9 <= ma) & (ma <= ra + 1e-9))
        cols["spread"].append(ra - rb)
        cols["spread_a"].append(aa - ab)
        cols["age"].append(np.array([alp[q.symbol][2] for q in qs]))
    out = {k: (np.concatenate(v) if v else np.zeros(0)) for k, v in cols.items()}
    t_a = alpaca_time(rec)
    n = len(out["d"])
    summary = dict(symbol=rec["symbol"], full=bool(rec.get("full")), alpaca=t_a, cboe=tau,
                   gap=(tau - t_a).total_seconds(), dF=pooled, expiries=len(by_e), forwards=len(dfs), n=n, spot=S,
                   inside=float(out["inside"].mean()) if n else float("nan"),
                   inside_raw=float(out["inside_raw"].mean()) if n else float("nan"),
                   med=float(np.median(np.abs(out["d"]))) if n else float("nan"))
    return out, summary


def inside(q, v) -> bool:
    return q.bid - 1e-9 <= v <= q.ask + 1e-9


def compare_marks(rec: dict, cjs: dict, curve, divs, days: int = DAYS) -> dict:
    """The desk's marks at a whole-chain moment: EquityMarks on Cboe's chain and on Alpaca's, and the latter's vols
    at the former's carry (its forwards), for Cboe's two-sided quotes on its surface; per "all" and "short" (within
    `days`) the counts [options, inside for the desk on Cboe's, on Alpaca's, on Alpaca's vols at the market's
    forwards, Alpaca's own mids]."""
    from lsvfpga.equity_marks import EquityMarks
    t0 = time.time()
    sym = rec["symbol"]
    cb = eq.parse_cboe(cjs)
    al = eq.chain_from_alpaca(Replay(rec), sym)
    em_c = EquityMarks.build(sym, chain=cb, curve=curve, divs=divs)
    em_a = EquityMarks.build(sym, chain=al, curve=curve, divs=divs)
    em_x = dataclasses.replace(em_a, carry=em_c.carry)
    alq = {q.symbol: q for q in al.quotes}
    day = cb.now.astimezone(NY).date()
    out = dict(all=np.zeros(5, dtype=int), short=np.zeros(5, dtype=int))
    for a in em_c.info.values():
        q = a.q
        T_a = em_a.expiry_T(q.expiry)
        if not q.bid or T_a <= 0:
            continue
        x = alq.get(q.symbol)
        hit = np.array([1, inside(q, em_c.desk(a.T, q.strike, q.call)[0]),
                        inside(q, em_a.desk(T_a, q.strike, q.call)[0]), inside(q, em_x.desk(a.T, q.strike, q.call)[0]),
                        bool(x and x.bid and x.ask and inside(q, 0.5 * (x.bid + x.ask)))], dtype=int)
        out["all"] += hit
        if (q.expiry.astimezone(NY).date() - day).days <= days:
            out["short"] += hit
    out.update(seconds=time.time() - t0, alpaca=al.now, cboe=cb.now)
    return out


def quote_lines(c: Dict[str, np.ndarray], groups) -> List[str]:
    L = []
    for label, mask in groups:
        n = int(mask.sum())
        if not n:
            continue
        d = c["d"][mask] * 100.0
        age = c["age"][mask]
        ins, raw = c["inside"][mask].mean() * 100.0, c["inside_raw"][mask].mean() * 100.0
        L.append(f"  {label:12s} {n:7d} {ins:6.1f} % {raw:5.1f} % {np.median(np.abs(d)):7.1f} "
                 f"{np.percentile(np.abs(d), 90):6.1f} {d.mean():+7.2f} {np.median(c['spread'][mask]) * 100:7.1f} "
                 f"{np.median(c['spread_a'][mask]) * 100:7.1f} "
                 + (f"{np.nanmedian(age):6.1f}" if np.isfinite(age).any() else f"{'-':>6s}"))
    return L


def report(d: str, marks: bool = False, days: int = DAYS, band: float = BAND, max_gap: float = MAX_GAP,
           log=print) -> str:
    """The report of a day's records (the module docstring) into d/report.txt and d/moments.csv; its text."""
    meta = {}
    if os.path.exists(os.path.join(d, "record.json")):
        with open(os.path.join(d, "record.json")) as f:
            meta = json.load(f)
    names = sorted(f[:-len(".json.gz")] for f in os.listdir(os.path.join(d, "alpaca"))
                   if f.endswith(".json.gz") and os.path.exists(os.path.join(d, "cboe", f)))
    order = {s: i for i, s in enumerate(meta.get("symbols", []))}
    bands = meta.get("bands") or {}                    # (an underlying's own band, record --symbols SYM:band)
    names.sort(key=lambda nm: (order.get(nm.split("_")[0], len(order)), nm))
    cols: Dict[str, List[Dict[str, np.ndarray]]] = {}
    sums = []
    for nm in names:
        try:
            rec = read_json_gz(os.path.join(d, "alpaca", nm + ".json.gz"))
            cjs = read_json_gz(os.path.join(d, "cboe", nm + ".json.gz"))
            c, s = compare_quotes(rec, cjs, days, bands.get(nm.split("_")[0], band))
        except Exception as e:                          # a moment's files: a line of the log
            log(f"{nm}: {type(e).__name__}: {e}")
            continue
        s["name"] = nm
        sums.append(s)
        if abs(s["gap"]) <= max_gap:
            cols.setdefault(s["symbol"], []).append(c)
    with open(os.path.join(d, "moments.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "moment", "whole_chain", "alpaca_utc", "cboe_utc", "gap_s", "forward_change_cents",
                    "forwards", "options", "inside_pct", "inside_raw_pct", "median_abs_d_cents", "spot"])
        for s in sums:
            w.writerow([s["symbol"], s["name"].split("_")[1], int(s["full"]), iso(s["alpaca"]), iso(s["cboe"]),
                        f"{s['gap']:.1f}", f"{s['dF'] * 100:.2f}", s["forwards"], s["n"], f"{s['inside'] * 100:.1f}",
                        f"{s['inside_raw'] * 100:.1f}", f"{s['med'] * 100:.2f}", f"{s['spot']:.2f}"])
    day = os.path.basename(os.path.normpath(d))
    every, full_every = meta.get("every"), meta.get("full_every")
    gaps = np.array([s["gap"] for s in sums])
    used = [s for s in sums if abs(s["gap"]) <= max_gap]
    dfs = np.abs([s["dF"] for s in used]) * 100.0
    L = [f"validate_quotes.py: Alpaca's option quotes against the market's at the same moment, {day} (New York)", "",
         f"Alpaca's quotes: its {meta.get('feed') or 'default'} feed (without a market-data subscription the free "
         f"indicative one, with Algo Trader Plus OPRA's); the market's: Cboe's delayed chain, fetched 15 minutes "
         f"later." + (f" A moment every {every} minutes, the whole chain every {full_every}." if every else "")
         + f" The options within {days} days and {band * 100:g} % of the stock (ln K/S)"
         + "".join(f", {s} {b * 100:g} %" for s, b in bands.items() if b != band) + "."
         + (f" Followed (each new file of Cboe's with Alpaca's whole chain nearest it, taken every {FOLLOW_EVERY:g} s):"
            f" {', '.join(meta['follow'])}." if meta.get("follow") else "")]
    if not sums:
        L += ["", "No moment with both chains."]
    else:
        per = ", ".join(f"{sym} {sum(1 for s in used if s['symbol'] == sym)}" for sym in cols)
        L.append(f"Moments with both: {per}; Cboe's chain from Alpaca's quotes: median "
                 f"{np.median(np.abs(gaps)):.1f} s, 90 % within {np.percentile(np.abs(gaps), 90):.1f} s "
                 f"({sum(1 for g in gaps if abs(g) > max_gap)} over {max_gap:g} s left out).")
        fetches = os.path.join(d, "cboe_fetches.csv")
        if os.path.exists(fetches):
            with open(fetches) as f:                    # (its last line can be half written while record runs)
                dl = np.array([v for v in (eq._f(r.get("delay_s")) for r in csv.DictReader(f)) if v is not None])
            if len(dl):
                L.append(f"Cboe's chain, fetched {len(dl)} times, showed a moment {np.min(dl) / 60:.0f} min "
                         f"{np.min(dl) % 60:.0f} s later at the least, {np.median(dl) / 60:.0f} min "
                         f"{np.median(dl) % 60:.0f} s the median.")
        if len(dfs):
            L.append(f"Alpaca's quotes moved to the market's moment by the forward's change (put-call parity, per "
                     f"expiry): median |change| {np.median(dfs):.2f} cents, 90 % within {np.percentile(dfs, 90):.2f}.")
        L += ["", "Per underlying, days to expiry and |delta| (Black-Scholes at the market's mid): the options with "
              "two-sided quotes on both, at every moment; Alpaca's mids inside the market's spread (moved, raw); "
              "|Alpaca's mid - the market's| (cents, moved: median, 90 %) and its mean (+: Alpaca's higher); the "
              "spreads (cents, medians: the market's, Alpaca's); the age of Alpaca's quotes (s since they last "
              "changed, median).", "",
              f"  {'':12s} {'n':>7s} {'inside':>8s} {'raw':>7s} {'|d| med':>7s} {'90 %':>6s} {'mean d':>7s} "
              f"{'spread':>7s} {'Alpaca':>7s} {'age':>6s}"]
        for sym, cs in cols.items():
            c = {k: np.concatenate([x[k] for x in cs]) for k in COLS}
            L.append(sym)
            L += quote_lines(c, [(lab, (c["days"] >= lo) & (c["days"] <= hi)) for lo, hi, lab in EXPIRIES])
            L += quote_lines(c, [(f"|d| {lab}", (c["delta"] >= lo) & (c["delta"] < hi)) for lo, hi, lab in DELTAS])
            L += quote_lines(c, [("all", np.ones(len(c["d"]), dtype=bool))])
    if marks and used:
        from lsvfpga.equity_marks import dividend_history
        L += ["", "The desk's marks (EquityMarks: Black-Scholes American at the vol of the surface fitted to a chain's "
              "European equivalents) at the whole-chain moments, for Cboe's two-sided quotes on its surface: inside "
              "the market's spread, the desk on Cboe's chain, on Alpaca's (as it marks: at its own forwards), on "
              f"Alpaca's vols at the market's forwards; Alpaca's own mids (not moved). After '|' those within {days} "
              "days.", "",
              f"  {'':12s} {'n':>5s} {'Cboe':>6s} {'Alpaca':>7s} {'vols':>6s} {'mids':>6s}  | {'n':>5s} {'Cboe':>6s} "
              f"{'Alpaca':>7s} {'vols':>6s} {'mids':>6s}"]
        carry_of = {}
        tot: Dict[str, Dict[str, np.ndarray]] = {}
        for s in used:
            if not s["full"]:
                continue
            sym = s["symbol"]
            try:
                if sym not in carry_of:
                    try:
                        curve = eq.RateCurve.fetch(s["cboe"])
                    except (OSError, ValueError):
                        curve = eq.RateCurve.flat(0.04)
                    carry_of[sym] = (curve, eq.project_dividends(dividend_history(sym, s["cboe"]), s["cboe"]))
                rec = read_json_gz(os.path.join(d, "alpaca", s["name"] + ".json.gz"))
                cjs = read_json_gz(os.path.join(d, "cboe", s["name"] + ".json.gz"))
                r = compare_marks(rec, cjs, *carry_of[sym], days=days)
            except Exception as e:
                log(f"{s['name']} marks: {type(e).__name__}: {e}")
                continue
            log(f"{s['name']}: the marks in {r['seconds']:.0f} s")
            t = tot.setdefault(sym, dict(all=np.zeros(5, dtype=int), short=np.zeros(5, dtype=int)))
            t["all"] += r["all"]
            t["short"] += r["short"]
            L.append(f"  {sym + ' ' + s['cboe'].astimezone(NY).strftime('%H:%M'):12s} " + marks_cells(r))
        for sym, t in tot.items():
            L.append(f"  {sym + ' all':12s} " + marks_cells(t))
    text = "\n".join(L) + "\n"
    with open(os.path.join(d, "report.txt"), "w") as f:
        f.write(text)
    return text


def marks_cells(r) -> str:
    def part(c):
        n = max(int(c[0]), 1)
        return f"{int(c[0]):5d} " + " ".join(f"{c[i] / n * 100:{6 if i != 2 else 7}.1f}" for i in range(1, 5))
    return part(r["all"]) + "  | " + part(r["short"])


# ----------------------------------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="what", required=True)
    x = sub.add_parser("record", help="the session now or next, then the report")
    x.add_argument("--symbols", default=SYMBOLS, help="SPY,QQQ,GRAB:0.35 (SYM:band: its own --band)")
    x.add_argument("--follow", default="", help="underlyings followed (the Recorder's docstring): GRAB:0.35,F,NIO")
    x.add_argument("--every", type=int, default=5, help="minutes between two moments")
    x.add_argument("--full-every", type=int, default=30, help="minutes between two whole chains (a multiple)")
    x.add_argument("--days", type=int, default=DAYS)
    x.add_argument("--band", type=float, default=BAND)
    x.add_argument("--feed", default=None, help="Alpaca's feed: indicative or opra (default: Alpaca's own)")
    x.add_argument("--root", default=ROOT, help="the records: <root>/<day>/")
    x.add_argument("--no-marks", action="store_true", help="the report without the marks")
    x.add_argument("--no-report", action="store_true")
    x.add_argument("--now", action="store_true", help="one moment now, the whole chain, Cboe's at once (a test: off "
                   "the session Cboe's shows the close)")
    x = sub.add_parser("report", help="a day's report")
    x.add_argument("--day", default=None, help="2026-10-19 (default: the last)")
    x.add_argument("--dir", default=None, help="the day's records (default: <root>/<day>)")
    x.add_argument("--root", default=ROOT)
    x.add_argument("--marks", action="store_true", help="the desk's marks too (about a minute a moment)")
    x.add_argument("--days", type=int, default=DAYS)
    x.add_argument("--band", type=float, default=BAND)
    x.add_argument("--max-gap", type=float, default=MAX_GAP, help="seconds")
    a = p.parse_args()
    root = os.path.expanduser(a.root)
    if a.what == "report":
        d = a.dir or os.path.join(root, a.day or sorted(x for x in os.listdir(root) if x[:2] == "20")[-1])
        print(report(os.path.expanduser(d), a.marks, a.days, a.band, a.max_gap), end="")
        return
    if a.full_every % a.every:
        sys.exit("--full-every must be a multiple of --every")
    api = ap.Alpaca()
    syms, bands = parse_symbols(a.symbols, a.band)
    follow, fb = parse_symbols(a.follow, a.band)
    bands.update(fb)
    syms += [s for s in follow if s not in syms]
    if a.now:
        open_, close = utcnow(), utcnow()
        plan = [(utcnow(), True)]
    else:
        open_, close = session(api)
        plan = moments(open_, close, a.every, a.full_every)
    if not plan:
        sys.exit(f"no moment between {open_:%H:%M} and {close:%H:%M} UTC")
    out = os.path.join(root, plan[0][0].astimezone(NY).date().isoformat())
    rec = Recorder(api, out, syms, a.days, a.band, a.feed, at_once=a.now, bands=bands,
                   follow=[] if a.now else follow)
    with open(os.path.join(out, "record.json"), "w") as f:
        json.dump(dict(symbols=syms, every=a.every, full_every=a.full_every, days=a.days, band=a.band, bands=bands,
                       follow=rec.follow, feed=a.feed, open=iso(open_), close=iso(close), pid=os.getpid()), f,
                  indent=1)
    with open(os.path.join(out, "record.pid"), "w") as f:
        f.write(f"{os.getpid()}\n")

    def stopped(*_):                                    # kill <pid>: as Ctrl-C (the waits end at once)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stopped)
    rec.log(f"pid {os.getpid()}: {', '.join(rec.symbols)}, {len(plan)} moment{'s' if len(plan) > 1 else ''} from "
            f"{plan[0][0].astimezone(NY):%Y-%m-%d %H:%M} to {plan[-1][0].astimezone(NY):%H:%M} New York "
            f"({sum(f for _, f in plan)} whole chains)" + (f"; {', '.join(rec.follow)} followed" if rec.follow else "")
            + f", into {out}")
    try:
        try:
            rec.run(plan, (open_, close))
        finally:
            os.remove(os.path.join(out, "record.pid"))
        rec.log("recorded")
        if not a.no_report:
            text = report(out, marks=not a.no_marks, days=a.days, band=a.band, log=rec.log)
            rec.log(f"the report: {os.path.join(out, 'report.txt')}")
            print(text, end="")
    except KeyboardInterrupt:
        rec.stop.set()
        rec.log("stopped")


if __name__ == "__main__":
    main()
