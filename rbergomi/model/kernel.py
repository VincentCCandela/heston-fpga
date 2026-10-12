"""Rough Bergomi: the kernel, its sum-of-exponentials approximation, the time
grid and the coefficients of the scheme the engine runs.

The model, under the pricing measure and on the forward F of an expiry:

    dF / F = sqrt(V_t) dW_t
    V_t    = xi0(t) exp( eta Y_t - eta^2/2 Var Y_t )
    Y_t    = int_0^t K(t - s) dZ_s,      K(tau) = sqrt(2H) tau^(H - 1/2),     Var Y_t = t^(2H)
    W      = rho Z + sqrt(1 - rho^2) Z_perp

Y is a Riemann-Liouville fractional Brownian motion: not a Markov process,
so there is no finite-dimensional PDE and the engine is a Monte Carlo
simulator.  What it runs is the hybrid scheme of Bennedsen, Lunde and
Pakkanen (2017) with kappa = 1 - the most recent cell of the integral
simulated exactly, older cells by the kernel's cell average - with one
change: the older cells are not summed as a convolution (O(n) work and O(n)
memory per step and path) but through a sum of exponentials

    K(tau) ~ sum_l w_l exp(-lam_l tau)          tau in [h_min, T_max]

so that the history is NF numbers per path, each updated by one multiply
and one multiply-add per step (section 1 of rbergomi/docs/design.md).

Cell i is (t_{i-1}, t_i] of length h_i, with Gaussians xi1, xi2, xi3:

    dZ_i = sqrt(h_i) xi1
    I_i  = int_cell K(t_i - s) dZ_s = c1 xi1 + c2 xi2              exact, jointly with dZ_i
    Y_i  = I_i + sum_l d_l G_l            d_l = exp(-lam_l h_i)
    G_l <- d_l G_l + a_l xi1              a_l = w_l phi(lam_l h_i) sqrt(h_i),  phi(z) = (1 - e^-z)/z

G_l holds the history up to the end of the previous cell; a_l xi1 is the
L2 projection of int_cell w_l exp(-lam_l (t_i - s)) dZ_s on dZ_i, i.e. the
hybrid scheme's "kernel at its cell average" factor by factor.  With the
exact kernel in place of the sum this is the BLP scheme term for term
(rb_float.simulate_hybrid), on any grid, not only a uniform one.

A cutoff.  K(tau) = sqrt(2H) tau^(H - 1/2) exp(-lg tau), lg >= 0, keeps the
power law at short lags and lets old shocks fade at the rate lg (the
"gamma kernel").  The skew still grows like T^(H - 1/2) at short expiries
but falls off faster beyond 1/lg, and Var Y_t levels off at
Gamma(2H + 1) / (2 lg)^(2H).  Nothing in the engine changes: the exact cell
takes incomplete gamma functions instead of powers, and the sum of
exponentials is the power law's with every rate moved up by lg -
exp(-lg tau) multiplies each term - so its relative error is the same.
lg = 0 is the rough Bergomi kernel, word for word.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Sequence

import numpy as np


# ----------------------------------------------------------------------
# the kernel and the exact near-field cell
# ----------------------------------------------------------------------
def kernel(tau, H: float, lg: float = 0.0):
    """K(tau) = sqrt(2H) tau^(H - 1/2) exp(-lg tau)."""
    tau = np.asarray(tau, dtype=float)
    return math.sqrt(2.0 * H) * tau ** (H - 0.5) * (np.exp(-lg * tau) if lg else 1.0)


def gamma_integral(s: float, b: float, h):
    """int_0^h u^(s-1) exp(-b u) du  (s > 0, b >= 0) = h^s e^(-bh) sum_n (bh)^n / (s (s+1) ... (s+n)):
    the lower incomplete gamma function b^-s gamma(s, bh), by its series (all terms positive)."""
    h = np.asarray(h, dtype=float)
    if b == 0.0:
        return h ** s / s
    x = b * h
    term = 1.0 / s * np.ones_like(x)
    tot = term.copy()
    n = 0
    while True:
        n += 1
        term = term * x / (s + n)
        tot = tot + term
        if np.all(term <= 1e-17 * tot) or n > 2000:
            break
    return h ** s * np.exp(-x) * tot


def near_field(h: float, H: float, lg: float = 0.0):
    """(c1, c2) with I = c1 xi1 + c2 xi2 when dZ = sqrt(h) xi1:

        Var dZ = h,  Cov(I, dZ) = int_0^h K,  Var I = int_0^h K^2
        (lg = 0: sqrt(2H) h^(H+1/2) / (H + 1/2) and h^(2H))."""
    if lg == 0.0:
        c1 = math.sqrt(2.0 * H) * h ** H / (H + 0.5)
        r = 2.0 * H / (H + 0.5) ** 2                  # <= 1, = 1 at H = 1/2 (then I = dZ)
        c2 = h ** H * math.sqrt(max(1.0 - r, 0.0))
        return c1, c2
    cov = math.sqrt(2.0 * H) * float(gamma_integral(H + 0.5, lg, h))
    var = 2.0 * H * float(gamma_integral(2.0 * H, 2.0 * lg, h))
    c1 = cov / math.sqrt(h)
    return c1, math.sqrt(max(var - c1 * c1, 0.0))


def phi(z):
    """(1 - e^-z) / z, the cell average of exp(-z u), u in [0, 1]; phi(0) = 1."""
    z = np.asarray(z, dtype=float)
    out = np.ones_like(z)
    big = z > 1e-8
    out[big] = -np.expm1(-z[big]) / z[big]
    small = ~big
    out[small] = 1.0 - 0.5 * z[small]
    return out


# ----------------------------------------------------------------------
# non-negative least squares (Lawson and Hanson), for the kernel fit
# ----------------------------------------------------------------------
def nnls(A: np.ndarray, b: np.ndarray, max_iter: int = 1000) -> np.ndarray:
    """argmin |A x - b|_2 subject to x >= 0."""
    m, n = A.shape
    passive = np.zeros(n, dtype=bool)
    x = np.zeros(n)
    w = A.T @ (b - A @ x)
    tol = 1e-12 * max(1.0, float(np.abs(A).max()) * float(np.abs(b).max()))
    it = 0
    while (~passive).any() and w[~passive].max() > tol and it < max_iter:
        j = int(np.argmax(np.where(passive, -np.inf, w)))
        passive[j] = True
        while True:
            it += 1
            z = np.zeros(n)
            z[passive] = np.linalg.lstsq(A[:, passive], b, rcond=None)[0]
            if (z[passive] > 0.0).all():
                x = z
                break
            neg = passive & (z <= 0.0)
            alpha = float(np.min(x[neg] / (x[neg] - z[neg])))
            x = x + alpha * (z - x)
            passive &= x > 1e-300
            x[~passive] = 0.0
            if it >= max_iter:
                break
        w = A.T @ (b - A @ x)
    return x


@dataclass
class Soe:
    """K(tau) ~ sum_l w[l] exp(-lam[l] tau) on [tau_min, tau_max]."""
    H: float
    lam: np.ndarray
    w: np.ndarray
    tau_min: float
    tau_max: float
    max_rel_err: float          # worst |fit / K - 1| on a fine grid of [tau_min, tau_max]

    def __call__(self, tau):
        tau = np.asarray(tau, dtype=float)
        return np.exp(-np.multiply.outer(tau, self.lam)) @ self.w

    @property
    def nf(self) -> int:
        return len(self.lam)


def soe_fit(H: float, tau_min: float, tau_max: float, nf: int, samples: int = 600) -> Soe:
    """Fit nf exponentials to the kernel in relative terms.

    Nodes: lam = 0 (a factor that never decays: it carries the kernel's
    level at the longest lags, and all of it at H = 1/2) and nf - 1 rates
    spaced geometrically from lo/tau_max to hi/tau_min.  Weights: the
    non-negative least-squares fit of fit/K - 1 on log-spaced samples.
    Non-negative weights keep every factor a positively weighted part of
    the same history, so no two factors cancel - which is what lets the
    engine give each one the same fixed-point format.  The two ends of the
    node range are picked from a few candidates by the worst relative error.
    Accuracy (worst relative error), from model/exp_kernel.py:

        nf    tau_max/tau_min = 1e3    1e4
         8           2e-3              7e-3
        10           3e-4              1.5e-3
        12           1e-4              3e-4
    """
    if not (0.0 < H <= 0.5):
        raise ValueError("H must be in (0, 1/2]")
    if not (0.0 < tau_min < tau_max):
        raise ValueError("need 0 < tau_min < tau_max")
    tau = np.geomspace(tau_min, tau_max, samples)
    K = kernel(tau, H)
    fine = np.geomspace(tau_min, tau_max, 8 * samples)
    Kf = kernel(fine, H)
    best = None
    for lo in (0.1, 0.3, 1.0):
        for hi in (1.0, 3.0, 10.0):
            if nf == 1:
                lam = np.zeros(1)
            else:
                lam = np.concatenate([[0.0], np.geomspace(lo / tau_max, hi / tau_min, nf - 1)])
            A = np.exp(-np.multiply.outer(tau, lam)) / K[:, None]
            w = nnls(A, np.ones(len(tau)))
            err = float(np.abs(np.exp(-np.multiply.outer(fine, lam)) @ w / Kf - 1.0).max())
            if best is None or err < best[0]:
                best = (err, lam, w)
            if nf == 1:
                break
        if nf == 1:
            break
    err, lam, w = best
    return Soe(H=H, lam=lam, w=w, tau_min=tau_min, tau_max=tau_max, max_rel_err=err)


# ----------------------------------------------------------------------
# time grid: segments of uniform steps that end on the expiries
# ----------------------------------------------------------------------
@dataclass
class Schedule:
    expiries: np.ndarray            # years, ascending; segment s ends on expiries[s]
    nsteps: List[int]               # steps per segment

    def __post_init__(self):
        self.expiries = np.asarray(self.expiries, dtype=float)
        if len(self.expiries) != len(self.nsteps) or len(self.nsteps) == 0:
            raise ValueError("one step count per expiry")
        if (np.diff(self.expiries) <= 0.0).any() or self.expiries[0] <= 0.0:
            raise ValueError("expiries must be positive and increasing")
        if min(self.nsteps) < 1:
            raise ValueError("every segment needs a step")

    @property
    def nseg(self) -> int:
        return len(self.nsteps)

    @property
    def h(self) -> np.ndarray:
        """step length of each segment"""
        start = np.concatenate([[0.0], self.expiries[:-1]])
        return (self.expiries - start) / np.asarray(self.nsteps, dtype=float)

    @property
    def nstep(self) -> int:
        return int(sum(self.nsteps))

    @property
    def step_seg(self) -> np.ndarray:
        """segment of every step"""
        return np.repeat(np.arange(self.nseg), self.nsteps)

    @property
    def step_h(self) -> np.ndarray:
        return self.h[self.step_seg]

    @property
    def times(self) -> np.ndarray:
        """t_0 = 0, t_1, ..., t_n: the grid (the expiries are on it exactly)"""
        t = [0.0]
        start = 0.0
        for s, n in enumerate(self.nsteps):
            end = float(self.expiries[s])
            t += list(start + (end - start) * np.arange(1, n + 1) / n)
            start = end
        t = np.array(t)
        t[np.cumsum(self.nsteps)] = self.expiries          # no rounding drift at the expiries
        return t

    @property
    def step_end(self) -> np.ndarray:
        """index (1..n) of the grid point that ends each segment"""
        return np.cumsum(self.nsteps)


def make_schedule(expiries: Sequence[float], per_expiry: int = 32, min_steps: int = 8,
                  max_total: int = 1024) -> Schedule:
    """Steps for a chain: segment s gets ceil(per_expiry (T_s - T_{s-1}) / T_s)
    steps, at least min_steps.  Every expiry then sees steps no longer than
    T_s / per_expiry over its own last stretch, and the first one exactly
    per_expiry steps; a chain of expiries a factor r apart costs about
    per_expiry (1 - 1/r) steps per expiry (model/exp_schedule.py has the
    accuracy).  min_steps must be at least the engine's lane count (the
    histogram unit takes one segment's paths while the next is computed)."""
    T = np.asarray(sorted(expiries), dtype=float)
    start = np.concatenate([[0.0], T[:-1]])
    n = [max(min_steps, int(math.ceil(per_expiry * (b - a) / b - 1e-9))) for a, b in zip(start, T)]
    if sum(n) > max_total:
        raise ValueError(f"the schedule needs {sum(n)} steps, more than {max_total}")
    return Schedule(T, n)


