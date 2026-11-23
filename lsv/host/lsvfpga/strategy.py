"""Defined-risk option selling on cheap stocks with high open interest, priced on the LSV engine (lsv/docs/strategy.md).

    st = Strategy(Config.load(path), run_dir, Market(api, gate), DryBroker())     # or PaperBroker(api)
    st.cycle(client)                    # client: lsvfpga.client.LsvClient (the board); None: the desk's prices
    st.scan(client)                     # the candidates alone: no orders, nothing recorded

A cycle, per underlying of the configuration:
  - the chain: Cboe's delayed one (the market's own quotes, 15 minutes old in a session), and the stock's price now
    (Alpaca's IEX feed, free);
  - the desk surface on the chain (the computer: EquityMarks.build); on the engine the stochastic part fitted there,
    every out-of-the-money option's delta (two forward marches with the stock either side: the legs kept), every
    leg's American price at the chain's moment and moved to the stock now (sticky strike, EquityMarks.moved), its
    delta, the chance of the stock ending above each strike (European calls either side of it, from the same
    forward march) and the expiries' at-the-money variances (the events, the vrp).  A leg whose LSV price fails
    EquityMarks.check takes the desk's, and so do chances further than PROB_TOL from the desk surface's;
  - the candidates, each of one expiry min_days to max_days out: a put spread (a put sold, the next listed one
    down bought), a call spread (a call sold, the next one up bought) or both as an iron condor, the sold strikes at
    |delta| short_delta.  Each with its credit (the market's mid moved to now by the model's change), the model's
    fair credit, the gap between the two at the chain's moment (the edge), the most it can lose (the gap between
    the strikes less the credit) and the chances of that, of any loss and of keeping all of the credit;
  - the orders: those of the last cycle filled or cancelled ("dry": simulated on the market's later quotes;
    "paper": Alpaca's paper account), positions closed where a rule says so (take_profit of the credit made, the
    expiry day with the stock near a sold strike, an event or an ex-date ahead), and new positions for the best
    candidates within the caps.
Every position's loss is capped by its structure, and the caps (per trade, per underlying, in all) are shares of
the configured capital counted at each structure's most it can lose.  An order is a limit order for one cycle of
the market's time: not filled in it, it is cancelled, and the next attempt at the same structure is a cent less
good for us (DryBroker: when a dry order counts as filled).
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import time
import traceback
from dataclasses import asdict, dataclass, field, fields
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from hestonfpga import equity as eq

from . import _MODEL  # noqa: F401  (model path)
from . import alpaca as ap
from .calib import NAMES
from .equity_marks import EquityMarks, dividend_history

import lsv_float as lf

UTC = dt.timezone.utc
NY = eq.NY
PROB_H = 0.01                 # the chance of ending above K: the slope of European calls at K (1 -+ PROB_H)
PROB_TOL = 0.03               # the LSV's chances within this of the desk surface's, else the desk's
LEG_DELTA = (0.01, 0.08)      # the legs priced: out of the money, |delta| from the first to the sold band's top plus
                              # the second (the engine's, the stock now; the bought ones lie further out)
DELTA_H = 0.005               # the engine's deltas: European prices with the stock this much either side
STOCK_JUMP = 0.2              # a price of the stock now this far from the chain's: not taken (the chain's instead)
OPEN = dt.time(9, 30)         # the session's open (New York): a chain from before it shows the last session
RV_DAYS = 20                  # the realized vol: close to close over this many trading days
EVENT_DAYS = 120.0            # events looked for over the expiries within this many days ...
EVENT_FIRST_DAYS = 3.0        # ... from this many on
PDE_DAYS = (3.0, 120.0)       # Heston and Bates (the PDE engine) fitted to the expiries this many days out: the
                              # strategy's horizon and the term structure just beyond it (theirs cannot follow all)
ENGINE_ERRORS = (OSError, ValueError, ArithmeticError)
MODELS = ("lsv", "heston", "bates", "desk")

CANDIDATES_HEADER = ("time_utc,chain_utc,symbol,expiry,kind,strikes,credit,fair,edge,natural,width,max_loss,p_max,"
                     "p_loss,p_full,vrp,score,sources,decision,why,label")
TRADES_HEADER = "time_utc,position,action,symbol,expiry,kind,strikes,qty,price,fees,pnl,reason,mode,label"
EQUITY_HEADER = ("time_utc,mode,realized,fees,unrealized,open_risk,positions,orders,new_today,capital,board,"
                 "symbols_priced,label")


class StrategyError(Exception):
    pass


class StaleChain(StrategyError):
    """Cboe's chain still shows the last session (the session's first minutes: 22 Oct 09:46, AMC's of 21 Oct
    15:59:59)."""


# ---- the configuration ---------------------------------------------------------------------------------------------
@dataclass
class Config:
    symbols: List[str] = field(default_factory=lambda: ["SOFI", "F", "MARA", "AMC", "NIO", "GRAB"])
    capital: float = 2000.0           # USD: the caps are shares of it
    risk_trade: float = 0.025         # the most a new position may lose, as a share of the capital
    risk_name: float = 0.05           # ... all positions and open orders on one underlying
    risk_total: float = 0.20          # ... all of them
    max_positions: int = 8            # positions and open orders to open them
    max_per_name: int = 1
    max_new_per_day: int = 3          # orders to open a position, a day
    daily_loss: float = 0.05          # no new positions once the day's loss (realized and on paper) is this share
    min_days: float = 4.0             # the expiries traded: calendar days from the chain's moment
    max_days: float = 21.0
    short_delta: Tuple[float, float] = (0.15, 0.30)    # the sold strikes' |delta| (the stock now)
    width_steps: int = 1              # the bought strike this many listed strikes beyond the sold one
    kinds: List[str] = field(default_factory=lambda: ["put", "call", "condor"])
    min_oi: float = 200.0             # each leg's open interest (contracts)
    max_spread: float = 0.05          # each leg's bid-ask spread at most this (USD per share) or max_spread_rel of
    max_spread_rel: float = 0.25      # its mid, whichever is larger
    min_credit: float = 0.05          # USD per share
    min_credit_frac: float = 0.20     # of the gap between the strikes
    edge_min: float = 0.0             # the market's mid credit less the model's fair credit (the chain's moment)
    vrp_min: float = 1.0              # the expiry's at-the-money vol over the stock's realized vol (RV_DAYS)
    max_p_max: float = 0.35           # the chance of losing the most it can
    take_profit: float = 0.5          # close once this share of the credit is made
    stop_mult: Optional[float] = None  # close once the loss is this many times the credit (None: the cap alone)
    near_pct: float = 0.03            # the expiry day: close a position with a sold strike within this of the stock
    expiry_close: str = "15:30"       # (New York) from this time on the expiry day
    entry_start: str = "10:00"        # new positions only between these times (New York)
    entry_end: str = "15:00"
    event_move: float = 0.03          # an at-the-money variance jump between two expiries of at least this move,
    event_ratio: float = 1.5          # at this many times the baseline's forward variance: an event between them
    fee: float = 0.03                 # USD per contract and leg, opening or closing (Alpaca: no commission; the
                                      # regulators' fees)
    every: float = 15.0               # minutes between cycles
    model: str = "lsv"                # the legs' prices and chances: "lsv" (the LSV engine), "heston" or "bates"
                                      # (the PDE engine, the Bates bitstream), "desk" (the computer alone)
    bates_jumps: str = "auto"         # Bates: "one" law, an "intensity" or a "law" per expiry interval, "auto" (a
                                      # law where the bitstream has it: the closest fit, minutes an underlying)
    dry_fill: str = "trades"          # dry orders: "trades", filled once the quotes reach the limit or every leg
                                      # trades at its share of it or better; "natural", the quotes alone
    label: str = ""                   # the code and settings the records come from (v1, v2 ...: the run directory's
                                      # VERSIONS.txt), in every row of candidates.csv, trades.csv and equity.csv and in
                                      # each order and position, so that the records before and after a change stay
                                      # apart

    @staticmethod
    def load(path: str) -> "Config":
        cfg = Config()
        if os.path.exists(path):
            with open(path) as f:
                js = json.load(f)
            names = {f_.name for f_ in fields(Config)}
            unknown = sorted(set(js) - names)
            if unknown:
                raise StrategyError(f"{path}: unknown settings {', '.join(unknown)}")
            for k, v in js.items():
                setattr(cfg, k, tuple(v) if k == "short_delta" else v)
        cfg.symbols = [s.upper() for s in cfg.symbols]
        bad = [k for k in cfg.kinds if k not in ("put", "call", "condor")]
        if bad:
            raise StrategyError(f"kinds {bad}: put, call or condor")
        if cfg.model not in MODELS:
            raise StrategyError(f"model {cfg.model!r}: one of {', '.join(MODELS)}")
        if cfg.dry_fill not in ("trades", "natural"):
            raise StrategyError(f"dry_fill {cfg.dry_fill!r}: trades or natural")
        return cfg

    def save(self, path: str):
        _write_json(path, asdict(self))


# ---- small things --------------------------------------------------------------------------------------------------
def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def ny_time(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def cents_down(x: float) -> float:
    return math.floor(x * 100.0 + 1e-6) / 100.0


def cents_up(x: float) -> float:
    return math.ceil(x * 100.0 - 1e-6) / 100.0


def _write_json(path: str, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, default=str)
    os.replace(tmp, path)


def _append(path: str, header: str, rows: Sequence[list]):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        if new:
            f.write(header + "\n")
        w = csv.writer(f)
        for r in rows:
            w.writerow(r)


def _t(s) -> dt.datetime:
    return s if isinstance(s, dt.datetime) else dt.datetime.fromisoformat(str(s))


def desk_delta(em: EquityMarks, T: float, K: float, call: bool) -> float:
    """The desk's delta (per share) of the European equivalent at the surface's vol."""
    from scipy.special import ndtr
    sig = max(em.iv(T, K), 1e-4)
    F, D, S = float(em.carry.F(T)), float(em.carry.D(T)), float(em.carry.spot)
    s = sig * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * s * s) / s
    return D * F / S * (float(ndtr(d1)) - (0.0 if call else 1.0))


def desk_above(em: EquityMarks, T: float, K: float, h: float = PROB_H) -> float:
    """The desk surface's chance that the stock ends above K at T: minus the slope of the undiscounted call there."""
    F = float(em.carry.F(T))

    def call(x):
        s = em.iv(T, x)
        return F * float(eq.black(x / F, s * s * T, True))
    return -(call(K * (1.0 + h)) - call(K * (1.0 - h))) / (2.0 * h * K)


