"""Option chains -> the quotes a rough Bergomi fit uses.

The same selection as the PDE engine's host (host/hestonfpga/market.py,
build_calib_set) - out-of-the-money options, a sane price, rows re-checked
against their own implied volatility, rows with their own time stamp moved
to the common time - written with numpy only, because that module needs
scipy.  Deribit BTC/ETH options are European, quoted in units of the
underlying, with Black-76 on each expiry's forward and no discounting:

    P_btc = (K/F) N(-d2) - N(-d1),   C_btc = N(d1) - (K/F) N(d2)

The engine prices the normalised undiscounted put p(k) = E[(1 - F_T/K)^+]
as a function of k = ln(K/F) (rb_float.put_black), so p = P_btc F/K and
calls go through parity.

Live chains: fetch_deribit is the PDE host's fetch_deribit_chain (one public
HTTPS request, no account) and save_snapshot writes its file format, so
either host reads what the other saved.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import re
import urllib.request
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np

MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
YEAR_SECONDS = 365.0 * 86400.0


def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


@dataclass
class OptionRow:
    name: str
    expiry: dt.datetime            # 08:00 UTC on the expiry date
    strike: float
    is_call: bool
    forward: float
    mark: float                    # price in units of the underlying
    bid: Optional[float]
    ask: Optional[float]
    mark_iv: float                 # as a fraction
    time: Optional[dt.datetime] = None
    open_interest: float = 0.0


def parse_instrument(name: str):
    """'BTC-30OCT26-90000-P' -> (expiry datetime, strike, is_call)."""
    _, d, k, t = name.split("-")
    return (dt.datetime(2000 + int(d[-2:]), MONTHS[d[-5:-2]], int(d[:-5]), 8, 0, tzinfo=dt.timezone.utc),
            float(k), t == "C")


def black_btc(forward: float, strike: float, tau: float, iv: float, is_call: bool) -> float:
    s = iv * math.sqrt(tau)
    d1 = math.log(forward / strike) / s + 0.5 * s
    d2 = d1 - s
    if is_call:
        return _ncdf(d1) - strike / forward * _ncdf(d2)
    return strike / forward * _ncdf(-d2) - _ncdf(-d1)


def rows_from_records(records: Iterable[dict]) -> List[OptionRow]:
    out = []
    for e in records:
        try:
            exp, k, is_call = parse_instrument(e["instrument_name"])
            if e.get("mark_price") in (None, "") or e.get("underlying_price") in (None, "") or e.get("mark_iv") in (None, ""):
                continue
            ts = e.get("creation_timestamp")
            when = None if ts in (None, "") else dt.datetime.fromtimestamp(float(ts) / 1000.0, dt.timezone.utc)
            out.append(OptionRow(e["instrument_name"], exp, k, is_call, float(e["underlying_price"]),
                                 float(e["mark_price"]),
                                 None if e.get("bid_price") in (None, "") else float(e["bid_price"]),
                                 None if e.get("ask_price") in (None, "") else float(e["ask_price"]),
                                 float(e["mark_iv"]) / 100.0, when, float(e.get("open_interest") or 0.0)))
        except (KeyError, ValueError, IndexError):
            continue
    return out


DERIBIT_SUMMARY = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={cur}&kind=option"
CSV_FIELDS = ("instrument_name", "underlying_price", "mark_price", "bid_price", "ask_price", "mark_iv", "open_interest")


def chain_from_response(js) -> Tuple[List[OptionRow], dt.datetime]:
    """A decoded get_book_summary_by_currency response -> (rows, snapshot time: the newest row's)."""
    if not isinstance(js, dict) or not isinstance(js.get("result"), list):
        err = js.get("error") if isinstance(js, dict) else None
        raise ValueError("Deribit: " + (str(err.get("message", err)) if isinstance(err, dict) else "unexpected response"))
    res = js["result"]
    if not res:
        raise ValueError("Deribit: the response lists no options")
    stamps = [e["creation_timestamp"] for e in res if e.get("creation_timestamp")]
    if stamps:
        ms = max(stamps)
    elif "usOut" in js:
        ms = js["usOut"] / 1000.0
    else:
        raise ValueError("Deribit: the response carries no time stamp")
    return rows_from_records(res), dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone.utc)


