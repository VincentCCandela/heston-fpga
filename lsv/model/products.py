"""Products beyond the vanillas, in float64: a second density marched with the leverage of the first.

The LSV march calibrates the leverage from its density at every step (lsv_float.march).  A second density on the
same grid, stepped with the same leverage and tables, sees the model with that leverage held fixed:

    started elsewhere        the model's spot greeks: the start at x0 = ln(1 + h) instead of 0 (the forward
                             bumped by h, the leverage a function of the unbumped coordinates, i.e. of the
                             level); prices at every quote from its marginals -> delta, gamma by differences
    absorbed at a barrier    knock-outs: after each step the mass in rows at or beyond the barrier is taken out
                             (discrete monitoring at the step ends); prices at every strike from its marginals;
                             the mass taken out so far is the probability of having touched

The coordinates are the march's: x = ln(S_t / F_0(t)), so a barrier at a fixed x is a barrier on S_t / F_0(t),
i.e. on the forward's level relative to its start (for a spot barrier with a carry, x_B moves with t).

    pair = march_pair(g, p, sched, slices, Second(start=..., down=..., up=...))
    pair.snaps, pair.snaps2, pair.absorbed      # per expiry: the first and the second density, the mass taken out

Checks (main): the second density started at 0 with no barrier equals the first; Black-Scholes (L = 1, xi -> 0)
knock-outs and touches against the closed forms for a driftless lognormal X = S/F.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np

import lsv_float as lf
import adi_float as af
from grid import Grid


@dataclass
class Second:
    start: np.ndarray                # [NX, NV] masses
    down: object = None              # rows i <= down are absorbed (None: no lower barrier); or one per segment
    up: object = None                # rows i >= up are absorbed; or one per segment
    first: object = 1                # the absorbing steps of a segment: first, first + every, ... (1-based);
    every: object = 1                # or one per segment (1, 1: every step)

    def at(self, si: int) -> "Second":
        """The barriers of segment si (the damping one is 0)."""
        pick = (lambda r: r[si] if isinstance(r, (list, tuple, np.ndarray)) else r)
        return Second(self.start, pick(self.down), pick(self.up), pick(self.first), pick(self.every))

    def absorbs(self, n: int) -> bool:
        q = n + 1 - self.first
        return q >= 0 and q % self.every == 0


@dataclass
class PairResult:
    taus: np.ndarray
    snaps: List[np.ndarray]          # the first density at the expiries
    snaps2: List[np.ndarray]         # the second
    absorbed: List[float]            # the second density's mass taken out up to each expiry


def absorb(m: np.ndarray, sec: Second) -> float:
    """Take out the mass at or beyond the barriers; returns how much."""
    out = 0.0
    if sec.down is not None:
        out += float(m[:sec.down + 1].sum())
        m[:sec.down + 1] = 0.0
    if sec.up is not None:
        out += float(m[sec.up:].sum())
        m[sec.up:] = 0.0
    return out


def march_pair(g: Grid, p: lf.SvParams, sched: Sequence[af.Segment], slices, sec: Second,
               eps: float = lf.EPS_ROW, extrapolate: int = 2) -> PairResult:
    """lsv_float.march, with a second density stepped with the first one's leverage."""
    m = lf.initial_masses(g, p.v0)
    m2 = sec.start.copy()
    gone = absorb(m2, sec.at(0))
    t = 0.0
    taus, snaps, snaps2, absd = [], [], [], []
    hist: list = []
    for si, seg in enumerate(sched):
        tb = lf.seg_tables(g, p, seg)
        bar = sec.at(si)
        for n in range(seg.nsteps):
            if slices is None:
                lam = np.ones(g.NX)
            else:
                E = lf.cond_mean_v(g, m, eps)
                lam = lf.leverage(slices.local_var(t + 0.5 * seg.dt, lf.G_FLOOR, lf.LV_CAP),
                                  lf.extrapolated(E, hist, t, seg.dt, extrapolate))
                hist = (hist + [(E, t)])[-2:]
            m = lf.step(g, m, lam, tb)
            m2 = lf.step(g, m2, lam, tb)
            if bar.absorbs(n):
                gone += absorb(m2, bar)
            t += seg.dt
        taus.append(t)
        snaps.append(m.copy())
        snaps2.append(m2.copy())
        absd.append(gone)
    ex = af.segment_expiry_index(sched)
    return PairResult(np.array(taus)[ex], [snaps[i] for i in ex], [snaps2[i] for i in ex], [absd[i] for i in ex])