def desk_inside(em: EquityMarks) -> dict:
    """The desk surface against the two-sided quotes it was fitted to: how many it puts inside their bid-ask."""
    sf = em.desk_surf
    n = ins = 0
    for q in sf.quotes:
        if math.isfinite(q.bid_iv):
            v = float(sf.iv(q.n, np.array([q.k]))[0])
            n += 1
            ins += int(q.bid_iv - 1e-12 <= v <= q.ask_iv + 1e-12)
    return dict(inside=ins, n=n, against="the chain's quotes")


def realized_vol(closes: Sequence[float], days: int = RV_DAYS) -> float:
    """Close-to-close vol of the last `days` daily returns, annualised (252), about zero; nan with too few."""
    c = np.asarray([x for x in closes if x and x > 0], dtype=float)
    if len(c) < days + 1:
        return math.nan
    r = np.diff(np.log(c[-(days + 1):]))
    return float(math.sqrt(252.0 * np.mean(r * r)))


def implied_events(T, w, move: float, ratio: float, days: float = EVENT_DAYS,
                   first_days: float = EVENT_FIRST_DAYS) -> List[dict]:
    """The intervals between two expiries T (years) over which the at-the-money total variance w rises by a jump:
    by move^2 at least more than its neighbours' forward variance over the interval (their median: the interval
    before and the two after), its own forward variance at least `ratio` times theirs.  An earnings report shows so
    in the options before it is announced; a term structure that rises or falls steadily does not.  The intervals up
    to `days`, the expiries from first_days (a nearer one's few quotes are too noisy for it); each as dict(after,
    before: the interval in years from the chain's moment, move: the jump as a move of the stock, ratio).
    Neighbours with no forward variance (a flat stretch: an expiry pinned to the one before) are no measure: left
    out, and with fewer than two others the median of every interval's up to `days` that has some."""
    T, w = np.asarray(T, dtype=float), np.asarray(w, dtype=float)
    keep = T * 365.0 >= first_days
    T, w = T[keep], w[keep]
    t = np.concatenate([[0.0], T])
    ww = np.concatenate([[0.0], w])
    dt_, dw = np.diff(t), np.diff(ww)
    fv = dw / np.maximum(dt_, 1e-12)
    pos = fv[(fv > 0.0) & (t[1:] * 365.0 <= days)]
    typical = float(np.median(pos)) if len(pos) else math.nan
    out = []
    for i in range(len(fv)):
        if t[i + 1] * 365.0 > days:
            break
        nb = [fv[j] for j in (i - 1, i + 1, i + 2) if 0 <= j < len(fv)]
        if len(nb) < 2:
            continue
        nb = [v for v in nb if v > 0.0]
        base = float(np.median(nb)) if len(nb) >= 2 else typical
        if not base > 0.0:
            continue
        jump = dw[i] - base * dt_[i]
        if jump >= move * move and fv[i] >= ratio * base:
            out.append(dict(after=float(t[i]), before=float(t[i + 1]), move=math.sqrt(jump), ratio=fv[i] / base))
    return out


def desk_atm(em: EquityMarks) -> Tuple[np.ndarray, np.ndarray]:
    """The desk surface's expiries and at-the-money total variances."""
    sf = em.desk_surf
    T = np.asarray(sf.T, dtype=float)
    return T, np.array([float(sf.w(n, np.array([0.0]))[0]) for n in range(len(T))])


def atm_variance(c: float) -> float:
    """The total variance of an at-the-money call (undiscounted, in units of the forward): c = 2 N(sqrt(w) / 2) - 1."""
    from scipy.special import ndtri
    return float((2.0 * ndtri(min(max((c + 1.0) / 2.0, 0.5 + 1e-12), 1.0 - 1e-12))) ** 2)


def read_events(path: str) -> Dict[str, List[Tuple[dt.date, str]]]:
    """The events listed in a file (symbol,date[,note] lines, # comments): per symbol (date, note)."""
    out: Dict[str, List[Tuple[dt.date, str]]] = {}
    if not path or not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 2:
                continue
            try:
                out.setdefault(parts[0].upper(), []).append((dt.date.fromisoformat(parts[1]), ",".join(parts[2:])))
            except ValueError:
                continue
    return out


# ---- the market's data ---------------------------------------------------------------------------------------------
class Market:
    """The data of a cycle: Cboe's delayed chains (through `gate`, one request at a time and spaced: validate_quotes
    .Gate), and with Alpaca's keys (api) the stock's price now, its daily closes and the session's clock; the
    Treasury's curve and the dividends (Alpaca's corporate actions), each fetched once a day."""

    def __init__(self, api: Optional[ap.Alpaca] = None, gate=None, events_path: Optional[str] = None):
        self.api, self.gate, self.events_path = api, gate, events_path
        self._day: Dict[tuple, object] = {}

    def _daily(self, key, day, fn):
        k = (key, day)
        if k not in self._day:
            self._day[k] = fn()
        return self._day[k]

    def chain(self, symbol: str) -> eq.EqChain:
        """Cboe's chain now; after freeze(), the first one fetched each time (the models compared on one chain)."""
        frozen = getattr(self, "frozen", None)
        if frozen is not None and symbol in frozen:
            return frozen[symbol]
        ch = self.gate.call(eq.fetch_cboe, symbol) if self.gate is not None else eq.fetch_cboe(symbol)
        if frozen is not None:
            frozen[symbol] = ch
        return ch

    def freeze(self):
        self.frozen = {}

    def stock_now(self, symbol: str) -> Optional[float]:
        """The stock's price now: the middle of IEX's quote, or its last trade (after freeze(), the first one)."""
        frozen = getattr(self, "frozen", None)
        if frozen is not None:
            key = ("stock", symbol)
            if key not in frozen:
                frozen[key] = self._stock_now(symbol)
            return frozen[key]
        return self._stock_now(symbol)

    def _stock_now(self, symbol: str) -> Optional[float]:
        if self.api is None:
            return None
        try:
            st = self.api.stock(symbol)
        except (ap.AlpacaError, OSError):
            return None
        q, tr = st.get("latestQuote") or {}, st.get("latestTrade") or {}
        bp, ak, p = float(q.get("bp") or 0), float(q.get("ap") or 0), float(tr.get("p") or 0)
        if bp > 0 and ak >= bp and (ak - bp) <= 0.02 * ak:
            return 0.5 * (bp + ak)
        return p or None

    def closes(self, symbol: str, day: dt.date) -> List[float]:
        def fetch():
            if self.api is None:
                return []
            try:
                bars = self.api.bars(symbol, (day - dt.timedelta(days=60)).isoformat())
            except (ap.AlpacaError, OSError):
                return []
            return [float(b["c"]) for b in bars if dt.date.fromisoformat(str(b["t"])[:10]) < day]
        return self._daily(("closes", symbol), day, fetch)

    def close_on(self, symbol: str, day: dt.date) -> Optional[float]:
        """The stock's close on a day (IEX's daily bar), None without one."""
        if self.api is None:
            return None
        try:
            bars = self.api.bars(symbol, day.isoformat())
        except (ap.AlpacaError, OSError):
            return None
        got = [float(b["c"]) for b in bars if str(b["t"])[:10] == day.isoformat()]
        return got[0] if got else None

    def clock(self, now: dt.datetime) -> dict:
        """is_open, next_open, next_close: Alpaca's clock, else 09:30-16:00 New York on weekdays."""
        if self.api is not None:
            try:
                c = self.api.clock()
                return dict(is_open=bool(c.get("is_open")), next_open=_t(c["next_open"]).astimezone(UTC),
                            next_close=_t(c["next_close"]).astimezone(UTC))
            except (ap.AlpacaError, OSError, KeyError, ValueError):
                pass
        n = now.astimezone(NY)
        day = n.date()
        o = dt.datetime.combine(day, OPEN, NY)
        c = dt.datetime.combine(day, dt.time(16, 0), NY)
        is_open = day.weekday() < 5 and o <= n < c
        nxt = day if (day.weekday() < 5 and n < o) else day + dt.timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += dt.timedelta(days=1)
        return dict(is_open=is_open, next_open=dt.datetime.combine(nxt, OPEN, NY).astimezone(UTC),
                    next_close=(c if is_open else dt.datetime.combine(nxt, dt.time(16, 0), NY)).astimezone(UTC))

    def curve(self, now: dt.datetime) -> eq.RateCurve:
        def fetch():
            try:
                return eq.RateCurve.fetch(now)
            except (OSError, ValueError):
                return eq.RateCurve.flat(0.04)
        return self._daily("curve", now.astimezone(NY).date(), fetch)

    def divs(self, symbol: str, now: dt.datetime) -> List[eq.Dividend]:
        return self._daily(("divs", symbol), now.astimezone(NY).date(),
                           lambda: eq.project_dividends(dividend_history(symbol, now), now))

    def events(self) -> Dict[str, List[Tuple[dt.date, str]]]:
        return read_events(self.events_path)


# ---- one underlying at a cycle ---------------------------------------------------------------------------------------
@dataclass
class Leg:
    symbol: str                   # OCC
    expiry: dt.datetime
    T: float                      # years from the chain's moment
    K: float
    call: bool
    bid: Optional[float]
    ask: Optional[float]
    oi: float
    vol: float = 0.0              # the day's volume so far (contracts)
    held: bool = False            # a leg of a position or an open order
    fair0: float = math.nan       # the model's price at the chain's moment (USD per share)
    fair1: float = math.nan       # ... with the stock now
    delta: float = math.nan       # per share, the stock now
    source: str = ""              # "lsv", or "desk" and why

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid + self.ask) if self.bid and self.ask else math.nan


