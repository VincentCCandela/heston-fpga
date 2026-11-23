"""Floating-point reference of the LSV engine: a forward march of the joint
density of (x, v) that fits the leverage at every step, so that the model
reprices the desk surface.  Every other model of this engine (the integer
model, the RTL) is checked against the operations written here.

The model, under the forward measure (X = F_t / F_0(t), x = ln X, E[X_t] = 1):

    dx = -L(x,t)^2 v/2 dt + L(x,t) sqrt(v) dW1
    dv = kappa (theta - v) dt + xi sqrt(v) dW2,      d<W1, W2> = rho dt

With L = 1 this is Heston.  The leverage makes the marginal of x that of
Dupire's local volatility model for the desk surface (Gyongy):

    L(x, t)^2 = sigma_loc^2(x, t) / E[v | x_t = x]

E[v | x] needs the density of (x, v) at time t, hence a forward march of the
Fokker-Planck equation m_t = A^T m for the masses m (density times cell
size).  One march prices every strike of every expiry: at an expiry the
masses are summed against the payoffs.

Discretisation.  The PDE engine's grid weights (model/grid.py) define the
backward operator A = A0 + A1 + A2 in difference form (rows sum to zero),
with the leverage in A1 = lam_i v_j (l_i, r_i rows) and in the mixed term
A0 = rho xi L_i v_j D_v D_x, lam = L^2.  The march uses A^T, whose columns
sum to zero, so every part of it conserves the mass, and every part is
written as fluxes across the interfaces between nodes: a flux leaves one
node and enters the next, so the mass is conserved by construction, also
when the fluxes are rounded.

    x       J_(k+1/2) = R_k a_k - Lw_(k+1) a_(k+1),   R_k = r_k lam_k v_j dt,  Lw_k = l_k lam_k v_j dt
    v       Jv_(l+1/2) = Ec_l a_l - Ea_(l+1) a_(l+1), Ea, Ec = the v operator's a2, c2 times dt
    mixed   K_(l+1/2) = hp_l psi_l - hm_(l+1) psi_(l+1),  psi = rho xi v dt a     (D_v^T, along v)
            G_(k+1/2) = gp_k f_k - gm_(k+1) f_(k+1),      f = L (K_(l-1/2) - K_(l+1/2))  (D_x^T, along x)
    node    (A^T a) = J_(k-1/2) - J_(k+1/2) + Jv_(l-1/2) - Jv_(l+1/2) + G_(k-1/2) - G_(k+1/2)

Rows 0 and NX-1 (x = +-3) have no coefficients of their own: what flows into
them stays there.  The desk surface's wings put a few per cent of the mass
of a long expiry beyond x = -3 (ETH, a year out: 1.4 %); kept at x = -3, it
prices the puts that are quoted to within 0.1 vol point.  Reflected back
into the grid instead, it would cost up to 1.4 vol points on them.

Time stepping: Hundsdorfer-Verwer on A^T, in delta form, exactly the
structure of the backward engine: the explicit operator acts on masses, the
two solves on increments.

    D0 = dt A^T m ;  D2 = W' Z' D0 ;  Y = m + D2                         (Douglas: m' = Y)
    E0 = (D0 + dt A^T Y)/2 - D2 ;  m' = Y + W' Z' E0                      th = 1/2 + sqrt(3)/6
    Z' = (I - th dt A1^T)^-1 (x),  W' = (I - th dt A2^T)^-1 (v)

The x solve is the transposed matrix of the backward engine's, factorised
from the last row up and normalised as that engine's sweeps are:

    descending  p_i = 1 + A_i + C_i (1 - rho_(i+1)),  Pd_i = 1/p_i,  rho_i = A_i Pd_i      (rho, Pd in [0, 1])
                g_i = Pd_i d_i + Q_i g_(i+1),          Q_i = A_(i+1) Pd_i
    ascending   y_i = g_i + R_i y_(i-1),               R_i = C_(i-1) Pd_i
    A_i = th dt v_j lam_i l_i,  C_i = th dt v_j lam_i r_i

The pivots are those of the backward matrix, so they are bounded below by
1; Q and R are ratios of neighbouring rows' coefficients, about 1 where the
leverage is smooth.  The leverage changes every step, so this factorisation
is done again every step (the hardware does it on the fly, in the first
sweep).  The v solve is the backward engine's cyclic reduction of
I - th dt A2 (the same for every x row and every step of a segment),
transposed: its levels in reverse order, each reading its neighbours'
coefficients, the row prescale last.

The leverage at each step, from the masses at its start:

    E_i = (S1_i + eps vbar) / (S0_i + eps),   S0_i = sum_j m_ij,  S1_i = sum_j v_j m_ij,  vbar = sum S1 / sum S0
    E_i extrapolated to the middle of the step from the trend over the last two steps (bounded)
    lam_i = clip(sigma_loc^2(x_i, t + dt/2) / E_i, LAM_MIN, LAM_MAX)

eps keeps rows without mass (the far wings, and everything off the start
nodes) at the overall mean.  sigma_loc^2 is Dupire's, from the desk
surface's slices at the grid's nodes (smiles.Slices).

Prices at an expiry come from the marginal M_i = S0_i, at every node's
strike exactly, by sums without cancellation:

    P(x_k) = P(x_(k-1)) + (e^(x_k) - e^(x_(k-1))) sum_(i<k) M_i       C(x_k) = C(x_(k+1)) + (e^(x_(k+1)) - e^(x_k)) sum_(i>k) M_i

and a quote between nodes is a cubic (4-point Lagrange) through the four
nodes around it: calls above the forward, puts below.

Two marches price a chain.  The density of a one-day expiry needs nodes
0.001 apart at the money ("fine"); with steps of a few days, as the long
expiries can afford, such a grid makes the leverage feedback unstable.  So
the expiries up to CUT_DAYS come from a march on the fine grid with small
steps, the later ones from a march on the "coarse" grid (plan()).  Each
march's segments end on every expiry of the surface up to its last, so a
segment lies within one interval of the local variance; E[v|x] is
extrapolated to mid-step in both.  Expiries under SHORT_DAYS get a third,
short march of their own, and the other two leave their smiles out.
"""
from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_PDE = os.path.normpath(os.path.join(_HERE, "..", "..", "model"))
if _PDE not in sys.path:
    sys.path.append(_PDE)