# ---- closed forms: X = S/F driftless lognormal, X_0 = 1, total variance s^2 = sigma^2 T ------------------------
def _N(x):
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def bs(K: float, s: float, call: bool, X0: float = 1.0) -> float:
    d1 = (math.log(X0 / K) + 0.5 * s * s) / s
    d2 = d1 - s
    c = X0 * _N(d1) - K * _N(d2)
    return c if call else c - X0 + K


def bs_touch(H: float, s: float) -> float:
    """P(the path touches H before T), X_0 = 1, continuous monitoring (reflection with drift -sigma^2/2)."""
    h = math.log(H)
    mu = -0.5 * s * s                       # the log's drift times T
    if H > 1.0:
        return _N((-h + mu) / s) + math.exp(2.0 * mu * h / (s * s)) * _N((-h - mu) / s)
    return _N((h - mu) / s) + math.exp(2.0 * mu * h / (s * s)) * _N((h + mu) / s)


def bs_ko(K: float, H: float, s: float, call: bool) -> float:
    """Knock-out at H (up if H > 1, down if H < 1), X_0 = 1, continuous monitoring, the payoff only where it can
    be reached without crossing H: up-and-out put (K <= H), down-and-out call (K >= H).  The image of the
    driftless lognormal: price = vanilla(K) - H vanilla(K / H^2)."""
    return bs(K, s, call) - H * bs(K / (H * H), s, call)


def killed_density(z: np.ndarray, T: float, mu: float, sigma: float, lo: Optional[float], hi: Optional[float],
                   nimg: int = 12) -> np.ndarray:
    """The density at z of Z_T for Z_t = mu t + sigma W_t, Z_0 = 0, killed on reaching lo < 0 or hi > 0 (None:
    no barrier there): the driftless killed density by images, times the Girsanov factor."""
    s2 = sigma * sigma * T
    phi = (lambda u: np.exp(-0.5 * u * u / s2) / math.sqrt(2.0 * math.pi * s2))
    if lo is None and hi is None:
        q = phi(z)
    elif lo is None:
        q = phi(z) - phi(z - 2.0 * hi)
    elif hi is None:
        q = phi(z) - phi(z - 2.0 * lo)
    else:
        L = hi - lo
        q = np.zeros_like(z)
        for n in range(-nimg, nimg + 1):
            q += phi(z - 2.0 * n * L) - phi(z - 2.0 * hi + 2.0 * n * L)
    q = q * np.exp(mu * z / (sigma * sigma) - 0.5 * mu * mu * T / (sigma * sigma))
    if lo is not None:
        q = np.where(z > lo, q, 0.0)
    if hi is not None:
        q = np.where(z < hi, q, 0.0)
    return q


