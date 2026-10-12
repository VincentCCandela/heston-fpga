"""Floating-point reference for the Bates extension of the PDE engine.

Bates = Heston + lognormal jumps in the price: jumps arrive at rate lam, and
a jump multiplies the price by e^Y with Y ~ N(mu, delta^2).  For the
normalised put p(x, v, tau), x = ln(F/K), the PDE becomes a PIDE:

    p_tau = L_heston p  -  lam*kbar p_x  +  lam (E[p(x + Y)] - p)
    kbar  = E[e^Y] - 1 = exp(mu + delta^2/2) - 1

Three decisions turn this into something the engine can do.

1. Moving frame.  With z = x - lam*kbar*tau the drift term disappears
   exactly (no coefficient of L_heston depends on x), so the grid is used
   as it is and a quote at (x, T) is simply sampled at z = x - lam*kbar*T.
   The payoff kink stays at z = 0, where the grid is fine.

2. Slope form of the jump operator.  For a piecewise-linear u with slope
   changes kappa_m at the nodes (and first slope kappa_0),

       E[u(z_i + Y)] - u(z_i) = sum_m k_i(z_m) kappa_m
       k_i(y) = E[(z_i + Y - y)^+] - (z_i - y)^+
              = delta R(t) + (a + mu)^+ - a^+ ,   a = z_i - y, t = (a + mu)/delta
       R(t)   = phi(t) - |t| Phi(-|t|)            (even, 0.3989 at 0, gone beyond |t| = 6)

   Like the stencils of the diffusion part this is a difference form: a
   constant and a straight line give exactly zero, and nothing has to be
   truncated at the ends of the grid.  Row 0 carries the first slope with
   coefficient E[Y] = mu (the field continues linearly to the left).

3. Simpson hat averaging.  Point values k_i(z_m) treat the curvature as
   point masses at the nodes; the error is a bias of about
   lam*T*h^2*u''/12 that grows with expiry (several vol points at lam = 40).
   Spreading each kappa_m as a hat over its two cells and integrating k_i
   against it with Simpson's rule removes it:

       3 ghat[i][m] = k_i(z_m) + omega_m k_i(mid_{m-1}) + (2 - omega_m) k_i(mid_m)
       omega_m      = 2 dm / (dm + dp)

   Two evaluations of k per coefficient (node and midpoint), one multiply.

Time stepping is IMEX: the jump term is treated explicitly, together with
the mixed derivative, in both stages of the Hundsdorfer-Verwer scheme

    D0 = dt F(U) + lam dt J(U)        J(U)_i = sum_m ghat[i][m] kappa_m(U)
    FY = dt F(Y) + lam dt J(Y)

so the implicit solves are the Heston ones, untouched.  With lam = 0 the
scheme is the Heston scheme.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np
from scipy.special import ndtr

import adi_float as af
from grid import Grid
from heston_cf import jump_kbar

SQRT_2PI = np.sqrt(2.0 * np.pi)


@dataclass
class Jumps:
    lam: float      # jumps per year
    mu: float       # mean of the log jump size
    delta: float    # standard deviation of the log jump size

    @property
    def kbar(self) -> float:
        return jump_kbar(self.mu, self.delta)

    @property
    def mean_abs(self) -> float:
        """E|Y|: a bound on every coefficient of the jump operator."""
        t = self.mu / self.delta
        return float(self.delta * (2.0 * np.exp(-0.5 * t * t) / SQRT_2PI + t * (2.0 * ndtr(t) - 1.0)))

    def shift(self, tau):
        """Frame shift: a quote at (x, tau) lives at z = x - shift(tau)."""
        return self.lam * self.kbar * np.asarray(tau, dtype=float)


def R_fun(t):
    """phi(t) - |t| Phi(-|t|)."""
    a = np.abs(t)
    return np.exp(-0.5 * a * a) / SQRT_2PI - a * ndtr(-a)


def kfun(a, mu: float, delta: float):
    """k(a) = E[(a + Y)^+] - a^+ for Y ~ N(mu, delta^2)."""
    s = a + mu
    return delta * R_fun(s / delta) + np.maximum(s, 0.0) - np.maximum(a, 0.0)


def jump_coeffs3(g: Grid, mu: float, delta: float) -> np.ndarray:
    """3 * ghat[i, m] (the factor 3 is folded into the output scale, as in the hardware)."""
    N = g.NX
    z = g.x
    k0 = kfun(z[:, None] - z[None, :], mu, delta)             # k_i(z_m)
    kp = kfun(z[:, None] - g.xmid[None, :], mu, delta)        # k_i(mid_m)
    km = np.zeros_like(kp)
    km[:, 1:] = kp[:, :-1]                                    # k_i(mid_{m-1})
    G3 = k0 + 2.0 * kp + g.omega[None, :] * (km - kp)
    G3[:, 0] = 3.0 * mu
    G3[:, N - 1] = 0.0
    return G3


def curvature(g: Grid, U: np.ndarray) -> np.ndarray:
    """kappa[m, j]: slope changes of U along x (row 0: the first slope, last row: zero)."""
    Dm = np.zeros_like(U)
    Dp = np.zeros_like(U)
    Dm[1:] = U[:-1] - U[1:]
    Dp[:-1] = U[1:] - U[:-1]
    return g.idm[:, None] * Dm + g.idp[:, None] * Dp


def jump_apply(g: Grid, G3: np.ndarray, U: np.ndarray) -> np.ndarray:
    """E[U(z + Y)] - U(z) on the grid."""
    return (G3 @ curvature(g, U)) / 3.0


def jump_matrix(g: Grid, mu: float, delta: float) -> np.ndarray:
    """The operator U -> E[U(. + Y)] - U as an NX x NX matrix (for experiments)."""
    K = np.zeros((g.NX, g.NX))
    for m in range(g.NX):
        if m > 0:
            K[m, m - 1] += g.idm[m]
            K[m, m] -= g.idm[m]
        if m < g.NX - 1:
            K[m, m + 1] += g.idp[m]
            K[m, m] -= g.idp[m]
    return jump_coeffs3(g, mu, delta) @ K / 3.0


def solve(g: Grid, p: af.Params, schedule: Sequence[af.Segment], jumps=None, keep: bool = True):
    """Run the schedule in the moving frame.  Returns (taus, snapshots) like adi_float.solve.
    jumps: one Jumps for every segment, or a list with a Jumps (or None) per segment - a jump law
    per segment, as the engine's MODE bit 2 runs them.  The moving frame of segment s then advances
    by its own lam kbar dt."""
    per = jumps if isinstance(jumps, (list, tuple)) else [jumps] * len(schedule)
    cache = {}
    U = g.payoff()
    tau = 0.0
    taus: List[float] = []
    snaps: List[np.ndarray] = []
    for seg, jp in zip(schedule, per):
        on = jp is not None and jp.lam > 0.0
        if on and (jp.mu, jp.delta) not in cache:
            cache[(jp.mu, jp.delta)] = jump_coeffs3(g, jp.mu, jp.delta)
        G3 = cache[(jp.mu, jp.delta)] if on else None
        ex = af.explicit_tables(g, p, seg.dt)
        xt = af.thomas_x_tables(g, seg.theta * seg.dt)
        vt = af.pcr_v_tables(g, p, seg.theta * seg.dt)
        a = jp.lam * seg.dt if on else 0.0
        for _ in range(seg.nsteps):
            D0 = af.explicit(g, U, ex)
            if on:
                D0 = D0 + a * jump_apply(g, G3, U)
            D2 = af.solve_v(g, af.solve_x(g, D0, xt), vt)
            Y = U + D2
            if seg.mode == "hv":
                FY = af.explicit(g, Y, ex)
                if on:
                    FY = FY + a * jump_apply(g, G3, Y)
                E0 = -D2 + 0.5 * D0 + 0.5 * FY
                U = Y + af.solve_v(g, af.solve_x(g, E0, xt), vt)
            else:
                U = Y
            tau += seg.dt
        taus.append(tau)
        if keep:
            snaps.append(U.copy())
    return np.array(taus), snaps


def schedule_for(expiries: Sequence[float], total_steps: int = 50, damping_steps: int = 2,
                 min_steps: int = 2, max_dt: Optional[float] = None,
                 damp_dt_max: Optional[float] = None, min_dt: Optional[float] = None) -> List[af.Segment]:
    """adi_float.schedule_for with an optional cap on the step size.

    The explicit jump term needs lam*dt of order one or less (see
    exp_bates_accuracy.py), so a schedule for Bates is built with
    max_dt = limit / lam_max.  Segments that violate the cap get more steps;
    the total can then exceed total_steps.
    """
    sched = af.schedule_for(expiries, total_steps, damping_steps, min_steps, damp_dt_max, min_dt)
    if max_dt is None:
        return sched
    out = []
    for s in sched:
        if s.dt > max_dt:
            span = s.dt * s.nsteps
            n = int(np.ceil(span / max_dt - 1e-9))
            s = af.Segment(dt=span / n, nsteps=n, mode=s.mode, theta=s.theta)
        out.append(s)
    return out


if __name__ == "__main__":
    # self-check: operator identities and one price against the closed form
    import warnings
    warnings.filterwarnings("ignore")
    from grid import interp2
    from heston_cf import put_bates

    for name in ("wide", "short"):
        g = Grid.profile(name)
        jp = Jumps(lam=10.0, mu=-0.03, delta=0.06)
        W = jump_matrix(g, jp.mu, jp.delta)
        one = np.ones(g.NX)
        e_const = np.abs(W @ one).max()
        e_lin = np.abs(W @ g.x - jp.mu).max()                 # E[z + Y] - z = mu
        ez = np.exp(g.x)
        inner = slice(20, g.NX - 20)
        e_exp = np.abs((W @ ez)[inner] / ez[inner] - jp.kbar).max()   # E[e^(z+Y)] - e^z = kbar e^z
        bound = np.abs(jump_coeffs3(g, jp.mu, jp.delta)).max() / 3.0
        print(f"{name:5s} J(1) = {e_const:.1e}, J(z) - mu = {e_lin:.1e}, J(e^z)/e^z - kbar = {e_exp:.1e}, "
              f"max |ghat| = {bound:.4f} <= E|Y| = {jp.mean_abs:.4f}")
        assert e_const < 1e-12 and e_lin < 1e-12 and e_exp < 2e-4 and bound <= jp.mean_abs
        par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
        v0 = 0.25
        T = np.array([7, 14, 30]) / 365.0
        _, snaps = solve(g, af.Params(**par), af.schedule_for(T), jp)
        worst = 0.0
        for k, tau in enumerate(T):
            for x in (-0.1, 0.0, 0.1):
                ref = put_bates(x, tau, v0, lam=jp.lam, mu_j=jp.mu, delta=jp.delta, **par)
                worst = max(worst, abs(interp2(g, snaps[k + 1], x - jp.shift(tau), v0) - ref))
        print(f"{name:5s} 9 prices against the closed form: max error {worst:.1e}")
        assert worst < 2e-4