import adi_float as af                     # noqa: E402  (the PDE engine's float model: segments, PCR tables)
from grid import Grid, bracket, lagrange4  # noqa: E402

NX, NV = 256, 32
X_MAX, V_MAX, V_CONC = 3.0, 8.0, 0.10
PROFILES = {"coarse": 0.15, "fine": 0.02}  # x concentration; the order is the ROM's
PROFILE_NAMES = list(PROFILES)
THETA_HV = af.THETA_HV
LAM_MIN, LAM_MAX = 1e-3, 4096.0            # bounds of L^2
EPS_ROW = 1e-7                             # mass a row's conditional mean is shrunk with, towards vbar
EXTRAP_MAX = 0.5                           # E[v|x] is extrapolated to mid-step by at most half its last change ...
EXTRAP_REL = 0.2                           # ... and by at most this fraction of itself
G_FLOOR = 1e-4                             # Dupire's denominator is held at least this
LV_CAP = 400.0                             # and the local variance at most this

CUT_DAYS = 35.0                            # expiries up to this many days come from the fine grid's march
SHORT_DAYS = 0.5                           # expiries closer than this have a march of their own (fine grid) ...
SHORT_STEPS = 64                           # ... of at most this many steps; the others leave their smiles out
DT_MIN = 2.0 ** -18                        # the engine's shortest step (block exponent 17, lsv_fixed.EXP_MAX): 2 min
MIN_EXPIRY_DAYS = 15.0 / 1440.0            # the shortest expiry a march can price (damping half steps >= DT_MIN)
FINE_STEPS, COARSE_STEPS = 120, 200        # time steps of the two marches (damping half steps included)
FIRST_MIN = 40                             # at least this many before the first expiry of the fine march
DAMPING = 4                                # Douglas (theta = 1) half steps at the start, at least
D0_MAX = 1.0                               # the first step's explicit increment is held to this (the datapath's
                                           # words reach 2), by shorter damping steps if need be ...
D0_OVER = 1.5                              # ... but none under DT_MIN: steps of DT_MIN then, the increment up to this
                                           # (MARA of 22 Oct, 100 % vol, bit for bit: no word saturated up to 1.96,
                                           # 4 at 2.35)