def bs_barrier(kappas: Sequence[float], calls: Sequence[bool], T: float, sigma: float, lo: Optional[float],
               hi: Optional[float], carry: float = 0.0, monitor_dt: float = 0.0, n: int = 40001):
    """Black-Scholes knock-outs and the survival probability, for X_t = S_t / F_0(t) a driftless lognormal
    (vol sigma) and barriers on the spot: alive while lo < ln(S_t / S_0) < hi, with F_0(t) = S_0 e^(carry t)
    (carry 0: barriers on the expiry's forward, lo < x_t < hi).  kappas: strikes / F_0(T); prices in units of
    F_0(T).  monitor_dt > 0: monitored every monitor_dt years (the BGK shift of the continuous barriers).
    Returns (prices, survival)."""
    shift = 0.5826 * sigma * math.sqrt(monitor_dt)
    lo_ = None if lo is None else lo - shift
    hi_ = None if hi is None else hi + shift
    mu = carry - 0.5 * sigma * sigma                 # Z_t = x_t + carry t
    sd = sigma * math.sqrt(T)
    a = -12.0 * sd + mu * T if lo_ is None else lo_
    b = 12.0 * sd + mu * T if hi_ is None else hi_
    z = np.linspace(a, b, n)
    dens = killed_density(z, T, mu, sigma, lo_, hi_)
    X = np.exp(z - carry * T)
    surv = float(np.trapz(dens, z))
    out = []
    for kap, c in zip(kappas, calls):
        pay = np.maximum(X - kap, 0.0) if c else np.maximum(kap - X, 0.0)
        out.append(float(np.trapz(pay * dens, z)))
    return np.array(out), surv


def bs_barrier_discrete(kappas: Sequence[float], calls: Sequence[bool], T: float, sigma: float,
                        lo: Optional[float], hi: Optional[float], carry: float = 0.0, every: float = 1.0 / 365.0,
                        first: Optional[float] = None, n: int = 8192):
    """bs_barrier with the barriers looked at only at t = first, first + every, ... up to T, and at T (first:
    default every): the killed
    density carried from one look to the next by the exact Gaussian transition (FFT convolution on a uniform
    grid of Z = x + carry t), the mass beyond the barriers taken out at each look.  Returns (prices, survival)."""
    mu = carry - 0.5 * sigma * sigma
    sd = sigma * math.sqrt(T)
    a = (lo if lo is not None else -10.0 * sd) - 8.0 * sd + min(mu * T, 0.0)
    b = (hi if hi is not None else 10.0 * sd) + 8.0 * sd + max(mu * T, 0.0)
    z = np.linspace(a, b, n)
    dz = z[1] - z[0]
    t1 = every if first is None else first
    looks = (list(np.arange(t1, T - 1e-12, every)) if t1 < T - 1e-12 else []) + [T]
    dens = np.zeros(n)
    i0 = int(np.searchsorted(z, 0.0))                 # the start: a unit mass at 0 split onto two nodes
    w1 = (0.0 - z[i0 - 1]) / dz
    dens[i0 - 1], dens[i0] = (1.0 - w1) / dz, w1 / dz
    t = 0.0
    kern_x = (np.arange(2 * n) - n) * dz
    for tl in looks:
        tau = tl - t
        g = np.exp(-0.5 * (kern_x - mu * tau) ** 2 / (sigma * sigma * tau)) / math.sqrt(2 * math.pi * sigma * sigma * tau)
        conv = np.fft.irfft(np.fft.rfft(dens, 4 * n) * np.fft.rfft(g, 4 * n), 4 * n)[n:2 * n] * dz
        dens = np.maximum(conv, 0.0)
        if lo is not None:
            dens[z <= lo] = 0.0
        if hi is not None:
            dens[z >= hi] = 0.0
        t = tl
    X = np.exp(z - carry * T)
    surv = float(dens.sum() * dz)
    out = []
    for kap, c in zip(kappas, calls):
        pay = np.maximum(X - kap, 0.0) if c else np.maximum(kap - X, 0.0)
        out.append(float((pay * dens).sum() * dz))
    return np.array(out), surv


def bgk_shift(H: float, sigma: float, dt: float) -> float:
    """Broadie-Glasserman-Kou: a barrier monitored every dt is worth a continuous one moved away from the start
    by exp(0.5826 sigma sqrt(dt))."""
    beta = 0.5826
    return H * math.exp(beta * sigma * math.sqrt(dt)) if H > 1.0 else H * math.exp(-beta * sigma * math.sqrt(dt))