def fetch_deribit(currency: str = "BTC", timeout: float = 15.0,
                  url: Optional[str] = None) -> Tuple[List[OptionRow], dt.datetime]:
    """Every option of a currency in one HTTPS request (public, no account).
    OSError on network and HTTP errors, ValueError on a response that is not
    a chain.  url replaces Deribit's address (a test server)."""
    req = urllib.request.Request(url or DERIBIT_SUMMARY.format(cur=currency),
                                 headers={"User-Agent": "heston-fpga/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        try:
            js = json.load(f)
        except ValueError:
            raise ValueError("Deribit: the response is not JSON") from None
    return chain_from_response(js)


def save_snapshot(path: str, rows: Sequence[OptionRow], now: dt.datetime, note: str = ""):
    """The PDE host's snapshot format (host/hestonfpga/market.py): read_snapshot reads it back."""
    with open(path, "w") as f:
        f.write(f"# creation_timestamp {int(round(now.timestamp() * 1000))} ms{'; ' + note if note else ''}\n")
        f.write(",".join(CSV_FIELDS) + ",creation_timestamp\n")
        for r in rows:
            bid = "" if r.bid is None else f"{r.bid:.10g}"
            ask = "" if r.ask is None else f"{r.ask:.10g}"
            ts = "" if r.time is None else str(int(round(r.time.timestamp() * 1000)))
            f.write(f"{r.name},{r.forward:.10g},{r.mark:.10g},{bid},{ask},{r.mark_iv * 100.0:.10g},"
                    f"{r.open_interest:.10g},{ts}\n")


def read_snapshot(path: str):
    """A saved chain (host/data/*.csv) -> (rows, snapshot time from '# creation_timestamp <ms>')."""
    now = None
    with open(path) as f:
        text = f.read()
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        m = re.search(r"creation_timestamp\s+(\d+)", line)
        if m:
            now = dt.datetime.fromtimestamp(int(m.group(1)) / 1000.0, dt.timezone.utc)
    if now is None:
        raise ValueError(f"{path}: no '# creation_timestamp <ms>' line")
    body = "".join(l + "\n" for l in text.splitlines() if not l.startswith("#"))
    return rows_from_records(csv.DictReader(io.StringIO(body))), now


def _thin(rec: list, max_quotes: int) -> list:
    """At most max_quotes of rec (sorted by expiry, then k): every expiry keeps
    min(its count, c) quotes evenly spaced over its strikes, with c as large as
    the total allows."""
    if len(rec) <= max_quotes:
        return rec
    by = {}
    for t in rec:
        by.setdefault(t[0], []).append(t)
    ns = [len(v) for v in by.values()]
    c = max_quotes
    while c > 1 and sum(min(n, c) for n in ns) > max_quotes:
        c -= 1
    out = []
    for s in sorted(by):
        v = by[s]
        if len(v) > c:
            v = [v[i] for i in np.unique(np.round(np.linspace(0, len(v) - 1, c)).astype(int))]
        out += v
    return out


@dataclass
class Quotes:
    """One entry per quote; expiries ascending, one per distinct expiry."""
    names: List[str]
    expiries: np.ndarray           # years
    ei: np.ndarray                 # quote -> expiry index
    k: np.ndarray                  # ln(K/F)
    is_call: np.ndarray
    iv: np.ndarray                 # market implied vol (mark)
    half_spread: np.ndarray        # half bid-ask spread in vol units (nan if a side is missing)
    strike: np.ndarray
    forward: np.ndarray

    def __len__(self) -> int:
        return len(self.k)

    def atm_vols(self) -> np.ndarray:
        """Market vol nearest the money for every expiry (for a starting forward variance curve)."""
        out = np.zeros(len(self.expiries))
        for s in range(len(self.expiries)):
            m = self.ei == s
            j = np.argmin(np.abs(self.k[m]))
            out[s] = self.iv[m][j]
        return out


def build_quotes(rows: Sequence[OptionRow], now: dt.datetime, min_days: float = 0.25, max_days: float = 400.0,
                 max_abs_k: float = 1.0, min_price: float = 3e-4, max_expiries: int = 16, max_quotes: int = 256,
                 check_tol: float = 0.03, max_age: float = 900.0) -> Quotes:
    """Out-of-the-money quotes with a sane price.  A row is dropped when the
    Black price from its mark_iv does not reproduce its mark price, or when
    its own time stamp is more than max_age seconds from `now`; a row with
    its own time stamp is moved to the common time through its implied vol.
    More than max_quotes are thinned evenly over each expiry's strikes (the
    PDE host cuts its sorted list instead, which drops the longest expiries
    of a full live chain; the saved chains never reach the limit)."""
    sel = []
    for r in rows:
        tau = (r.expiry - now).total_seconds() / YEAR_SECONDS
        if not (min_days / 365.0 <= tau <= max_days / 365.0) or r.mark_iv <= 0.0 or r.mark < min_price:
            continue
        k = math.log(r.strike / r.forward)
        if abs(k) > max_abs_k:
            continue
        own = tau
        if r.time is not None:
            if abs((r.time - now).total_seconds()) > max_age:
                continue
            own = (r.expiry - r.time).total_seconds() / YEAR_SECONDS
            if own <= 0.0:
                continue
        if abs(black_btc(r.forward, r.strike, own, r.mark_iv, r.is_call) - r.mark) > max(check_tol * r.mark, 2e-4):
            continue
        if (r.strike >= r.forward) != r.is_call:
            continue                                   # in the money: its out-of-the-money twin carries the information
        sel.append((tau, k, r))
    taus = sorted({round(t, 9) for t, _, _ in sel})
    if len(taus) > max_expiries:
        idx = np.unique(np.round(np.linspace(0, len(taus) - 1, max_expiries)).astype(int))
        taus = [taus[i] for i in idx]
    rec = []
    for tau, k, r in sel:
        t9 = round(tau, 9)
        if t9 not in taus:
            continue
        half = np.nan
        if r.bid is not None and r.ask is not None and r.ask > r.bid >= 0.0:
            # the spread in vol units, through the vega of the quoted price: dP_btc/dsigma = phi(d1) sqrt(tau)
            s = r.mark_iv * math.sqrt(tau)
            d1 = -k / s + 0.5 * s
            vega = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi) * math.sqrt(tau)
            half = 0.5 * (r.ask - r.bid) / max(vega, 1e-12)
        rec.append((taus.index(t9), k, r.is_call, r.mark_iv, half, r.name, r.strike, r.forward))
    rec.sort(key=lambda t: (t[0], t[1]))
    rec = _thin(rec, max_quotes)
    return Quotes(names=[t[5] for t in rec], expiries=np.array(taus), ei=np.array([t[0] for t in rec], dtype=int),
                  k=np.array([t[1] for t in rec]), is_call=np.array([t[2] for t in rec], dtype=bool),
                  iv=np.array([t[3] for t in rec]), half_spread=np.array([t[4] for t in rec]),
                  strike=np.array([t[6] for t in rec]), forward=np.array([t[7] for t in rec]))