def make_grid(profile: str) -> Grid:
    """One of the two grids: 256 x 32, x in [-3, 3], v in [0, 8]."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; choose from {PROFILE_NAMES}")
    return Grid(NX=NX, NV=NV, x_max=X_MAX, x_conc=PROFILES[profile], v_max=V_MAX, v_conc=V_CONC, name=profile)


@dataclass
class SvParams:
    """The stochastic part: Heston's v (xi is a Heston fit's vol of vol times the mixing fraction)."""
    kappa: float
    theta: float
    xi: float
    rho: float
    v0: float


# ----------------------------------------------------------------------------------------------------
# tables of one segment
# ----------------------------------------------------------------------------------------------------
@dataclass
class SegTables:
    dt: float
    th: float
    hv: bool
    vdt: np.ndarray            # [NV] v_j dt                       (x fluxes, times lam_k r_k or lam_k l_k)
    Ea: np.ndarray             # [NV] a2_j dt                       (v fluxes)
    Ec: np.ndarray             # [NV] c2_j dt
    mix: np.ndarray            # [NV] rho xi v_j dt                 (mixed fluxes, times L_k)
    s: np.ndarray              # [NV] th dt v_j                     (x solve, times lam_k l_k or lam_k r_k)
    al: np.ndarray             # [NV] th dt c2_j                    (v solve's interface system)
    be: np.ndarray             # [NV] th dt a2_(j+1)
    N0: np.ndarray             # its PCR tables
    KC: np.ndarray
    K1: np.ndarray
    K2: np.ndarray
    bN0: np.ndarray            # PCR of I - th dt A2 (the backward engine's; the dense checks only)
    bKC: np.ndarray
    bK1: np.ndarray
    bK2: np.ndarray


def seg_tables(g: Grid, p: SvParams, seg: af.Segment) -> SegTables:
    a2, c2 = g.v_operator(p.kappa, p.theta, p.xi)
    bN0, bKC, bK1, bK2 = af.pcr_v_tables(g, af.Params(p.kappa, p.theta, p.xi, p.rho), seg.theta * seg.dt)
    al, be, N0, KC, K1, K2 = vflux_tables(g, p, seg.theta * seg.dt)
    return SegTables(dt=seg.dt, th=seg.theta, hv=seg.mode == "hv", vdt=g.v * seg.dt, Ea=a2 * seg.dt, Ec=c2 * seg.dt,
                     mix=p.rho * p.xi * g.v * seg.dt, s=seg.theta * seg.dt * g.v, al=al, be=be, N0=N0, KC=KC, K1=K1,
                     K2=K2, bN0=bN0, bKC=bKC, bK1=bK1, bK2=bK2)


# ----------------------------------------------------------------------------------------------------
# the operators of the march
# ----------------------------------------------------------------------------------------------------
def explicit_T(g: Grid, a: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """dt A^T a, as interface fluxes (module docstring)."""
    L = np.sqrt(lam)
    out = np.zeros_like(a)
    R = (g.r * lam)[:, None] * tb.vdt[None, :]
    Lw = (g.l * lam)[:, None] * tb.vdt[None, :]
    J = R[:-1] * a[:-1] - Lw[1:] * a[1:]
    out[1:] += J
    out[:-1] -= J
    Jv = tb.Ec[None, :-1] * a[:, :-1] - tb.Ea[None, 1:] * a[:, 1:]
    out[:, 1:] += Jv
    out[:, :-1] -= Jv
    psi = tb.mix[None, :] * a
    K = g.hp[None, :-1] * psi[:, :-1] - g.hm[None, 1:] * psi[:, 1:]
    f = np.zeros_like(a)
    f[:, 1:] += K
    f[:, :-1] -= K
    f *= L[:, None]
    G = g.gp[:-1, None] * f[:-1] - g.gm[1:, None] * f[1:]
    out[1:] += G
    out[:-1] -= G
    return out


def xsolve_T(g: Grid, r: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """(I - th dt A1^T)^-1 r along x for every v line, in flux form: z = r + phi_(i-1/2) - phi_(i+1/2), the
    interface fluxes phi from their own (row-dominant) tridiagonal system, so z has r's mass exactly:

        (1 + a_m + b_(m+1)) phi_m - a_m phi_(m-1) - b_(m+1) phi_(m+1) = a_m r_m - b_(m+1) r_(m+1)
        a_i = th dt v_j lam_i r_i,  b_i = th dt v_j lam_i l_i        (interface m between rows m and m+1)

    solved by the PDE engine's normalised Thomas sweeps (factors in [0, 1]), the factors made on the fly:
    den = 1 + b + a (1 - cp_prev), P = 1/den, Q = a P, cp = b P."""
    a = (lam * g.r)[:, None] * tb.s[None, :]
    b = (lam * g.l)[:, None] * tb.s[None, :]
    am, bm = a[:-1], b[1:]
    rhs = am * r[:-1] - bm * r[1:]
    n = rhs.shape[0]
    f = np.zeros_like(rhs)
    cpa = np.zeros_like(rhs)
    fi = np.zeros(r.shape[1])
    cp = np.zeros(r.shape[1])
    for m in range(n):
        P = 1.0 / (1.0 + bm[m] + am[m] * (1.0 - cp))
        fi = P * rhs[m] + am[m] * P * fi
        cp = bm[m] * P
        f[m] = fi
        cpa[m] = cp
    phi = np.zeros_like(rhs)
    nxt = np.zeros(r.shape[1])
    for m in range(n - 1, -1, -1):
        nxt = f[m] + cpa[m] * nxt
        phi[m] = nxt
    z = r.copy()
    z[1:] += phi
    z[:-1] -= phi
    return z


def vflux_tables(g: Grid, p: SvParams, thdt: float):
    """PCR tables of the v solve's interface system (31 interfaces, padded to 32 with an empty one):

        (1 + al_m + be_m) psi_m - al_m psi_(m-1) - be_m psi_(m+1) = al_m r_m - be_m r_(m+1)
        al_m = th dt c2_m,  be_m = th dt a2_(m+1)

    in the PDE engine's row-normalised PCR form (af.pcr_v_tables' algorithm)."""
    a2, c2 = g.v_operator(p.kappa, p.theta, p.xi)
    NV = g.NV
    al = np.zeros(NV)
    be = np.zeros(NV)
    al[:-1] = thdt * c2[:-1]
    be[:-1] = thdt * a2[1:]
    B = 1.0 + al + be
    N0 = 1.0 / B
    alpha = al / B
    gamma = be / B
    alpha[0] = 0.0          # interface 0 has none below it: its coupling multiplies nothing.  Zero, it keeps every
                            # coefficient towards a neighbour outside the row zero at every level (a stream need not mask)
    levels = int(np.log2(NV))
    KC = np.zeros((levels, NV))
    K1 = np.zeros((levels, NV))
    K2 = np.zeros((levels, NV))
    for lev in range(levels):
        s = 1 << lev
        al_m = np.zeros(NV)
        ga_m = np.zeros(NV)
        al_p = np.zeros(NV)
        ga_p = np.zeros(NV)
        al_m[s:] = alpha[:-s]
        ga_m[s:] = gamma[:-s]
        al_p[:-s] = alpha[s:]
        ga_p[:-s] = gamma[s:]
        nrm = 1.0 / (1.0 - alpha * ga_m - gamma * al_p)
        KC[lev] = nrm
        K1[lev] = nrm * alpha
        K2[lev] = nrm * gamma
        alpha, gamma = K1[lev] * al_m, K2[lev] * ga_p
    return al, be, N0, KC, K1, K2


def vsolve_T(r: np.ndarray, tb: SegTables) -> np.ndarray:
    """(I - th dt A2^T)^-1 r along v for every x row, in flux form: y = r + psi_(j-1/2) - psi_(j+1/2), the
    interface fluxes psi by cyclic reduction of their system (vflux_tables)."""
    rhs = np.zeros_like(r)
    rhs[:, :-1] = tb.al[None, :-1] * r[:, :-1] - tb.be[None, :-1] * r[:, 1:]
    de = rhs * tb.N0[None, :]
    for lev in range(tb.KC.shape[0]):
        s = 1 << lev
        dm = np.zeros_like(de)
        dp = np.zeros_like(de)
        dm[:, s:] = de[:, :-s]
        dp[:, :-s] = de[:, s:]
        de = tb.KC[lev][None, :] * de + tb.K1[lev][None, :] * dm + tb.K2[lev][None, :] * dp
    psi = de[:, :-1]
    y = r.copy()
    y[:, 1:] += psi
    y[:, :-1] -= psi
    return y


def pcr_T(d: np.ndarray, tb: SegTables) -> np.ndarray:
    """The same solve as vsolve_T by the backward engine's PCR transposed (for the dense checks)."""
    nv = d.shape[1]
    y = d.copy()
    for lev in reversed(range(tb.bKC.shape[0])):
        s = 1 << lev
        K1s = np.zeros(nv)
        K2s = np.zeros(nv)
        K1s[:-s] = tb.bK1[lev][s:]
        K2s[s:] = tb.bK2[lev][:-s]
        yp = np.zeros_like(y)
        ym = np.zeros_like(y)
        yp[:, :-s] = y[:, s:]
        ym[:, s:] = y[:, :-s]
        y = tb.bKC[lev][None, :] * y + K1s[None, :] * yp + K2s[None, :] * ym
    return y * tb.bN0[None, :]


