"""A desk's vanilla surface: arbitrage-free smiles for every expiry, fitted to
the bid-ask band of every quote.

    surf = surface.fit(rows, now)          # market.OptionRow list, the chain's common time
    surf.iv(expiry, strike)                # implied vol (a fraction) of a listed expiry
    surf.iv_at(T, k)                       # ... at any time to expiry T, k = ln(K/F_T) (interpolated in time)
    surf.price(row)                        # in the chain's quote unit (Deribit: the underlying)
    surf.quality(rows)                     # how it sits against the order book, and how Deribit's mark does
    surf.arbitrage()                       # what the static-arbitrage checks found
    surface.fit(rows2, now2, prev=surf)    # the next snapshot, started from this one

This is the marking layer: the prices a desk quotes and books vanillas at.
The FPGA's models (Heston, Bates, rough Bergomi) are the dynamics; they are
calibrated to the same quotes and priced next to it (host/price.py).  It runs
on the computer: it is a few small least-squares problems, and the Bates
bitstream has no multiplier left.

Total implied variance w(k) = sigma^2 T as a function of k = ln(K/F), for the
expiry i:

    w_i(k) = SVI(k; a_i, b_i, rho_i, m_i, sigma_i) + B_i(k) c_i

The backbone is a raw SVI slice per expiry (Gatheral), all fitted together: the
slopes of the wings far out, b (1 + rho) and b (1 - rho), are non-decreasing
from one expiry to the next and at most 2 (Lee), so the tails, where nobody
quotes, are in calendar order and their densities positive; at finite k the
slices are held apart.  It starts from an eSSVI fit (Hendriks and Martini,
whose slices are SVI slices), itself started from SSVI (Gatheral and
Jacquier).  Each expiry has its own skew and wings: where quotes are missing,
at the end of a smile or between two, the backbone has that expiry's shape,
which is what marks of the strikes nobody quotes rest on.

B_i(k) c_i is a cubic B-spline correction for expiry i, with a knot at every
quoted strike and steps growing by TAIL_GROWTH beyond them, out to |k| =
K_CHECK, where it vanishes.  It makes each smile follow its quotes.  Its
curvature (integrated over k in units of the smile's own width) and its size
(more so the further from the quotes) are penalised, so beyond its last quote
a smile carries on smoothly.  Where the corrections reach, the arbitrage
conditions are penalties:
  - butterflies: Gatheral's density condition g(k) >= 0;
  - calendar spreads: w non-decreasing from one expiry to the next at every k.

The quotes: the out-of-the-money option of every strike, and the in-the-money
one, its bid and ask turned into the out-of-the-money option's by put-call
parity - a second bid-ask for the same implied vol, as tight as the first near
the money.  Each is measured against its own spread: with h its half-spread in
vol (at least H_FLOOR), z = (iv - mid)/h and, LAM_OUT times heavier, the
distance outside the band (bid..ask, BAND_MARGIN half-spreads inside) over h,
each costing log(1 + z^2) - quadratic while small, slowly growing when large,
so one wrong quote cannot pull a smile far.  A quote with no bid has only its
ask as a bound.  An expiry without a single bid (an expiring day's options on
a cheap stock: bid at nothing, offered at a cent) takes its level at the money
from the exchange's marks, else from the expiries with two-sided quotes around
it, as w_at interpolates; at most its lowest ask (_anchors).  The weights were
chosen by cross-validation: the fit is judged by how it marks quotes it was
not given (every fourth strike held out in turn, put and call), not only by
the ones it was.

The fit: the backbone to all quotes; each expiry's correction alone, from a
robust start (reweighted least squares in which every quote counts the same,
whatever its spread); any two neighbours that still cross, solved together;
each expiry once more against its neighbours; then a quote still more than
OUTLIER half-spreads outside its spread is left out (the worst first, one at a
time) and the fit redone.  The penalties are always enforced on a coarse grid,
and on a fine grid at the points that come close to their bound (added to
until the fine grid shows no violation).  From a previous surface the same
expiries start where they were, against their neighbours from the start.
arbitrage() checks the result on every point of the fine grid, independently
of the penalties: g, the calendar steps of w, and the normalised call prices
themselves (decreasing and convex in the strike, non-decreasing in the expiry
at a fixed k).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import math
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import numpy as np
from scipy.interpolate import BSpline
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.special import expit, ndtr

from .market import YEAR_SECONDS, OptionRow

H_FLOOR = 0.002                 # a half-spread below 0.2 vol point counts as 0.2
LAM_OUT = 30.0                  # weight of the distance outside bid..ask, against the distance from the mid ...
LAM_MID = 1.0                   # ... which has this weight
BAND_MARGIN = 0.02              # the band the fit aims for is this much of a half-spread inside the bid and the ask
LAM_CURV = 10.0                 # the correction's curvature, integrated over k, in units of the smile's width
LAM_RIDGE = 0.01                # the correction's size, in units of w at the money ...
LAM_DECAY = 0.1                 # ... more so with the square of the distance from the quotes (in quoted spans)
PEN = 100.0                     # weight of an arbitrage penalty
G_MARGIN = 1e-3                 # g is held at or above this ...
G_NEAR = 0.25                   # ... and at or above this within Z_NEAR of the smile's width (L) from the money: there a
Z_NEAR = 1.0                    # hole in the density is noise between neighbouring mids followed too closely; it makes
                                # Dupire's local vol spike (the LSV engine could not march it: lsv/docs/design.md 11)
CAL_MARGIN = 1e-3               # adjacent expiries are held this far apart (times the shorter one's w at the money)
NEAR = 10.0                     # a constraint within NEAR margins of its bound is carried in the problem
K_CHECK = 6.0                   # the arbitrage checks cover |k| <= K_CHECK (strikes 0.0025 to 400 times the forward)
MAX_KNOTS = 24                  # knots at the quoted strikes: at most this many
COARSE_KNOT = 0.05              # beyond the quotes, the first knot step is at least this ...
TAIL_GROWTH = 1.5               # ... and each next one this much longer, out to +-K_CHECK
MAX_ROUNDS = 6                  # of carrying more constraints and solving again
OUTLIER = 3.0                   # a quote still this many half-spreads outside its spread is left out, and the fit redone
MAX_OUTLIERS = 5                # rounds of that (one quote per expiry each)
BB_H = 0.005                    # the backbone's fit counts a half-spread below 0.5 vol point as 0.5
ITM_QUOTES = True               # fit the in-the-money quotes too (by parity), not only the out-of-the-money ones
BB_ESSVI = True                 # start the backbone from an eSSVI fit (else from the SSVI fit)
BB_NFEV = 100                   # the backbone fit's budget ...
BB_FTOL = 1e-6                  # ... and tolerance (it is the base; the corrections finish the job)
BB_RHO_STEP = 0.3               # the backbone's skew from one expiry to the next: a step this big costs as much as a quote
# How far a mark can be trusted where the option itself is not quoted: the rms distance from the mid, in vol points,
# that the surface showed on quotes it was not given (every fourth strike, the outermost two strikes, a whole expiry
# hidden in turn; three whole chains, README "Desk-ready marks").  A quoted option's mark is inside its own spread.
UNCERTAINTY = {"between quotes": 0.34, "beyond the quotes": 0.93, "between expiries": 1.06}
BB_PSI_STEP = 0.5               # ... and the same for log(psi / sqrt(theta))
BB_TERM = 0.01                  # an expiry without a two-sided quote: its vol at the money this far from where the
                                # two-sided expiries put it (_anchors) costs as much as a quote



MIN_DAYS = 15.0 / 1440.0        # the shortest expiry marked: 15 minutes (the expiring day's options too; under that
                                # an option is marked before the first smile, at its implied vol: w_at)

def _grid(*parts):
    """Sorted union of linspaces, without points closer than 1e-9."""
    x = np.sort(np.concatenate([np.linspace(*a) for a in parts]))
    return x[np.concatenate([[True], np.diff(x) > 1e-9])]


_KF = _grid((-K_CHECK, K_CHECK, 12001), (-0.6, 0.6, 6001))                # where the constraints are watched and checked
_KC = _grid((-K_CHECK, -0.6, 55), (-0.6, 0.6, 121), (0.6, K_CHECK, 55))   # where they are always enforced


# ---- Black, normalised: prices in units of the forward, k = ln(K/F) ------------------------------------

def otm_price(w, k):
    """Out-of-the-money price (call above the forward, put at or below) for total variance w."""
    s = np.sqrt(np.maximum(w, 1e-300))
    d1 = -k / s + 0.5 * s
    d2 = d1 - s
    return np.where(k > 0, ndtr(d1) - np.exp(k) * ndtr(d2), np.exp(k) * ndtr(-d2) - ndtr(-d1))


def call_price(w, k):
    s = np.sqrt(np.maximum(w, 1e-300))
    d1 = -k / s + 0.5 * s
    return ndtr(d1) - np.exp(k) * ndtr(d1 - s)


def implied_w(p, k, iters=90):
    """Total variance of out-of-the-money prices p at k (bisection, vectorised); nan where p has none."""
    p, k = np.broadcast_arrays(np.asarray(p, dtype=float), np.asarray(k, dtype=float))
    lo = np.full(p.shape, 1e-14)
    hi = np.full(p.shape, 25.0)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        below = otm_price(mid, k) < p
        lo = np.where(below, mid, lo)
        hi = np.where(below, hi, mid)
    w = 0.5 * (lo + hi)
    cap = np.where(k > 0, 1.0, np.exp(k))                     # an OTM call is worth less than F, a put less than K
    return np.where((p > 0) & (p < cap) & (w > 2e-14) & (w < 24.9), w, np.nan)


def _robust(z):
    """The residual that makes the cost of z log(1 + z^2) instead of z^2 (quadratic for small z, slowly
    growing for large ones: one wrong quote cannot pull the smile far), and its derivative in z."""
    z = np.asarray(z, dtype=float)
    z2 = z * z
    l = np.log1p(z2)
    small = z2 < 1e-8
    f = np.where(small, 1.0 - 0.25 * z2, np.sqrt(l / np.where(small, 1.0, z2)))          # sqrt(log1p(z^2)) / |z|
    r = z * f
    d = np.where(small, 1.0 - 0.75 * z2, 1.0 / ((1.0 + z2) * np.where(small, 1.0, f)))      # dr/dz
    return r, d


def _g(x, w, w1, w2):
    """Gatheral's g (the density is non-negative where g >= 0) and its derivatives in w and w1 (in w2: 1/2)."""
    ws = np.maximum(w, 1e-14)
    u = 1.0 - x * w1 / (2.0 * ws)
    g = u * u - w1 * w1 / 4.0 * (1.0 / ws + 0.25) + w2 / 2.0
    gw = u * x * w1 / ws ** 2 + w1 * w1 / (4.0 * ws ** 2)
    gw1 = -u * x / ws - w1 / 2.0 * (1.0 / ws + 0.25)
    return g, gw, gw1