# ----------------------------------------------------------------------
# coefficients of the scheme (natural units: Y, not eta Y / ln 2)
# ----------------------------------------------------------------------
@dataclass
class SchemeCoefs:
    """Per segment: near field c1, c2; per segment and factor: decay d, injection a."""
    c1: np.ndarray                  # (nseg,)
    c2: np.ndarray                  # (nseg,)
    d: np.ndarray                   # (nseg, nf)
    a: np.ndarray                   # (nseg, nf)
    soe: Soe = None
    extra: dict = field(default_factory=dict)


def scheme_coefs(sch: Schedule, H: float, nf: int, soe: Soe = None, lg: float = 0.0) -> SchemeCoefs:
    """The fit covers every lag the history can be asked for: from the
    shortest step to the last expiry.  lg: the kernel's cutoff rate (the power
    law's exponentials, each decaying lg faster)."""
    h = sch.h
    if soe is None:
        tau_max = float(sch.expiries[-1])
        tau_min = float(h.min())
        if tau_min >= tau_max:
            tau_min = 0.5 * tau_max
        soe = soe_fit(H, tau_min, tau_max, nf)
    lam = soe.lam + lg if lg else soe.lam
    c = np.array([near_field(x, H, lg) for x in h])
    d = np.exp(-np.outer(h, lam))
    a = soe.w[None, :] * phi(np.outer(h, lam)) * np.sqrt(h)[:, None]
    return SchemeCoefs(c1=c[:, 0], c2=c[:, 1], d=d, a=a, soe=soe)


