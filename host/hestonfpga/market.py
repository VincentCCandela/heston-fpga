"""Option-chain handling: Deribit book summaries -> calibration quotes.

Deribit BTC/ETH options are European, cash-settled and quoted in units of
the underlying, with Black-76 on the expiry's forward F and no discounting:

    C_btc = N(d1) - (K/F) N(d2)          P_btc = (K/F) N(-d2) - N(-d1)

The engine works with the normalised undiscounted put p = P/K as a function
of x = ln(F/K), so  p = P_btc * F / K  and calls go through parity,
p = c - e^x + 1.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

import numpy as np
from scipy.stats import norm

MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
YEAR_SECONDS = 365.0 * 86400.0


@dataclass
class OptionRow:
    name: str
    expiry: dt.datetime        # 08:00 UTC on the expiry date
    strike: float
    is_call: bool
    forward: float
    mark: float                # price in units of the underlying
    bid: Optional[float]
    ask: Optional[float]
    mark_iv: float             # as a fraction (0.35 = 35 %)
    open_interest: float
    time: Optional[dt.datetime] = None   # when this row was quoted, if it carries its own time stamp


def parse_instrument(name: str):
    """'BTC-30OCT26-90000-P' -> (expiry datetime, strike, is_call)."""
    _, d, k, t = name.split("-")
    day = int(d[:-5])
    mon = MONTHS[d[-5:-2]]
    year = 2000 + int(d[-2:])
    return (dt.datetime(year, mon, day, 8, 0, tzinfo=dt.timezone.utc), float(k), t == "C")


def black_btc(forward: float, strike: float, tau: float, iv: float, is_call: bool) -> float:
    s = iv * np.sqrt(tau)
    d1 = np.log(forward / strike) / s + 0.5 * s
    d2 = d1 - s
    if is_call:
        return float(norm.cdf(d1) - strike / forward * norm.cdf(d2))
    return float(strike / forward * norm.cdf(-d2) - norm.cdf(-d1))


def rows_from_summary(entries: Iterable[dict]) -> List[OptionRow]:
    """entries: the 'result' list of public/get_book_summary_by_currency."""
    out = []
    for e in entries:
        try:
            exp, k, is_call = parse_instrument(e["instrument_name"])
            if e.get("mark_price") is None or e.get("underlying_price") is None or e.get("mark_iv") is None:
                continue
            ts = e.get("creation_timestamp")
            when = None if ts in (None, "") else dt.datetime.fromtimestamp(float(ts) / 1000.0, dt.timezone.utc)
            out.append(OptionRow(e["instrument_name"], exp, k, is_call, float(e["underlying_price"]),
                                 float(e["mark_price"]),
                                 None if e.get("bid_price") in (None, "") else float(e["bid_price"]),
                                 None if e.get("ask_price") in (None, "") else float(e["ask_price"]),
                                 float(e["mark_iv"]) / 100.0, float(e.get("open_interest") or 0.0), when))
        except (KeyError, ValueError, IndexError):
            continue
    return out


def rows_from_csv(path: str) -> List[OptionRow]:
    with open(path) as f:
        text = "".join(line for line in f if not line.startswith("#"))
    return rows_from_summary(csv.DictReader(io.StringIO(text)))


CSV_FIELDS = ("instrument_name", "underlying_price", "mark_price", "bid_price", "ask_price", "mark_iv", "open_interest")


def read_snapshot(path: str):
    """A saved chain -> (rows, snapshot time).  The time is taken from a
    comment line '# creation_timestamp <ms since the epoch> ...'."""
    now = None
    with open(path) as f:
        for line in f:
            if not line.startswith("#"):
                break
            m = re.search(r"creation_timestamp\s+(\d+)", line)
            if m:
                now = dt.datetime.fromtimestamp(int(m.group(1)) / 1000.0, dt.timezone.utc)
    if now is None:
        raise ValueError(f"{path}: no '# creation_timestamp <ms>' line")
    return rows_from_csv(path), now


def save_snapshot(path: str, rows: Sequence[OptionRow], now: dt.datetime, note: str = ""):
    with open(path, "w") as f:
        f.write(f"# creation_timestamp {int(round(now.timestamp() * 1000))} ms{'; ' + note if note else ''}\n")
        f.write(",".join(CSV_FIELDS) + ",creation_timestamp\n")
        for r in rows:
            bid = "" if r.bid is None else f"{r.bid:.10g}"
            ask = "" if r.ask is None else f"{r.ask:.10g}"
            ts = "" if r.time is None else str(int(round(r.time.timestamp() * 1000)))
            f.write(f"{r.name},{r.forward:.10g},{r.mark:.10g},{bid},{ask},{r.mark_iv * 100.0:.10g},"
                    f"{r.open_interest:.10g},{ts}\n")


def _thin(order: np.ndarray, ei: np.ndarray, max_quotes: int) -> np.ndarray:
    """At most max_quotes of `order` (quote indices sorted by expiry, then x): every expiry keeps
    min(its count, c) quotes evenly spaced over its strikes, c as large as the total allows.  The
    spacing is counted from the lowest strike, as rbergomi/host/rbfpga/chain.py counts it, so both
    hosts fit the same quotes of a chain."""
    if len(order) <= max_quotes:
        return order
    groups = [order[ei[order] == k][::-1] for k in np.unique(ei[order])]          # strikes ascending
    c = max_quotes
    while c > 1 and sum(min(len(g), c) for g in groups) > max_quotes:
        c -= 1
    out = [(g if len(g) <= c else g[np.unique(np.round(np.linspace(0, len(g) - 1, c)).astype(int))])[::-1]
           for g in groups]
    return np.concatenate(out)


@dataclass
class CalibSet:
    """What the calibrator needs, one entry per quote."""
    names: List[str]
    expiries: np.ndarray       # years, ascending, one per distinct expiry
    expiry_index: np.ndarray   # quote -> expiry
    x: np.ndarray              # ln(F/K)
    p_mkt: np.ndarray          # normalised put
    vega: np.ndarray           # d p / d (implied vol)
    iv_mkt: np.ndarray
    spread_vol: np.ndarray     # half bid-ask spread in vol units (nan if one side is missing)

    def __len__(self) -> int:
        return len(self.x)


def build_calib_set(rows: Sequence[OptionRow], now: dt.datetime, min_days: float = 4.0, max_days: float = 400.0,
                    max_abs_x: float = 1.0, min_price: float = 3e-4, max_expiries: int = 12,
                    max_quotes: int = 256, check_tol: float = 0.03, max_age: float = 900.0) -> CalibSet:
    """Keep out-of-the-money quotes with a sane price, convert to (x, p).

    A row is dropped when the Black price recomputed from its mark_iv does not
    reproduce its mark price (a transcription or feed error), or when it
    carries a time stamp more than max_age seconds from `now` (a stale quote).
    A row with its own time stamp is priced at the common time `now` from its
    implied volatility, so quotes collected over a few minutes sit on one
    time grid.

    min_days: the engine's own error in implied vol on its wide grid is below
    about 0.4 points from 5 days out and around 1 point at one day; on the
    short grid it is below 0.2 points from half a day out
    (model/exp_bates_accuracy.py).  The default suits the wide grid.
    max_expiries: the engine's schedule has 16 segments, one of which is the
    damping segment.
    max_quotes: the engine's quote table.  More quotes than that are thinned
    evenly over each expiry's strikes, every expiry keeping as many as the
    total allows (cutting the sorted list instead dropped the longest expiries
    of a full live chain)."""
    sel = []
    for r in rows:
        tau = (r.expiry - now).total_seconds() / YEAR_SECONDS
        if not (min_days / 365.0 <= tau <= max_days / 365.0):
            continue
        x = np.log(r.forward / r.strike)
        if abs(x) > max_abs_x or r.mark < min_price or r.mark_iv <= 0.0:
            continue
        own = tau
        if r.time is not None:
            if abs((r.time - now).total_seconds()) > max_age:
                continue
            own = (r.expiry - r.time).total_seconds() / YEAR_SECONDS
            if own <= 0.0:
                continue
        model = black_btc(r.forward, r.strike, own, r.mark_iv, r.is_call)
        if abs(model - r.mark) > max(check_tol * r.mark, 2e-4):
            continue
        otm = (r.strike >= r.forward) if r.is_call else (r.strike <= r.forward)
        if not otm:
            continue
        sel.append((tau, x, r))
    taus = sorted({round(t, 9) for t, _, _ in sel})
    if len(taus) > max_expiries:
        # keep an even spread over the available expiries
        idx = np.unique(np.round(np.linspace(0, len(taus) - 1, max_expiries)).astype(int))
        taus = [taus[i] for i in idx]
    names, ei, xs, ps, vg, ivs, sp = [], [], [], [], [], [], []
    for tau, x, r in sel:
        t9 = round(tau, 9)
        if t9 not in taus:
            continue
        k = taus.index(t9)
        scale = r.forward / r.strike
        mark = r.mark
        if r.time is not None and abs((r.time - now).total_seconds()) > 1.0:
            mark = black_btc(r.forward, r.strike, tau, r.mark_iv, r.is_call)      # moved to the common time
        p = mark * scale if not r.is_call else mark * scale - np.exp(x) + 1.0
        s = r.mark_iv * np.sqrt(tau)
        d1 = x / s + 0.5 * s
        vega = np.exp(x) * norm.pdf(d1) * np.sqrt(tau)
        half = np.nan
        if r.bid is not None and r.ask is not None and r.ask > r.bid >= 0.0:
            half = 0.5 * (r.ask - r.bid) * scale / max(vega, 1e-12)
        names.append(r.name); ei.append(k); xs.append(x); ps.append(p); vg.append(vega); ivs.append(r.mark_iv); sp.append(half)
    order = _thin(np.lexsort((np.array(xs), np.array(ei))), np.array(ei), max_quotes)
    return CalibSet([names[i] for i in order], np.array(taus), np.array(ei)[order], np.array(xs)[order],
                    np.array(ps)[order], np.array(vg)[order], np.array(ivs)[order], np.array(sp)[order])