# ---- the backbone ---------------------------------------------------------------------------------------

def _phi(theta, eta, gamma):
    return eta * theta ** (-gamma) * (1.0 + theta) ** (gamma - 1.0)


def _ssvi(theta, rho, phi, k):
    """SSVI total variance and its first two k-derivatives."""
    z = phi * k + rho
    R = np.sqrt(z * z + 1.0 - rho * rho)
    return (0.5 * theta * (1.0 + rho * phi * k + R), 0.5 * theta * (rho * phi + phi * z / R),
            0.5 * theta * phi * phi * (1.0 - rho * rho) / R ** 3)


def _rawsvi(a, b, rho, m, sig, k):
    """Raw SVI total variance a + b (rho (k - m) + sqrt((k - m)^2 + sig^2)) and its first two k-derivatives."""
    y = k - m
    d = np.sqrt(y * y + sig * sig)
    return a + b * (rho * y + d), b * (rho + y / d), b * sig * sig / d ** 3


@dataclass
class Backbone:
    """One raw SVI slice per expiry (a, b, rho, m, sigma).  Its wings far out have slopes b (1 + rho) and b (1 - rho),
    non-decreasing from one expiry to the next and at most 2 (Lee), so the tails are in calendar order and free of
    butterflies; at finite k the slices are held apart by the fit (and the fine checks verify)."""
    a: np.ndarray
    b: np.ndarray
    rho: np.ndarray
    m: np.ndarray
    sig: np.ndarray

    def w(self, i, k):
        return _rawsvi(float(self.a[i]), float(self.b[i]), float(self.rho[i]), float(self.m[i]), float(self.sig[i]),
                       np.asarray(k, dtype=float))

    def params(self, i):
        return np.array([self.a[i], self.b[i], self.rho[i], self.m[i], self.sig[i]])


def _anchors(qs: List[dict]):
    """The expiries without a two-sided quote (an expiring day's options on a cheap stock: the out-of-the-money ones
    bid at nothing, offered at a cent).  An ask is only an upper bound, so nothing in their quotes holds such a
    smile up, and the fit would let its variance at the money sink to nothing (a march of the LSV engine through it
    diverges).  Its level at the money comes from the exchange's marks where it has them (Deribit's), else from
    the expiries with two-sided quotes, as w_at interpolates between smiles: total variance linear in T between the
    two around it, their implied vol before the first of them and after the last.  Its vol there at most its lowest
    ask.  [(i, terms, vol, cap)]: expiry i's vol at the money should be vol (the marks') or, when that is None,
    the one of the total variance sum c_j w_j(0) over terms [(j, c_j)]; and at most cap."""
    two = [i for i, q in enumerate(qs) if np.isfinite(q["mid"]).any()]
    out = []
    for i, q in enumerate(qs):
        if i in two or not two:
            continue
        cap = float(np.min(q["ask"]))
        marked = np.isfinite(q["mark"]) & (q["mark"] > 0)
        if marked.any():
            order = np.argsort(q["k"][marked])
            out.append((i, [], float(np.interp(0.0, q["k"][marked][order], q["mark"][marked][order])), cap))
            continue
        a = max((j for j in two if j < i), default=None)
        b = min((j for j in two if j > i), default=None)
        if a is not None and b is not None:
            u = (q["T"] - qs[a]["T"]) / (qs[b]["T"] - qs[a]["T"])
            terms = [(a, 1.0 - u), (b, u)]
        else:
            j = a if b is None else b
            terms = [(j, q["T"] / qs[j]["T"])]
        out.append((i, terms, None, cap))
    return out


def _anchored(anchors, qs: List[dict], w0) -> np.ndarray:
    """The residuals of the anchors (_anchors), w0 every expiry's total variance at the money."""
    out = []
    for i, terms, vol, cap in anchors:
        T = qs[i]["T"]
        want = vol if vol is not None else math.sqrt(max(sum(c * w0[j] for j, c in terms), 1e-14) / T)
        out.append((math.sqrt(max(float(w0[i]), 1e-14) / T) - min(want, cap)) / BB_TERM)
    return np.array(out)


