"""Floating-point reference for the PDE engine.

Solves, for the normalised undiscounted put p(x, v, tau),

    p_tau = (v/2)(p_xx - p_x) + rho*sigma*v p_xv
            + (sigma^2 v / 2) p_vv + kappa (theta - v) p_v
    p(x, v, 0) = (1 - e^x)^+

with the Hundsdorfer-Verwer ADI scheme written in *delta form*, pass for
pass the way the hardware does it:

    pass A   D0 = dt*F(U)                ; forward x-sweep of (I - th*dt*A1) D1 = D0
    pass B   backward x-sweep            ; PCR solve (I - th*dt*A2) D2 = D1 ; Y = U + D2
    pass C   E0 = -D2 + D0/2 + dt*F(Y)/2 ; forward x-sweep
    pass D   backward x-sweep            ; PCR solve                         ; U = Y + E2

A "Douglas" step is passes A and B only (used with theta = 1 for damping the
payoff kink, Rannacher style).  The x-direction uses a normalised Thomas
factorisation, the v-direction uses row-normalised parallel cyclic reduction.
Both are written here exactly as the fixed-point model and the RTL do them,
only in float64.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np

from grid import Grid

THETA_HV = 0.5 + np.sqrt(3.0) / 6.0


@dataclass
class Segment:
    """nsteps time steps of size dt; mode 'hv' or 'douglas'."""
    dt: float
    nsteps: int
    mode: str = "hv"
    theta: float = THETA_HV


@dataclass
class Params:
    kappa: float
    theta: float
    sigma: float
    rho: float


# ----------------------------------------------------------------------
# tables (float): everything the datapath multiplies by
# ----------------------------------------------------------------------
def explicit_tables(g: Grid, p: Params, dt: float):
    a2, c2 = g.v_operator(p.kappa, p.theta, p.sigma)
    vdt = g.v * dt
    Ea = a2 * dt
    Ec = c2 * dt
    Mm = p.rho * p.sigma * g.v * dt * g.hm
    Mp = p.rho * p.sigma * g.v * dt * g.hp
    return vdt, Ea, Ec, Mm, Mp


def thomas_x_tables(g: Grid, thdt: float):
    """Normalised Thomas factors of I - thdt * v_j * L1, for all (i, j).

    Row i of line j:  -A u_{i-1} + (1 + A + C) u_i - C u_{i+1} = d,
    A = s_j l_i, C = s_j r_i, s_j = thdt * v_j.  With cp = -c' >= 0:

        den_i = 1 + C_i + A_i (1 - cp_{i-1})
        P_i   = 1 / den_i       (0, 1]
        Q_i   = A_i / den_i     [0, 1)
        cp_i  = C_i / den_i     [0, 1)

        forward :  f_i = P_i d_i + Q_i f_{i-1}
        backward:  y_i = f_i + cp_i y_{i+1}
    """
    NX, NV = g.NX, g.NV
    s = thdt * g.v
    P = np.zeros((NX, NV))
    Q = np.zeros((NX, NV))
    CP = np.zeros((NX, NV))
    cp_prev = np.zeros(NV)
    for i in range(NX):
        A = s * g.l[i]
        C = s * g.r[i]
        den = 1.0 + C + A * (1.0 - cp_prev)
        P[i] = 1.0 / den
        Q[i] = A / den
        CP[i] = C / den
        cp_prev = CP[i]
    return P, Q, CP


def pcr_v_tables(g: Grid, p: Params, thdt: float):
    """Row-normalised PCR coefficients for I - thdt * A2 (shared by all x-lines).

    Normalised rows  x_j - al_j x_{j-s} - ga_j x_{j+s} = de_j  (al, ga >= 0).
    Level update with stride s:

        n_j   = 1 / (1 - al_j ga_{j-s} - ga_j al_{j+s})
        K1_j  = n_j al_j ,  K2_j = n_j ga_j ,  KC_j = n_j
        de'_j = KC_j de_j + K1_j de_{j-s} + K2_j de_{j+s}
        al'_j = K1_j al_{j-s} ,  ga'_j = K2_j ga_{j+s}

    Level 0 normalises the raw rows: de_j = N0_j d_j with N0_j = 1/B_j.
    After log2(NV) levels the rows are decoupled and de is the solution.
    """
    NV = g.NV
    a2, c2 = g.v_operator(p.kappa, p.theta, p.sigma)
    A = thdt * a2
    C = thdt * c2
    B = 1.0 + A + C
    N0 = 1.0 / B
    al = A / B
    ga = C / B
    levels = int(np.log2(NV))
    assert 1 << levels == NV
    KC = np.zeros((levels, NV))
    K1 = np.zeros((levels, NV))
    K2 = np.zeros((levels, NV))
    for lev in range(levels):
        s = 1 << lev
        al_m = np.zeros(NV); ga_m = np.zeros(NV)
        al_p = np.zeros(NV); ga_p = np.zeros(NV)
        al_m[s:] = al[:-s]; ga_m[s:] = ga[:-s]
        al_p[:-s] = al[s:]; ga_p[:-s] = ga[s:]
        n = 1.0 / (1.0 - al * ga_m - ga * al_p)
        KC[lev] = n
        K1[lev] = n * al
        K2[lev] = n * ga
        al, ga = K1[lev] * al_m, K2[lev] * ga_p
    return N0, KC, K1, K2


# ----------------------------------------------------------------------
# kernels
# ----------------------------------------------------------------------
def explicit(g: Grid, U: np.ndarray, tabs) -> np.ndarray:
    """dt * F(U) with F = A0 + A1 + A2, difference form."""
    vdt, Ea, Ec, Mm, Mp = tabs
    Dm = np.zeros_like(U)
    Dp = np.zeros_like(U)
    Dm[1:] = U[:-1] - U[1:]
    Dp[:-1] = U[1:] - U[:-1]
    X = g.l[:, None] * Dm + g.r[:, None] * Dp
    G = g.gm[:, None] * Dm + g.gp[:, None] * Dp
    Gm = np.zeros_like(U); Gp = np.zeros_like(U)
    Gm[:, 1:] = G[:, :-1] - G[:, 1:]
    Gp[:, :-1] = G[:, 1:] - G[:, :-1]
    Um = np.zeros_like(U); Up = np.zeros_like(U)
    Um[:, 1:] = U[:, :-1] - U[:, 1:]
    Up[:, :-1] = U[:, 1:] - U[:, :-1]
    return vdt[None, :] * X + Mm[None, :] * Gm + Mp[None, :] * Gp + Ea[None, :] * Um + Ec[None, :] * Up


def solve_x(g: Grid, D: np.ndarray, xt) -> np.ndarray:
    P, Q, CP = xt
    NX = g.NX
    F = np.zeros_like(D)
    f_prev = np.zeros(g.NV)
    for i in range(NX):
        f_prev = P[i] * D[i] + Q[i] * f_prev
        F[i] = f_prev
    Y = np.zeros_like(D)
    y_next = np.zeros(g.NV)
    for i in range(NX - 1, -1, -1):
        y_next = F[i] + CP[i] * y_next
        Y[i] = y_next
    return Y


def solve_v(g: Grid, D: np.ndarray, vt) -> np.ndarray:
    N0, KC, K1, K2 = vt
    de = D * N0[None, :]
    for lev in range(KC.shape[0]):
        s = 1 << lev
        dm = np.zeros_like(de); dp = np.zeros_like(de)
        dm[:, s:] = de[:, :-s]
        dp[:, :-s] = de[:, s:]
        de = KC[lev][None, :] * de + K1[lev][None, :] * dm + K2[lev][None, :] * dp
    return de


# ----------------------------------------------------------------------
# driver
# ----------------------------------------------------------------------
def solve(g: Grid, p: Params, schedule: Sequence[Segment], keep: bool = True):
    """Run the schedule.  Returns (taus, snapshots) with one snapshot of the
    whole field at the end of every segment."""
    U = g.payoff()
    tau = 0.0
    taus: List[float] = []
    snaps: List[np.ndarray] = []
    for seg in schedule:
        ex = explicit_tables(g, p, seg.dt)
        xt = thomas_x_tables(g, seg.theta * seg.dt)
        vt = pcr_v_tables(g, p, seg.theta * seg.dt)
        for _ in range(seg.nsteps):
            D0 = explicit(g, U, ex)
            D2 = solve_v(g, solve_x(g, D0, xt), vt)
            Y = U + D2
            if seg.mode == "hv":
                E0 = -D2 + 0.5 * D0 + 0.5 * explicit(g, Y, ex)
                E2 = solve_v(g, solve_x(g, E0, xt), vt)
                U = Y + E2
            else:
                U = Y
            tau += seg.dt
        taus.append(tau)
        if keep:
            snaps.append(U.copy())
    return np.array(taus), snaps


def schedule_for(expiries: Sequence[float], total_steps: int = 50,
                 damping_steps: int = 2, min_steps: int = 2,
                 damp_dt_max: Optional[float] = None, min_dt: Optional[float] = None) -> List[Segment]:
    """Build a schedule whose segment ends land exactly on the given expiries.

    Steps are allotted so step sizes grow roughly geometrically; the first
    `damping_steps` are implicit (theta = 1) Douglas steps that smooth the
    kink in the payoff.

    damp_dt_max caps the size of those damping steps: they act on the raw
    payoff, whose explicit increment dt*v*(u_xx - u_x)/2 at the kink grows
    with dt and with the fineness of the x grid, and must stay inside the
    datapath's range (engine_model.damping_cap).  If the cap binds, the same
    stretch of time is covered by more, smaller damping steps.

    min_dt is the smallest step the engine can take (its block exponent ends
    at 2^-16 years, eight minutes): segments that would step faster get
    fewer steps, and an expiry too close for even one step is an error.
    """
    T = np.asarray(sorted(expiries), dtype=float)
    assert T[0] > 0.0
    edges = np.concatenate([[0.0], T])
    # weight ~ change in sqrt(tau): near-uniform steps in sqrt-time
    w = np.sqrt(edges[1:]) - np.sqrt(edges[:-1])
    budget = total_steps - damping_steps
    n = np.maximum(min_steps, np.round(budget * w / w.sum()).astype(int))
    while n.sum() > budget:
        n[np.argmax(n)] -= 1
    while n.sum() < budget:
        n[np.argmax(w / n)] += 1
    if min_dt is not None:
        span = edges[1:] - edges[:-1]
        cap = np.floor(span / min_dt + 1e-9).astype(int)
        cap[0] = int(np.floor(span[0] / (2.0 * min_dt) + 1e-9)) - (damping_steps + 1) // 2   # damping steps are half steps
        if (cap < 1).any():
            k = int(np.argmax(cap < 1))
            raise ValueError(f"expiry {k} is too close to the previous one for the smallest time step "
                             f"({min_dt * 365 * 1440:.0f} minutes)")
        n = np.minimum(n, cap)
    sched: List[Segment] = []
    first_dt = (edges[1] - edges[0]) / (n[0] + damping_steps / 2.0)
    # damping: `damping_steps` Douglas half-steps with theta = 1
    nd = damping_steps
    if damp_dt_max is not None and first_dt / 2.0 > damp_dt_max:
        nd = int(np.ceil(damping_steps * first_dt / 2.0 / damp_dt_max - 1e-9))
    sched.append(Segment(dt=damping_steps * first_dt / 2.0 / nd, nsteps=nd, mode="douglas", theta=1.0))
    sched.append(Segment(dt=first_dt, nsteps=int(n[0])))
    for k in range(1, len(T)):
        sched.append(Segment(dt=(edges[k + 1] - edges[k]) / n[k], nsteps=int(n[k])))
    return sched


def segment_expiry_index(schedule: Sequence[Segment]) -> List[int]:
    """Index into the snapshot list for each expiry (skips the damping segment)."""
    return list(range(1, len(schedule)))