@dataclass
class Book:
    symbol: str
    chain: eq.EqChain
    em: EquityMarks
    S1: float                                 # the stock now (outside a session: the chain's)
    window: List[dt.datetime]                 # the expiries traded
    legs: Dict[str, Leg]
    above: Dict[dt.datetime, Tuple[np.ndarray, np.ndarray]]   # per expiry: strikes, chance of ending above each
    rv: float
    events: List[dict]                        # dict(expiry: the first one after it, move, source)
    exdates: List[dt.datetime]
    board: bool = False                       # priced on the engine
    notes: List[str] = field(default_factory=list)
    cands: List["Candidate"] = field(default_factory=list)
    fit: dict = field(default_factory=dict)   # the model's fit to the chain (Strategy._price)
    atm: Optional[Tuple[np.ndarray, np.ndarray]] = None   # the engine's expiries and at-the-money total variances

    def p_above(self, e: dt.datetime, x: float) -> float:
        K, P = self.above[e]
        return float(np.interp(x, K, P))

    def event_before(self, e: dt.datetime) -> Optional[dict]:
        return next((v for v in self.events if v["expiry"] <= e), None)

    def atm_vol(self, e: dt.datetime) -> float:
        """The expiry's at-the-money vol: the engine's (atm), else the desk surface's."""
        T = self.em.expiry_T(e)
        if self.atm is not None:
            hit = np.where(np.abs(self.atm[0] - T) < 1e-9)[0]
            if len(hit):
                return math.sqrt(float(self.atm[1][hit[0]]) / T)
        return self.em.iv(T, float(self.em.carry.F(T)))


@dataclass
class Candidate:
    symbol: str
    expiry: dt.datetime
    kind: str                                 # "put", "call", "condor"
    legs: List[Tuple[int, Leg]]               # (-1 sold, +1 bought)
    mid0: float = 0.0                         # the market's mid credit at the chain's moment (USD per share)
    nat0: float = 0.0                         # ... its natural credit: sold at the bids, bought at the asks
    fair0: float = 0.0                        # the model's credit at the chain's moment
    fair1: float = 0.0                        # ... with the stock now
    width: float = 0.0                        # the widest gap between a sold strike and its bought one
    p_max: float = math.nan                   # the chance of losing the most it can
    p_loss: float = math.nan                  # ... of losing anything
    p_full: float = math.nan                  # ... of keeping all of the credit
    vrp: float = math.nan
    why: List[str] = field(default_factory=list)
    qty: int = 0
    decision: str = ""

    @property
    def edge(self) -> float:
        return self.mid0 - self.fair0

    @property
    def credit(self) -> float:
        """The market's mid now: the chain's, moved by the model's change since."""
        return self.fair1 + self.edge

    @property
    def natural(self) -> float:
        return self.nat0 + self.fair1 - self.fair0

    @property
    def max_loss(self) -> float:
        return self.width - self.credit

    @property
    def score(self) -> float:
        return self.edge / self.max_loss if self.max_loss > 0 else -math.inf

    @property
    def strikes(self) -> str:
        return " ".join(f"{'+' if s > 0 else '-'}{'C' if l.call else 'P'}{l.K:g}" for s, l in self.legs)

    @property
    def key(self) -> str:
        return f"{self.symbol} {self.expiry.astimezone(NY):%Y-%m-%d} {self.strikes}"


def sides(legs) -> Tuple[Optional[Tuple], Optional[Tuple]]:
    """(sold put, bought put) and (sold call, bought call) of a structure's legs [(side, leg)], None where none."""
    def pair(call):
        s = [l for d, l in legs if d < 0 and l.call == call]
        b = [l for d, l in legs if d > 0 and l.call == call]
        return (s[0], b[0]) if s and b else None
    return pair(False), pair(True)


# ---- the orders ------------------------------------------------------------------------------------------------------
def natural_price(order: dict, chain: eq.EqChain) -> Optional[float]:
    """The order's natural price in the chain, per share: opening, the credit (each sold leg at its bid, each bought
    at its ask); closing, the debit (sold legs bought back at their asks, bought ones sold at their bids, a missing
    bid as nothing).  None where a quote it needs is missing."""
    q = {x.symbol: x for x in chain.quotes}
    tot = 0.0
    for side, sym, _, _ in order["legs"]:
        x = q.get(sym)
        if order["action"] == "open":
            p = None if x is None else (x.bid if side < 0 else x.ask)
            if not p:
                return None
            tot += p if side < 0 else -p
        else:
            if side < 0:
                if x is None or not x.ask:
                    return None
                tot += x.ask
            else:
                tot -= (x.bid or 0.0) if x is not None else 0.0
    return tot


def leg_targets(legs, mids, net_mid: float, limit: float, action: str) -> List[float]:
    """Each leg's share of an order's limit: its mid now, less (a leg sold) or plus (bought) the same concession on
    every leg, so that the shares add up to the limit (a credit opening, a debit closing)."""
    n = len(legs)
    if action == "open":
        give = (net_mid - limit) / n                 # (a credit asked below the mid: each leg a little worse)
        buys = [side > 0 for side, _, _, _ in legs]
    else:
        give = (limit - net_mid) / n                 # (a debit offered above the mid)
        buys = [side < 0 for side, _, _, _ in legs]
    return [m + give if b else m - give for m, b in zip(mids, buys)]


class DryBroker:
    """Orders simulated on the market's later chains, each order live for `life_utc` (one cycle of the market's
    time after it went in).  Filled at its limit, never at a better price, never in part, by the first chain
    showing a moment in its life where
      - "natural": the natural price reaches the limit (a credit at least it, a debit at most it); or
      - "trades" (default): that, or every leg trades in its life at its share of the limit or better (leg_targets:
        a leg sold at the target or above, a leg bought at it or below), or is quoted so then.
    The second rule counts the trades that happen inside the spread: on 20-21 October about half the trades of
    these options' legs were at the mid wherever the spread left a cent for it (lsv/docs/strategy.md).  A trade at
    our price is not our fill (others may be ahead of us), so it is the hopeful side, "natural" the cautious one."""
    name = "dry"

    def __init__(self, fill: str = "trades"):
        self.fill = fill

    def submit(self, order: dict):
        order["broker_id"] = None

    def cancel(self, order: dict):
        pass

    def poll(self, order: dict, book: Optional[Book]) -> Optional[Tuple[float, int]]:
        """(price, quantity) filled, or None; order["seen_utc"] the latest chain's moment checked."""
        placed = _t(order["placed_utc"])
        if book is None or book.chain.now <= placed:
            return None
        ch = book.chain
        order["seen_utc"] = max(order.get("seen_utc") or "", ch.now.isoformat(timespec="seconds"))
        end = _t(order.get("life_utc") or order["placed_utc"])
        lim, qty = float(order["limit"]), int(order["qty"])
        live = ch.now <= end or "life_utc" not in order
        nat = natural_price(order, ch) if live else None
        if nat is not None and (nat >= lim - 1e-9 if order["action"] == "open" else nat <= lim + 1e-9):
            order["fill_how"] = "the quotes"
            return lim, qty
        if self.fill != "trades" or not order.get("targets"):
            return None
        q = {x.symbol: x for x in ch.quotes}
        how = []
        for (side, sym, _, _), tgt in zip(order["legs"], order["targets"]):
            x = q.get(sym)
            buy = side > 0 if order["action"] == "open" else side < 0
            if x is None or not math.isfinite(tgt):
                return None
            t_ = x.last_time
            if x.last and t_ is not None and placed < t_ <= end and (x.last <= tgt + 1e-9 if buy else
                                                                   x.last >= tgt - 1e-9):
                how.append(f"{sym} traded at {x.last:.2f}")
            elif live and (x.ask and x.ask <= tgt + 1e-9 if buy else x.bid and x.bid >= tgt - 1e-9):
                how.append(f"{sym} quoted at {(x.ask if buy else x.bid):.2f}")
            else:
                return None
        order["fill_how"] = "; ".join(how)
        return lim, qty

    def done(self, order: dict) -> bool:
        """Its life is over: a chain shown at or after its end has been checked."""
        if "life_utc" not in order:
            return order.get("seen_utc") is not None
        return bool(order.get("seen_utc")) and _t(order["seen_utc"]) >= _t(order["life_utc"])


class PaperBroker:
    """Alpaca's paper account: each order one order of legs (Alpaca's mleg: a credit as a negative limit), for the
    day; its fills as Alpaca reports them (the net price it gives, else the limit).  Alpaca fills paper orders
    against the market's best prices and some in parts."""
    name = "paper"

    def __init__(self, api: ap.Alpaca):
        self.api = api

    def legs(self, order: dict):
        act = order["action"]
        out = []
        for side, sym, _, _ in order["legs"]:
            buy = side > 0 if act == "open" else side < 0
            out.append(("buy" if buy else "sell", sym, 1, f"{'buy' if buy else 'sell'}_to_{act}"))
        return out

    def submit(self, order: dict):
        net = -float(order["limit"]) if order["action"] == "open" else float(order["limit"])
        o = self.api.submit(ap.legs_order(self.legs(order), int(order["qty"]), net, "day"))
        order["broker_id"] = o.get("id")
        order["broker_status"] = o.get("status")

    def _fill(self, o: dict, order: dict) -> Optional[Tuple[float, int]]:
        q = int(float(o.get("filled_qty") or 0))
        if q <= 0:
            return None
        px = o.get("filled_avg_price")
        return (abs(float(px)) if px not in (None, "") else float(order["limit"])), q

    def poll(self, order: dict, book: Optional[Book]) -> Optional[Tuple[float, int]]:
        if not order.get("broker_id"):
            return None
        o = self.api.order(order["broker_id"])
        order["broker_status"] = o.get("status")
        return self._fill(o, order) if o.get("status") == "filled" else None

    def cancel(self, order: dict) -> Optional[Tuple[float, int]]:
        """Cancelled; what it filled meanwhile, if anything (a part)."""
        if not order.get("broker_id"):
            return None
        try:
            self.api.cancel(order["broker_id"])
        except ap.AlpacaError:
            pass                                            # (already filled, cancelled or expired)
        o = self.api.order(order["broker_id"])
        order["broker_status"] = o.get("status")
        return self._fill(o, order)

    def done(self, order: dict) -> bool:
        return True