def _fit_ssvi(qs: List[dict]):
    """SSVI with one rho and phi(theta) = eta theta^-gamma (1 + theta)^(gamma - 1) for all expiries, fitted to every
    quote: the start of the eSSVI fit (it is an eSSVI with p and m non-decreasing).  Returns theta, rho, eta, gamma."""
    n = len(qs)
    anchors = _anchors(qs)
    atm = []
    for q in qs:
        ref = np.where(np.isfinite(q["mid"]), q["mid"], q["mark"])
        atm.append(float(ref[np.argmin(np.abs(q["k"]))]) ** 2 * q["T"])
    for i, terms, vol, _ in anchors:                # nothing holds these up: they start where the others put them
        if vol is None:
            atm[i] = sum(c * atm[j] for j, c in terms)
    th0 = np.maximum.accumulate(np.maximum(atm, 1e-8))
    rho0, eta0, gam0 = -0.3, 0.8, 0.4
    inc = np.maximum(np.diff(np.concatenate([[0.0], th0])), 1e-4 * th0 + 1e-12)
    e = min(max(eta0 * (1 + abs(rho0)) / 2.0, 1e-6), 1 - 1e-6)
    x0 = np.concatenate([np.log(inc), [rho0, math.log(e / (1.0 - e)), gam0]])
    lo = np.concatenate([np.full(n, -40.0), [-0.99, -12.0, 0.01]])
    hi = np.concatenate([np.full(n, 3.0), [0.99, 12.0, 0.5]])
    h = [np.maximum(np.where(np.isfinite(q["ask"] - q["bid"]), 0.5 * (q["ask"] - q["bid"]), 0.05), BB_H) for q in qs]
    sq = math.sqrt(LAM_OUT)

    def unpack(x):
        theta = np.cumsum(np.exp(x[:n]))
        rho = float(x[n])
        return theta, rho, float(2.0 * expit(x[n + 1]) / (1.0 + abs(rho))), float(x[n + 2])

    def fun(x):
        theta, rho, eta, gamma = unpack(x)
        out = []
        for i, q in enumerate(qs):
            w = _ssvi(theta[i], rho, _phi(theta[i], eta, gamma), q["k"])[0]
            iv = np.sqrt(np.maximum(w, 1e-14) / q["T"])
            mid = np.isfinite(q["mid"])
            out.append(np.where(mid, (iv - np.where(mid, q["mid"], 0.0)) / h[i], 0.0))
            out.append(sq * (np.maximum(iv - q["ask"], 0.0) + np.maximum(q["bid"] - iv, 0.0)) / h[i])
        if anchors:
            out.append(_anchored(anchors, qs, theta))
        return np.concatenate(out)
    f = least_squares(fun, np.clip(x0, lo + 1e-9, hi - 1e-9), bounds=(lo, hi), x_scale="jac", max_nfev=400)
    return unpack(f.x)


def _fit_essvi(qs: List[dict]):
    """eSSVI (Hendriks and Martini 2019) to every quote of every expiry, from the SSVI fit: each expiry an SSVI slice
    with its own at-the-money total variance theta, curvature psi = theta phi and skew rho; p = psi (1 + rho) and
    m = psi (1 - rho), twice its wings' slopes far out.  Each expiry's quotes depend on its own three parameters
    (log theta, log p, log m); between neighbours, penalties: theta, p and m non-decreasing, the slices not crossing
    on a coarse grid, a weak smoothness of rho and psi / sqrt(theta).  Returns theta, p, m."""
    n = len(qs)
    anchors = _anchors(qs)
    theta, rho, eta, gamma = _fit_ssvi(qs)
    psi = theta * _phi(theta, eta, gamma)
    th0, p0, m0 = theta, psi * (1.0 + rho), psi * (1.0 - rho)
    x0 = np.log(np.concatenate([th0, p0, m0]))
    h = [np.maximum(np.where(np.isfinite(q["ask"] - q["bid"]), 0.5 * (q["ask"] - q["bid"]), 0.05), BB_H) for q in qs]
    sq = math.sqrt(LAM_OUT)
    nq = [len(q["k"]) for q in qs]
    kc = _KC[np.abs(_KC) <= 3.0]

    def unpack(x):
        return np.exp(x[:n]), np.exp(x[n:2 * n]), np.exp(x[2 * n:])

    def fun(x):
        theta, p, m = unpack(x)
        psi, rho = 0.5 * (p + m), (p - m) / (p + m)
        out = []
        for i, q in enumerate(qs):
            w = _ssvi(theta[i], rho[i], psi[i] / theta[i], q["k"])[0]
            iv = np.sqrt(np.maximum(w, 1e-14) / q["T"])
            mid = np.isfinite(q["mid"])
            out.append(_robust(np.where(mid, (iv - np.where(mid, q["mid"], 0.0)) / h[i], 0.0))[0])
            out.append(sq * _robust((np.maximum(iv - q["ask"], 0.0) + np.maximum(q["bid"] - iv, 0.0)) / h[i])[0])
        top = np.maximum(p, m)
        out.append(PEN * np.maximum(psi * top - 4.0 * theta * (1.0 - G_MARGIN), 0.0) / theta)     # butterflies
        out.append(PEN * np.maximum(top - 4.0 * (1.0 - G_MARGIN), 0.0))                          # Lee
        if n > 1:
            for v in (theta, p, m):                                                             # non-decreasing
                out.append(PEN * np.minimum(np.diff(v) / v[1:], 0.0))
            w = np.array([_ssvi(theta[i], rho[i], psi[i] / theta[i], kc)[0] for i in range(n)])
            out.append(PEN * (np.minimum(np.diff(w, axis=0) - CAL_MARGIN * theta[:-1, None], 0.0)
                              / theta[:-1, None]).ravel())
            out.append(np.diff(rho) / BB_RHO_STEP)
            out.append(np.diff(np.log(psi / np.sqrt(theta))) / BB_PSI_STEP)
        if anchors:
            out.append(_anchored(anchors, qs, theta))
        return np.concatenate(out)

    # which parameters each residual depends on
    rows = []
    for i in range(n):
        rows += [[i]] * (2 * nq[i])
    rows += [[i] for i in range(n)] * 2
    if n > 1:
        rows += [[i, i + 1] for i in range(n - 1)] * 3
        for i in range(n - 1):
            rows += [[i, i + 1]] * len(kc)
        rows += [[i, i + 1] for i in range(n - 1)] * 2
    rows += [[i] + [j for j, _ in terms] for i, terms, _, _ in anchors]
    J = lil_matrix((len(rows), 3 * n), dtype=int)
    for r, idx in enumerate(rows):
        for i in idx:
            J[r, i] = J[r, n + i] = J[r, 2 * n + i] = 1
    f = least_squares(fun, x0, jac_sparsity=J, x_scale="jac", max_nfev=300, ftol=1e-8)
    return unpack(f.x)


