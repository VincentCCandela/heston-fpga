"""Reference-free checks of a model's prices: properties that every correct set of prices has, whatever the
model and whatever the market did.  Nothing in them is a model or a reference: no closed form, no
Black-Scholes (no implied vols, no vegas, no lognormal anything), no second implementation, no market quotes.
They use only what no-arbitrage alone says, and what the engine says about its own state.

Prices are undiscounted, in units of the forward (options on F_T / F_0; a put becomes a call by put-call
parity, c = p + 1 - K/F, which is itself no more than no-arbitrage), and so is every result.

    rep = chain(T, k, price, call)        # per expiry: log-moneyness ln(K/F), price per unit of the forward,
                                          # call or put
    rep.summary()                         # one line
    rep.problems()                        # what exceeds the tolerance, one line each

Static no-arbitrage, per expiry:
  bounds     max(1 - K/F, 0) <= c <= 1: a call is worth at least its intrinsic value, at most the forward
  monotone   -1 <= dc/dK <= 0 between neighbouring strikes: a call spread is worth between nothing and its width
  convex     every butterfly of three neighbouring strikes is worth nothing or more: no negative density
  parity     a call and a put at the same strike give the same call, where both are priced
Between expiries:
  calendar   at the same K/F, a later expiry's call is worth at least an earlier one's: checked at the earlier
             expiry's strikes, the later one's calls interpolated linearly in K/F.  A chord lies above a convex
             curve, so the interpolation can hide a violation but never makes one that is not there.
Each reports its worst violation (0 if none), in units of the forward, and how many pairs or triples of
quotes violate it by more than the tolerance.

From the engine's own state:
  density(x, m)          a final marginal on its grid (masses m at log-moneyness x = ln(S/F)): its total mass
                         (1: nothing created or lost), its mean forward E[e^x] (1: the martingale), its negative
                         mass (none)
  replicates(values)     a Monte Carlo result repeated with independent seeds: each quantity's standard error,
                         from the spread of the repeats alone
  martingale(mean, se)   a Monte Carlo's E[F_T/F_0] - 1, in its standard errors

numpy only, like everything a service imports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Sequence

import numpy as np


def to_calls(k, price, call) -> np.ndarray:
    """Calls in units of the forward from any mix of calls and puts: c = p + 1 - K/F for a put (parity)."""
    k, price = np.asarray(k, dtype=np.float64), np.asarray(price, dtype=np.float64)
    return np.where(np.asarray(call, dtype=bool), price, price + 1.0 - np.exp(k))


@dataclass
class Worst:
    worst: float = 0.0          # the largest violation (0: none), in units of the forward
    count: int = 0              # violations larger than the tolerance
    checked: int = 0            # pairs, triples or points checked
    where: str = ""             # the worst one: expiry and strike

    def add(self, v: float, tol: float, where: str):
        self.checked += 1
        if v > tol:
            self.count += 1
        if v > self.worst:
            self.worst, self.where = v, where


NAMES = (("bounds", "price bounds"), ("monotone", "call spreads"), ("convex", "butterflies"),
         ("parity", "put-call parity pairs"), ("calendar", "calendar spreads"))


@dataclass
class ChainChecks:
    bounds: Worst = field(default_factory=Worst)
    monotone: Worst = field(default_factory=Worst)
    convex: Worst = field(default_factory=Worst)
    parity: Worst = field(default_factory=Worst)
    calendar: Worst = field(default_factory=Worst)
    expiries: int = 0
    quotes: int = 0
    tol: float = 0.0

    def clean(self) -> bool:
        return not any(getattr(self, n).count for n, _ in NAMES)

    def summary(self) -> str:
        parts = []
        for n, label in NAMES:
            w = getattr(self, n)
            if n == "parity" and not w.checked:
                continue
            parts.append(f"{label} {w.count}/{w.checked}" + (f" (worst {w.worst:.1e} at {w.where})" if w.count else ""))
        return (f"static arbitrage, {self.quotes} quotes in {self.expiries} expiries, violated by more than "
                f"{self.tol:.0e} of the forward: " + "; ".join(parts))

    def problems(self) -> List[str]:
        return [f"{getattr(self, n).count} {label} violated, the worst by {getattr(self, n).worst:.2e} of the "
                f"forward at {getattr(self, n).where}" for n, label in NAMES if getattr(self, n).count]

    def as_dict(self) -> dict:
        return {n: dict(worst=getattr(self, n).worst, count=getattr(self, n).count,
                        checked=getattr(self, n).checked, where=getattr(self, n).where) for n, _ in NAMES}


def chain(T: Sequence[float], k: Sequence[np.ndarray], price: Sequence[np.ndarray], call: Sequence[np.ndarray],
          tol: float = 1e-6, skip: Sequence[int] = ()) -> ChainChecks:
    """The static checks above for a chain: per expiry n, the quotes' k[n] = ln(K/F), price[n] (per unit of the
    forward, undiscounted) and call[n].  Quotes without a price (nan) and the expiries in skip are left out.  A
    violation counts when it is larger than tol (in units of the forward)."""
    rep = ChainChecks(tol=tol)
    curves = []
    for n in range(len(T)):
        if n in skip:
            continue
        kk, pp = np.asarray(k[n], dtype=np.float64), np.asarray(price[n], dtype=np.float64)
        m = np.isfinite(pp) & np.isfinite(kk)
        if not m.any():
            continue
        kk, pp, cc = kk[m], pp[m], np.asarray(call[n], dtype=bool)[m]
        o = np.argsort(kk, kind="stable")
        kk, c = kk[o], to_calls(kk[o], pp[o], cc[o])
        K = np.exp(kk)
        rep.expiries += 1
        rep.quotes += len(kk)
        tag = f"{T[n] * 365:.2f} d"
        for i in range(len(c)):
            rep.bounds.add(max(max(1.0 - K[i], 0.0) - c[i], c[i] - 1.0, 0.0), tol, f"{tag}, k {kk[i]:+.3f}")
        for i in range(len(c) - 1):
            dK = K[i + 1] - K[i]
            if dK <= 0.0:                               # a call and a put at the same strike
                rep.parity.add(abs(c[i + 1] - c[i]), tol, f"{tag}, k {kk[i]:+.3f}")
                continue
            dc = c[i + 1] - c[i]                       # in [-dK, 0] without arbitrage
            rep.monotone.add(max(dc, -dK - dc, 0.0), tol, f"{tag}, k {kk[i]:+.3f}..{kk[i + 1]:+.3f}")
        for i in range(1, len(c) - 1):
            a, b = K[i] - K[i - 1], K[i + 1] - K[i]
            if a <= 0.0 or b <= 0.0:
                continue
            fly = (b * c[i - 1] + a * c[i + 1]) / (a + b) - c[i]      # the butterfly at K[i], >= 0
            rep.convex.add(max(-fly, 0.0), tol, f"{tag}, k {kk[i]:+.3f}")
        u, first = np.unique(K, return_index=True)       # (a strike priced twice: its first price)
        curves.append((float(T[n]), u, c[first], tag))
    curves.sort(key=lambda cv: cv[0])
    for (T1, K1, c1, t1), (T2, K2, c2, t2) in zip(curves, curves[1:]):
        if T2 <= T1 or len(K2) < 2:
            continue
        for x, ce in zip(K1, c1):
            if K2[0] <= x <= K2[-1]:
                rep.calendar.add(max(ce - float(np.interp(x, K2, c2)), 0.0), tol, f"{t1} -> {t2}, k {np.log(x):+.3f}")
    return rep


def density(x: np.ndarray, m: np.ndarray) -> Dict[str, float]:
    """A final marginal: masses m (summing to 1 when nothing is created or lost) at log-moneyness x = ln(S/F)
    (E[e^x] = 1 for a martingale).  mass - 1, forward - 1 (in units of the forward), the negative mass (<= 0)
    and the smallest mass."""
    x, m = np.asarray(x, dtype=np.float64), np.asarray(m, dtype=np.float64)
    return dict(mass=float(m.sum()) - 1.0, forward=float((m * np.exp(x)).sum()) - 1.0,
                negative=float(m[m < 0].sum()), min=float(m.min()))


def replicates(values) -> Dict[str, np.ndarray]:
    """values: (R, ...) the same quantities from R >= 2 runs with independent seeds and as many paths each.
    mean, and se: the standard error of one run's value (the repeats' sample standard deviation), from the
    spread of the repeats alone."""
    v = np.asarray(values, dtype=np.float64)
    if v.shape[0] < 2:
        raise ValueError("replicates needs at least two runs")
    return dict(mean=v.mean(axis=0), se=v.std(axis=0, ddof=1))


def martingale(mean, se) -> np.ndarray:
    """E[F_T/F_0] - 1 in standard errors (0 for a martingale, within a few)."""
    mean, se = np.asarray(mean, dtype=np.float64), np.asarray(se, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        return (mean - 1.0) / se