# ---- the strategy ----------------------------------------------------------------------------------------------------
class Strategy:
    def __init__(self, cfg: Config, run_dir: str, market: Market, broker, log=print):
        self.cfg, self.dir, self.market, self.broker, self.log = cfg, os.path.expanduser(run_dir), market, broker, log
        os.makedirs(self.dir, exist_ok=True)
        self.state_path = os.path.join(self.dir, "state.json")
        self.state = self.load_state()
        self._pde: Dict[tuple, dict] = {}           # (symbol, chain's moment) -> the PDE fits of it (_pde_fit)
        self._desk_why: Dict[str, str] = {}         # symbol -> why the engine failed it (logged when it changes)

    # ---- records ----
    def load_state(self) -> dict:
        try:
            with open(self.state_path) as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {}
        st.setdefault("created_utc", utcnow().isoformat(timespec="seconds"))
        for k, v in (("next_id", 1), ("realized", 0.0), ("fees", 0.0), ("orders", []), ("positions", []),
                     ("attempts", {}), ("sv", {}), ("day", ""), ("new_today", 0), ("day_start", 0.0)):
            st.setdefault(k, v)
        return st

    def save_state(self):
        _write_json(self.state_path, self.state)

    def say(self, msg: str, now: Optional[dt.datetime] = None):
        line = f"{(now or utcnow()).astimezone(NY):%Y-%m-%d %H:%M:%S} {msg}"
        self.log(line)
        with open(os.path.join(self.dir, "log.txt"), "a") as f:
            f.write(line + "\n")

    def stopped(self) -> bool:
        return os.path.exists(os.path.join(self.dir, "STOP"))

    def open_positions(self) -> List[dict]:
        return [p for p in self.state["positions"] if p["status"] == "open"]

    def open_orders(self) -> List[dict]:
        return [o for o in self.state["orders"] if o["status"] == "open"]

    def risk(self, symbol: Optional[str] = None) -> float:
        """The most the open positions and the orders to open more can lose (USD), on one underlying or all."""
        tot = 0.0
        for p in self.open_positions():
            if symbol is None or p["symbol"] == symbol:
                tot += max(p["width"] - p["credit"], 0.0) * 100.0 * p["qty"]
        for o in self.open_orders():
            if o["action"] == "open" and (symbol is None or o["symbol"] == symbol):
                tot += max(o["width"] - o["limit"], 0.0) * 100.0 * o["qty"]
        return tot

    # ---- one underlying ----
    def book(self, symbol: str, cl, now: dt.datetime, session_open: bool, keep: Sequence[str] = ()) -> Book:
        cfg = self.cfg
        ch = self.market.chain(symbol)
        if session_open and ch.now < dt.datetime.combine(now.astimezone(NY).date(), OPEN, NY):
            raise StaleChain(f"Cboe's chain shows {ch.now.astimezone(NY):%d %b %H:%M}, before today's open: the "
                             "last session's quotes")
        notes = []
        S1 = self.market.stock_now(symbol) if session_open else None
        if S1 is None or abs(S1 / ch.spot - 1.0) > STOCK_JUMP:
            if session_open:
                notes.append(f"the stock now: none taken ({S1}); the chain's {ch.spot:g}")
            S1 = ch.spot
        days = {e: (e - ch.now).total_seconds() / 86400.0 for e in ch.expiries()}
        window = [e for e, d in days.items() if cfg.min_days <= d <= cfg.max_days]
        held = sorted({eq.expiry_time(ap.parse_occ(s)[1]) for s in keep})
        exps = eq.select_expiries(ch, include=window + [e for e in held if e in days])
        em = EquityMarks.build(symbol, chain=ch, curve=self.market.curve(ch.now), divs=self.market.divs(symbol, ch.now),
                               expiries=exps, keep=keep)
        on_surf = {round(float(T), 9) for T in em.surf.T}
        window = sorted(e for e in window if round(em.expiry_T(e), 9) in on_surf)
        # every two-sided option out of the money in the traded expiries (the deltas narrow them: _narrow), and the
        # legs held
        legs: Dict[str, Leg] = {}
        for e in window:
            T = em.expiry_T(e)
            F = float(em.carry.F(T))
            for q in ch.of(e):
                if (q.bid and q.ask) and (q.strike >= F if q.call else q.strike <= F):
                    legs[q.symbol] = Leg(q.symbol, e, T, q.strike, q.call, q.bid, q.ask, q.open_interest, q.volume)
        byname = {q.symbol: q for q in ch.quotes}
        for s in keep:
            if s in legs:
                legs[s].held = True
                continue
            _, day, call, K = ap.parse_occ(s)
            e = eq.expiry_time(day)
            q = byname.get(s)
            if e <= ch.now or round(em.expiry_T(e), 9) not in on_surf:
                notes.append(f"{s}: not on the surface")
                continue
            legs[s] = Leg(s, e, em.expiry_T(e), K, call, q.bid if q else None, q.ask if q else None,
                          q.open_interest if q else 0.0, q.volume if q else 0.0, held=True)
        b = Book(symbol, ch, em, S1, window, legs, {}, realized_vol(self.market.closes(symbol, ch.now.astimezone(NY)
                                                                                      .date())),
                 [], [d.ex for d in em.carry.divs if d.ex > ch.now], notes=notes)
        self._price(b, cl, now)
        self._events(b)
        return b

    def _narrow(self, b: Book):
        """The legs kept: those held, and the others with |delta| LEG_DELTA (the engine's where it gave one, else
        the desk's with the stock now)."""
        lo, hi = LEG_DELTA[0], self.cfg.short_delta[1] + LEG_DELTA[1]
        em1 = None
        for sym, l in list(b.legs.items()):
            if l.held:
                continue
            if not math.isfinite(l.delta):
                em1 = em1 or b.em.moved(b.S1)
                l.delta = desk_delta(em1, l.T, l.K, l.call)
            if not lo <= abs(l.delta) <= hi:
                del b.legs[sym]

    def _events(self, b: Book):
        """The events before each expiry: from the at-the-money variances (the engine's, else the desk surface's)
        and from events.csv."""
        em, cfg = b.em, self.cfg
        exps = sorted(b.chain.expiries())
        T, w = b.atm if b.atm is not None else desk_atm(em)
        for ev in implied_events(T, w, cfg.event_move, cfg.event_ratio):
            after = [e for e in exps if em.expiry_T(e) >= ev["before"] - 1e-9]
            if after:
                b.events.append(dict(expiry=after[0], move=ev["move"],
                                     source=f"the options: a {ev['move'] * 100:.1f} % move priced in before "
                                            f"{after[0].astimezone(NY):%d %b}"))
        for day, note in self.market.events().get(b.symbol, []):
            after = [e for e in exps if e.astimezone(NY).date() >= day]
            if after:
                b.events.append(dict(expiry=after[0], move=math.nan,
                                     source=f"listed: {day:%d %b}{' ' + note if note else ''}"))

    def _price(self, b: Book, cl, now: Optional[dt.datetime] = None):
        """Every leg's prices at the chain's moment and moved to the stock now, its delta and the chances, by the
        configured model (cl: its engine's client, lsvfpga.client.LsvClient or hestonfpga.pde.PdeClient), the legs
        narrowed by their deltas first (_narrow); a leg's or a chance's left to the desk where the checks say so, the
        desk's for all without an engine.  An engine's failure goes to log.txt (its traceback) when it differs from
        the underlying's last, and so does its end."""
        em, model = b.em, self.cfg.model
        why = "the desk's model" if model == "desk" else "no board"
        if model != "desk" and cl is not None and b.legs:
            t0 = time.time()
            try:
                if model == "lsv":
                    self._price_lsv(b, cl)
                else:
                    self._price_pde(b, cl, model)
                b.board = True
                if self._desk_why.pop(b.symbol, None) is not None:
                    self.say(f"{b.symbol}: priced on the board again", now)
            except ENGINE_ERRORS + (StrategyError,) as e:
                why = f"the engine: {type(e).__name__}: {e}"
                b.notes.append(f"desk prices ({why})")
                if self._desk_why.get(b.symbol) != why:
                    self._desk_why[b.symbol] = why
                    self.say(f"{b.symbol}: the desk's prices ({why})", now)
                    with open(os.path.join(self.dir, "log.txt"), "a") as f:
                        f.write(traceback.format_exc())
                b.board = False
                for l in b.legs.values():
                    l.fair0 = l.fair1 = l.delta = math.nan
                    l.source = ""
                b.above.clear()
                b.atm = None
            b.fit["seconds"] = time.time() - t0
        if not b.board:
            b.fit = dict(desk_inside(em), model="desk", seconds=b.fit.get("seconds", 0.0))
        self._narrow(b)
        legs = list(b.legs.values())
        em1 = em.moved(b.S1)
        for l in legs:
            if not math.isfinite(l.fair1):
                l.fair0 = em.desk(l.T, l.K, l.call)[0]
                l.fair1 = em1.desk(l.T, l.K, l.call)[0]
                l.delta = desk_delta(em1, l.T, l.K, l.call)
                l.source = l.source or f"desk: {why}"
        for e in b.window:
            if e not in b.above:
                Ks = sorted({l.K for l in legs if l.expiry == e})
                T = em.expiry_T(e)
                b.above[e] = (np.array(Ks), np.array([desk_above(em1, T, K) for K in Ks]))

    def _price_lsv(self, b: Book, cl):
        """The LSV engine:
          - the stochastic part fitted there (from the last cycle's), the chain's quotes priced by its marches
            (EquityMarks.european: the steps it needs);
          - every out-of-the-money leg's delta, the stock now: European prices from two forward marches with the
            stock DELTA_H either side (sticky strike); the legs narrowed by them (_narrow);
          - at the chain's moment the legs' American prices (backward marches) and at-the-money calls of every
            expiry from EVENT_FIRST_DAYS on (the events' and the vrp's variances: Book.atm);
          - with the stock now the legs' American prices and deltas, and the chances from calls either side of each
            strike."""
        em = b.em
        prev = self.state["sv"].get(b.symbol)
        em.fit(cl, start=lf.SvParams(*prev) if prev else None)
        res = em.european(cl)
        self.state["sv"][b.symbol] = [float(getattr(em.sv, n)) for n in NAMES]
        med, rms, worst, ins, dins, n = res.stats(two_sided=True)
        b.fit = dict(model="lsv", rms=rms, worst=worst, inside=ins, n=n, against="the desk surface",
                     desk_inside=dins)
        S1 = b.S1
        out = [l for l in b.legs.values() if not l.held]
        if out:
            eus = [(l.T, l.K, l.call) for l in out]
            up, dn = em.moved(S1 * (1.0 + DELTA_H)), em.moved(S1 * (1.0 - DELTA_H))
            _, pu = up.pricer(cl).price_with([], eus)
            _, pd = dn.pricer(cl).price_with([], eus)
            for l, a, c in zip(out, pu, pd):
                if a is not None and c is not None:
                    usd_u = a * float(up.carry.D(l.T)) * float(up.carry.F(l.T))
                    usd_d = c * float(dn.carry.D(l.T)) * float(dn.carry.F(l.T))
                    l.delta = (usd_u - usd_d) / (2.0 * DELTA_H * S1)
        self._narrow(b)
        legs = list(b.legs.values())
        opts = [(l.T, l.K, l.call) for l in legs]
        Ts = [float(T) for T in em.surf.T if T * 365.0 >= EVENT_FIRST_DAYS]
        r0, at = em.pricer(cl).price_with(opts, [(T, float(em.carry.F(T)), True) for T in Ts])
        got = [(T, atm_variance(c)) for T, c in zip(Ts, at) if c is not None]
        if len(got) >= 3:
            b.atm = (np.array([T for T, _ in got]), np.array([w for _, w in got]))
        em1 = em.moved(S1)
        euro = []
        for e in b.window:
            for l in legs:
                if l.expiry == e:
                    euro += [(l.T, l.K * (1.0 - PROB_H), True), (l.T, l.K * (1.0 + PROB_H), True)]
        r1, eu = em1.pricer(cl).price_with(opts, euro)
        for l, a, c in zip(legs, r0, r1):
            n0, n1 = em.check(a), em1.check(c)
            if not n0 and not n1:
                l.fair0, l.fair1, l.delta, l.source = a.mark_usd, c.mark_usd, c.delta, "lsv"
            else:
                l.source = f"desk: {n0 or n1}"
        self._chances(b, em1, euro, eu)

    def _pde_fit(self, b: Book, cl, model: str):
        """(CalibSet, CalibResult) of Heston or Bates fitted on the PDE engine to the chain's European equivalents
        (PDE_DAYS), on a business-time clock (hestonfpga/calib.py); Bates from Heston's optimum with every jump seed,
        then with config's bates_jumps; each from the last cycle's fit of as many expiries when there is one."""
        from hestonfpga import calib as hc
        from hestonfpga import market as hm
        for key in [k for k in self._pde if k[0] == b.symbol and k[1] != b.chain.now]:
            del self._pde[key]                                        # (an earlier chain's)
        got = self._pde.setdefault((b.symbol, b.chain.now), {})
        if model in got:
            return got["cs"], got[model]
        if "cs" not in got:
            got["cs"] = hm.build_calib_set(b.em.rows, b.chain.now, min_days=PDE_DAYS[0], max_days=PDE_DAYS[1])
        cs = got["cs"]
        if len(cs) < 8:
            raise StrategyError(f"{len(cs)} quotes to fit {model} to")
        jumps = hc.jump_terms(self.cfg.bates_jumps, cl)
        prev = self.state.setdefault("pde", {}).get(b.symbol, {}).get(model)
        if prev and prev.get("nexp") == len(cs.expiries):
            start = {k: np.asarray(v) if isinstance(v, list) else v for k, v in prev["params"].items()}
            res = hc.calibrate(cl, cs, start, model=model, clock=True,
                               clock_start=None if prev.get("clock") is None else np.asarray(prev["clock"]),
                               jumps=jumps if model == "bates" and np.ndim(start.get("lam", 0.0)) else "one")
        elif model == "heston":
            res = hc.calibrate(cl, cs, None, model="heston", clock=True)
        else:
            h = self._pde_fit(b, cl, "heston")[1]
            res = hc.calibrate(cl, cs, dict(h.params), model="bates", seeds=hc.JUMP_SEEDS, clock=True,
                               clock_start=h.clock)
            if jumps != "one":
                one = res
                res = hc.calibrate(cl, cs, dict(one.params), model="bates", clock=True, clock_start=one.clock,
                                   jumps=jumps)
                res.solves += one.solves
                res.seconds += one.seconds
        got[model] = res
        self.state["pde"].setdefault(b.symbol, {})[model] = dict(
            params={k: np.asarray(v).tolist() for k, v in res.params.items()},
            clock=None if res.clock is None else np.asarray(res.clock).tolist(), nexp=len(cs.expiries))
        return cs, res

    def _price_pde(self, b: Book, cl, model: str):
        """Heston or Bates on the PDE engine: fitted (_pde_fit), then in its solves every out-of-the-money leg's
        European price at the chain's moment and, the stock moved by x, at K / x times x (the models' prices scale
        with the forward), plus the desk's early-exercise premium (Black-Scholes's at the surface's vol: next to
        nothing out of the money, short dated); the delta from the engine's grid (the legs then narrowed by it), the
        chances from its calls either side of K / x, and at-the-money calls of the fit's expiries (Book.atm)."""
        from hestonfpga import calib as hc
        from hestonfpga import market as hm
        from hestonfpga import pricing as hp
        em = b.em
        cs, res = self._pde_fit(b, cl, model)
        x = b.S1 / b.chain.spot
        legs = list(b.legs.values())
        rows = []
        for l in legs:
            F = float(em.carry.F(l.T))
            todo = [("0", l.K, l.call), ("1", l.K / x, l.call)]
            if l.expiry in b.window:
                todo += [("d", l.K * (1.0 - PROB_H) / x, True), ("u", l.K * (1.0 + PROB_H) / x, True)]
            for tag, K, call in todo:
                rows.append(hm.OptionRow(f"{l.symbol}|{tag}", l.expiry, K, call, F, 0.0, None, None,
                                         max(em.iv(l.T, K), 0.05), 0.0))
        at = {}
        for e in b.chain.expiries():
            T = em.expiry_T(e)
            if any(abs(T - t) < 1e-9 for t in cs.expiries):
                F = float(em.carry.F(T))
                at[f"atm|{e.isoformat()}"] = T
                rows.append(hm.OptionRow(f"atm|{e.isoformat()}", e, F, True, F, 0.0, None, None,
                                         max(em.iv(T, F), 0.05), 0.0))
        table = hp.price_rows(cl, rows, b.chain.now, res.params, cs.expiries,
                              max_abs_x=min(1.0, 0.74 * float(cl.g.x[-1])),
                              lam_max=hc.BOX["lam"][1] if model == "bates" else 0.0, clock=res.clock)
        got = {o.name: o for o in table.options}
        by: Dict[dt.datetime, Dict[float, float]] = {}
        for l in legs:
            o0, o1 = got.get(f"{l.symbol}|0"), got.get(f"{l.symbol}|1")
            if o0 is None or o1 is None:
                l.source = f"desk: beyond the {model} fit's expiries or grid"
                continue
            F, D = float(em.carry.F(l.T)), float(em.carry.D(l.T))
            sig = em.iv(l.T, l.K)
            prem = em.desk(l.T, l.K, l.call)[0] - D * F * float(eq.black(l.K / F, sig * sig * l.T, l.call))
            l.fair0 = D * o0.model_usd + max(prem, 0.0)
            l.fair1 = x * D * o1.model_usd + max(prem, 0.0)
            l.delta = D * F / float(em.carry.spot) * float(o1.model_delta)
            l.source = model
            dn, up = got.get(f"{l.symbol}|d"), got.get(f"{l.symbol}|u")
            if l.expiry in b.window and dn is not None and up is not None:
                by.setdefault(l.expiry, {})[l.K] = -(up.model_usd - dn.model_usd) / (2.0 * PROB_H * l.K / x)
        for e, m in by.items():
            Ks = sorted(m)
            b.above[e] = (np.array(Ks), np.array([m[K] for K in Ks]))
        tw = sorted((T, atm_variance(got[k].model_usd / got[k].forward)) for k, T in at.items() if k in got)
        if len(tw) >= 3:
            b.atm = (np.array([T for T, _ in tw]), np.array([w for _, w in tw]))
        b.fit = dict(model=model, rms=res.rmse_vol * 100.0, worst=res.max_vol * 100.0,
                     inside=int((np.abs(res.residuals) <= cs.spread_vol).sum()), n=len(cs),
                     against="the market's mids (the fit's quotes)", solves=res.solves + table.solves,
                     at_bound=list(res.at_bound), params=res.summary())

    def _chances(self, b: Book, em1: EquityMarks, euro, eu):
        """The chances of ending above each strike from the engine's calls either side of it, the desk surface's
        where they differ by more than PROB_TOL (or a call is missing)."""
        by: Dict[dt.datetime, Dict[float, float]] = {}
        legs = list(b.legs.values())
        i = 0
        for e in b.window:
            for l in legs:
                if l.expiry != e:
                    continue
                lo, hi = eu[i], eu[i + 1]
                i += 2
                d = desk_above(em1, l.T, l.K)
                p = d
                if lo is not None and hi is not None:
                    F = float(em1.carry.F(l.T))
                    p_lsv = -(hi - lo) * F / (2.0 * PROB_H * l.K)
                    if abs(p_lsv - d) <= PROB_TOL:
                        p = p_lsv
                    else:
                        b.notes.append(f"{l.symbol}: the engine's chance {p_lsv:.3f} against the desk's {d:.3f}: "
                                       f"the desk's")
                by.setdefault(e, {})[l.K] = p
        for e, m in by.items():
            Ks = sorted(m)
            b.above[e] = (np.array(Ks), np.array([m[K] for K in Ks]))

    # ---- the candidates ----
    def candidates(self, b: Book) -> List[Candidate]:
        cfg = self.cfg
        out: List[Candidate] = []
        lo, hi = cfg.short_delta
        for e in b.window:
            verts: Dict[str, List[Candidate]] = {"put": [], "call": []}
            for kind, call in (("put", False), ("call", True)):
                lst = sorted((l for l in b.legs.values() if l.expiry == e and l.call == call),
                             key=lambda l: l.K, reverse=not call)          # from the money outwards
                for i, s in enumerate(lst):
                    j = i + cfg.width_steps
                    if not lo <= abs(s.delta) <= hi or j >= len(lst):
                        continue
                    verts[kind].append(self._fill_in(Candidate(b.symbol, e, kind, [(-1, s), (+1, lst[j])]), b))
            for kind in ("put", "call"):
                if kind in cfg.kinds:
                    out += verts[kind]
            if "condor" in cfg.kinds:
                for p in verts["put"]:
                    for c in verts["call"]:
                        out.append(self._fill_in(Candidate(b.symbol, e, "condor", p.legs + c.legs), b))
        b.cands = out
        return out

    def _fill_in(self, c: Candidate, b: Book) -> Candidate:
        """The candidate's numbers and what keeps it out (c.why)."""
        cfg = self.cfg
        for s, l in c.legs:
            sgn = -s                                                  # (+1 for a sold leg: credit)
            c.mid0 += sgn * l.mid
            c.nat0 += sgn * ((l.bid if s < 0 else l.ask) or math.nan)
            c.fair0 += sgn * l.fair0
            c.fair1 += sgn * l.fair1
        put, call = sides(c.legs)
        c.width = max(abs(x[0].K - x[1].K) for x in (put, call) if x)
        cr = c.credit
        pa = lambda x: b.p_above(c.expiry, x)                         # noqa: E731
        c.p_max = (1.0 - pa(put[1].K) if put else 0.0) + (pa(call[1].K) if call else 0.0)
        c.p_loss = (1.0 - pa(put[0].K - cr) if put else 0.0) + (pa(call[0].K + cr) if call else 0.0)
        c.p_full = (pa(put[0].K) if put else 1.0) - (pa(call[0].K) if call else 0.0)
        c.vrp = b.atm_vol(c.expiry) / b.rv if b.rv and math.isfinite(b.rv) else math.nan
        why = c.why                                                   # ("what: the detail" each)
        for s, l in c.legs:
            spread = (l.ask or math.inf) - (l.bid or 0.0)
            if l.oi < cfg.min_oi:
                why.append(f"open interest: {l.oi:.0f} at {l.K:g}")
            if not l.bid or spread > max(cfg.max_spread, cfg.max_spread_rel * l.mid) + 1e-9:
                why.append(f"spread: {spread:.2f} at {l.K:g}")
        if not math.isfinite(cr) or c.max_loss <= 0.0:
            why.append("no risk: at these prices (quotes out of date?)")
        else:
            if cr < cfg.min_credit - 1e-9:
                why.append(f"credit: {cr:.2f} under {cfg.min_credit:.2f}")
            if cr < cfg.min_credit_frac * c.width - 1e-9:
                why.append(f"credit to width: {cr:.2f} under {cfg.min_credit_frac:.0%} of {c.width:g}")
            if c.edge < cfg.edge_min - 1e-9:
                why.append(f"edge: {c.edge:+.3f}, the mid under the model's fair credit")
            if c.p_max > cfg.max_p_max + 1e-9:
                why.append(f"chance of the most loss: {c.p_max:.0%}")
        if not math.isfinite(c.vrp):
            why.append("realized vol: none")
        elif c.vrp < cfg.vrp_min - 1e-9:
            why.append(f"implied to realized vol: {b.atm_vol(c.expiry):.0%} over {b.rv:.0%} = {c.vrp:.2f}")
        ev = b.event_before(c.expiry)
        if ev:
            why.append(f"event: {ev['source']}")
        if call and any(x <= c.expiry for x in b.exdates):
            why.append("ex-dividend: a date before the expiry, a sold call")
        return c

    # ---- sizing ----
    def size(self, c: Candidate, limit: float) -> Tuple[int, str]:
        cfg = self.cfg
        per = (c.width - limit) * 100.0
        caps = dict(trade=cfg.risk_trade * cfg.capital, name=cfg.risk_name * cfg.capital - self.risk(c.symbol),
                    total=cfg.risk_total * cfg.capital - self.risk())
        room = min(caps.values())
        q = int(math.floor(room / per + 1e-9)) if per > 0 else 0
        if q < 1:
            return 0, (f"the most it can lose, {per:.0f} USD, above the room ({', '.join(f'{k} {v:.0f}' for k, v in caps.items())}"
                       " USD)")
        return q, ""

    # ---- the cycle ----
    def scan(self, cl, now: Optional[dt.datetime] = None, session_open: Optional[bool] = None) -> Dict[str, Book]:
        """The books and their candidates, nothing recorded or sent.  An underlying whose data or prices fail is
        left out of the cycle (its traceback in log.txt; a chain of the last session in a line)."""
        now = now or utcnow()
        if session_open is None:
            session_open = self.market.clock(now)["is_open"]
        books = {}
        for sym in self.cfg.symbols:
            try:
                b = self.book(sym, cl, now, session_open, self._held(sym))
                self.candidates(b)
                books[sym] = b
            except StaleChain as e:
                self.say(f"{sym}: no book: {e}", now)
            except Exception as e:                       # (one underlying's data: the others go on)
                self.say(f"{sym}: no book: {type(e).__name__}: {e}", now)
                with open(os.path.join(self.dir, "log.txt"), "a") as f:
                    f.write(traceback.format_exc())
        return books

    def _held(self, symbol: str) -> List[str]:
        out = set()
        for x in self.open_positions() + self.open_orders():
            if x["symbol"] == symbol:
                out |= {leg[1] for leg in x["legs"]}
        return sorted(out)

    def cycle(self, cl, now: Optional[dt.datetime] = None, entries: bool = True) -> Dict[str, Book]:
        """One cycle: the books, the last cycle's orders filled or cancelled, expired positions settled, exits,
        entries, the records."""
        now = now or utcnow()
        self._new_day(now)
        trading = self.market.clock(now)["is_open"]
        books = self.scan(cl, now, trading)
        self._poll(books, now)
        self._settle(books, now)
        self._manage(books, now, trading)
        if entries and trading:
            self._enter(books, now)
        self._record(books, now, cl is not None)
        self.save_state()
        return books

    def _new_day(self, now: dt.datetime):
        day = now.astimezone(NY).date().isoformat()
        if self.state["day"] != day:
            self.state.update(day=day, new_today=0, attempts={}, day_start=self.state["realized"] - self.state["fees"],
                              day_start_unrealized=None)

    def _poll(self, books: Dict[str, Book], now: dt.datetime):
        """The last cycle's orders: filled, or cancelled once they had their look at the market (paper: Alpaca's
        status; the part filled before the cancel kept)."""
        for o in self.open_orders():
            try:
                got = self.broker.poll(o, books.get(o["symbol"]))
                if got is None and self.broker.done(o):
                    got = self.broker.cancel(o)
                    if got is None:
                        o["status"] = "cancelled"
                        self.say(f"order {o['id']} ({o['action']} {o['key']}) not filled at {o['limit']:.2f}: "
                                 f"cancelled", now)
                        continue
            except (ap.AlpacaError, OSError) as e:
                self.say(f"order {o['id']}: the broker: {e}", now)
                continue
            if got is not None:
                self._filled(o, got[0], got[1], now)

    def _filled(self, o: dict, price: float, qty: int, now: dt.datetime):
        o["status"] = "filled"
        o["filled_utc"] = now.isoformat(timespec="seconds")
        o["fill_price"] = price
        fees = self.cfg.fee * len(o["legs"]) * qty
        self.state["fees"] += fees
        if o["action"] == "open":
            pid = self.state["next_id"]
            self.state["next_id"] += 1
            p = dict(id=pid, symbol=o["symbol"], expiry=o["expiry"], kind=o["kind"], legs=o["legs"], qty=qty,
                     credit=price, width=o["width"], key=o["key"], opened_utc=o["filled_utc"], status="open",
                     fees=fees, reason=o["reason"], label=o.get("label", self.cfg.label))
            self.state["positions"].append(p)
            self._trade(now, p, "open", qty, price, fees, 0.0, o["reason"])
            self.say(f"opened #{pid}: {o['kind']} {o['key']} x{qty} for a credit of {price:.2f} (the most it can "
                     f"lose {(o['width'] - price) * 100 * qty:.0f} USD; filled by {o.get('fill_how') or 'Alpaca'})",
                     now)
        else:
            p = next(x for x in self.state["positions"] if x["id"] == o["position"])
            self._close(p, price, now, o["reason"] + (f"; filled by {o['fill_how']}" if o.get("fill_how") else ""),
                        fees, qty)

    def _close(self, p: dict, debit: float, now: dt.datetime, reason: str, fees: float, qty: Optional[int] = None):
        qty = p["qty"] if qty is None else qty
        pnl = (p["credit"] - debit) * 100.0 * qty - fees
        self.state["realized"] += (p["credit"] - debit) * 100.0 * qty
        p["fees"] = p.get("fees", 0.0) + fees
        if qty < p["qty"]:                                       # (a part: the rest stays open)
            p["qty"] -= qty
        else:
            p.update(status="closed", closed_utc=now.isoformat(timespec="seconds"), debit=debit, close_reason=reason)
        self._trade(now, p, "close", qty, debit, fees, pnl, reason)
        self.say(f"closed #{p['id']}: {p['kind']} {p['key']} x{qty} for {debit:.2f} ({reason}): "
                 f"{pnl:+.2f} USD after fees", now)

    def _trade(self, now, p, action, qty, price, fees, pnl, reason):
        _append(os.path.join(self.dir, "trades.csv"), TRADES_HEADER,
                [[now.isoformat(timespec="seconds"), p["id"], action, p["symbol"], p["expiry"][:10], p["kind"],
                  " ".join(f"{'+' if s > 0 else '-'}{'C' if c else 'P'}{K:g}" for s, _, K, c in p["legs"]), qty,
                  f"{price:.2f}", f"{fees:.2f}", f"{pnl:.2f}", reason, self.broker.name, self.cfg.label]])

    def _settle(self, books: Dict[str, Book], now: dt.datetime):
        """Positions past their expiry (16:00 New York) settled at the stock's close that day: each leg's value then
        (Alpaca exercises an option in the money by a cent or more)."""
        for p in self.open_positions():
            e = _t(p["expiry"])
            if now < e + dt.timedelta(minutes=16):
                continue
            day = e.astimezone(NY).date()
            S = self.market.close_on(p["symbol"], day)
            b = books.get(p["symbol"])
            if S is None and b is not None and b.chain.now >= e and b.chain.now.astimezone(NY).date() == day:
                S = b.chain.spot                                  # (Cboe's chain after the close shows the close)
            if S is None:
                self.say(f"#{p['id']}: expired, waiting for the close of {day}", now)
                continue
            debit = sum((-s) * (max(S - K, 0.0) if c else max(K - S, 0.0)) for s, _, K, c in p["legs"])
            self._close(p, debit, now, f"expired, the stock at {S:g}", 0.0)

    def _manage(self, books: Dict[str, Book], now: dt.datetime, trading: bool = True):
        """The open positions marked (what closing them costs now: the market's mid moved as the candidates'
        credit), and closed where a rule says so (orders only while the market is open)."""
        cfg = self.cfg
        closing = {o["position"] for o in self.open_orders() if o["action"] == "close"}
        unreal = 0.0
        for p in self.open_positions():
            b = books.get(p["symbol"])
            legs = [b.legs.get(sym) for _, sym, _, _ in p["legs"]] if b else []
            if not b or any(l is None for l in legs):
                continue
            pairs = list(zip([s for s, _, _, _ in p["legs"]], legs))
            close0 = sum(-s * l.fair0 for s, l in pairs)              # the cost to buy the structure back
            close1 = sum(-s * l.fair1 for s, l in pairs)
            mid0 = sum(-s * l.mid for s, l in pairs)
            nat0 = 0.0                                                # sold ones at their asks, bought at their bids
            for s, l in pairs:
                nat0 = (nat0 + l.ask if l.ask else math.nan) if s < 0 else nat0 - (l.bid or 0.0)
            cmid = close1 + (mid0 - close0 if math.isfinite(mid0) else 0.0)
            cnat = nat0 + close1 - close0 if math.isfinite(nat0) else cmid + 0.05
            p["mark"] = cmid
            unreal += (p["credit"] - cmid) * 100.0 * p["qty"]
            if p["id"] in closing or not trading:
                continue
            e = _t(p["expiry"])
            n = now.astimezone(NY)
            reason, urgent = "", False
            put, call = sides(pairs)
            sold = [x[0] for x in (put, call) if x]
            if n.date() == e.astimezone(NY).date() and n.time() >= ny_time(cfg.expiry_close):
                near = [l for l in sold if (b.S1 <= l.K * (1 + cfg.near_pct) if not l.call
                                            else b.S1 >= l.K * (1 - cfg.near_pct))]
                if near:
                    reason, urgent = (f"the expiry day: the stock {b.S1:g} within {cfg.near_pct:.0%} of the sold "
                                      f"{near[0].K:g}"), True
            ev = b.event_before(e)
            if not reason and ev:
                reason = f"an event before the expiry ({ev['source']})"
            exd = [x for x in b.exdates if x <= e and (x - now).total_seconds() < 1.5 * 86400]
            if not reason and call and exd and b.S1 >= call[0].K * (1 - cfg.near_pct):
                reason, urgent = f"the ex-dividend date {exd[0].astimezone(NY):%d %b} with the sold call near", True
            if not reason and cmid <= (1.0 - cfg.take_profit) * p["credit"] + 1e-9:
                reason = f"{(1 - cmid / p['credit']) * 100:.0f} % of the credit made"
            if not reason and cfg.stop_mult and cmid - p["credit"] >= cfg.stop_mult * p["credit"]:
                reason = f"the loss {cmid - p['credit']:.2f} past {cfg.stop_mult:g} credits"
            if not reason:
                continue
            key = f"close {p['id']}"
            k = self.state["attempts"].get(key, 0)
            cap = max(cents_up(cnat) + 0.01, cents_up(cmid))
            limit = max(cap if urgent else min(cap, cents_up(cmid) + 0.01 * k), 0.0)
            self.state["attempts"][key] = k + 1
            mids = [l.mid + (l.fair1 - l.fair0) if math.isfinite(l.mid) else l.fair1 for _, l in pairs]
            self._order(now, dict(action="close", position=p["id"], symbol=p["symbol"], expiry=p["expiry"],
                                  kind=p["kind"], legs=p["legs"], qty=p["qty"], limit=limit, width=p["width"],
                                  key=p["key"], reason=reason,
                                  targets=leg_targets(p["legs"], mids, cmid, limit, "close")))
        if self.state.get("day_start_unrealized") is None:
            self.state["day_start_unrealized"] = unreal
        self.state["unrealized"] = unreal

    def _enter(self, books: Dict[str, Book], now: dt.datetime):
        cfg = self.cfg
        n = now.astimezone(NY).time()
        if self.stopped():
            self.say("STOP: no new positions", now)
            return
        if not ny_time(cfg.entry_start) <= n <= ny_time(cfg.entry_end):
            return
        day_pnl = (self.state["realized"] - self.state["fees"] - self.state["day_start"]
                   + self.state.get("unrealized", 0.0) - (self.state.get("day_start_unrealized") or 0.0))
        if day_pnl <= -cfg.daily_loss * cfg.capital:
            self.say(f"the day's loss {day_pnl:+.0f} USD: no new positions today", now)
            return
        cands = [c for b in books.values() for c in b.cands if not c.why]
        cands.sort(key=lambda c: (c.score, c.credit / c.max_loss), reverse=True)
        taken = {(x["symbol"], x["expiry"][:10], x["kind"]) for x in self.open_positions() + self.open_orders()}
        for c in cands:
            per_name = sum(1 for x in self.open_positions() + self.open_orders() if x["symbol"] == c.symbol)
            count = len(self.open_positions()) + len([o for o in self.open_orders() if o["action"] == "open"])
            if self.state["new_today"] >= cfg.max_new_per_day:
                c.decision = "the day's new positions done"
                continue
            if count >= cfg.max_positions:
                c.decision = "positions at the most"
                continue
            if per_name >= cfg.max_per_name:
                c.decision = f"{c.symbol}: positions at the most"
                continue
            if (c.symbol, c.expiry.isoformat()[:10], c.kind) in taken:
                c.decision = "held"
                continue
            k = self.state["attempts"].get(c.key, 0)
            bound = cents_up(max(c.fair1 + cfg.edge_min, c.natural))
            limit = max(round(c.credit, 2) - 0.01 * k, bound)
            if limit > round(c.credit, 2) + 1e-9:
                c.decision = "the bound above the mid"
                continue
            qty, why = self.size(c, limit)
            if not qty:
                c.decision = why
                continue
            self.state["attempts"][c.key] = k + 1
            self.state["new_today"] += 1
            c.qty, c.decision = qty, f"order at {limit:.2f}"
            taken.add((c.symbol, c.expiry.isoformat()[:10], c.kind))
            legs = [[s, l.symbol, l.K, l.call] for s, l in c.legs]
            mids = [l.mid + (l.fair1 - l.fair0) if math.isfinite(l.mid) else l.fair1 for _, l in c.legs]
            self._order(now, dict(action="open", position=None, symbol=c.symbol, expiry=c.expiry.isoformat(),
                                  kind=c.kind, legs=legs, qty=qty, limit=limit, width=c.width, key=c.key,
                                  targets=leg_targets(legs, mids, c.credit, limit, "open"),
                                  reason=(f"edge {c.edge:+.3f}, fair {c.fair1:.3f}, chances: most loss {c.p_max:.0%},"
                                          f" any loss {c.p_loss:.0%}; vrp {c.vrp:.2f}")))

    def _order(self, now: dt.datetime, o: dict):
        o.update(id=self.state["next_id"], placed_utc=now.isoformat(timespec="seconds"), status="open",
                 life_utc=(now + dt.timedelta(minutes=self.cfg.every)).isoformat(timespec="seconds"),
                 label=self.cfg.label)
        self.state["next_id"] += 1
        try:
            self.broker.submit(o)
        except (ap.AlpacaError, OSError) as e:
            self.say(f"order to {o['action']} {o['key']}: refused: {e}", now)
            return
        self.state["orders"].append(o)
        self.say(f"order {o['id']}: {o['action']} {o['kind']} {o['key']} x{o['qty']} at "
                 f"{'a credit' if o['action'] == 'open' else 'a debit'} of {o['limit']:.2f} ({o['reason']})", now)

    def _record(self, books: Dict[str, Book], now: dt.datetime, board: bool):
        rows = []
        t = now.isoformat(timespec="seconds")
        for b in books.values():
            for c in b.cands:
                srcs = sorted({l.source.split(":")[0] for _, l in c.legs})
                rows.append([t, b.chain.now.isoformat(timespec="seconds"), c.symbol, c.expiry.astimezone(NY).date(),
                             c.kind, c.strikes, f"{c.credit:.4f}", f"{c.fair1:.4f}", f"{c.edge:+.4f}",
                             f"{c.natural:.4f}", f"{c.width:g}", f"{c.max_loss:.4f}", f"{c.p_max:.3f}",
                             f"{c.p_loss:.3f}", f"{c.p_full:.3f}", f"{c.vrp:.2f}", f"{c.score:.4f}", "/".join(srcs),
                             c.decision or ("" if not c.why else "out"), "; ".join(c.why), self.cfg.label])
        if rows:
            _append(os.path.join(self.dir, "candidates.csv"), CANDIDATES_HEADER, rows)
        st = self.state
        _append(os.path.join(self.dir, "equity.csv"), EQUITY_HEADER,
                [[t, self.broker.name, f"{st['realized']:.2f}", f"{st['fees']:.2f}", f"{st.get('unrealized', 0.0):.2f}",
                  f"{self.risk():.2f}", len(self.open_positions()), len(self.open_orders()), st["new_today"],
                  f"{self.cfg.capital:.0f}", int(board), "/".join(f"{s}{'*' if b.board else ''}"
                                                                  for s, b in books.items()), self.cfg.label]])

    # ---- views ----
    def status(self) -> str:
        st, cfg = self.state, self.cfg
        L = [f"strategy ({self.broker.name}) in {self.dir}: capital {cfg.capital:,.0f} USD; realized "
             f"{st['realized']:+,.2f}, fees {st['fees']:,.2f}, on paper {st.get('unrealized', 0.0):+,.2f} (at the last "
             f"cycle's marks)",
             f"the most the open positions and orders can lose: {self.risk():,.0f} USD of {cfg.risk_total * cfg.capital:,.0f}"
             f" allowed; {len(self.open_positions())} positions, {len(self.open_orders())} open orders, "
             f"{st['new_today']} new on {st['day'] or '-'}" + ("; STOP: no new positions" if self.stopped() else "")]
        for p in self.open_positions():
            m = p.get("mark")
            L.append(f"  #{p['id']} {p['kind']:6s} {p['key']} x{p['qty']}: credit {p['credit']:.2f}, most loss "
                     f"{(p['width'] - p['credit']) * 100 * p['qty']:.0f} USD"
                     + (f", to close now about {m:.2f} ({(p['credit'] - m) * 100 * p['qty']:+.0f} USD)" if m is not None
                        else ""))
        for o in self.open_orders():
            L.append(f"  order {o['id']}: {o['action']} {o['key']} x{o['qty']} at {o['limit']:.2f} ({o['placed_utc']})")
        return "\n".join(L)

    def report(self) -> str:
        path = os.path.join(self.dir, "trades.csv")
        rows = list(csv.DictReader(open(path))) if os.path.exists(path) else []
        closes = [r for r in rows if r["action"] == "close"]
        pnl = [float(r["pnl"]) for r in closes]
        L = [f"{len([r for r in rows if r['action'] == 'open'])} positions opened, {len(closes)} closed"]
        opened = {r["position"]: r.get("label", "") for r in rows if r["action"] == "open"}
        labels = sorted({r.get("label", "") for r in rows})
        if len(labels) > 1:                          # each version's own: the positions it opened, wherever closed
            for lab in labels:
                mine = [float(r["pnl"]) for r in closes if opened.get(r["position"], r.get("label", "")) == lab]
                L.append(f"  opened under {lab or '-'}: {sum(1 for x in opened.values() if x == lab)}, of them closed "
                         f"{len(mine)}, {sum(mine):+,.2f} USD")
        if pnl:
            win = [x for x in pnl if x > 0]
            L.append(f"closed: {sum(pnl):+,.2f} USD after fees; {len(win)} of {len(pnl)} made money; the best "
                     f"{max(pnl):+,.2f}, the worst {min(pnl):+,.2f}")
            by: Dict[str, List[float]] = {}
            for r in closes:
                by.setdefault(f"{r['symbol']} {r['kind']}", []).append(float(r["pnl"]))
            for k, v in sorted(by.items()):
                L.append(f"  {k:14s} {len(v):3d} closed, {sum(v):+9,.2f} USD")
            reasons: Dict[str, int] = {}
            for r in closes:
                reasons[r["reason"].split(":")[0].split(" (")[0]] = reasons.get(r["reason"].split(":")[0]
                                                                                 .split(" (")[0], 0) + 1
            L.append("closed because: " + "; ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
        return "\n".join(L)


# ---- the models compared -------------------------------------------------------------------------------------------
def leg_stats(b: Book, model: str) -> dict:
    """The traded expiries' legs priced by `model` itself (not left to the desk) against their bid-ask at the
    chain's moment: how many inside, |mark - mid| in cents (median), how many left to the desk."""
    own = [l for l in b.legs.values() if l.expiry in b.window and l.bid and l.ask]
    mine = [l for l in own if l.source == model or (model == "desk" and l.source.startswith("desk"))]
    ins = sum(int(l.bid - 1e-9 <= l.fair0 <= l.ask + 1e-9) for l in mine)
    err = [abs(l.fair0 - l.mid) * 100.0 for l in mine]
    return dict(n=len(mine), inside=ins, med=float(np.median(err)) if err else math.nan, desk=len(own) - len(mine))


def compare_books(results: Dict[str, Dict[str, Book]], models: Sequence[str]) -> str:
    """The models side by side on the same chains (Strategy.scan with each): per underlying their fit to the
    chain, their marks of the strategy's legs against the market's bid-ask, the candidates they pass and the best
    one, the fair credit of the same structures across them; then the totals."""
    syms = list(dict.fromkeys(s for m in models for s in results.get(m, {})))
    L = []
    tot = {m: dict(n=0, inside=0, err=[], passing=0, cands=0, seconds=0.0, desk=0) for m in models}
    best: Dict[str, Dict[str, str]] = {}
    for sym in syms:
        b0 = next(results[m][sym] for m in models if sym in results.get(m, {}))
        L.append(f"{sym}: Cboe's chain at {b0.chain.now.astimezone(NY):%Y-%m-%d %H:%M} New York, the stock "
                 f"{b0.chain.spot:g}; the expiries {', '.join(f'{e.astimezone(NY):%d %b}' for e in b0.window) or 'none'};"
                 f" {len(b0.legs)} legs; events: {'; '.join(e['source'] for e in b0.events) or 'none'}")
        L.append(f"  {'model':7s} {'the fit to the chain':42s} {'legs inside':>11s} {'|mark-mid|':>10s} "
                 f"{'pass':>6s} {'secs':>5s}  the best candidate")
        keyed: Dict[str, Dict[str, Candidate]] = {}
        for m in models:
            b = results.get(m, {}).get(sym)
            if b is None:
                L.append(f"  {m:7s} (no book)")
                continue
            f = b.fit
            if f.get("model") != m:
                fit = f"(not priced by it: {'; '.join(b.notes)[:60]})" if m != "desk" else ""
            elif "rms" in f:
                fit = f"rms {f['rms']:.2f} vol pts vs {'desk' if m == 'lsv' else 'mids'}; {f['inside']}/{f['n']} inside"
            else:
                fit = f"{f['inside']}/{f['n']} quotes inside"
            st = leg_stats(b, m)
            good = sorted((c for c in b.cands if not c.why), key=lambda c: -c.score)
            keyed[m] = {c.key: c for c in b.cands}
            top = good[0] if good else None
            best.setdefault(sym, {})[m] = top.key if top else ""
            t = tot[m]
            t["n"] += st["n"]
            t["inside"] += st["inside"]
            t["err"] += [abs(l.fair0 - l.mid) * 100.0 for l in b.legs.values() if l.expiry in b.window and l.bid
                         and l.ask and (l.source == m or (m == "desk" and l.source.startswith("desk")))]
            t["passing"] += len(good)
            t["cands"] += len(b.cands)
            t["seconds"] += f.get("seconds", 0.0)
            t["desk"] += st["desk"]
            L.append(f"  {m:7s} {fit[:42]:42s} {st['inside']:>4d}/{st['n']:<3d} {'' if not st['n'] else f'{100 * st['inside'] / st['n']:3.0f}%':>4s}"
                     f" {f'{st['med']:.2f} c' if st['n'] else '-':>10s} {len(good):>3d}/{len(b.cands):<3d}"
                     f"{f.get('seconds', 0.0):5.0f}  "
                     + (f"{top.kind} {top.expiry.astimezone(NY):%d %b} {top.strikes}: credit {top.credit:.3f}, fair "
                        f"{top.fair1:.3f}, edge {top.edge:+.3f}; most loss {top.max_loss * 100:.0f} $, P {top.p_max:.0%}; "
                        f"any loss {top.p_loss:.0%}" if top else "none"))
        common = set.intersection(*[set(k) for k in keyed.values()]) if keyed else set()
        if common and len(keyed) > 1:
            spread = sorted((max(keyed[m][k].fair1 for m in keyed) - min(keyed[m][k].fair1 for m in keyed), k)
                            for k in common)
            pm = {m: float(np.median([keyed[m][k].p_max for k in common])) for m in keyed}
            L.append(f"  the same {len(common)} structures: the fair credit across the models differs by "
                     f"{np.median([s for s, _ in spread]) * 100:.1f} c at the median, {spread[-1][0] * 100:.1f} c at "
                     f"most ({spread[-1][1]}); the chance of the most loss (median): "
                     + ", ".join(f"{m} {v:.0%}" for m, v in pm.items()))
        L.append("")
    L.append("All underlyings")
    L.append(f"  {'model':7s} {'legs inside':>15s} {'|mark-mid| median':>18s} {'passing':>9s} {'left to desk':>13s} "
             f"{'secs':>6s}  the best candidate the same as the first model's")
    ref = models[0]
    for m in models:
        t = tot[m]
        same = sum(1 for s in best if best[s].get(m) and best[s].get(m) == best[s].get(ref))
        have = sum(1 for s in best if best[s].get(ref))
        L.append(f"  {m:7s} {t['inside']:>6d}/{t['n']:<5d}{(100 * t['inside'] / t['n']) if t['n'] else 0:3.0f}% "
                 f"{(f'{np.median(t['err']):.2f} c' if t['err'] else '-'):>18s} {t['passing']:>4d}/{t['cands']:<4d} "
                 f"{t['desk']:>13d} {t['seconds']:6.0f}  {same}/{have}")
    for m in models:
        for sym in syms:
            b = results.get(m, {}).get(sym)
            if b is not None and b.fit.get("params"):
                L.append(f"  {m} {sym}: {b.fit['params']}")
    return "\n".join(L) + "\n"
