"""The desk surface as the LSV engine sees it, with numpy only.

    surf = smiles.load("lsv/data/surface_btc_2026-10-11.json")   # what lsv/host/export_surface.py wrote
    surf.w(n, k), surf.w_derivs(n, k)        # expiry n's total implied variance and its first two k-derivatives
    sl = surf.slices(x)                      # every expiry's w, w', w'' at the nodes x (k = x)
    sl.local_var(t)                          # Dupire's local variance at those nodes at time t

The surface is host/hestonfpga/surface.py's: per expiry a raw SVI slice plus a
cubic B-spline correction, total implied variance w(k) with k = ln(K/F_T),
F_T the expiry's own forward. Between two expiries w is linear in T at a
fixed k, before the first expiry it is that expiry's w scaled by T/T_1 (a
constant implied vol), which is what Surface.w_at does. This file evaluates
the same functions without scipy (the B-spline by the Cox-de Boor recursion),
so the engine's models and tests do not need it; export_surface.py checks
that both give the same numbers.

Dupire's local variance in these coordinates (Gatheral):

    sigma_loc^2(k, T) = w_T / g,   g = (1 - k w'/(2w))^2 - (w'^2/4)(1/w + 1/4) + w''/2

w_T >= 0 is the calendar condition and g >= 0 the butterfly condition; the
desk surface keeps both (g >= 1e-3 on its slices).  With w linear in T
between expiries, w_T is constant there and sigma_loc^2 jumps at an expiry.

Prices are normalised by the forward: a call is E[(X - e^k)^+], X = F_T/F_0
with E[X] = 1.
"""
from __future__ import annotations

import json
import math
import dataclasses
from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np


# ---- Black, normalised by the forward ----------------------------------------------------------------

_erfc = np.frompyfunc(math.erfc, 1, 1)


def norm_cdf(x):
    return 0.5 * np.asarray(_erfc(-np.asarray(x, dtype=float) / math.sqrt(2.0)), dtype=float)


def black(k, w, call):
    """Normalised undiscounted Black price of a call (call True) or put at k = ln(K/F), total variance w."""
    k = np.asarray(k, dtype=float)
    w = np.asarray(w, dtype=float)
    s = np.sqrt(np.maximum(w, 1e-300))
    d1 = -k / s + 0.5 * s
    d2 = d1 - s
    c = norm_cdf(d1) - np.exp(k) * norm_cdf(d2)
    c = np.where(w > 0.0, c, np.maximum(1.0 - np.exp(k), 0.0))
    return np.where(call, c, c - 1.0 + np.exp(k))


def implied_vol(p, k, T, call, iters: int = 100):
    """Black implied vol of normalised prices p (vectorised bisection on the total variance); nan outside
    the no-arbitrage range."""
    p, k, call = np.broadcast_arrays(np.asarray(p, dtype=float), np.asarray(k, dtype=float),
                                     np.asarray(call, dtype=bool))
    lo_p = np.where(call, np.maximum(1.0 - np.exp(k), 0.0), np.maximum(np.exp(k) - 1.0, 0.0))
    hi_p = np.where(call, 1.0, np.exp(k))
    ok = (p > lo_p) & (p < hi_p)
    lo = np.zeros(p.shape)
    hi = np.full(p.shape, 16.0)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        below = black(k, mid, call) < p
        lo = np.where(below, mid, lo)
        hi = np.where(below, hi, mid)
    return np.where(ok, np.sqrt(0.5 * (lo + hi) / T), np.nan)


# ---- the smiles --------------------------------------------------------------------------------------
BUMP_FIT_K = 3.5                # a vol bump is refitted over |k| <= this ...
BUMP_WEIGHT_SD = 5.0            # ... weighted exp(-(k / (this * the ATM sd))^2 / 2) ...
BUMP_WEIGHT_FLOOR = 1e-3        # ... plus this

def _rawsvi(a, b, rho, m, sig, k):
    """Raw SVI total variance and its first two k-derivatives."""
    y = k - m
    d = np.sqrt(y * y + sig * sig)
    return a + b * (rho * y + d), b * (rho + y / d), b * sig * sig / d ** 3


def _padded(t):
    """surface._padded: three more knots on either side."""
    d = t[1] - t[0]
    e = t[-1] - t[-2]
    return np.concatenate([t[0] - d * np.arange(3, 0, -1), t, t[-1] + e * np.arange(1, 4)])