def _fit_backbone(qs: List[dict], prev: Optional[Backbone] = None) -> Backbone:
    """The backbone: a raw SVI slice per expiry, fitted to every quote of every expiry together (the robust band
    objective, half-spreads of at least BB_H) and started from the previous snapshot's backbone or from the eSSVI
    fit (whose slices are SVI slices).  Variables per expiry: log of the slice's minimum, log of its two wing
    slopes P = b (1 + rho) and M = b (1 - rho), its centre m and log of its width sigma; each expiry's quotes depend
    on its own five.  Between neighbours, penalties: P and M non-decreasing, the slices not crossing on a coarse
    grid; and a weak smoothness of rho, of sigma / sqrt(w(0)) and of m / sqrt(w(0)) across expiries, which holds a
    thinly quoted expiry near its neighbours.  Each expiry its own wings: where quotes are missing, at the end of a
    smile or between two, the backbone has the market's shape there rather than an average one."""
    n = len(qs)
    anchors = _anchors(qs)
    if prev is not None and len(prev.a) == n:
        a0, b0, r0, m0, s0 = (np.asarray(v, dtype=float) for v in (prev.a, prev.b, prev.rho, prev.m, prev.sig))
    else:
        if BB_ESSVI:
            theta, p, mm = _fit_essvi(qs)
        else:
            theta, rho1, eta, gamma = _fit_ssvi(qs)
            psi1 = theta * _phi(theta, eta, gamma)
            p, mm = psi1 * (1.0 + rho1), psi1 * (1.0 - rho1)
        psi, rho = 0.5 * (p + mm), (p - mm) / (p + mm)
        a0, b0, r0 = theta * (1.0 - rho * rho) / 2.0, psi / 2.0, rho
        m0, s0 = -rho * theta / psi, theta * np.sqrt(1.0 - rho * rho) / psi
    wmin0 = a0 + b0 * s0 * np.sqrt(1.0 - r0 * r0)
    x0 = np.concatenate([np.log(np.maximum(wmin0, 1e-10)), np.log(b0 * (1 + r0)), np.log(b0 * (1 - r0)), m0,
                         np.log(s0)])
    lo = np.concatenate([np.full(n, -40.0), np.full(2 * n, -30.0), np.full(n, -1.5), np.full(n, math.log(1e-4))])
    hi = np.concatenate([np.full(n, 3.0), np.full(2 * n, math.log(2.0)), np.full(n, 1.5), np.full(n, math.log(3.0))])
    h = [np.maximum(np.where(np.isfinite(q["ask"] - q["bid"]), 0.5 * (q["ask"] - q["bid"]), 0.05), BB_H) for q in qs]
    sq = math.sqrt(LAM_OUT)
    nq = [len(q["k"]) for q in qs]
    kc = _KC

    def unpack(x):
        wmin, P, M, m, sig = np.exp(x[:n]), np.exp(x[n:2 * n]), np.exp(x[2 * n:3 * n]), x[3 * n:4 * n], np.exp(x[4 * n:])
        b, rho = 0.5 * (P + M), (P - M) / (P + M)
        a = wmin - b * sig * np.sqrt(1.0 - rho * rho)
        return a, b, rho, m, sig, P, M

    def fun(x):
        a, b, rho, m, sig, P, M = unpack(x)
        out = []
        for i, q in enumerate(qs):
            w = _rawsvi(a[i], b[i], rho[i], m[i], sig[i], q["k"])[0]
            iv = np.sqrt(np.maximum(w, 1e-14) / q["T"])
            mid = np.isfinite(q["mid"])
            out.append(_robust(np.where(mid, (iv - np.where(mid, q["mid"], 0.0)) / h[i], 0.0))[0])
            out.append(sq * _robust((np.maximum(iv - q["ask"], 0.0) + np.maximum(q["bid"] - iv, 0.0)) / h[i])[0])
        if n > 1:
            out.append(PEN * np.minimum(np.diff(P) / P[1:], 0.0))
            out.append(PEN * np.minimum(np.diff(M) / M[1:], 0.0))
            w = np.array([_rawsvi(a[i], b[i], rho[i], m[i], sig[i], kc)[0] for i in range(n)])
            w0 = np.maximum(w[:, np.argmin(np.abs(kc))], 1e-12)
            out.append(PEN * (np.minimum(np.diff(w, axis=0) - CAL_MARGIN * w0[:-1, None], 0.0) / w0[:-1, None]).ravel())
            sd = np.sqrt(w0)
            out.append(np.diff(rho) / BB_RHO_STEP)
            out.append(np.diff(np.log(sig / sd)) / BB_PSI_STEP)
            out.append(np.diff(m / sd) / BB_PSI_STEP)
        if anchors:
            out.append(_anchored(anchors, qs, [_rawsvi(a[i], b[i], rho[i], m[i], sig[i], 0.0)[0] for i in range(n)]))
        return np.concatenate(out)

    rows = []
    for i in range(n):
        rows += [[i]] * (2 * nq[i])
    if n > 1:
        rows += [[i, i + 1] for i in range(n - 1)] * 2
        for i in range(n - 1):
            rows += [[i, i + 1]] * len(kc)
        rows += [[i, i + 1] for i in range(n - 1)] * 3
    rows += [[i] + [j for j, _ in terms] for i, terms, _, _ in anchors]
    J = lil_matrix((len(rows), 5 * n), dtype=int)
    for r, idx in enumerate(rows):
        for i in idx:
            for c in range(5):
                J[r, c * n + i] = 1
    f = least_squares(fun, np.clip(x0, lo + 1e-9, hi - 1e-9), bounds=(lo, hi), jac_sparsity=J, x_scale="jac",
                      max_nfev=BB_NFEV, ftol=BB_FTOL)
    a, b, rho, m, sig, _, _ = unpack(f.x)
    return Backbone(a, b, rho, m, sig)


# ---- the corrections ------------------------------------------------------------------------------------

def _padded(t):
    """t with three more knots on either side, so that every basis function of t is a whole function inside
    the padded spline's base interval."""
    d = t[1] - t[0]
    e = t[-1] - t[-2]
    return np.concatenate([t[0] - d * np.arange(3, 0, -1), t, t[-1] + e * np.arange(1, 4)])


def _basis(t, x, nu):
    """Values (nu = 0) or derivatives of every cubic B-spline of knot vector t at x, as a matrix."""
    n = len(t) - 4
    C = np.zeros((n + 6, n))
    C[3:3 + n] = np.eye(n)
    sp = BSpline(_padded(t), C, 3, extrapolate=False)
    return np.nan_to_num((sp.derivative(nu) if nu else sp)(np.asarray(x, dtype=float)))


def _spline(t, c):
    """The correction as one BSpline (zero outside [t[0], t[-1]])."""
    return BSpline(_padded(t), np.concatenate([np.zeros(3), c, np.zeros(3)]), 3, extrapolate=False)


def _knots(k):
    """Knots at the quoted strikes k (at most MAX_KNOTS of them, evenly picked) and one more on either side;
    beyond them, steps growing by TAIL_GROWTH out to +-K_CHECK."""
    u = np.unique(np.round(np.asarray(k, dtype=float), 9))
    if len(u) > MAX_KNOTS:
        u = u[np.round(np.linspace(0, len(u) - 1, MAX_KNOTS)).astype(int)]
    gap = float(np.median(np.diff(u))) if len(u) > 1 else 0.02
    t = [u[0] - gap, *u, u[-1] + gap]
    step = max(2.0 * gap, COARSE_KNOT)
    left, right = [t[0]], [t[-1]]
    while left[-1] > -K_CHECK:
        left.append(max(left[-1] - step * TAIL_GROWTH ** (len(left) - 1), -K_CHECK - 1e-6))
    while right[-1] < K_CHECK:
        right.append(min(right[-1] + step * TAIL_GROWTH ** (len(right) - 1), K_CHECK + 1e-6))
    return np.array(left[:0:-1] + t + right[1:])


