"""A book of option positions, marked and risked on the desk surface.

    positions = book.read("book.csv")                    # instrument,quantity[,price]
    rep = book.risk(positions, rows, surf)               # marks, greeks, by expiry and in total
    grid = book.scenarios(positions, rows, surf)         # P&L for spot and vol shocks, full revaluation
    ex = book.explain(positions, rows0, surf0, rows1, surf1)   # P&L from one snapshot to the next, explained

rows are the chain the surface was fitted to (market.OptionRow; they give each expiry's forward), surf the desk
surface (surface.Surface).  An expiry the chain does not list is marked between the listed ones (surface.w_at,
the forward interpolated likewise) and says so.

Units.  A quantity is in contracts of one unit of the underlying (Deribit: one BTC), negative when short.
Values are in USD: the option's price in the chain's quote unit times the forward of its expiry, undiscounted
like the rest of the project.  Delta is dV/dF in units of the underlying, gamma the change of delta for a 1 %
move of the forward, vega USD per vol point, theta USD per calendar day with the vol held (Black-76 on the
forward, pricing.black_greeks).  Given price.py's deltas with the FPGA model's smile dynamics
(pricing.add_desk: a PriceTable's desk_delta_smile, or that column of its CSV), the book has those too.

Scenarios revalue every position on the surface: the forwards moved by a fraction, the smiles moving with them
in moneyness (an option's vol is the surface's at its new ln(K/F)) or staying put by strike (sticky="strike"),
and all vols shifted by a number of points.  explain() sets the change of the book's value from one snapshot
to the next against what the first one's greeks said: delta and gamma on the move of each expiry's forward,
vega on the move of each option's vol, theta on the time passed; the rest is the residual.
"""
from __future__ import annotations

import csv
import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import numpy as np

from . import pricing, surface
from .market import YEAR_SECONDS, OptionRow, parse_instrument


@dataclass
class Position:
    name: str
    quantity: float
    price: Optional[float] = None          # what it was traded at, quote units (for P&L since the trade)


@dataclass
class Line:
    pos: Position
    expiry: dt.datetime
    T: float                               # years
    strike: float
    is_call: bool
    forward: float
    iv: float
    mark: float                            # quote units, per contract
    value: float                           # USD, the position
    delta: float                           # the position's, units of the underlying
    gamma1: float                          # change of delta for a 1 % move of the forward
    vega: float                            # USD per vol point
    theta: float                           # USD per calendar day
    delta_smile: float = math.nan          # with the FPGA model's smile dynamics
    source: str = "quoted"                 # how the mark came about: quoted, between quotes, beyond the quotes,
                                           # between expiries (or before the first / beyond the last expiry)
    uncertainty: float = math.nan          # vol points: the half-spread if quoted, else surface.UNCERTAINTY


def read(path: str) -> List[Position]:
    """instrument,quantity[,price] with a header line; '#' lines are comments."""
    out = []
    with open(path) as f:
        rd = csv.DictReader(l for l in f if l.strip() and not l.startswith("#"))
        for r in rd:
            price = r.get("price")
            out.append(Position(r["instrument"].strip(), float(r["quantity"]),
                                float(price) if price not in (None, "") else None))
    return out


def forwards(rows: Sequence[OptionRow]) -> Dict[dt.datetime, float]:
    """The forward of every expiry of a chain (its rows' median)."""
    by: Dict[dt.datetime, list] = {}
    for r in rows:
        by.setdefault(r.expiry, []).append(r.forward)
    return {e: float(np.median(v)) for e, v in by.items()}


def _forward_at(fw: Dict[dt.datetime, float], now: dt.datetime, expiry: dt.datetime):
    """Forward of an expiry: the chain's, or between the two listed around it (linear in time), or the nearest."""
    if expiry in fw:
        return fw[expiry], "listed"
    exps = sorted(fw)
    T = (expiry - now).total_seconds() / YEAR_SECONDS
    Ts = np.array([(e - now).total_seconds() / YEAR_SECONDS for e in exps])
    Fs = np.array([fw[e] for e in exps])
    where = "between expiries" if Ts[0] < T < Ts[-1] else ("before the first expiry" if T <= Ts[0] else "beyond the last expiry")
    return float(np.interp(T, Ts, Fs)), where


def _value(surf: surface.Surface, T: float, K: float, F: float, is_call: bool, smile=None, dvol: float = 0.0,
           k_vol: Optional[float] = None):
    """Price (quote units), vol and greeks of one contract.  smile: the expiry's Smile (else the surface between
    expiries); dvol: vol points added; k_vol: the ln(K/F) at which the vol is read (default the option's own)."""
    k = math.log(K / F)
    kv = k if k_vol is None else k_vol
    w = float(smile.w(kv)) if smile is not None else float(surf.w_at(T, kv))
    iv = math.sqrt(max(w, 0.0) / T) + dvol / 100.0
    iv = max(iv, 1e-4)
    w = iv * iv * T
    c = float(surface.call_price(w, k))
    price = c if is_call else c - 1.0 + math.exp(k)
    return price, iv, pricing.black_greeks(F, K, T, iv, is_call)