def _bspline(tp, c, x, nu):
    """Cubic spline with knots tp and coefficients c (len(tp) - 4 of them), or its nu-th derivative, at x;
    zero outside [tp[3], tp[-4]] (scipy's BSpline with extrapolate=False, nan set to zero)."""
    B = _bspline_basis(tp, x, nu)
    return B[:, :len(c)] @ c


def _bspline_basis(tp, x, nu):
    """Every cubic B-spline of the knots tp (or its nu-th derivative) at x: [len(x), len(tp) - 4], zero rows
    outside [tp[3], tp[-4]]."""
    x = np.asarray(x, dtype=float)
    n = len(tp) - 1
    # degree-0 bases
    B = ((tp[None, :-1] <= x[:, None]) & (x[:, None] < tp[None, 1:])).astype(float)    # [nx, n]
    last = x == tp[-4]                                     # the closed right end of the base interval
    if last.any():
        B[last] = 0.0
        B[last, len(tp) - 5] = 1.0
    for p in range(1, 4 - nu):
        left = (x[:, None] - tp[None, :n - p]) / (tp[None, p:n] - tp[None, :n - p])
        right = (tp[None, p + 1:n + 1] - x[:, None]) / (tp[None, p + 1:n + 1] - tp[None, 1:n - p + 1])
        B = left * B[:, :n - p] + right * B[:, 1:n - p + 1]
    # derivatives: B'_{i,p} = p (B_{i,p-1} / (t_{i+p} - t_i) - B_{i+1,p-1} / (t_{i+p+1} - t_{i+1}))
    for p in range(4 - nu, 4):
        m = n - p
        a = p / (tp[p:p + m] - tp[:m])
        b = p / (tp[p + 1:p + 1 + m] - tp[1:1 + m])
        Bn = np.zeros((len(x), m))
        Bn += B[:, :m] * a[None, :]
        Bn -= B[:, 1:m + 1] * b[None, :]
        B = Bn
    inside = (x >= tp[3]) & (x <= tp[-4])
    return np.where(inside[:, None], B[:, :len(tp) - 4], 0.0)


@dataclass
class Smile:
    T: float                      # years from the surface's time
    forward: float
    svi: np.ndarray               # raw SVI a, b, rho, m, sigma
    knots: np.ndarray             # of the correction
    coef: np.ndarray
    expiry: str = ""

    def __post_init__(self):
        self.svi = np.asarray(self.svi, dtype=float)
        self.knots = np.asarray(self.knots, dtype=float)
        self.coef = np.asarray(self.coef, dtype=float)
        self._tp = _padded(self.knots)
        self._c = np.concatenate([np.zeros(3), self.coef, np.zeros(3)])

    def w_derivs(self, k):
        k = np.atleast_1d(np.asarray(k, dtype=float))
        w, w1, w2 = _rawsvi(*self.svi, k)
        return (w + _bspline(self._tp, self._c, k, 0), w1 + _bspline(self._tp, self._c, k, 1),
                w2 + _bspline(self._tp, self._c, k, 2))

    def w(self, k):
        return self.w_derivs(k)[0]

    def shifted(self, delta: float) -> "Smile":
        """This smile moved by delta in k, exactly: w'(k) = w(k + delta) (SVI's m and the correction's knots move by
        -delta), and the forward times e^delta.  With every forward moved so, each strike keeps its implied vol: the
        smile after a move of the spot by e^delta, sticky strike."""
        a, b, rho, m, sig = (float(v) for v in self.svi)
        return Smile(T=self.T, forward=self.forward * math.exp(delta), svi=np.array([a, b, rho, m - delta, sig]),
                     knots=self.knots - delta, coef=self.coef.copy(), expiry=self.expiry)

    def basis(self, k, nu: int = 0) -> np.ndarray:
        """The correction's B-spline basis (its free coefficients) or its nu-th derivative at k: [len(k), ncoef]."""
        k = np.atleast_1d(np.asarray(k, dtype=float))
        return _bspline_basis(self._tp, k, nu)[:, 3:3 + len(self.coef)]

    def vol_bumped(self, eps: float, cap=None) -> "Smile":
        """This smile with its implied vol raised by eps at every k (eps = 0.01: one vol point), w + 2 eps sqrt(w T)
        + eps^2 T.  The SVI part stays and the bump goes into the correction, refitted on its own knots by least
        squares over |k| <= BUMP_FIT_K (the grids reach 3), weighted to the density (BUMP_WEIGHT_SD of the ATM
        standard deviation, a floor beyond): within four of those standard deviations it is eps to about 2 % of
        eps (check_bumps); far out in the wings of the long expiries, where the knots are a unit of k apart, it is
        rougher.  cap: a function of k bounding the bump (Surface.vol_bumped: half the calendar spread to the next
        expiry, where that one is not bumped too)."""
        sd = math.sqrt(max(float(self.w(np.array([0.0]))[0]), 1e-12))
        k = np.linspace(-BUMP_FIT_K, BUMP_FIT_K, 7001)
        target = 2.0 * eps * np.sqrt(np.maximum(self.w(k), 0.0) * self.T) + eps * eps * self.T
        if cap is not None:
            target = np.minimum(target, cap(k))
        wt = np.sqrt(np.exp(-0.5 * (k / (BUMP_WEIGHT_SD * sd)) ** 2) + BUMP_WEIGHT_FLOOR)
        dc = np.linalg.lstsq(self.basis(k) * wt[:, None], target * wt, rcond=None)[0]
        return Smile(T=self.T, forward=self.forward, svi=self.svi.copy(), knots=self.knots.copy(), coef=self.coef + dc,
                     expiry=self.expiry)

    def pieces(self, lo: float, hi: float):
        """The correction as cubic pieces on its knot intervals that meet [lo, hi]: rows (t_j, s0, s1, s2, s3)
        with correction(x) = s0 + s1 u + s2 u^2 + s3 u^3, u = x - t_j, for t_j <= x < t_(j+1) (empty intervals
        left out).  The Taylor coefficients at each interval's left knot."""
        t = self.knots
        j = np.array([k for k in range(len(t) - 1) if t[k + 1] > t[k] and t[k + 1] > lo and t[k] <= hi])
        x0 = t[j]
        d = [_bspline(self._tp, self._c, x0, nu) for nu in range(4)]
        return np.stack([x0, d[0], d[1], d[2] / 2.0, d[3] / 6.0], axis=1)