class _Carried:
    """Points of a fine grid carried in a problem: k, fixed parts (backbone values) and basis rows."""

    def __init__(self, nb_parts):
        self.x = np.zeros(0)
        self.fixed = None
        self.B = None
        self.nb_parts = nb_parts

    def add(self, x, fixed, B):
        if self.fixed is None:
            self.x, self.fixed, self.B = x, fixed, B
        else:
            self.x = np.concatenate([self.x, x])
            self.fixed = [np.concatenate([a, b]) for a, b in zip(self.fixed, fixed)]
            self.B = [[np.vstack([a, b]) for a, b in zip(A, Bn)] for A, Bn in zip(self.B, B)]


class _Slice:
    """The quotes of one expiry, its correction and the pieces its fits need."""

    def __init__(self, q: dict, i: int):
        self.i = i
        self.expiry, self.T, self.forward = q["expiry"], q["T"], q["forward"]
        self.k, self.bid, self.ask, self.mid, self.names, self.mark = q["k"], q["bid"], q["ask"], q["mid"], q["names"], q["mark"]
        half = 0.5 * (self.ask - self.bid)
        self.h = np.where(np.isfinite(half), np.maximum(half, H_FLOOR), 0.05)
        ref = np.where(np.isfinite(self.mid), self.mid, self.ask)
        self.wscale = max(float(np.nanmin(ref)) ** 2 * self.T, 1e-8)
        self.L = math.sqrt(self.wscale)                                     # the smile's own width in k
        self.lo, self.hi = float(self.k.min()), float(self.k.max())
        self.use = np.ones(len(self.k), dtype=bool)                         # quotes the fit takes (not outliers)
        self.c = None

    def setup(self, bb: Backbone):
        """Knots, and the backbone and the basis at every point the fits use."""
        self.bb = bb
        self.t = _knots(self.k)
        self.nb = len(self.t) - 4
        span = max(self.hi - self.lo, self.L)
        self.bq = bb.w(self.i, self.k)[0]
        self.Bq = _basis(self.t, self.k, 0)
        self.xc = np.unique(np.concatenate([_KC, np.linspace(self.lo - 0.3 * span, self.hi + 0.3 * span, 61)]))
        self.bc = bb.w(self.i, self.xc)
        self.Bc = [_basis(self.t, self.xc, nu) for nu in (0, 1, 2)]
        self.bg = bb.w(self.i, _KF)                                          # the fine grid: backbone only
        self.carried = np.zeros(len(_KF), dtype=bool)
        self.act = _Carried(3)
        # curvature of the correction, integrated over k in units of the smile's width
        xr = np.unique(np.concatenate([np.linspace(self.lo - 2 * span, self.hi + 2 * span, 241),
                                       np.linspace(-K_CHECK, K_CHECK, 121)]))
        dx = np.gradient(xr)
        self.curv = math.sqrt(LAM_CURV) * np.sqrt(dx / self.L)[:, None] * _basis(self.t, xr, 2) * (self.L ** 2 / self.wscale)
        # size, more costly the further a basis function sits from the quotes
        centre = np.array([self.t[j:j + 5].mean() for j in range(self.nb)])
        far = np.maximum(np.maximum(self.lo - centre, centre - self.hi), 0.0) / span
        self.ridge = np.sqrt(LAM_RIDGE + LAM_DECAY * far ** 2) / self.wscale

    def iv(self, c):
        return np.sqrt(np.maximum(self.bq + self.Bq @ c, 1e-14) / self.T)

    def g_floor(self, x):
        """The bound on g at x: G_NEAR near the money, G_MARGIN elsewhere."""
        return np.where(np.abs(x) <= Z_NEAR * self.L, G_NEAR, G_MARGIN)

    def residuals(self, c):
        """This expiry's own residuals and their Jacobian in c: its quotes, the butterflies (coarse grid,
        and the carried fine points), the correction's curvature and size."""
        res, jac = [], []
        w = self.bq + self.Bq @ c
        iv = np.sqrt(np.maximum(w, 1e-14) / self.T)
        div = self.Bq / (2.0 * iv * self.T)[:, None]
        has_mid = np.isfinite(self.mid) & self.use
        r, d = _robust(np.where(has_mid, (iv - np.where(has_mid, self.mid, 0.0)) / self.h, 0.0))
        sm = math.sqrt(LAM_MID)
        res.append(sm * r)
        jac.append((sm * d / self.h)[:, None] * div)
        ask, bid = self.ask - BAND_MARGIN * self.h, np.where(self.bid > 0, self.bid + BAND_MARGIN * self.h, 0.0)
        over, under = (iv > ask) & self.use, (iv < bid) & self.use
        sq = math.sqrt(LAM_OUT)
        r, d = _robust((np.where(over, iv - ask, 0.0) + np.where(under, bid - iv, 0.0)) / self.h)
        res.append(sq * r)
        jac.append(sq * (d * (over.astype(float) - under.astype(float)) / self.h)[:, None] * div)
        parts = [(self.xc, self.bc, self.Bc)]
        if self.act.fixed is not None:
            parts.append((self.act.x, self.act.fixed, self.act.B[0]))
        for x, b, B in parts:
            w, w1, w2 = b[0] + B[0] @ c, b[1] + B[1] @ c, b[2] + B[2] @ c
            g, gw, gw1 = _g(x, w, w1, w2)
            gf = self.g_floor(x)
            bad = g < gf
            res.append(PEN * np.where(bad, g - gf, 0.0))
            jac.append(PEN * bad[:, None] * (gw[:, None] * B[0] + gw1[:, None] * B[1] + 0.5 * B[2]))
            neg = w < 0
            res.append(PEN * np.where(neg, w, 0.0) / self.wscale)
            jac.append(PEN * neg[:, None] * B[0] / self.wscale)
        res.append(self.curv @ c)
        jac.append(self.curv)
        res.append(self.ridge * c)
        jac.append(np.diag(self.ridge))
        return np.concatenate(res), np.vstack(jac)

    def linear_start(self, rounds: int = 8):
        """A start for the full problem: the correction that fits the mids (with the curvature and size terms)
        in the linearised problem - w is linear in c, and iv - mid ~ (w - mid^2 T) / (2 mid T).  Every quote
        counts the same here, whatever its spread, and the fit is reweighted a few times (weights
        1 / (1 + (r / 2.4 s)^2), s a robust scale of the residuals r): a quote far from where its neighbours
        put the smile is a suspect, however narrow its spread, and does not pull the start towards it."""
        m = np.isfinite(self.mid) & self.use
        if not m.any():
            return np.zeros(self.nb)
        scale = 1.0 / (2.0 * self.mid[m] * self.T * float(np.median(self.h[m])))
        target = (self.mid[m] ** 2 * self.T - self.bq[m]) * scale
        A0 = self.Bq[m] * scale[:, None]
        reg = np.vstack([self.curv, np.diag(self.ridge)])
        wt = np.ones(int(m.sum()))
        for _ in range(rounds):
            sw = np.sqrt(wt)
            c = np.linalg.lstsq(np.vstack([A0 * sw[:, None], reg]), np.concatenate([target * sw, np.zeros(reg.shape[0])]),
                                rcond=None)[0]
            r = A0 @ c - target
            sc = max(1.4826 * float(np.median(np.abs(r))), 0.2)
            wt = 1.0 / (1.0 + (r / (2.4 * sc)) ** 2)
        return c

    def outliers(self, c):
        """The quote the fit takes that sits furthest outside its spread, if that is more than OUTLIER
        half-spreads (its index), else None."""
        iv = self.iv(c)
        beyond = np.where(self.use & np.isfinite(self.mid), np.maximum(np.maximum(iv - self.ask, self.bid - iv), 0.0)
                          / self.h, 0.0)
        j = int(np.argmax(beyond))
        return j if beyond[j] > OUTLIER else None

    def fine(self, c):
        """w, w', w'' on the whole fine grid."""
        sp = _spline(self.t, c)
        return [self.bg[n] + np.nan_to_num((sp.derivative(n) if n else sp)(_KF)) for n in range(3)]

    def watch(self, c):
        """Carry the fine points close to their bound; True if one not carried yet violates it."""
        w, w1, w2 = self.fine(c)
        g = _g(_KF, w, w1, w2)[0]
        gf = self.g_floor(_KF)
        near = gf > G_MARGIN
        new = ((g < np.where(near, 0.5 * gf, 0.0)) | (w < 0)) & ~self.carried
        add = ((g < np.where(near, 2.0 * gf, NEAR * G_MARGIN)) | (w < 0)) & ~self.carried
        if add.any():
            x = _KF[add]
            self.act.add(x, [v[add] for v in self.bg], [[_basis(self.t, x, nu) for nu in (0, 1, 2)]])
            self.carried |= add
        return bool(new.any())


