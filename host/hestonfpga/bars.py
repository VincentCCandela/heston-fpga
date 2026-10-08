"""Ticks -> observations for the particle filter.

The filter wants a log-return r over a time span dt (in years); dt may
differ from one observation to the next.  Two ways to get there:

TickBuilder   every trade is an observation the moment it arrives: the
              return since the last observation, over the time since then.
              Nothing waits for a clock.  Trades closer together than
              min_dt_s are folded into the next observation: at spacings far
              below a tenth of a second the price mostly hops between bid and
              ask, and the filter would take that for volatility.

BarBuilder    bars of fixed length.  A bar is only known to be complete
              when a trade of a later bar arrives, so observations come up to
              a bar late.  A bar with no trade carries no information about
              the price and is merged into the next one that has a trade,
              whose dt grows accordingly.  (Fed as "return exactly zero", an
              empty bar would tell the filter that variance collapsed.)
"""
from __future__ import annotations

import math
from typing import Iterable, Iterator, List, Optional, Tuple

YEAR_SECONDS = 365.0 * 86400.0


class TickBuilder:
    """Feed trades in time order; get [(t, r, dt_years)] - at most one - per trade.

        tb = TickBuilder(min_dt_s=0.2)
        for t, price in trades:
            for t_obs, r, dt in tb.add(t, price):       # available before the next trade is looked at
                ...
    """
    def __init__(self, min_dt_s: float = 0.2, max_gap_s: float = 3600.0):
        self.min_dt = max(float(min_dt_s), 1e-6)     # never zero: an observation needs a time span
        self.max_gap = float(max_gap_s)
        self.ref_price: Optional[float] = None       # price and time of the last observation
        self.ref_time: Optional[float] = None
        self.trades = 0
        self.bars = 0

    def add(self, t: float, price: float) -> List[Tuple[float, float, float]]:
        if price <= 0.0:
            return []
        self.trades += 1
        if self.ref_time is None:                    # very first trade: reference point only
            self.ref_price, self.ref_time = price, t
            return []
        dt = t - self.ref_time
        if dt < self.min_dt:                         # too soon (or out of order): the next observation covers it
            return []
        out = []
        if dt <= self.max_gap:                       # after a long outage the return is not an observation
            out.append((t, math.log(price / self.ref_price), dt / YEAR_SECONDS))
            self.bars += 1
        self.ref_price, self.ref_time = price, t
        return out

    def flush(self) -> List[Tuple[float, float, float]]:
        return []


class BarBuilder:
    """Feed trades in time order; get (t_end, r, dt_years) per finished bar.

        bb = BarBuilder(period_s=1.0)
        for t, price in trades:
            for t_end, r, dt in bb.add(t, price):
                ...
    """
    def __init__(self, period_s: float = 1.0, max_gap_s: float = 3600.0):
        self.period = float(period_s)
        self.max_gap = float(max_gap_s)
        self.bar_end: Optional[float] = None     # end of the bar being filled
        self.last_price: Optional[float] = None  # last trade seen
        self.ref_price: Optional[float] = None   # close of the last emitted bar
        self.ref_time: Optional[float] = None
        self.dirty = False                       # the bar being filled has a trade
        self.trades = 0
        self.bars = 0

    def add(self, t: float, price: float) -> List[Tuple[float, float, float]]:
        out: List[Tuple[float, float, float]] = []
        if price <= 0.0:
            return out
        self.trades += 1
        if self.bar_end is None:                 # very first trade: reference point only
            self.bar_end = (math.floor(t / self.period) + 1) * self.period
            self.ref_price, self.ref_time = price, t
            self.last_price = price
            return out
        if t >= self.bar_end:
            if self.dirty:
                out += self._close()
            # jump over empty bars
            self.bar_end = (math.floor(t / self.period) + 1) * self.period
        self.last_price = price
        self.dirty = True
        return out

    def flush(self) -> List[Tuple[float, float, float]]:
        """Close the bar being filled (end of a replay)."""
        return self._close() if self.dirty else []

    def _close(self) -> List[Tuple[float, float, float]]:
        t_end = self.bar_end
        dt = t_end - self.ref_time
        self.dirty = False
        out = []
        if 0.0 < dt <= self.max_gap:
            out.append((t_end, math.log(self.last_price / self.ref_price), dt / YEAR_SECONDS))
            self.bars += 1
        # after a long outage the return is not an observation of the diffusion: drop it
        self.ref_price, self.ref_time = self.last_price, t_end
        return out


def observations_from_bars(times_s: Iterable[float], closes: Iterable[float], period_s: float,
                           merge_flat: bool = True) -> Tuple[List[float], List[float], List[float]]:
    """Bar closes -> (t_end, r, dt_years) lists.  `times_s` are bar start times.
    With merge_flat a bar whose close equals the previous close is treated as
    a bar without trades."""
    t_out: List[float] = []
    r_out: List[float] = []
    dt_out: List[float] = []
    ref_p = ref_t = None
    for t, c in zip(times_s, closes):
        t_end = t + period_s
        if ref_p is None:
            ref_p, ref_t = c, t_end
            continue
        if merge_flat and c == ref_p:
            continue
        t_out.append(t_end)
        r_out.append(math.log(c / ref_p))
        dt_out.append((t_end - ref_t) / YEAR_SECONDS)
        ref_p, ref_t = c, t_end
    return t_out, r_out, dt_out


def builder(period_s: float, min_dt_s: float = 0.2):
    """period_s > 0: bars of that length; 0: every trade (at least min_dt_s apart)."""
    return BarBuilder(period_s) if period_s > 0.0 else TickBuilder(min_dt_s)


def trades_to_observations(trades: Iterable[Tuple[float, float]], period_s: float,
                           min_dt_s: float = 0.2) -> Iterator[Tuple[float, float, float]]:
    """Convenience wrapper for a finite, time-ordered trade list."""
    bb = builder(period_s, min_dt_s)
    for t, p in trades:
        yield from bb.add(t, p)
    yield from bb.flush()