def leverage_beta(h, H: float, eta: float):
    """beta = (eta/2) sqrt(2H) h^H / ((H + 1/2)(H + 3/2)).

    Over a cell of length h the variance moves with J_t = int_{t_{i-1}}^t K(t - s) dZ_s,
    so int sqrt(V) dZ = sqrt(V_{i-1}) (dZ + (eta/2) int J dZ + ...).  The projection of
    (eta/2) int J dZ on xi1^2 - 1 (xi1 = dZ / sqrt(h)) is beta sqrt(h): the left-point
    step leaves out sqrt(v) beta (xi1^2 - 1) per cell, the leverage inside the cell
    (model/exp_euler.py).  The same constant gives the short-time at-the-money skew
    (rb_float.skew_formula)."""
    return 0.5 * eta * math.sqrt(2.0 * H) * np.asarray(h, dtype=float) ** H / ((H + 0.5) * (H + 1.5))


def scheme_variance(sch: Schedule, c1, c2, d, a) -> np.ndarray:
    """Var Y at t_0 .. t_n for the recursion above, exactly, for whatever
    coefficients are given (the engine's are rounded: the host passes them
    back in here, so that the compensator matches the arithmetic the engine
    actually does).  Returns an array of n + 1 values, the first 0."""
    seg = sch.step_seg
    nf = d.shape[1]
    C = np.zeros((nf, nf))                  # covariance of the history factors G
    out = np.zeros(sch.nstep + 1)
    for i, s in enumerate(seg):
        ds = d[s]
        Hc = ds[:, None] * C * ds[None, :]  # covariance of d_l G_l
        out[i + 1] = c1[s] ** 2 + c2[s] ** 2 + Hc.sum()
        # G <- d G + a xi1: xi1 is independent of the old G, so
        C = Hc + np.outer(a[s], a[s])
    return out


def model_variance(times, H: float, lg: float = 0.0) -> np.ndarray:
    """Var Y_t = int_0^t K^2: t^(2H), or with a cutoff 2H int_0^t u^(2H-1) exp(-2 lg u) du."""
    if lg == 0.0:
        return np.asarray(times, dtype=float) ** (2.0 * H)
    return 2.0 * H * gamma_integral(2.0 * H, 2.0 * lg, times)