class _Pair:
    """The calendar spread between expiries i and i+1."""

    def __init__(self, a: _Slice, b: _Slice):
        self.a, self.b = a, b
        self.ca, self.Ca = a.bb.w(a.i, _KC)[0], _basis(a.t, _KC, 0)
        self.cb, self.Cb = b.bb.w(b.i, _KC)[0], _basis(b.t, _KC, 0)
        self.carried = np.zeros(len(_KF), dtype=bool)
        self.act = None
        self.margin = CAL_MARGIN * a.wscale

    def gap_fine(self, ca, cb):
        return self.b.fine(cb)[0] - self.a.fine(ca)[0]

    def residuals(self, ca, cb):
        """Rows and their Jacobians in ca and cb: always on the coarse grid, and at the carried fine points."""
        res, ja, jb = [], [], []
        parts = [(self.ca, self.Ca, self.cb, self.Cb)] + ([self.act] if self.act is not None else [])
        for va, A, vb, B in parts:
            gap = (vb + B @ cb) - (va + A @ ca) - self.margin
            bad = (gap < 0)[:, None]
            res.append(PEN * np.minimum(gap, 0.0) / self.a.wscale)
            ja.append(-PEN * bad * A / self.a.wscale)
            jb.append(PEN * bad * B / self.a.wscale)
        return np.concatenate(res), np.vstack(ja), np.vstack(jb)

    def watch(self, ca, cb):
        gap = self.gap_fine(ca, cb)
        new = (gap < 0) & ~self.carried
        add = (gap < NEAR * self.margin) & ~self.carried
        if add.any():
            x = _KF[add]
            part = (self.a.bg[0][add], _basis(self.a.t, x, 0), self.b.bg[0][add], _basis(self.b.t, x, 0))
            self.act = part if self.act is None else tuple(np.concatenate([u, v]) if u.ndim == 1 else np.vstack([u, v])
                                                           for u, v in zip(self.act, part))
            self.carried |= add
        return bool(new.any())


def _solve(sl: List[_Slice], free: Sequence[int], pairs: Sequence[_Pair], max_nfev: int = 200) -> float:
    """The corrections of sl[i], i in `free`, move (from their .c, which gets the result); the others stay.
    Residuals: each moving expiry's own, and the calendar spreads of every pair one of whose expiries moves.
    Points of the fine grids found violated after a solve are carried and the problem solved again."""
    free = list(free)
    pos = {sl[i].i: n for n, i in enumerate(free)}
    sizes = [sl[i].nb for i in free]
    offs = np.concatenate([[0], np.cumsum(sizes)]).astype(int)
    pairs = [p for p in pairs if p.a.i in pos or p.b.i in pos]

    def cof(x, s):
        return x[offs[pos[s.i]]:offs[pos[s.i] + 1]] if s.i in pos else s.c

    def assemble(x):
        res, rows = [], []
        for i in free:
            r, J = sl[i].residuals(cof(x, sl[i]))
            res.append(r)
            rows.append([(sl[i].i, J)])
        for p in pairs:
            r, Ja, Jb = p.residuals(cof(x, p.a), cof(x, p.b))
            res.append(r)
            rows.append([(p.a.i, Ja), (p.b.i, Jb)])
        n = sum(len(r) for r in res)
        J = np.zeros((n, offs[-1]))
        r0 = 0
        for r, blocks in zip(res, rows):
            for i, B in blocks:
                if i in pos:
                    J[r0:r0 + len(r), offs[pos[i]]:offs[pos[i] + 1]] += B
            r0 += len(r)
        return np.concatenate(res), J

    x = np.concatenate([sl[i].c for i in free])
    cost = None
    for _ in range(MAX_ROUNDS):
        cache = {}

        def fun(x):
            key = x.tobytes()
            if key not in cache:
                cache.clear()
                cache[key] = assemble(x)
            return cache[key][0]

        def jac(x):
            fun(x)
            return cache[x.tobytes()][1]
        f = least_squares(fun, x, jac=jac, x_scale="jac", max_nfev=max_nfev, method="trf", ftol=1e-6, xtol=1e-6)
        x, cost = f.x, f.cost
        for i in free:
            sl[i].c = cof(x, sl[i]).copy()
        violated = False
        for i in free:
            violated |= sl[i].watch(sl[i].c)
        for p in pairs:
            violated |= p.watch(p.a.c, p.b.c)
        if not violated:
            break
    return cost


# ---- the surface ----------------------------------------------------------------------------------------

@dataclass
class Smile:
    expiry: dt.datetime
    T: float                    # years from the surface's time
    forward: float
    svi: np.ndarray             # the backbone's slice: raw SVI a, b, rho, m, sigma
    knots: np.ndarray           # of the correction
    coef: np.ndarray
    k_quoted: tuple             # the strikes it was fitted to, as ln(K/F)

    def __post_init__(self):
        self._sp = _spline(self.knots, self.coef)

    def _corr(self, k, nu=0):
        f = self._sp if nu == 0 else self._sp.derivative(nu)
        return np.nan_to_num(f(k))

    def w_derivs(self, k):
        """Total implied variance at k = ln(K/F) and its first two k-derivatives."""
        k = np.asarray(k, dtype=float)
        w, w1, w2 = _rawsvi(*self.svi, k)
        return w + self._corr(k), w1 + self._corr(k, 1), w2 + self._corr(k, 2)

    def w(self, k):
        k = np.asarray(k, dtype=float)
        x = np.atleast_1d(k)
        w = _rawsvi(*self.svi, x)[0] + self._corr(x)
        return w.reshape(k.shape) if k.shape else float(w[0])

    def iv(self, k):
        return np.sqrt(np.maximum(self.w(k), 0.0) / self.T)