def step(g: Grid, m: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """One time step (HV or Douglas) of the masses with the leverage lam held over it."""
    D0 = explicit_T(g, m, lam, tb)
    D2 = vsolve_T(xsolve_T(g, D0, lam, tb), tb)
    Y = m + D2
    if not tb.hv:
        return Y
    E0 = 0.5 * (D0 + explicit_T(g, Y, lam, tb)) - D2
    return Y + vsolve_T(xsolve_T(g, E0, lam, tb), tb)


# ----------------------------------------------------------------------------------------------------
# start, leverage, prices
# ----------------------------------------------------------------------------------------------------
def bracket_lo(nodes: np.ndarray, x: float) -> int:
    """i with nodes[i] <= x < nodes[i+1]."""
    return int(min(max(np.searchsorted(nodes, x, side="right") - 1, 0), len(nodes) - 2))


def initial_masses(g: Grid, v0: float, x0: float = 0.0) -> np.ndarray:
    """The point mass at x = x0, v = v0 on the four nodes around it: in x with E[e^x] = e^x0 exactly, in v with
    the mean v0."""
    m = np.zeros((g.NX, g.NV))
    i0 = bracket_lo(g.x, x0)
    ex0, ex1 = np.exp(g.x[i0]), np.exp(g.x[i0 + 1])
    wx1 = (np.exp(x0) - ex0) / (ex1 - ex0)
    j0 = bracket_lo(g.v, v0)
    wv1 = (v0 - g.v[j0]) / (g.v[j0 + 1] - g.v[j0])
    for di, wx in ((0, 1.0 - wx1), (1, wx1)):
        for dj, wv in ((0, 1.0 - wv1), (1, wv1)):
            m[i0 + di, j0 + dj] = wx * wv
    return m


def cond_mean_v(g: Grid, m: np.ndarray, eps: float = EPS_ROW):
    """E[v | x_i], shrunk towards the overall mean in rows that hold less than about eps."""
    S0 = m.sum(axis=1)
    S1 = m @ g.v
    vbar = S1.sum() / S0.sum()
    return (S1 + eps * vbar) / (S0 + eps)


def extrapolated(E: np.ndarray, hist: list, t: float, dt: float, back: int) -> np.ndarray:
    """E at the middle of the step from its trend over the last `back` steps (hist: (E, t) of them)."""
    if back == 0 or len(hist) < back:
        return E
    Eb, tb_ = hist[-back]
    f = min(0.5 * dt / (t - tb_), EXTRAP_MAX)
    return np.clip(E + f * (E - Eb), (1.0 - EXTRAP_REL) * E, (1.0 + EXTRAP_REL) * E)


def leverage(sig2: np.ndarray, E: np.ndarray) -> np.ndarray:
    return np.clip(sig2 / E, LAM_MIN, LAM_MAX)


def node_prices(g: Grid, m: np.ndarray):
    """Calls and puts at every node's strike (k = x_k) from the marginal of x, without cancellation."""
    M = m.sum(axis=1)
    ex = np.exp(g.x)
    de = np.diff(ex)
    below = np.concatenate([[0.0], np.cumsum(M)[:-1]])                 # sum_(i<k) M_i
    above = np.concatenate([np.cumsum(M[::-1])[::-1][1:], [0.0]])     # sum_(i>k) M_i
    P = np.concatenate([[0.0], np.cumsum(de * below[1:])])
    C = np.concatenate([np.cumsum((de * above[:-1])[::-1])[::-1], [0.0]])
    return C, P


def quote_prices(g: Grid, C: np.ndarray, P: np.ndarray, k: Sequence[float], call: Sequence[bool]) -> np.ndarray:
    """Prices at strikes k = ln(K/F) by 4-point Lagrange interpolation of the node prices."""
    out = np.zeros(len(k))
    for q, (kk, c) in enumerate(zip(k, call)):
        i0 = bracket(g.x, kk)
        out[q] = lagrange4(g.x[i0:i0 + 4], kk) @ (C if c else P)[i0:i0 + 4]
    return out


# ----------------------------------------------------------------------------------------------------
# schedules, the two marches
# ----------------------------------------------------------------------------------------------------
class StepError(ValueError):
    """A schedule would need a step shorter than the engine's (DT_MIN)."""


def schedule(expiries: Sequence[float], total_steps: int, damping_steps: int = DAMPING, min_steps: int = 2,
             power: float = 0.5, first_min: int = 0, mode: str = "hv", theta: float = THETA_HV,
             damp_dt_max: Optional[float] = None, damp_over: float = 1.0) -> List[af.Segment]:
    """Segments ending on the expiries, steps about uniform in t^power (at least first_min in the first
    segment), after damping_steps Douglas (theta = 1) half steps; if those would be longer than damp_dt_max,
    more and shorter ones cover the same time.  Where those would be shorter than DT_MIN, with damp_over > 1:
    steps of DT_MIN (or just over) instead, up to damp_over times damp_dt_max (StepError past that)."""
    T = np.asarray(sorted(expiries), dtype=float)
    edges = np.concatenate([[0.0], T])
    w = edges[1:] ** power - edges[:-1] ** power
    budget = total_steps - damping_steps
    n = np.maximum(min_steps, np.round(budget * w / w.sum()).astype(int))
    n[0] = max(n[0], first_min)
    while n.sum() > budget:
        n[int(np.argmax(np.where(np.arange(len(n)) == 0, 0, n)))] -= 1
    while n.sum() < budget:
        n[int(np.argmax(w / n))] += 1
    if (n < 1).any():
        raise ValueError(f"{total_steps} steps ({damping_steps} damping) cannot cover {len(T)} expiries")
    first_dt = (edges[1] - edges[0]) / (n[0] + damping_steps / 2.0)
    nd = damping_steps
    if damp_dt_max is not None and first_dt / 2.0 > damp_dt_max:
        span = damping_steps * first_dt / 2.0                   # the damping half steps' time
        nd = int(np.ceil(span / damp_dt_max - 1e-9))
        if span / nd < DT_MIN * (1.0 - 1e-9) and damp_over > 1.0:
            nd = max(damping_steps, int(np.floor(span / DT_MIN + 1e-9)))
            if span / nd > damp_over * damp_dt_max * (1.0 + 1e-9):
                raise StepError(f"damping steps of {span / nd * 525600:.2f} min, {span / nd / damp_dt_max:.2f} times "
                                f"their cap of {damp_dt_max * 525600:.2f} min (at most {damp_over:g}): the engine's "
                                f"shortest step is {DT_MIN * 525600:.2f} min")
    sched = [af.Segment(dt=damping_steps * first_dt / 2.0 / nd, nsteps=nd, mode="douglas", theta=1.0),
             af.Segment(dt=first_dt, nsteps=int(n[0]), mode=mode, theta=theta)]
    for k in range(1, len(T)):
        sched.append(af.Segment(dt=(edges[k + 1] - edges[k]) / n[k], nsteps=int(n[k]), mode=mode, theta=theta))
    short = min(sg.dt for sg in sched)
    if short < DT_MIN * (1.0 - 1e-9):
        raise StepError(f"a step of {short * 525600 * 60:.0f} s: the engine's shortest is {DT_MIN * 525600:.2f} min "
                        f"(fewer steps, or an expiry at least {MIN_EXPIRY_DAYS * 1440:.0f} min away)")
    return sched


@dataclass
class March:
    profile: str
    expiries: List[int]                  # the chain's expiries this march prices (indices)
    sched: List[af.Segment]              # segments ending on every expiry from `first` up to the last of them
    extrapolate: int                     # leverage trend over this many steps (0: none)
    first: int = 0                       # the march's surface starts at this expiry (surf.after(first))
    name: str = ""                       # "short", "fine" or "coarse"


def damping_cap(g: Grid, p: SvParams, slices=None, x0s: Sequence[float] = (0.0,)) -> float:
    """The longest first step whose explicit increment from the point mass stays within D0_MAX (the leverage
    at t = 0: the local variance at a minute over v0); x0s: every start the march has (a second density's too)."""
    lam = np.ones(g.NX) if slices is None else leverage(slices.local_var(1.0 / 525600.0, G_FLOOR, LV_CAP),
                                                         np.full(g.NX, p.v0))
    tb = seg_tables(g, p, af.Segment(dt=1.0, nsteps=1, mode="douglas", theta=1.0))
    rate = max(float(np.abs(explicit_T(g, initial_masses(g, p.v0, x0), lam, tb)).max()) for x0 in x0s)
    return D0_MAX / rate


def plan(T: Sequence[float], cut_days: float = CUT_DAYS, fine_steps: int = FINE_STEPS,
         coarse_steps: int = COARSE_STEPS, first_min: int = FIRST_MIN, p: Optional[SvParams] = None,
         surf=None, x0s: Sequence[float] = (0.0,), short_days: float = SHORT_DAYS,
         short_steps: int = SHORT_STEPS, short_x0s: Optional[Sequence[float]] = None) -> List[March]:
    """The marches that price a chain with expiries T (years): expiries under short_days on a fine march of
    their own, the fine one up to cut_days, the coarse one for the rest.  Each march's segments end on every
    expiry from its first (March.first) up to its last one, so that each lies within one interval of the
    surface (the local variance's).  The fine and coarse marches leave the short expiries' smiles out (their
    local volatility before such an expiry is a narrow valley that degrades the expiries after it).  With p
    (and surf, for the leverage), the damping steps are capped by damping_cap() (for starts at every x0s: a
    second density's; the short march's at short_x0s if given, since a start 1 % away is several of its standard
    deviations out, where the cap would ask for steps shorter than DT_MIN).  A cap under DT_MIN gives steps of
    DT_MIN while the first increment stays within D0_OVER (a stock at 100 % vol fitted with a v0 of a fifth of
    that); a short march past that (a local vol at the money several times today's) is left out: no march
    prices those expiries (unpriced()), the others are priced as ever; a fine or coarse one raises StepError."""
    T = np.asarray(T, dtype=float)
    out = []
    over = D0_OVER / D0_MAX
    tiny = [n for n in range(len(T)) if T[n] * 365.0 < short_days]
    f0 = len(tiny)                                       # T is sorted: the short ones come first
    short = [n for n in range(f0, len(T)) if T[n] * 365.0 <= cut_days]
    long_ = [n for n in range(f0, len(T)) if T[n] * 365.0 > cut_days]

    def cap(profile, first, starts=x0s):
        if p is None:
            return None
        g = make_grid(profile)
        return damping_cap(g, p, surf.after(first).slices(g.x) if surf is not None else None, starts)

    if tiny:
        if T[0] < MIN_EXPIRY_DAYS / 365.0 * (1.0 - 1e-9):
            raise ValueError(f"an expiry {T[0] * 525600:.1f} min away: a march prices expiries from "
                             f"{MIN_EXPIRY_DAYS * 1440:.0f} min on")
        # as many steps as the damping half steps of the first interval allow (each at least DT_MIN)
        ns = min(short_steps, max(DAMPING + 1, int(T[0] / (2.0 * DT_MIN)) + DAMPING // 2))
        try:
            out.append(March("fine", tiny, schedule(T[:tiny[-1] + 1], ns, first_min=min(first_min, ns - DAMPING),
                                                    damp_dt_max=cap("fine", 0, x0s if short_x0s is None else
                                                                    short_x0s), damp_over=over),
                             2, first=0, name="short"))
        except StepError:                               # its cap asks for steps under DT_MIN: those
            pass                                        # expiries go unpriced (unpriced())
    if short:
        out.append(March("fine", short, schedule(T[f0:short[-1] + 1], fine_steps, first_min=first_min,
                                                 damp_dt_max=cap("fine", f0), damp_over=over), 2, first=f0,
                         name="fine"))
    if long_:
        out.append(March("coarse", long_, schedule(T[f0:long_[-1] + 1], coarse_steps, min_steps=1,
                                                   damp_dt_max=cap("coarse", f0), damp_over=over), 2, first=f0,
                         name="coarse"))
    return out


def unpriced(marches: Sequence[March], n_expiries: int) -> List[int]:
    """The expiries no march of a plan prices (a short march left out by plan(): its steps would be shorter
    than the engine's)."""
    done = {n for m in marches for n in m.expiries}
    return [n for n in range(n_expiries) if n not in done]


@dataclass
class MarchResult:
    taus: np.ndarray                     # every expiry of the march
    snaps: List[np.ndarray]              # masses at every expiry
    lam_hist: Optional[List[np.ndarray]] = None
    t_hist: Optional[List[float]] = None


def march(g: Grid, p: SvParams, sched: Sequence[af.Segment], slices=None, eps: float = EPS_ROW,
          extrapolate: int = 2, keep_lam: bool = False) -> MarchResult:
    """Run a schedule from the point mass.  slices: smiles.Slices at the grid's nodes (None: L = 1, the
    stochastic volatility model alone)."""
    m = initial_masses(g, p.v0)
    t = 0.0
    taus, snaps, lams, ts = [], [], [], []
    hist: list = []
    for seg in sched:
        tb = seg_tables(g, p, seg)
        for _ in range(seg.nsteps):
            if slices is None:
                lam = np.ones(g.NX)
            else:
                E = cond_mean_v(g, m, eps)
                lam = leverage(slices.local_var(t + 0.5 * seg.dt, G_FLOOR, LV_CAP),
                               extrapolated(E, hist, t, seg.dt, extrapolate))
                hist = (hist + [(E, t)])[-2:]
            if keep_lam:
                lams.append(lam.copy())
                ts.append(t)
            m = step(g, m, lam, tb)
            t += seg.dt
        taus.append(t)
        snaps.append(m.copy())
    ex = af.segment_expiry_index(sched)
    return MarchResult(np.array(taus)[ex], [snaps[i] for i in ex], lams if keep_lam else None,
                       ts if keep_lam else None)


def price_chain(surf, p: SvParams, k_by_expiry, call_by_expiry, plan_=None, leverage_on: bool = True):
    """Prices (normalised by the forward) of strikes k, call flags, per expiry of the surface: the
    marches of plan() (or plan_); nan for an expiry no march prices (unpriced())."""
    T = surf.T
    marches = plan_ if plan_ is not None else plan(T, p=p, surf=surf if leverage_on else None)
    out = [np.full(len(k_by_expiry[n]), np.nan) for n in range(len(T))]
    for mr in marches:
        g = make_grid(mr.profile)
        sub = surf.after(mr.first)
        res = march(g, p, mr.sched, slices=sub.slices(g.x) if leverage_on else None, extrapolate=mr.extrapolate)
        for n in mr.expiries:                       # snapshots: every expiry from the march's first to its last
            C, P = node_prices(g, res.snaps[n - mr.first])
            out[n] = quote_prices(g, C, P, k_by_expiry[n], call_by_expiry[n])
    return out


# ----------------------------------------------------------------------------------------------------
# the backward step with leverage, and the exact transpose of it (for the checks)
# ----------------------------------------------------------------------------------------------------
def explicit(g: Grid, u: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """dt A u, the backward operator in difference form (the PDE engine's stencil with the leverage)."""
    L = np.sqrt(lam)
    Dm = np.zeros_like(u)
    Dp = np.zeros_like(u)
    Dm[1:] = u[:-1] - u[1:]
    Dp[:-1] = u[1:] - u[:-1]
    X = g.l[:, None] * Dm + g.r[:, None] * Dp
    G = g.gm[:, None] * Dm + g.gp[:, None] * Dp
    Gm = np.zeros_like(u)
    Gp = np.zeros_like(u)
    Gm[:, 1:] = G[:, :-1] - G[:, 1:]
    Gp[:, :-1] = G[:, 1:] - G[:, :-1]
    Um = np.zeros_like(u)
    Up = np.zeros_like(u)
    Um[:, 1:] = u[:, :-1] - u[:, 1:]
    Up[:, :-1] = u[:, 1:] - u[:, :-1]
    mixed = g.hm[None, :] * Gm + g.hp[None, :] * Gp
    return (lam[:, None] * tb.vdt[None, :] * X + L[:, None] * tb.mix[None, :] * mixed
            + tb.Ea[None, :] * Um + tb.Ec[None, :] * Up)


def xsolve(g: Grid, d: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """(I - th dt A1)^-1 d: the PDE engine's normalised Thomas sweeps."""
    A = (lam * g.l)[:, None] * tb.s[None, :]
    C = (lam * g.r)[:, None] * tb.s[None, :]
    nx = d.shape[0]
    f = np.zeros_like(d)
    CP = np.zeros_like(d)
    fi = np.zeros(d.shape[1])
    cp = np.zeros(d.shape[1])
    for i in range(nx):
        den = 1.0 + C[i] + A[i] * (1.0 - cp)
        fi = (d[i] + A[i] * fi) / den
        cp = C[i] / den
        f[i] = fi
        CP[i] = cp
    y = np.zeros_like(d)
    yi = np.zeros(d.shape[1])
    for i in range(nx - 1, -1, -1):
        yi = f[i] + CP[i] * yi
        y[i] = yi
    return y


def step_backward(g: Grid, u: np.ndarray, lam: np.ndarray, tb: SegTables) -> np.ndarray:
    """The PDE engine's step (HV or Douglas) with the leverage: u^n = S u^(n+1)."""
    D0 = explicit(g, u, lam, tb)
    D2 = af.solve_v(None, xsolve(g, D0, lam, tb), (tb.bN0, tb.bKC, tb.bK1, tb.bK2))
    Y = u + D2
    if not tb.hv:
        return Y
    E0 = -D2 + 0.5 * D0 + 0.5 * explicit(g, Y, lam, tb)
    return Y + af.solve_v(None, xsolve(g, E0, lam, tb), (tb.bN0, tb.bKC, tb.bK1, tb.bK2))


# ----------------------------------------------------------------------------------------------------
# Heston in closed form, numpy only (the Lewis integral on a fixed Gauss-Legendre grid)
# ----------------------------------------------------------------------------------------------------
def heston_cf(u, tau, v0, kappa, theta, sigma, rho):
    """E[exp(i u x_tau)], x = ln(F_tau / F_0), the forward measure ("little trap" form)."""
    u = np.asarray(u, dtype=complex)
    iu = 1j * u
    beta = kappa - rho * sigma * iu
    d = np.sqrt(beta * beta + sigma * sigma * (iu + u * u))
    gg = (beta - d) / (beta + d)
    e = np.exp(-d * tau)
    Cc = (kappa * theta / sigma ** 2) * ((beta - d) * tau - 2.0 * np.log((1.0 - gg * e) / (1.0 - gg)))
    D = ((beta - d) / sigma ** 2) * (1.0 - e) / (1.0 - gg * e)
    return np.exp(Cc + D * v0)


def heston_calls(k, tau, p: SvParams, panels: int = 400, order: int = 16) -> np.ndarray:
    """Normalised calls E[(X - e^k)^+] = 1 - e^(k/2)/pi int_0^inf Re[e^(-iuk) phi(u - i/2)] / (u^2 + 1/4) du."""
    k = np.atleast_1d(np.asarray(k, dtype=float))
    umax = max(60.0, 40.0 / np.sqrt(max(p.v0, p.theta) * tau))
    xg, wg = np.polynomial.legendre.leggauss(order)
    edges = np.linspace(0.0, 1.0, panels + 1) ** 2 * umax
    a, b = edges[:-1, None], edges[1:, None]
    u = (0.5 * (b - a) * xg[None, :] + 0.5 * (a + b)).ravel()
    w = (0.5 * (b - a) * wg[None, :]).ravel()
    phi = heston_cf(u - 0.5j, tau, p.v0, p.kappa, p.theta, p.xi, p.rho)
    integ = (np.exp(-1j * np.outer(k, u)) * phi[None, :]).real / (u * u + 0.25)[None, :]
    return 1.0 - np.exp(0.5 * k) / np.pi * (integ @ w)


# ----------------------------------------------------------------------------------------------------
# self-checks
# ----------------------------------------------------------------------------------------------------
def _small_grid():
    return Grid(NX=24, NV=16, x_conc=0.3)


def check_operators() -> float:
    """On a small grid, as dense matrices: explicit_T = (dt A)^T, xsolve_T = Z^T, vsolve_T = pcr_T = W^T, the
    step's columns sum to one (mass), and the transposed operators' columns to zero."""
    g = _small_grid()
    p = SvParams(kappa=2.0, theta=0.3, xi=1.2, rho=-0.6, v0=0.25)
    rng = np.random.default_rng(1)
    lam = np.exp(rng.normal(0.0, 0.4, g.NX))
    N = g.NX * g.NV
    E = np.eye(N)
    worst = 0.0
    for seg in (af.Segment(dt=0.02, nsteps=1, mode="hv"), af.Segment(dt=0.01, nsteps=1, mode="douglas", theta=1.0)):
        tb = seg_tables(g, p, seg)
        cols = lambda f: np.stack([f(E[:, c].reshape(g.NX, g.NV)).ravel() for c in range(N)], axis=1)
        A = cols(lambda u: explicit(g, u, lam, tb))
        Z = cols(lambda u: xsolve(g, u, lam, tb))
        W = cols(lambda u: af.solve_v(None, u, (tb.bN0, tb.bKC, tb.bK1, tb.bK2)))
        AT = cols(lambda a: explicit_T(g, a, lam, tb))
        ZT = cols(lambda a: xsolve_T(g, a, lam, tb))
        WT = cols(lambda a: vsolve_T(a, tb))
        WT2 = cols(lambda a: pcr_T(a, tb))
        S = cols(lambda a: step(g, a, lam, tb))
        for got, want in ((AT, A.T), (ZT, Z.T), (WT, W.T), (WT2, W.T)):
            worst = max(worst, float(np.abs(got - want).max() / max(np.abs(want).max(), 1.0)))
        worst = max(worst, float(np.abs(AT.sum(axis=0)).max()), float(np.abs(S.sum(axis=0) - 1.0).max()))
    return worst


def check_heston(profile: str, steps: int = 120):
    """L = 1: the march against the closed form; worst iv error (vol points) over strikes at 0, +-1, +-2
    standard deviations, per expiry; and the mass and E[X] at the end."""
    g = make_grid(profile)
    p = SvParams(kappa=1.5, theta=0.36, xi=1.2, rho=-0.4, v0=0.30)
    T = np.array([1, 2, 7, 14, 30, 60, 91, 182, 365]) / 365.0
    res = march(g, p, schedule(T, steps, first_min=20))
    import smiles
    rows = []
    for n, tau in enumerate(T):
        C, P = node_prices(g, res.snaps[n])
        k = np.array([-2, -1, 0, 1, 2]) * np.sqrt(p.theta * tau)
        call = k >= 0
        got = quote_prices(g, C, P, k, call)
        ref = heston_calls(k, tau, p)
        ref = np.where(call, ref, ref - 1.0 + np.exp(k))
        rows.append((tau * 365, float(np.abs(smiles.implied_vol(got, k, tau, call)
                                             - smiles.implied_vol(ref, k, tau, call)).max() * 100)))
    M = res.snaps[-1].sum(axis=1)
    return rows, abs(M.sum() - 1.0), abs(M @ np.exp(g.x) - 1.0)


def check_marks(path: str, sv: SvParams, two_sided: bool = False):
    """The desk surface's marks: |model iv - desk iv| in vol points (median, rms, max) over the quotes (two_sided:
    those with a bid as well), and how many of them the model and the desk put inside bid..ask."""
    import smiles
    surf = smiles.load(path)
    ks, cs = [], []
    for n in range(len(surf.T)):
        qs = [q for q in surf.quotes if q.n == n]
        ks.append(np.array([q.k for q in qs]))
        cs.append(np.array([q.call for q in qs]))
    prices = price_chain(surf, sv, ks, cs)
    err, ins, dins = [], 0, 0
    for n in range(len(surf.T)):
        qs = [q for q in surf.quotes if q.n == n]
        iv = smiles.implied_vol(prices[n], ks[n], surf.T[n], cs[n])
        desk = surf.iv(n, ks[n])
        bid = np.array([q.bid_iv for q in qs])
        ask = np.array([q.ask_iv for q in qs])
        m = np.isfinite(bid) if two_sided else np.ones(len(bid), dtype=bool)
        err.append(((iv - desk) * 100)[m])
        ins += int(((iv >= bid - 1e-12) & (iv <= ask + 1e-12))[m].sum())
        dins += int(((desk >= bid - 1e-12) & (desk <= ask + 1e-12))[m].sum())
    e = np.concatenate(err)
    return float(np.nanmedian(np.abs(e))), float(np.sqrt(np.nanmean(e * e))), float(np.nanmax(np.abs(e))), ins, dins, len(e)


# the stochastic parts of the saved surfaces: Heston fitted to their expiries of 30 days and more
SURFACES = {
    "surface_btc_2026-10-09.json": SvParams(kappa=6.4401, theta=0.19332, xi=2.8811, rho=-0.15353, v0=0.13985),
    "surface_btc_2026-10-11.json": SvParams(kappa=6.0009, theta=0.2017, xi=2.7636, rho=-0.19422, v0=0.13920),
    "surface_eth_2026-10-11.json": SvParams(kappa=7.2936, theta=0.36927, xi=3.9522, rho=-0.13882, v0=0.24818),
    # 06:57 UTC, the day's own expiry 1.04 hours away (the short march)
    "surface_btc_2026-10-12.json": SvParams(kappa=9.292, theta=0.1961, xi=3.789, rho=-0.2073, v0=0.1439),
    # SPY at the 16 Oct close, the European equivalents of its American options: the variance scaled by 8
    # (lsvfpga/calib.variance_scale: theta 0.0423, xi 0.884, v0 0.0287 unscaled), fitted on the engine within
    # calib.EQUITY_BOX (it lands on its edges: the leverage takes up the rest)
    "surface_spy_2026-10-16.json": SvParams(kappa=2.0, theta=0.33862, xi=2.5, rho=-0.3, v0=0.22974),
}
VARIANCE_SCALE = {"surface_spy_2026-10-16.json": 8.0}    # the surfaces whose stochastic part is in a scaled variance


if __name__ == "__main__":
    import time
    t0 = time.time()
    print(f"dense checks (A^T, Z^T, W^T, column sums of A^T and of the step): worst {check_operators():.1e}")
    for prof in PROFILE_NAMES:
        rows, mass, fwd = check_heston(prof)
        print(f"Heston on the {prof} grid, L = 1, against the closed form, worst iv error (vol points):")
        print("   " + "  ".join(f"{d:4.0f}d {e:4.2f}" for d, e in rows))
        print(f"   mass - 1 = {mass:.1e}, E[X] - 1 = {fwd:.1e}")
    data = os.path.normpath(os.path.join(_HERE, "..", "data"))
    for name, sv in SURFACES.items():
        path = os.path.join(data, name)
        if os.path.exists(path):
            med, rms, mx, ins, dins, n = check_marks(path, sv)
            m2, r2, x2, _, _, n2 = check_marks(path, sv, two_sided=True)
            print(f"{name}: LSV against the desk marks, vol points: median {med:.3f} rms {rms:.3f} max {mx:.2f} (the "
                  f"{n2} two-sided quotes: rms {r2:.3f} max {x2:.2f}); inside bid..ask {ins}/{n} (the desk surface: "
                  f"{dins})")
    print(f"({time.time() - t0:.1f} s)")