@dataclass
class Quote:
    n: int                        # expiry index
    k: float                      # ln(K/F_T)
    call: bool
    bid_iv: float                 # nan: no bid
    ask_iv: float
    name: str = ""


@dataclass
class Surface:
    now: str
    smiles: List[Smile]
    quotes: List[Quote]
    source: str = ""

    @property
    def T(self) -> np.ndarray:
        return np.array([s.T for s in self.smiles])

    def after(self, first: int) -> "Surface":
        """The surface without its first `first` expiries (quotes renumbered): what a march that starts at
        expiry `first` sees (lsv_float.March.first)."""
        if first == 0:
            return self
        return Surface(now=self.now, smiles=self.smiles[first:],
                       quotes=[dataclasses.replace(q, n=q.n - first) for q in self.quotes if q.n >= first],
                       source=self.source)

    def w_derivs(self, n: int, k):
        return self.smiles[n].w_derivs(k)

    def shifted(self, delta: float) -> "Surface":
        """The surface after the spot moved by e^delta, each strike keeping its implied vol (sticky strike): every
        smile moved by delta in k and every forward by e^delta (Smile.shifted); the quotes keep their strikes, so
        their k moves by -delta."""
        return Surface(now=self.now, smiles=[s.shifted(delta) for s in self.smiles],
                       quotes=[dataclasses.replace(q, k=q.k - delta) for q in self.quotes], source=self.source)

    def vol_bumped(self, eps: float, which: Optional[Sequence[int]] = None) -> "Surface":
        """The expiries `which` (None: all) with their implied vols raised by eps (Smile.vol_bumped).  Where the next
        expiry is not bumped too, the bump stays within half the calendar spread to it, so the bumped surface
        keeps its calendar order (far out in a wing two expiries can lie within less than a vol point)."""
        sel = set(range(len(self.smiles))) if which is None else set(int(n) for n in which)
        out = []
        for n, s in enumerate(self.smiles):
            if n not in sel:
                out.append(s)
                continue
            cap = None
            if n + 1 < len(self.smiles) and n + 1 not in sel:
                nxt = self.smiles[n + 1]
                cap = (lambda k, s=s, nxt=nxt: 0.5 * np.maximum(nxt.w(k) - s.w(k), 0.0))
            out.append(s.vol_bumped(eps, cap))
        return Surface(now=self.now, smiles=out, quotes=list(self.quotes), source=self.source)

    def w(self, n: int, k):
        return self.smiles[n].w(k)

    def iv(self, n: int, k):
        return np.sqrt(np.maximum(self.w(n, k), 0.0) / self.smiles[n].T)

    def slices(self, x) -> "Slices":
        x = np.asarray(x, dtype=float)
        W, W1, W2 = (np.array(a) for a in zip(*[s.w_derivs(x) for s in self.smiles]))
        return Slices(self.T, x, W, W1, W2)