@dataclass
class Surface:
    now: dt.datetime
    smiles: List[Smile]
    backbone: Backbone
    seconds: float              # fit time
    rounds: int                 # rounds of solving crossing neighbours together
    n_quotes: int
    outliers: List[str]         # quotes left out of the fit (OUTLIER)

    def smile(self, expiry: dt.datetime) -> Optional[Smile]:
        for s in self.smiles:
            if s.expiry == expiry:
                return s
        return None

    def w_at(self, T: float, k):
        """Total implied variance at any time to expiry T (years from the surface's time) and k = ln(K/F_T),
        F_T the forward to that time: linear in T at a fixed k between the two listed expiries around it,
        which keeps every calendar spread in order; at a constant implied vol before the first expiry and
        after the last."""
        k = np.asarray(k, dtype=float)
        Ts = np.array([s.T for s in self.smiles])
        if T <= Ts[0]:
            return self.smiles[0].w(k) * T / Ts[0]
        if T >= Ts[-1]:
            return self.smiles[-1].w(k) * T / Ts[-1]
        i = int(np.searchsorted(Ts, T)) - 1
        a = (T - Ts[i]) / (Ts[i + 1] - Ts[i])
        return (1.0 - a) * self.smiles[i].w(k) + a * self.smiles[i + 1].w(k)

    def iv_at(self, T: float, k):
        """Implied vol at any T and k (w_at)."""
        return np.sqrt(np.maximum(self.w_at(T, k), 0.0) / T)

    def iv(self, expiry: dt.datetime, strike: float, forward: Optional[float] = None) -> float:
        """Implied vol of a listed expiry (nan for an expiry the surface does not have)."""
        s = self.smile(expiry)
        if s is None:
            return float("nan")
        return float(s.iv(math.log(strike / (forward or s.forward))))

    def price(self, row: OptionRow) -> float:
        """Black price in the chain's quote unit (units of the forward), at the surface's time."""
        s = self.smile(row.expiry)
        if s is None:
            return float("nan")
        k = math.log(row.strike / row.forward)
        c = float(call_price(s.w(k), k))
        return c if row.is_call else c - 1.0 + math.exp(k)

    # -- checks ---------------------------------------------------------------------------------------
    def arbitrage(self) -> Dict[str, float]:
        """Static-arbitrage checks on the fine grid of |k| <= K_CHECK, every expiry over all of it.  Values
        below zero (beyond rounding) are arbitrage:
          g_min          smallest density condition over all smiles
          calendar_min   smallest step of total variance from one expiry to the next at a fixed k
          convex_min     smallest change of slope of the call price in the strike (prices per unit of F)
          slope_room     smallest distance of that slope from its bounds -1 and 0
          price_cal_min  smallest step of the call price from one expiry to the next at a fixed k
        and clean: all of them at or above zero (to rounding)."""
        k = _KF
        K = np.exp(k)
        out = dict(g_min=np.inf, calendar_min=np.inf, convex_min=np.inf, slope_room=np.inf, price_cal_min=np.inf)
        prev_w = prev_c = None
        for s in self.smiles:
            w, w1, w2 = s.w_derivs(k)
            out["g_min"] = min(out["g_min"], float(_g(k, w, w1, w2)[0].min()))
            c = call_price(w, k)
            slope = np.diff(c) / np.diff(K)
            out["slope_room"] = min(out["slope_room"], float(np.minimum(-slope, slope + 1.0).min()))
            out["convex_min"] = min(out["convex_min"], float(np.diff(slope).min()))
            if prev_w is not None:
                out["calendar_min"] = min(out["calendar_min"], float((w - prev_w).min()))
                out["price_cal_min"] = min(out["price_cal_min"], float((c - prev_c).min()))
            prev_w, prev_c = w, c
        tol = 1e-9
        out["clean"] = bool(out["g_min"] >= -tol and out["calendar_min"] >= -tol * 1e-3 and out["convex_min"] >= -tol
                            and out["slope_room"] >= -tol and out["price_cal_min"] >= -tol)
        return out

    def quality(self, rows: Sequence[OptionRow], names: Optional[Sequence[str]] = None) -> Dict[str, dict]:
        """The surface and Deribit's mark against the order book, over the out-of-the-money quotes of the
        surface's expiries with a bid and an ask (only `names`, if given).  In vol points: median and rms
        distance from the mid, worst distance, worst distance outside bid..ask; and how many sit between
        the bid and the ask."""
        quotes = _quotes(rows, self.now, expiries={s.expiry for s in self.smiles})
        out = {}
        for label in ("surface", "mark"):
            e_all, beyond_all, per = [], [], []
            for q in quotes:
                keep = np.isfinite(q["mid"]) & np.isfinite(q["ask"])
                if names is not None:
                    keep &= np.isin(np.array(q["names"]), list(names))
                if not keep.any():
                    continue
                v = self.smile(q["expiry"]).iv(q["k"]) if label == "surface" else q["mark"]
                e = (v - q["mid"])[keep] * 100.0
                beyond = np.maximum(np.maximum(v - q["ask"], q["bid"] - v), 0.0)[keep] * 100.0
                e_all.append(e)
                beyond_all.append(beyond)
                per.append(dict(expiry=q["expiry"], days=q["T"] * 365.0, quotes=int(keep.sum()),
                                between=int((beyond <= 1e-9).sum()), median=float(np.median(np.abs(e))),
                                rms=float(np.sqrt(np.mean(e * e))), worst=float(np.abs(e).max()),
                                worst_beyond=float(beyond.max())))
            e = np.concatenate(e_all) if e_all else np.zeros(0)
            beyond = np.concatenate(beyond_all) if beyond_all else np.zeros(0)
            out[label] = dict(quotes=int(e.size), between=int((beyond <= 1e-9).sum()),
                              median=float(np.median(np.abs(e))) if e.size else float("nan"),
                              rms=float(np.sqrt(np.mean(e * e))) if e.size else float("nan"),
                              worst=float(np.abs(e).max()) if e.size else float("nan"),
                              worst_beyond=float(beyond.max()) if e.size else float("nan"), per_expiry=per)
        return out

    def summary(self) -> str:
        out = f"{len(self.smiles)} smiles from {self.n_quotes} quotes in {self.seconds:.2f} s"
        if self.outliers:
            out += f" ({len(self.outliers)} left out as wrong: {', '.join(self.outliers[:3])}{' ...' if len(self.outliers) > 3 else ''})"
        return out

    def calib_set(self, cs):
        """A copy of a calibration set (market.CalibSet) whose targets are this surface's prices at the same
        points instead of the exchange's marks: for fitting the dynamics to the desk's own marks."""
        p, iv, vega = cs.p_mkt.copy(), cs.iv_mkt.copy(), cs.vega.copy()
        for j, T in enumerate(cs.expiries):
            sm = next((s for s in self.smiles if abs(s.T - T) < 1e-9), None)
            if sm is None:
                continue
            m = cs.expiry_index == j
            x = cs.x[m]                                   # ln(F/K) = -k
            w = sm.w(-x)
            p[m] = (call_price(w, -x) - 1.0 + np.exp(-x)) * np.exp(x)     # the normalised put E[(K - F)^+]/K
            iv[m] = np.sqrt(w / T)
            sd = np.sqrt(w)
            d1 = x / sd + 0.5 * sd
            vega[m] = np.exp(x) * np.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi) * math.sqrt(T)
        return dataclasses.replace(cs, p_mkt=p, iv_mkt=iv, vega=vega)


# ---- fitting ---------------------------------------------------------------------------------------------