def risk(positions: Sequence[Position], rows: Sequence[OptionRow], surf: surface.Surface,
         smile_deltas: Optional[Dict[str, float]] = None) -> List[Line]:
    """Every position marked and risked on the surface (positions it cannot place are skipped, with a
    ValueError if none can be).  smile_deltas: per instrument, one contract's delta with the FPGA model's smile
    dynamics (pricing.PriceTable's desk_delta_smile, or the column of price.py's CSV)."""
    fw = forwards(rows)
    now = surf.now
    smile_delta = smile_deltas or {}
    quotes = {r.name: r for r in rows}
    out = []
    for p in positions:
        expiry, K, is_call = parse_instrument(p.name)
        T = (expiry - now).total_seconds() / YEAR_SECONDS
        if T <= 0:
            continue
        F, where = _forward_at(fw, now, expiry)
        sm = surf.smile(expiry)
        if sm is None and where == "listed":
            where = "listed, but not in the surface"
        price, iv, (dl, gm, vg, th) = _value(surf, T, K, F, is_call, sm)
        q = p.quantity
        ds = smile_delta.get(p.name, math.nan)
        quote = quotes.get(p.name)
        if sm is None:
            src, unc = where, surface.UNCERTAINTY["between expiries"] if where == "between expiries" else math.nan
        elif quote is not None and quote.bid is not None and quote.ask is not None and quote.ask > quote.bid > 0.0:
            src = "quoted"
            unc = 0.5 * (quote.ask - quote.bid) * F / vg * 100.0 if vg > 0 else math.nan
        else:
            k = math.log(K / F)
            src = "between quotes" if sm.k_quoted[0] <= k <= sm.k_quoted[1] else "beyond the quotes"
            unc = surface.UNCERTAINTY[src]
        out.append(Line(p, expiry, T, K, is_call, F, iv, price, q * price * F, q * dl, q * gm * F * 0.01,
                        q * vg / 100.0, q * th / 365.0, q * ds if math.isfinite(ds) else math.nan, src, unc))
    if positions and not out:
        raise ValueError("no position of the book could be marked on this chain")
    return out


def totals(lines: Sequence[Line]) -> Dict[str, Dict[str, float]]:
    """Value and greeks summed by expiry ('%d%b%y') and over the book ('total')."""
    keys = ("value", "delta", "gamma1", "vega", "theta", "delta_smile")
    out: Dict[str, Dict[str, float]] = {}
    for ln in lines:
        for g in (ln.expiry.strftime("%d%b%y").upper(), "total"):
            d = out.setdefault(g, {k: 0.0 for k in keys})
            for k in keys:
                v = getattr(ln, k)
                d[k] = d[k] + v if math.isfinite(v) and math.isfinite(d[k]) else (math.nan if k == "delta_smile" else d[k])
    return out


def scenarios(positions: Sequence[Position], rows: Sequence[OptionRow], surf: surface.Surface,
              spot: Sequence[float] = (-0.20, -0.10, -0.05, 0.0, 0.05, 0.10, 0.20),
              vol: Sequence[float] = (-10.0, -5.0, 0.0, 5.0, 10.0), sticky: str = "moneyness") -> np.ndarray:
    """P&L of the book in USD, [spot shock][vol shock], every position revalued on the surface: the forwards
    times (1 + s), all vols plus v points; sticky "moneyness" (the smile moves with the forward) or "strike"."""
    base = risk(positions, rows, surf)
    out = np.zeros((len(spot), len(vol)))
    for i, s in enumerate(spot):
        for j, v in enumerate(vol):
            total = 0.0
            for ln in base:
                F1 = ln.forward * (1.0 + s)
                sm = surf.smile(ln.expiry)
                kv = math.log(ln.strike / F1) if sticky == "moneyness" else math.log(ln.strike / ln.forward)
                price, _, _ = _value(surf, ln.T, ln.strike, F1, ln.is_call, sm, dvol=v, k_vol=kv)
                total += ln.pos.quantity * price * F1 - ln.value
            out[i, j] = total
    return out


@dataclass
class Explained:
    actual: float
    delta: float
    gamma: float
    vega: float
    theta: float
    lines: List[tuple] = field(default_factory=list)   # (name, actual, delta, gamma, vega, theta) per position

    @property
    def residual(self) -> float:
        return self.actual - (self.delta + self.gamma + self.vega + self.theta)


def explain(positions: Sequence[Position], rows0: Sequence[OptionRow], surf0: surface.Surface,
            rows1: Sequence[OptionRow], surf1: surface.Surface) -> Explained:
    """The change of the book's value from snapshot 0 to snapshot 1, and what snapshot 0's greeks explain of
    it: delta and gamma on each expiry's forward move, vega on each option's vol move, theta on the time."""
    l0 = {ln.pos.name: ln for ln in risk(positions, rows0, surf0)}
    l1 = {ln.pos.name: ln for ln in risk(positions, rows1, surf1)}
    dt_days = (surf1.now - surf0.now).total_seconds() / 86400.0
    ex = Explained(0.0, 0.0, 0.0, 0.0, 0.0)
    for name, a in l0.items():
        b = l1.get(name)
        if b is None:
            continue
        dF = b.forward - a.forward
        q = a.pos.quantity
        gamma_pos = a.gamma1 / (a.forward * 0.01) if a.forward else 0.0            # back to d(delta)/dF
        parts = (b.value - a.value, a.delta * dF, 0.5 * gamma_pos * dF * dF,
                 a.vega * (b.iv - a.iv) * 100.0, a.theta * dt_days)
        ex.actual += parts[0]
        ex.delta += parts[1]
        ex.gamma += parts[2]
        ex.vega += parts[3]
        ex.theta += parts[4]
        ex.lines.append((name,) + parts)
    return ex