@dataclass
class Slices:
    """Every expiry's w, w', w'' at the nodes x (k = x)."""
    T: np.ndarray                 # [n]
    x: np.ndarray                 # [NX]
    W: np.ndarray                 # [n, NX]
    W1: np.ndarray
    W2: np.ndarray

    def at(self, t: float):
        """w, w', w'' and w_T at time t (linear in t between expiries, from w = 0 at t = 0, constant
        implied vol beyond the last expiry)."""
        T = self.T
        if t >= T[-1]:
            a = t / T[-1]
            return a * self.W[-1], a * self.W1[-1], a * self.W2[-1], self.W[-1] / T[-1]
        n = int(np.searchsorted(T, t, side="right"))          # T[n-1] <= t < T[n]
        T0 = T[n - 1] if n > 0 else 0.0
        z = np.zeros_like(self.x)
        W0, W10, W20 = (self.W[n - 1], self.W1[n - 1], self.W2[n - 1]) if n > 0 else (z, z, z)
        a = (t - T0) / (T[n] - T0)
        return ((1.0 - a) * W0 + a * self.W[n], (1.0 - a) * W10 + a * self.W1[n], (1.0 - a) * W20 + a * self.W2[n],
                (self.W[n] - W0) / (T[n] - T0))

    def local_var(self, t: float, g_floor: float = 1e-4, cap: float = 400.0) -> np.ndarray:
        """Dupire's local variance at the nodes at time t (t > 0)."""
        w, w1, w2, wT = self.at(t)
        k = self.x
        ws = np.maximum(w, 1e-12)
        u = 1.0 - k * w1 / (2.0 * ws)
        g = u * u - w1 * w1 / 4.0 * (1.0 / ws + 0.25) + w2 / 2.0
        return np.clip(np.maximum(wT, 0.0) / np.maximum(g, g_floor), 0.0, cap)


def check_bumps(surf: Surface, delta: float = 0.01, eps: float = 0.01, z: float = 4.0):
    """(the largest |w'(k - delta) - w(k)| of the shifted smiles, the largest |iv' - iv - eps| of the vol-bumped ones
    within z ATM standard deviations, in units of eps): how exactly Surface.shifted and Surface.vol_bumped do
    what they say."""
    k = np.linspace(-3.0, 3.0, 6001)
    sh, vb = 0.0, 0.0
    for s in surf.smiles:
        sh = max(sh, float(np.abs(s.shifted(delta).w(k - delta) - s.w(k)).max()))
        sd = math.sqrt(max(float(s.w(np.array([0.0]))[0]), 1e-12))
        kz = np.linspace(-z * sd, z * sd, 801)
        iv = np.sqrt(np.maximum(s.w(kz), 0.0) / s.T)
        ivb = np.sqrt(np.maximum(s.vol_bumped(eps).w(kz), 0.0) / s.T)
        vb = max(vb, float(np.abs(ivb - iv - eps).max()) / eps)
    return sh, vb


def load(path: str) -> Surface:
    with open(path) as f:
        d = json.load(f)
    sm = [Smile(T=s["T"], forward=s["forward"], svi=s["svi"], knots=s["knots"], coef=s["coef"],
                expiry=s.get("expiry", "")) for s in d["smiles"]]
    qs = [Quote(n=q["n"], k=q["k"], call=bool(q["call"]),
                bid_iv=float("nan") if q.get("bid_iv") is None else q["bid_iv"],
                ask_iv=float("nan") if q.get("ask_iv") is None else q["ask_iv"], name=q.get("name", ""))
          for q in d.get("quotes", [])]
    return Surface(now=d.get("now", ""), smiles=sm, quotes=qs, source=d.get("source", ""))


def dump(surf: Surface, path: str):
    d = dict(now=surf.now, source=surf.source,
             smiles=[dict(expiry=s.expiry, T=s.T, forward=s.forward, svi=[float(v) for v in s.svi],
                          knots=[float(v) for v in s.knots], coef=[float(v) for v in s.coef]) for s in surf.smiles],
             quotes=[dict(n=q.n, k=q.k, call=q.call, name=q.name,
                          bid_iv=None if not math.isfinite(q.bid_iv) else q.bid_iv,
                          ask_iv=None if not math.isfinite(q.ask_iv) else q.ask_iv) for q in surf.quotes])
    with open(path, "w") as f:
        json.dump(d, f, indent=1)