def _quotes(rows: Sequence[OptionRow], now: dt.datetime, min_days: Optional[float] = None, max_days: float = 400.0,
            max_abs_k: float = 1.0, expiries=None, itm: bool = False) -> List[dict]:
    """Per expiry, the out-of-the-money option of every strike with an ask: k, and the implied vols of its
    bid, ask and mid (bid 0 when there is none, and mid nan), each from its own quote time.  itm: the
    in-the-money option of each strike as well, its bid and ask turned into the out-of-the-money option's by
    put-call parity on the expiry's forward (a second bid-ask for the same implied vol; near the money as tight
    as the first).  'itm' marks them."""
    groups: Dict[dt.datetime, list] = {}
    min_days = MIN_DAYS if min_days is None else min_days
    for r in rows:
        if expiries is not None and r.expiry not in expiries:
            continue
        tau = (r.expiry - now).total_seconds() / YEAR_SECONDS
        if expiries is None and not (min_days / 365.0 <= tau <= max_days / 365.0):
            continue
        if r.forward <= 0 or r.strike <= 0 or tau <= 0:
            continue
        k = math.log(r.strike / r.forward)
        out_of = (k > 0) == r.is_call
        if abs(k) > max_abs_k or (not out_of and not itm):
            continue
        if r.ask is None or not r.ask > 0 or (r.bid is not None and r.bid > r.ask):
            continue
        own = (r.expiry - r.time).total_seconds() / YEAR_SECONDS if r.time is not None else tau
        if own <= 0:
            continue
        intrinsic = 0.0 if out_of else abs(1.0 - math.exp(k))         # what parity takes off an in-the-money price
        groups.setdefault(r.expiry, []).append((k, r, tau, own, intrinsic))
    out = []
    for exp in sorted(groups):
        g = sorted(groups[exp], key=lambda e: (e[0], e[4] > 0))
        k = np.array([e[0] for e in g])
        own = np.array([e[3] for e in g])
        cut = np.array([e[4] for e in g])
        bid = np.array([e[1].bid if (e[1].bid is not None and e[1].bid > 0) else 0.0 for e in g]) - cut
        ask = np.array([e[1].ask for e in g]) - cut
        bid = np.maximum(bid, 0.0)
        ivb = np.where(bid > 0, np.sqrt(implied_w(bid, k) / own), 0.0)
        iva = np.where(ask > 0, np.sqrt(implied_w(np.maximum(ask, 1e-300), k) / own), np.nan)
        ivm = np.where(bid > 0, np.sqrt(implied_w(0.5 * (bid + ask), k) / own), np.nan)
        keep = np.isfinite(iva) & np.isfinite(ivb)
        if not keep.any():
            continue
        out.append(dict(expiry=exp, T=g[0][2], forward=float(np.median([e[1].forward for e in g])), k=k[keep],
                        bid=ivb[keep], ask=iva[keep], mid=ivm[keep], names=[e[1].name for e, kp in zip(g, keep) if kp],
                        mark=np.array([e[1].mark_iv for e in g])[keep], itm=(cut > 0)[keep]))
    return out


def fit(rows: Sequence[OptionRow], now: dt.datetime, min_days: Optional[float] = None, max_days: float = 400.0,
        max_abs_k: float = 1.0, prev: Optional[Surface] = None, stages: Optional[dict] = None) -> Surface:
    """Fit the surface to a chain (see the module's docstring).  prev: the previous snapshot's surface,
    which starts this fit (faster, and keeps the surface steady).  stages: if a dict, gets the surface after
    each stage ('backbone', 'alone'), for diagnostics."""
    t0 = time.perf_counter()
    qs = _quotes(rows, now, min_days, max_days, max_abs_k, itm=ITM_QUOTES)
    if not qs:
        raise ValueError("no usable out-of-the-money quote")
    sl = [_Slice(q, i) for i, q in enumerate(qs)]
    same = prev is not None and [s.expiry for s in prev.smiles] == [s.expiry for s in sl]
    bb = _fit_backbone(qs, prev.backbone if same else None)
    for s in sl:
        s.setup(bb)
        s.c = np.zeros(s.nb)
        old = prev.smile(s.expiry) if prev is not None else None
        if old is not None:                          # the previous correction: as it was on the same knots,
            if len(old.knots) == len(s.t) and np.allclose(old.knots, s.t, rtol=0.0, atol=1e-12):
                s.c = np.array(old.coef) + np.linalg.lstsq(s.Bc[0], old.w(s.xc) - s.bc[0] - s.Bc[0] @ old.coef,
                                                           rcond=None)[0]
            else:                                    # else what reproduces the previous smile on these
                s.c = np.linalg.lstsq(np.vstack([s.Bc[0], np.diag(s.ridge) * s.wscale * 1e-3]),
                                      np.concatenate([old.w(s.xc) - s.bc[0], np.zeros(s.nb)]), rcond=None)[0]
    if stages is not None:
        stages["backbone"] = _surface(sl, bb, now, t0, 0, zero=True)
    pairs = [_Pair(sl[i], sl[i + 1]) for i in range(len(sl) - 1)]
    warm = [prev is not None and prev.smile(s.expiry) is not None for s in sl]
    for s, w in zip(sl, warm):
        if not w:
            s.c = s.linear_start()
        s.watch(s.c)
    for p in pairs:
        if warm[p.a.i] and warm[p.b.i]:
            p.watch(p.a.c, p.b.c)
    for s, w in zip(sl, warm):
        _solve(sl, [s.i], pairs if w else [])        # from a previous surface: in order with the neighbours already
    if stages is not None:
        stages["alone"] = _surface(sl, bb, now, t0, 0)
    rounds = _uncross(sl, pairs)
    for s in sl:                                     # polish: each against its neighbours, where a next fit starts
        _solve(sl, [s.i], pairs)
    rounds += _uncross(sl, pairs)
    # quotes that are wrong (a spike no arbitrage-free smile goes through, a stale quote): left out, fit redone
    outliers = []
    for _ in range(MAX_OUTLIERS):                    # one at a time, the worst first: a wrong quote drags its
        bad = [(s, s.outliers(s.c)) for s in sl]     # neighbours out of their spreads until it is gone
        bad = [(s, j) for s, j in bad if j is not None]
        if not bad:
            break
        for s, j in bad:
            s.use[j] = False
            outliers.append(s.names[j])
            _solve(sl, [s.i], pairs)
        rounds += _uncross(sl, pairs)
    return _surface(sl, bb, now, t0, rounds, outliers=outliers)


def _uncross(sl, pairs) -> int:
    """Solve any two neighbours whose smiles cross together, until none do.  Returns the rounds it took."""
    for rounds in range(MAX_ROUNDS + 1):
        crossing = [p for p in pairs if p.gap_fine(p.a.c, p.b.c).min() < 0]
        if not crossing or rounds == MAX_ROUNDS:
            return rounds
        for p in crossing:
            _solve(sl, [p.a.i, p.b.i], pairs)
    return MAX_ROUNDS


def _surface(sl, bb, now, t0, rounds, zero=False, outliers=()) -> Surface:
    smiles = [Smile(s.expiry, s.T, s.forward, bb.params(s.i), s.t,
                    np.zeros(s.nb) if zero else np.array(s.c), (s.lo, s.hi)) for s in sl]
    return Surface(now, smiles, bb, time.perf_counter() - t0, rounds, int(sum(len(s.k) for s in sl)), list(outliers))
