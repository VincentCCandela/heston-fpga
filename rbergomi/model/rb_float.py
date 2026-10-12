"""Float64 references for the rough Bergomi engine.

    simulate_soe      the engine's scheme (kernel.py) on any schedule, from given Gaussians: what the
                      fixed-point model (rb_fixed.py) is measured against, Gaussian for Gaussian
    simulate_hybrid   Bennedsen-Lunde-Pakkanen hybrid scheme, kappa = 1, uniform grid, the far field
                      as a convolution with the kernel at the optimal points b*_k: the textbook scheme
    simulate_exact    the variance process exact in law on the grid: Cholesky factor of the joint law
                      of (Y at the grid points, increments of Z)

All three move the forward with the same step,

    X_i = X_{i-1} + sqrt(v_i / N_i) (rho xi1_i + rho' xi3_i + lev rho beta_i (xi1_i^2 - 1)) - v_i / 2
    v_i = xi0bar_i h_i exp(eta Y_{i-1} - eta^2/2 VarY_{i-1}),   N_i = 1 + 2 (lev rho beta_i)^2

(xi0bar_i: the forward variance curve averaged over cell i, so E[sum v_i]
is the variance swap exactly; rho' = sqrt(1 - rho^2)), and all three take
dZ_i = sqrt(h_i) xi1_i, so with the same xi1 they differ only in how Y is
built from the past.  lev = 0 is the textbook left-point (Ito) step.  lev =
1 adds the leverage that step leaves out inside every cell: the variance
moves with dZ during the cell, and the projection of int sqrt(V) dZ -
sqrt(V_{i-1}) dZ on xi1^2 - 1 is sqrt(v_i) beta_i (kernel.leverage_beta).
1/N_i keeps the step's variance at exactly v_i, and the compensator v_i/2
then makes exp(X) a martingale up to O(v^(3/2)).  Without that term the
skew converges like h^(2H) - hardly at all for H ~ 0.1 - and the wings are
off by vol points at any affordable step count (model/exp_euler.py).
VarY is the scheme's own variance of Y ("scheme", the default: E[V_t] =
xi0(t) exactly for the discretised process) or t^(2H) ("model", what most
published implementations use).

Prices are normalised undiscounted puts p(k) = E[(K - F_T)^+] / K as a
function of k = ln(K / F_0), from X = ln(F_T / F_0) at each expiry.  (The
PDE engine's x = ln(F/K) is -k.)
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Union

import numpy as np

from kernel import (Schedule, SchemeCoefs, kernel, leverage_beta, model_variance, near_field, scheme_coefs,
                    scheme_variance)

Xi0 = Union[float, Sequence[float], Callable]


@dataclass
class RbParams:
    H: float
    eta: float
    rho: float
    xi0: Xi0                     # a number, one level per segment, or a function of t (vectorised)
    lg: float = 0.0              # the kernel's cutoff rate (kernel.py): 0 is rough Bergomi
    lam: float = 0.0             # jumps in the forward, independent of the variance (host side only,
    mu_j: float = 0.0            #   rbfpga/client.py): lam per year, log sizes N(mu_j, delta^2);
    delta: float = 0.1           #   lam = 0 is rough Bergomi


class PiecewiseXi0:
    """A forward variance curve constant between given times: levels[s] on (times[s-1], times[s]]
    (times[-1] = 0), the last level beyond.  Cell averages are exact (xi0_cells), so a schedule
    whose cells straddle the curve's steps - another chain's expiries - keeps every cell's variance
    swap, and the total variance to any time."""
    def __init__(self, times, levels):
        self.times = np.asarray(times, dtype=float)
        self.levels = np.asarray(levels, dtype=float)
        if len(self.times) != len(self.levels) or (np.diff(self.times) <= 0).any():
            raise ValueError("one level per time, times increasing")

    def __call__(self, t):
        i = np.minimum(np.searchsorted(self.times, np.asarray(t, dtype=float), side="left"), len(self.levels) - 1)
        return self.levels[i]

    def integral(self, t):
        """int_0^t xi0"""
        t = np.asarray(t, dtype=float)
        edges = np.concatenate([[0.0], self.times[:-1]])
        lo = np.minimum(t[..., None], edges)
        hi = np.minimum(t[..., None], np.concatenate([self.times[:-1], [np.inf]]))
        return ((hi - lo) * self.levels).sum(axis=-1)

    def cell_average(self, a, b):
        return (self.integral(b) - self.integral(a)) / (np.asarray(b, dtype=float) - np.asarray(a, dtype=float))


def xi0_cells(sch: Schedule, xi0: Xi0) -> np.ndarray:
    """The forward variance curve averaged over every cell of the schedule."""
    if hasattr(xi0, "cell_average"):
        t = sch.times
        return xi0.cell_average(t[:-1], t[1:])
    if callable(xi0):
        t = sch.times
        a, b = t[:-1], t[1:]
        m = 0.5 * (a + b)
        return (xi0(a) + 4.0 * xi0(m) + xi0(b)) / 6.0           # Simpson, per cell
    lev = np.asarray(xi0, dtype=float)
    if lev.ndim == 0:
        return np.full(sch.nstep, float(lev))
    if len(lev) != sch.nseg:
        raise ValueError("xi0: one level per segment")
    return lev[sch.step_seg]


def gaussians(npaths: int, nstep: int, rng: np.random.Generator, antithetic: bool = False):
    """(xi1, xi2, xi3), each (npaths, nstep); antithetic: path 2m+1 is path 2m negated."""
    if antithetic:
        if npaths % 2:
            raise ValueError("antithetic pairs need an even number of paths")
        z = rng.standard_normal((3, npaths // 2, nstep))
        g = np.empty((3, npaths, nstep))
        g[:, 0::2] = z
        g[:, 1::2] = -z
    else:
        g = rng.standard_normal((3, npaths, nstep))
    return g[0], g[1], g[2]


def _forward(sch: Schedule, p: RbParams, Y: np.ndarray, varY: np.ndarray, xi1, xi3, lev: float = 1.0,
             path: bool = False) -> np.ndarray:
    """X at every expiry from Y at t_0..t_{n-1} (Y[:, i] is Y at t_i, Y[:, 0] = 0); path: X at every
    grid point t_0 .. t_n instead, (npaths, n + 1)."""
    vh = xi0_cells(sch, p.xi0) * sch.step_h                     # deterministic part of v_i
    rr = math.sqrt(max(1.0 - p.rho * p.rho, 0.0))
    mb = lev * p.rho * leverage_beta(sch.step_h, p.H, p.eta)   # rho beta per step
    nrm = 1.0 / np.sqrt(1.0 + 2.0 * mb * mb)
    npaths = Y.shape[0]
    X = np.zeros(npaths)
    out = np.zeros((npaths, sch.nseg))
    full = np.zeros((npaths, sch.nstep + 1)) if path else None
    ends = set(int(e) for e in sch.step_end)
    seg_of_end = {int(e): s for s, e in enumerate(sch.step_end)}
    for i in range(sch.nstep):
        v = vh[i] * np.exp(p.eta * Y[:, i] - 0.5 * p.eta * p.eta * varY[i])
        x1 = xi1[:, i]
        X += np.sqrt(v) * nrm[i] * (p.rho * x1 + rr * xi3[:, i] + mb[i] * (x1 * x1 - 1.0)) - 0.5 * v
        if path:
            full[:, i + 1] = X
        if i + 1 in ends:
            out[:, seg_of_end[i + 1]] = X
    return full if path else out


def path_statistics(sch: Schedule, Xp: np.ndarray, specs) -> (np.ndarray, np.ndarray):
    """What the engine's histograms receive, from paths X = ln(F/F_0) at every grid point (Xp:
    (npaths, n + 1)), in float64.  specs: one rb_fixed.PathSpec-like object per segment (stat,
    window, up, down).  A window starts at t_0 or, with window set, at the segment's start t_w;
    its dates are t_w and every grid point after it, its fixings the grid points after it.
    Returns (R, knocked), each (npaths, nseg): R as a ratio to F at the window's start - the forward
    at the expiry ("fwd"), the largest or smallest value on the window's dates ("max", "min"), the
    average over its fixings ("avg") - and whether the path reached a barrier on those dates."""
    ends = [0] + [int(e) for e in sch.step_end]
    R = np.zeros((Xp.shape[0], sch.nseg))
    kn = np.zeros((Xp.shape[0], sch.nseg), dtype=bool)
    iw = 0
    for s, ps in enumerate(specs):
        if ps.window:
            iw = ends[s]
        rel = Xp[:, iw:ends[s + 1] + 1] - Xp[:, iw:iw + 1]       # dates of the window up to this expiry
        top, bot = rel.max(axis=1), rel.min(axis=1)
        R[:, s] = np.exp({"fwd": rel[:, -1], "max": top, "min": bot}[ps.stat]) if ps.stat != "avg" else \
            np.exp(rel[:, 1:]).mean(axis=1)
        if ps.up is not None:
            kn[:, s] |= top >= math.log(ps.up)
        if ps.down is not None:
            kn[:, s] |= bot <= math.log(ps.down)
    return R, kn


# ----------------------------------------------------------------------
# the engine's scheme
# ----------------------------------------------------------------------
def simulate_soe(sch: Schedule, p: RbParams, xi1, xi2, xi3, nf: int = 8, coefs: SchemeCoefs = None,
                 compensator: str = "scheme", return_y: bool = False, lev: float = 1.0, path: bool = False):
    """X = ln(F_T/F_0) at every expiry, (npaths, nseg); path: at every grid point, (npaths, n + 1)."""
    if coefs is None:
        coefs = scheme_coefs(sch, p.H, nf, lg=p.lg)
    seg = sch.step_seg
    npaths = xi1.shape[0]
    G = np.zeros((npaths, coefs.d.shape[1]))
    Y = np.zeros((npaths, sch.nstep + 1))
    for i in range(sch.nstep):
        s = seg[i]
        Hh = G * coefs.d[s]
        Y[:, i + 1] = coefs.c1[s] * xi1[:, i] + coefs.c2[s] * xi2[:, i] + Hh.sum(axis=1)
        G = Hh + np.outer(xi1[:, i], coefs.a[s])
    if compensator == "scheme":
        varY = scheme_variance(sch, coefs.c1, coefs.c2, coefs.d, coefs.a)
    else:
        varY = model_variance(sch.times, p.H, p.lg)
    X = _forward(sch, p, Y, varY, xi1, xi3, lev, path=path)
    return (X, Y, varY) if return_y else X


# ----------------------------------------------------------------------
# the textbook hybrid scheme (uniform grid)
# ----------------------------------------------------------------------
def hybrid_weights(n: int, h: float, H: float) -> np.ndarray:
    """g[k] for k = 0..n: g[1] unused (exact cell), g[k] = K(b*_k h) for k >= 2 with
    b*_k = ((k^(a+1) - (k-1)^(a+1)) / (a+1))^(1/a), a = H - 1/2: the kernel at the point
    where it equals its average over the cell [(k-1)h, kh] (BLP 2017, eq. (2.8))."""
    g = np.zeros(n + 1)
    a = H - 0.5
    k = np.arange(2, n + 1, dtype=float)
    if abs(a) < 1e-12:
        g[2:] = 1.0
        return g
    b = ((k ** (a + 1.0) - (k - 1.0) ** (a + 1.0)) / (a + 1.0)) ** (1.0 / a)
    g[2:] = kernel(b * h, H)
    return g


def simulate_hybrid(T: float, n: int, p: RbParams, xi1, xi2, xi3, compensator: str = "scheme",
                    return_y: bool = False, lev: float = 1.0):
    """One expiry T, n uniform steps.  Returns X at T, (npaths, 1)."""
    sch = Schedule([T], [n])
    h = T / n
    c1, c2 = near_field(h, p.H)
    g = hybrid_weights(n, h, p.H)
    dZ = math.sqrt(h) * xi1
    npaths = xi1.shape[0]
    # far field: Y_i = sum_{k=2}^{i} g[k] dZ_{i-k+1}  (cells are 1-based; column j-1 holds cell j)
    L = 1 << int(math.ceil(math.log2(2 * n)))
    conv = np.fft.irfft(np.fft.rfft(dZ, L, axis=1) * np.fft.rfft(g[1:n + 1] * (np.arange(1, n + 1) >= 2), L), L,
                        axis=1)
    Y = np.zeros((npaths, n + 1))
    # cell i (1-based) ends at t_i: near field of cell i plus conv of cells 1..i-1
    # conv[:, m] = sum_j gg[j] dZ[:, m - j] with gg[j] = g[j + 1]  ->  Y_i uses m = i - 1
    Y[:, 1:] = c1 * xi1 + c2 * xi2 + conv[:, :n]
    if compensator == "scheme":
        var = np.zeros(n + 1)
        far = np.cumsum(g[2:] ** 2 * h)
        var[1:] = c1 * c1 + c2 * c2
        var[2:] += far[:n - 1]
    else:
        var = model_variance(sch.times, p.H)
    X = _forward(sch, p, Y, var, xi1, xi3, lev)
    return (X, Y, var) if return_y else X


# ----------------------------------------------------------------------
# the variance process exact on the grid
# ----------------------------------------------------------------------
_GL_X, _GL_W = np.polynomial.legendre.leggauss(24)


def _cov_yy(a: float, D: float, H: float) -> float:
    """2H int_0^a u^al (u + D)^al du, al = H - 1/2 (Cov(Y_s, Y_t), s = a <= t = a + D)."""
    al = H - 0.5
    if D <= 0.0:
        return a ** (2.0 * H)
    # u = a v^(1/(al+1)) removes the u^al singularity: integrand (a v^p + D)^al, p = 1/(al+1);
    # it changes fast near v ~ (D/a)^(1/p), so integrate on a graded mesh
    p = 1.0 / (al + 1.0)
    vk = min((D / a) ** (1.0 / p), 1.0)
    edges = np.unique(np.concatenate([[0.0], np.geomspace(max(vk * 1e-3, 1e-14), 1.0, 40)]))
    tot = 0.0
    for lo, hi in zip(edges[:-1], edges[1:]):
        v = 0.5 * (hi - lo) * _GL_X + 0.5 * (hi + lo)
        tot += 0.5 * (hi - lo) * float(_GL_W @ (a * v ** p + D) ** al)
    return 2.0 * H * a ** (al + 1.0) / (al + 1.0) * tot


def exact_factor(times: np.ndarray, H: float):
    """Lower Cholesky factor of Cov(dZ_1..dZ_n, Y_1..Y_n) (2n x 2n)."""
    t = np.asarray(times, dtype=float)
    n = len(t) - 1
    C = np.zeros((2 * n, 2 * n))
    h = np.diff(t)
    C[np.arange(n), np.arange(n)] = h
    s = math.sqrt(2.0 * H) / (H + 0.5)
    for i in range(1, n + 1):
        # Cov(Y_i, dZ_j) = int over cell j (up to t_i) of K(t_i - s) ds
        j = np.arange(1, i + 1)
        C[n + i - 1, j - 1] = s * ((t[i] - t[j - 1]) ** (H + 0.5) - (t[i] - t[j]) ** (H + 0.5))
        for k in range(1, i + 1):
            C[n + i - 1, n + k - 1] = _cov_yy(t[k], t[i] - t[k], H)
    C = np.tril(C) + np.tril(C, -1).T
    return np.linalg.cholesky(C)


def simulate_exact(sch: Schedule, p: RbParams, xi1, xi2, xi3, factor: Optional[np.ndarray] = None,
                   return_y: bool = False, lev: float = 1.0, path: bool = False):
    """X at every expiry (path: at every grid point).  dZ_i = sqrt(h_i) xi1_i (the first block
    of the factor is diagonal), the rest of Y from xi2 through the factor."""
    t = sch.times
    n = sch.nstep
    Lf = exact_factor(t, p.H) if factor is None else factor
    z = np.concatenate([xi1, xi2], axis=1)                       # (npaths, 2n)
    YY = z @ Lf[n:].T                                            # Y_1..Y_n
    Y = np.zeros((xi1.shape[0], n + 1))
    Y[:, 1:] = YY
    X = _forward(sch, p, Y, model_variance(t, p.H), xi1, xi3, lev, path=path)
    return (X, Y, model_variance(t, p.H)) if return_y else X


# ----------------------------------------------------------------------
# prices
# ----------------------------------------------------------------------
_erfc = np.frompyfunc(math.erfc, 1, 1)


def norm_cdf(x):
    return 0.5 * np.asarray(_erfc(-np.asarray(x, dtype=float) / math.sqrt(2.0)), dtype=float)


def put_black(k, w):
    """Normalised undiscounted Black put E[(1 - e^(X - k))^+], X ~ N(-w/2, w), w = total variance."""
    k = np.asarray(k, dtype=float)
    w = np.asarray(w, dtype=float)
    s = np.sqrt(np.maximum(w, 1e-300))
    d1 = (-k + 0.5 * w) / s
    d2 = d1 - s
    p = norm_cdf(-d2) - np.exp(-k) * norm_cdf(-d1)
    return np.where(w > 0.0, p, np.maximum(1.0 - np.exp(-k), 0.0))


def call_black(k, w):
    """E[(e^(X - k) - 1)^+] = put + e^-k - 1 (parity)."""
    return put_black(k, w) + np.exp(-np.asarray(k, dtype=float)) - 1.0


def implied_vol(p, k, T, call: bool = False):
    """Black implied vol from a normalised put (or call) price; nan outside the no-arbitrage range."""
    p = np.atleast_1d(np.asarray(p, dtype=float))
    k = np.broadcast_to(np.asarray(k, dtype=float), p.shape)
    out = np.full(p.shape, np.nan)
    for idx in np.ndindex(p.shape):
        kk, pp = float(k[idx]), float(p[idx])
        f = call_black if call else put_black
        lo_p = float(f(kk, 0.0))
        if not (lo_p < pp < (math.exp(-kk) if call else 1.0)):
            continue
        lo, hi = 0.0, 1.0
        while float(f(kk, hi)) < pp and hi < 1e4:
            hi *= 4.0
        for _ in range(100):
            mid = 0.5 * (lo + hi)
            if float(f(kk, mid)) < pp:
                lo = mid
            else:
                hi = mid
        out[idx] = math.sqrt(0.5 * (lo + hi) / T)
    return out if out.size > 1 else out[0]


def mc_puts(X: np.ndarray, k) -> np.ndarray:
    """mean over paths of (1 - e^(X - k))^+ for every k; X is (npaths,)."""
    k = np.atleast_1d(np.asarray(k, dtype=float))
    return np.maximum(1.0 - np.exp(X[:, None] - k[None, :]), 0.0).mean(axis=0)


def mc_otm(X: np.ndarray, k) -> np.ndarray:
    """Out-of-the-money prices: puts for k <= 0, calls for k > 0."""
    k = np.atleast_1d(np.asarray(k, dtype=float))
    e = np.exp(X[:, None] - k[None, :])
    return np.where(k <= 0.0, np.maximum(1.0 - e, 0.0).mean(axis=0), np.maximum(e - 1.0, 0.0).mean(axis=0))


def otm_vols(X: np.ndarray, k, T: float) -> np.ndarray:
    k = np.atleast_1d(np.asarray(k, dtype=float))
    p = mc_otm(X, k)
    return np.array([implied_vol(pp, kk, T, call=kk > 0.0) for pp, kk in zip(p, k)])


def skew_formula(H: float, eta: float, rho: float, T):
    """ATM skew d sigma_BS / dk at first order in eta (Bergomi-Guyon 2012), flat xi0:
    rho eta sqrt(2H) / (2 (H + 1/2)(H + 3/2)) T^(H - 1/2) - independent of xi0, and the
    T -> 0 limit of the skew for any eta (Bayer, Friz, Gulisashvili, Horvath, Stemper 2019)."""
    return rho * eta * math.sqrt(2.0 * H) / (2.0 * (H + 0.5) * (H + 1.5)) * np.asarray(T, dtype=float) ** (H - 0.5)


if __name__ == "__main__":
    # Self-checks of the references against each other and against what is known in closed form.
    rng = np.random.default_rng(20261008)
    ok = True

    # 1. the near field: (dZ, I) from c1, c2 has the right covariance
    H, h = 0.1, 1e-3
    c1, c2 = near_field(h, H)
    x1, x2 = rng.standard_normal((2, 400000))
    dz, I = math.sqrt(h) * x1, c1 * x1 + c2 * x2
    cov_exact = math.sqrt(2 * H) * h ** (H + 0.5) / (H + 0.5)
    e1 = abs(np.mean(dz * I) / cov_exact - 1.0)
    e2 = abs(np.var(I) / h ** (2 * H) - 1.0)
    print(f"near field, 400k draws: Cov(I, dZ) off by {e1:.1e}, Var I off by {e2:.1e} (sampling error ~3e-3)")
    ok &= e1 < 1e-2 and e2 < 1e-2

    # 2. variance of the schemes' Y against t^(2H)
    sch = Schedule([1 / 365, 7 / 365, 30 / 365, 0.25, 1.0], [32, 24, 24, 24, 24])
    for H in (0.05, 0.1, 0.3, 0.5):
        co = scheme_coefs(sch, H, 10)
        v = scheme_variance(sch, co.c1, co.c2, co.d, co.a)
        rel = np.abs(v[1:] / model_variance(sch.times[1:], H) - 1.0)
        print(f"H={H:4.2f}: SOE scheme Var Y / t^2H - 1: worst {rel.max():.1e} (kernel fit {co.soe.max_rel_err:.1e})")
        ok &= rel.max() < 0.02

    # 3. SOE scheme = hybrid scheme up to the kernel fit, with the same Gaussians (uniform grid)
    p = RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=0.235 ** 2)
    T, n, npaths = 0.5, 128, 20000
    g = gaussians(npaths, n, rng)
    Xh = simulate_hybrid(T, n, p, *g)[:, 0]
    for nf in (8, 10, 12):
        Xs = simulate_soe(Schedule([T], [n]), p, *g, nf=nf)[:, 0]
        ks = np.array([-0.3, -0.1, 0.0, 0.1, 0.2])
        d = np.abs(mc_otm(Xs, ks) - mc_otm(Xh, ks)) / (0.4 * math.sqrt(T))      # ~ implied vol difference
        print(f"SOE ({nf} factors) vs hybrid, same Gaussians: rms |X diff| {np.sqrt(np.mean((Xs - Xh) ** 2)):.1e}, "
              f"worst price diff ~ {d.max() * 100:.3f} vol pts")
        ok &= d.max() < 0.003

    # 4. martingale and the variance swap: E[F_T/F_0] = 1, E[sum v] = int xi0
    sch = Schedule([2 / 365, 0.1, 0.5], [32, 32, 32])
    lev = [0.6, 0.4, 0.3]
    p = RbParams(H=0.1, eta=2.0, rho=-0.7, xi0=lev)
    g = gaussians(60000, sch.nstep, rng, antithetic=True)
    X = simulate_soe(sch, p, *g, nf=10)
    m = np.exp(X).mean(axis=0) - 1.0
    se = np.exp(X).std(axis=0) / math.sqrt(X.shape[0])
    print("E[F_T/F_0] - 1 at the three expiries: " + ", ".join(f"{a:+.1e} ({abs(a) / b:.1f} s.e.)" for a, b in zip(m, se)))
    ok &= bool((np.abs(m) < 4 * se).all())

    # 5. eta = 0: deterministic variance, Black-Scholes with the integrated curve
    p0 = RbParams(H=0.1, eta=0.0, rho=-0.7, xi0=lev)
    X0 = simulate_soe(sch, p0, *g, nf=10)
    w = np.cumsum(np.asarray(lev) * np.diff(np.concatenate([[0.0], sch.expiries])))
    worst = 0.0
    for s in range(3):
        ks = np.array([-0.2, 0.0, 0.2]) * math.sqrt(w[s] / 0.04)
        pm = mc_puts(X0[:, s], ks)
        pb = put_black(ks, w[s])
        sd = np.maximum(1.0 - np.exp(X0[:, s][:, None] - ks[None, :]), 0.0).std(axis=0) / math.sqrt(X0.shape[0])
        worst = max(worst, float(np.max(np.abs(pm - pb) / sd)))
    print(f"eta = 0 against Black-Scholes: worst {worst:.1f} standard errors (antithetic pairs make this conservative)")
    ok &= worst < 4.0

    # 6. hybrid and SOE against the exact variance process, 6 months, statistically
    p = RbParams(H=0.1, eta=1.5, rho=-0.8, xi0=0.09)
    T, n = 0.5, 48
    sch = Schedule([T], [n])
    Lf = exact_factor(sch.times, p.H)
    ks = np.array([-0.2, -0.1, 0.0, 0.1])
    res = {"exact": [], "hybrid": [], "soe": []}
    for rep in range(4):
        g = gaussians(40000, n, rng)
        res["exact"].append(mc_otm(simulate_exact(sch, p, *g, factor=Lf)[:, 0], ks))
        res["hybrid"].append(mc_otm(simulate_hybrid(T, n, p, *g)[:, 0], ks))
        res["soe"].append(mc_otm(simulate_soe(sch, p, *g, nf=10)[:, 0], ks))
    for name in ("hybrid", "soe"):
        dif = np.array(res[name]) - np.array(res["exact"])
        mean, se = dif.mean(axis=0), dif.std(axis=0, ddof=1) / 2.0
        vega = math.sqrt(T) * 0.4
        print(f"{name:6s} - exact, 4 x 40k paths, {n} steps: " +
              ", ".join(f"k={kk:+.1f}: {mm / vega * 100:+.2f}+-{ss / vega * 100:.2f}" for kk, mm, ss in zip(ks, mean, se))
              + " vol pts")
    print("PASS" if ok else "FAIL")
    raise SystemExit(0 if ok else 1)