def _bs_case(profile: str, sigma: float, days: float, steps: int, H: float, Ks, call: bool):
    """The march with L = 1 and xi -> 0 (Black-Scholes at sigma): knock-outs at the node nearest H and touches,
    against the closed forms at that node's level moved by the BGK shift of the march's step."""
    g = lf.make_grid(profile)
    T = days / 365.0
    p = lf.SvParams(kappa=1.0, theta=sigma * sigma, xi=1e-4, rho=0.0, v0=sigma * sigma)
    sched = lf.schedule([T], steps, damping_steps=4)
    xb = math.log(H)
    if H > 1.0:
        row = int(np.searchsorted(g.x, xb))                 # first node at or above the barrier
        sec = Second(start=lf.initial_masses(g, p.v0), up=row)
    else:
        row = int(np.searchsorted(g.x, xb, side="right")) - 1
        sec = Second(start=lf.initial_masses(g, p.v0), down=row)
    He = math.exp(g.x[row])                                 # the barrier the grid sees
    dt = sched[-1].dt
    Hc = bgk_shift(He, sigma, dt)                           # its continuous equivalent
    pair = march_pair(g, p, sched, None, sec)
    C, P = lf.node_prices(g, pair.snaps2[-1])
    got = lf.quote_prices(g, C, P, np.log(Ks), [call] * len(Ks))
    s = sigma * math.sqrt(T)
    want = [bs_ko(K, Hc, s, call) for K in Ks]
    touch = pair.absorbed[-1]
    return He, Hc, got, want, touch, bs_touch(Hc, s), dt, [bs_ko(K, He, s, call) for K in Ks], bs_touch(He, s)


def check(verbose: bool = True) -> bool:
    ok = True
    # 1. the second density started where the first starts, with no barrier, is the first
    g = lf.make_grid("coarse")
    p = lf.SvParams(kappa=6.0, theta=0.2, xi=2.7, rho=-0.2, v0=0.14)
    sched = lf.schedule([10 / 365.0, 40 / 365.0], 30)
    pair = march_pair(g, p, sched, None, Second(start=lf.initial_masses(g, p.v0)))
    same = all(np.array_equal(a, b) for a, b in zip(pair.snaps, pair.snaps2))
    ok &= same
    if verbose:
        print(f"  the second density started at 0 with no barrier equals the first: {same}")
    # 2. Black-Scholes knock-outs and touches
    for profile, sigma, days, steps, H, Ks, call in (("coarse", 0.6, 30, 120, 1.15, [0.85, 0.95, 1.0, 1.05], False),
                                                     ("coarse", 0.6, 30, 120, 0.85, [0.95, 1.0, 1.05, 1.15], True),
                                                     ("fine", 0.6, 7, 120, 1.08, [0.95, 1.0, 1.03], False),
                                                     ("coarse", 0.5, 180, 200, 0.7, [0.8, 1.0, 1.2], True)):
        He, Hc, got, want, touch, wt, dt, want0, wt0 = _bs_case(profile, sigma, days, steps, H, Ks, call)
        err = max(abs(a - b) for a, b in zip(got, want))
        err0 = max(abs(a - b) for a, b in zip(got, want0))
        good = min(err, err0) < 2e-3
        ok &= good
        if verbose:
            print(f"  BS sigma {sigma} {days}d {profile}: barrier {H} -> node {He:.4f} (BGK {Hc:.4f}, step "
                  f"{dt * 365:.2f} d); {'up-out puts' if not call else 'down-out calls'} march/at node/BGK "
                  + " ".join(f"{a:.5f}/{c:.5f}/{b:.5f}" for a, b, c in zip(got, want, want0))
                  + f"; touch {touch:.4f}/{wt0:.4f}/{wt:.4f}  {'ok' if good else 'OFF'}")
    return ok


if __name__ == "__main__":
    print("PASS" if check() else "FAIL")
