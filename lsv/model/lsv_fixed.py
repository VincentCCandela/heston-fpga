"""Bit-accurate integer model of the LSV engine: the specification its RTL is
checked against, operation for operation (lsv_float.py is the mathematics,
this file is the arithmetic).

Words
    masses, increments          DW = 42 bits, DF = 40 fraction bits         Q2.40
    the solves' interface fluxes XW = 46 bits                               Q6.40
    coefficients built from the leverage, the grid weights, the slices, the
    leverage itself, the pivots' reciprocals                               LF (lfloat.py): 27-bit mantissa, exponent
    v fluxes' weights Ea, Ec    27 bits, EF = 12                            Q15.12 (times dt 2^e)
    mixed weights Kp, Km        27 bits, KPF = 22                           Q5.22  (times dt 2^e)
    mixed intermediate f        FW = 47 bits, FF = 40                       Q7.40
    PCR factors                 KW bits: N0 with KW-2, KC/K1/K2 with KW-3 fraction bits
    x solve's pivots            PW = 50 bits, PF = 26                       Q24.26
    its factor cq = a / den     RF = 26                                     Q0.26
    row sums S0 = sum m         exact (47 bits),  S1 = sum v m: SF = 44 fraction bits
    node prices                 PRF = 40
    quote weights               Q2.25, results Q0.32 (unsigned)

Every product of a coefficient and a datum is exact, then rounded once
(lfloat.prod); a flux across an interface is the difference of two such
products, each kept with GUARD more fraction bits, rounded once to the data
format, and added to one node and taken off the other: the explicit operator
conserves the mass exactly.

The block exponent e of a segment (dt 2^e in [0.5, 1)) is in vdt, Ea, Ec,
Kp, Km; the explicit operator's products are shifted by e on the way to the
data format.  The solves use true units (s = th dt v).
"""
from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import lfloat as lfl                       # noqa: E402
import lsv_float as lf                     # noqa: E402
import adi_float as af                     # noqa: E402
from grid import Grid, bracket, lagrange4  # noqa: E402

I64 = np.int64

DW, DF = 42, 40
XW = 46                  # the solves' interface fluxes and their right-hand sides: Q6.40 (they reach 3.3 in the
                         # first steps from the point mass, where the masses are still concentrated)
GUARD = 2
EW, EF = 27, 12
KPW, KPF = 27, 22
FW, FF = 47, 40
KW = 27
NF, KF = KW - 2, KW - 3
PW, PF = 50, 26
RF = 26
SF = 44
PRF = 40
QWF = 25
RESF = 32
EXP_MAX = 17
SNAP_SLOTS = 32          # the forward march's snapshots of E[v|x] for the backward march (the M2 array, 32 x 256)


class Sat:
    """Sticky saturation counts, one per place that can saturate (the status register's flags)."""
    def __init__(self):
        self.data = 0        # a datum (mass, increment) left the 36-bit range
        self.coef = 0        # a table word did not fit
        self.prod = 0        # a product left its 64-bit frame
        self.piv = 0         # a pivot did not fit
        self.lev = 0         # the leverage hit LAM_MIN or LAM_MAX in a row with mass

    def total(self):
        return self.data + self.coef + self.prod + self.piv


def sat_w(x, w, sc: Sat, attr: str = "data"):
    x = np.asarray(x, dtype=I64)
    hi = (I64(1) << I64(w - 1)) - 1
    lo = -(I64(1) << I64(w - 1))
    over = (x > hi) | (x < lo)
    n = int(np.count_nonzero(over))
    if n:
        setattr(sc, attr, getattr(sc, attr) + n)
        x = np.clip(x, lo, hi)
    return x


def rnd(x, s):
    return lfl.rnd(x, s)


def fix(v, F, W, name=""):
    q = np.floor(np.asarray(v, dtype=np.float64) * float(1 << F) + 0.5).astype(I64)
    hi = (1 << (W - 1)) - 1
    if np.any(q > hi) or np.any(q < -hi - 1):
        raise OverflowError(f"{name}: {np.abs(np.asarray(v)).max():.6g} does not fit Q{W - F}.{F}")
    return q


def LF(v):
    return lfl.from_float(v)


def lf_rows(a, NV):
    m, e = a
    return np.repeat(np.asarray(m)[:, None], NV, axis=1), np.repeat(np.asarray(e)[:, None], NV, axis=1)


def lf_cols(a, NX):
    m, e = a
    return np.repeat(np.asarray(m)[None, :], NX, axis=0), np.repeat(np.asarray(e)[None, :], NX, axis=0)


def lf_take(a, idx):
    return np.asarray(a[0])[idx], np.asarray(a[1])[idx]


ONE = LF(1.0)


# ----------------------------------------------------------------------------------------------------
# what does not change during a march: the grid ROM
# ----------------------------------------------------------------------------------------------------
@dataclass
class Rom:
    g: Grid
    l: tuple                 # LF [NX]
    r: tuple
    gm: tuple
    gp: tuple
    xh: tuple                # x / 2
    de: tuple                # e^x_(k+1) - e^x_k   [NX] (last unused)
    v: tuple                 # LF [NV]
    i0: int                  # the start's x nodes i0, i0 + 1
    wx1: float               # weight of node i0 + 1
    ex: tuple = None         # e^x  [NX] (the exercise value of the backward march)

    @staticmethod
    def build(profile: str) -> "Rom":
        g = lf.make_grid(profile)
        i0 = lf.bracket_lo(g.x, 0.0)
        ex0, ex1 = math.exp(g.x[i0]), math.exp(g.x[i0 + 1])
        de = np.zeros(g.NX)
        de[:-1] = np.diff(np.exp(g.x))
        return Rom(g=g, l=LF(g.l), r=LF(g.r), gm=LF(g.gm), gp=LF(g.gp), xh=LF(0.5 * g.x), de=LF(de), v=LF(g.v),
                   i0=i0, wx1=(1.0 - ex0) / (ex1 - ex0), ex=LF(np.exp(g.x)))


def start_masses(g: Grid, v0: float, x0: float = 0.0):
    """The point mass at (x0, v0) on the four nodes around it, from the host: in x with E[e^x] = e^x0, in v with
    the mean v0; rounded, the last one making the total exactly 1.  Returns i0, j0 and the masses at (i0, j0),
    (i0, j0 + 1), (i0 + 1, j0), (i0 + 1, j0 + 1)."""
    i0 = lf.bracket_lo(g.x, x0)
    ex0, ex1 = math.exp(g.x[i0]), math.exp(g.x[i0 + 1])
    wx1 = (math.exp(x0) - ex0) / (ex1 - ex0)
    j0 = lf.bracket_lo(g.v, v0)
    wv1 = (v0 - g.v[j0]) / (g.v[j0 + 1] - g.v[j0])
    w = [(1 - wx1) * (1 - wv1), (1 - wx1) * wv1, wx1 * (1 - wv1)]
    q = [int(math.floor(x * (1 << DF) + 0.5)) for x in w]
    q.append((1 << DF) - sum(q))
    return i0, j0, q


def initial_masses(rom: Rom, v0: float) -> np.ndarray:
    """The four start masses, from the host: rounded, the last one making the total exactly 1."""
    g = rom.g
    i0, j0, q = start_masses(g, v0)
    m = np.zeros((g.NX, g.NV), dtype=I64)
    m[i0, j0], m[i0, j0 + 1], m[i0 + 1, j0], m[i0 + 1, j0 + 1] = q
    return m


# ----------------------------------------------------------------------------------------------------
# tables of a segment (from float64 here; the on-chip builder's model replaces this)
# ----------------------------------------------------------------------------------------------------
def block_exponent(dt: float) -> int:
    e = -int(math.floor(math.log2(dt))) - 1
    if not 0 <= e <= EXP_MAX:
        raise ValueError(f"dt = {dt} needs block exponent {e} outside 0..{EXP_MAX}")
    return e


@dataclass
class Seg:
    nsteps: int
    hv: bool
    e: int
    vdt: tuple               # LF [NV]  v dt 2^e
    s: tuple                 # LF [NV]  th dt v  (true units)
    Ea: np.ndarray           # [NV] EF
    Ec: np.ndarray
    Kp: np.ndarray           # [NV] KPF:  hp rho xi v dt 2^e
    Km: np.ndarray           # [NV]      -hm rho xi v dt 2^e
    al: tuple                # LF [NV]  th dt c2_m        (the v solve's interface system)
    be: tuple                # LF [NV]  th dt a2_(m+1)
    N0: np.ndarray           # [NV] NF  its PCR tables
    KC: np.ndarray           # [L, NV] KF
    K1: np.ndarray
    K2: np.ndarray
    dt: float = 0.0
    th: float = 0.0


def seg_from_float(g: Grid, p: lf.SvParams, seg: af.Segment) -> Seg:
    e = block_exponent(seg.dt)
    mdt = seg.dt * (1 << e)
    a2, c2 = g.v_operator(p.kappa, p.theta, p.xi)
    al, be, N0, KC, K1, K2 = lf.vflux_tables(g, p, seg.theta * seg.dt)
    mixv = p.rho * p.xi * g.v * mdt
    return Seg(nsteps=seg.nsteps, hv=seg.mode == "hv", e=e, vdt=LF(g.v * mdt), s=LF(seg.theta * seg.dt * g.v),
               Ea=fix(a2 * mdt, EF, EW, "Ea"), Ec=fix(c2 * mdt, EF, EW, "Ec"),
               Kp=fix(g.hp * mixv, KPF, KPW, "Kp"), Km=fix(-g.hm * mixv, KPF, KPW, "Km"), al=LF(al), be=LF(be),
               N0=fix(N0, NF, KW, "N0"), KC=fix(KC, KF, KW, "KC"), K1=fix(K1, KF, KW, "K1"), K2=fix(K2, KF, KW, "K2"),
               dt=seg.dt, th=seg.theta)


# ----------------------------------------------------------------------------------------------------
# the datapath
# ----------------------------------------------------------------------------------------------------
@dataclass
class RowCoef:
    """Per x row, from the leverage combiner: lam r, lam l (x fluxes and the x solve), gp L, gm L (mixed)."""
    lr: tuple
    ll: tuple
    gpL: tuple
    gmL: tuple
    lam: tuple


class Datapath:
    def __init__(self, rom: Rom):
        self.rom = rom
        self.sc = Sat()
        self.NX, self.NV = rom.g.NX, rom.g.NV

    # --- explicit operator, interface fluxes --------------------------------------------------------
    def explicit_T(self, a: np.ndarray, co: RowCoef, t: Seg) -> np.ndarray:
        """Half of dt A^T a: every flux of the operator, halved, rounded once, into one node and out of the other.
        (The HV step needs D0/2 and F(Y)/2; D0 itself is twice this, exactly.)"""
        NX, NV = self.NX, self.NV
        sc = self.sc
        oF = DF + GUARD - t.e - 1                   # the products' fraction bits: block exponent removed, halved
        vdt = lf_cols(t.vdt, NX)
        R = lfl.mul(lf_rows(co.lr, NV), vdt)
        Lw = lfl.mul(lf_rows(co.ll, NV), vdt)
        T1, s1 = lfl.prod(R, a, DF, oF)
        T2, s2 = lfl.prod(Lw, a, DF, oF)
        sc.prod += int(s1.sum() + s2.sum())
        J = rnd(T1[:-1] - T2[1:], GUARD)            # interfaces k + 1/2, k = 0 .. NX-2
        out = np.zeros_like(a)
        out[1:] += J
        out[:-1] -= J
        Jv, s5 = lfl.mac([(t.Ec[None, :-1], a[:, :-1]), (-t.Ea[None, 1:], a[:, 1:])], EF + t.e + 1)
        out[:, 1:] += Jv
        out[:, :-1] -= Jv
        K, s6 = lfl.mac([(t.Kp[None, :-1], a[:, :-1]), (t.Km[None, 1:], a[:, 1:])], KPF + t.e + 1 - (FF - DF))
        sc.prod += int(s5.sum() + s6.sum())
        f = np.zeros_like(a)
        f[:, 1:] += K
        f[:, :-1] -= K
        f = sat_w(f, FW, sc)
        U1, s3 = lfl.prod_wide(lf_rows(co.gpL, NV), f, FF, DF + GUARD, FW)
        U2, s4 = lfl.prod_wide(lf_rows(co.gmL, NV), f, FF, DF + GUARD, FW)
        sc.prod += int(np.count_nonzero(s3) + np.count_nonzero(s4))
        G = rnd(U1[:-1] - U2[1:], GUARD)
        out[1:] += G
        out[:-1] -= G
        return sat_w(out, DW, sc)

    # --- x solve in flux form: factors and elimination descending, substitution ascending ----------------
    def factors(self, co: RowCoef, t: Seg):
        """Per interface m (between rows m and m+1; m = NX-1 is an empty one): a_m = lam r s (rate m -> m+1),
        b_(m+1) = lam l s (rate m+1 -> m), and, from the top interface down, P = 1/den, cq = a P and
        bP = b_(m+1) P with den = 1 + a_m + b_(m+1) (1 - cq_(m+1))."""
        NX, NV = self.NX, self.NV
        s = lf_cols(t.s, NX)
        a = lfl.mul(lf_rows(co.lr, NV), s)                       # [NX, NV], row m: a_m
        bl = lfl.mul(lf_rows(co.ll, NV), s)
        b = (np.zeros((NX, NV), dtype=I64), np.full((NX, NV), lfl.EZ, dtype=I64))
        b[0][:-1], b[1][:-1] = bl[0][1:], bl[1][1:]               # row m: b_(m+1); the top interface has none
        Pm = np.zeros((NX, NV), dtype=I64)
        Pe = np.zeros((NX, NV), dtype=I64)
        Bm = np.zeros((NX, NV), dtype=I64)
        Be = np.zeros((NX, NV), dtype=I64)
        CQ = np.zeros((NX, NV), dtype=I64)
        cq = np.zeros(NV, dtype=I64)
        for m in range(NX - 1, -1, -1):
            am, bm = lf_take(a, m), lf_take(b, m)
            omc = (I64(1) << I64(RF)) - cq
            Bc, s1 = lfl.prod(bm, omc, RF, PF)
            Af, s2 = lfl.to_fix(am, PF, PW)
            den = sat_w((I64(1) << I64(PF)) + Af + Bc, PW, self.sc, "piv")
            self.sc.piv += int(s1.sum() + s2.sum())
            P = lfl.div(ONE, lfl.from_fix(den, PF))
            Pm[m], Pe[m] = P
            Bm[m], Be[m] = lfl.mul(bm, P)
            cq, _ = lfl.to_fix(lfl.mul(am, P), RF, RF + 2)
            CQ[m] = cq
        return a, b, (Pm, Pe), (Bm, Be), CQ

    def xsolve_T(self, r: np.ndarray, fac) -> np.ndarray:
        """(I - th dt A1^T)^-1 r = r + phi_(i-1/2) - phi_(i+1/2): exactly r's mass."""
        a, b, P, BP, CQ = fac
        NX, NV = self.NX, self.NV
        sc = self.sc
        t1, s1 = lfl.prod(a, r, DF, DF + GUARD)                  # a_m r_m
        rn = np.zeros_like(r)
        rn[:-1] = r[1:]
        t2, s2 = lfl.prod(b, rn, DF, DF + GUARD)                 # b_(m+1) r_(m+1)
        sc.prod += int(s1.sum() + s2.sum())
        rhs = sat_w(rnd(t1 - t2, GUARD), XW, sc)
        F = np.zeros_like(r)
        fi = np.zeros(NV, dtype=I64)
        for m in range(NX - 1, -1, -1):
            u1, s1 = lfl.prod(lf_take(P, m), rhs[m], DF, DF + GUARD)
            u2, s2 = lfl.prod(lf_take(BP, m), fi, DF, DF + GUARD)
            sc.prod += int(s1.sum() + s2.sum())
            fi = sat_w(rnd(u1 + u2, GUARD), XW, sc)
            F[m] = fi
        phi = np.zeros_like(r)
        prev = np.zeros(NV, dtype=I64)
        for m in range(NX):
            cqp, _ = lfl.mac([(CQ[m], prev)], RF)
            prev = sat_w(F[m] + cqp, XW, sc)
            phi[m] = prev
        z = r.copy()
        z[1:] += phi[:-1]
        z -= phi
        return sat_w(z, DW, sc)

    # --- v solve in flux form: the interface system by PCR ------------------------------------------------
    def vsolve_T(self, r: np.ndarray, t: Seg) -> np.ndarray:
        """(I - th dt A2^T)^-1 r = r + psi_(j-1/2) - psi_(j+1/2): exactly r's mass."""
        NX, NV = self.NX, self.NV
        sc = self.sc
        t1, s1 = lfl.prod(lf_cols(t.al, NX), r, DF, DF + GUARD)
        rn = np.zeros_like(r)
        rn[:, :-1] = r[:, 1:]
        t2, s2 = lfl.prod(lf_cols(t.be, NX), rn, DF, DF + GUARD)
        sc.prod += int(s1.sum() + s2.sum())
        rhs = sat_w(rnd(t1 - t2, GUARD), XW, sc)
        de = sat_w(lfl.mac([(t.N0[None, :], rhs)], NF)[0], XW, sc)
        for lev in range(t.KC.shape[0]):
            s = 1 << lev
            dm = np.zeros_like(de)
            dp = np.zeros_like(de)
            dm[:, s:] = de[:, :-s]
            dp[:, :-s] = de[:, s:]
            de = sat_w(lfl.mac([(t.KC[lev][None, :], de), (t.K1[lev][None, :], dm), (t.K2[lev][None, :], dp)], KF)[0],
                       XW, sc)
        de[:, NV - 1] = 0                                        # the empty top interface
        y = r.copy()
        y[:, 1:] += de[:, :-1]
        y -= de
        return sat_w(y, DW, sc)

    def step(self, m: np.ndarray, co: RowCoef, t: Seg, fac) -> np.ndarray:
        """D0/2 = explicit_T(m);  D2 = W' Z' (2 D0/2);  Y = m + D2;  E0 = D0/2 + F(Y)/2 - D2;  m' = Y + W' Z' E0.
        Every term conserves the mass, so the step does, exactly."""
        sc = self.sc
        D0h = self.explicit_T(m, co, t)
        D2 = self.vsolve_T(self.xsolve_T(sat_w(2 * D0h, DW, sc), fac), t)
        Y = sat_w(m + D2, DW, sc)
        if not t.hv:
            return Y
        FYh = self.explicit_T(Y, co, t)
        E0 = sat_w(D0h + FYh - D2, DW, sc)
        E2 = self.vsolve_T(self.xsolve_T(E0, fac), t)
        return sat_w(Y + E2, DW, sc)

    # --- row sums ---------------------------------------------------------------------------------------
    def row_sums(self, m: np.ndarray):
        S0 = m.sum(axis=1)
        vv = lf_cols(self.rom.v, self.NX)
        t, s1 = lfl.prod(vv, m, DF, SF)
        self.sc.prod += int(s1.sum())
        return S0, t.sum(axis=1)

    # --- the backward march (American exercise): the operators the forward march uses the transposes of -------
    # The value u (u / 16 of the option's, in units of the maturity's forward: american.SCALE) in difference
    # form, the PDE engine's: lsv_float.explicit, xsolve, adi_float.solve_v.  The same coefficients and tables;
    # differences first, then the products, then their sum.
    def explicit_B(self, u: np.ndarray, co: RowCoef, t: Seg) -> np.ndarray:
        """Half of dt A u:  x  rnd(Lw (x) (u_(i-1) - u_i) + R (x) (u_(i+1) - u_i), 2)
                            v  rnd(Ea (u_(j-1) - u_j) + Ec (u_(j+1) - u_j), EF + e + 1)
                            mixed  H = rnd(-Km (u_(j-1) - u_j) + Kp (u_(j+1) - u_j), ...) (FF bits),
                                   rnd(gmL (x) (H_(i-1) - H_i) + gpL (x) (H_(i+1) - H_i), 2)
        (the differences across an edge of the grid are zero; the weights vanish there anyway)."""
        NX, NV = self.NX, self.NV
        sc = self.sc
        oF = DF + GUARD - t.e - 1
        vdt = lf_cols(t.vdt, NX)
        R = lfl.mul(lf_rows(co.lr, NV), vdt)
        Lw = lfl.mul(lf_rows(co.ll, NV), vdt)
        dxm = np.zeros_like(u)
        dxp = np.zeros_like(u)
        dxm[1:] = u[:-1] - u[1:]
        dxp[:-1] = u[1:] - u[:-1]
        dxm, dxp = sat_w(dxm, DW, sc), sat_w(dxp, DW, sc)
        X1, s1 = lfl.prod(Lw, dxm, DF, oF)
        X2, s2 = lfl.prod(R, dxp, DF, oF)
        sc.prod += int(s1.sum() + s2.sum())
        out = rnd(X1 + X2, GUARD)
        dvm = np.zeros_like(u)
        dvp = np.zeros_like(u)
        dvm[:, 1:] = u[:, :-1] - u[:, 1:]
        dvp[:, :-1] = u[:, 1:] - u[:, :-1]
        dvm, dvp = sat_w(dvm, DW, sc), sat_w(dvp, DW, sc)
        V, s5 = lfl.mac([(t.Ea[None, :], dvm), (t.Ec[None, :], dvp)], EF + t.e + 1)
        H, s6 = lfl.mac([(-t.Km[None, :], dvm), (t.Kp[None, :], dvp)], KPF + t.e + 1 - (FF - DF))
        sc.prod += int(s5.sum() + s6.sum())
        H = sat_w(H, FW, sc)
        dhm = np.zeros_like(H)
        dhp = np.zeros_like(H)
        dhm[1:] = H[:-1] - H[1:]
        dhp[:-1] = H[1:] - H[:-1]
        dhm, dhp = sat_w(dhm, FW, sc), sat_w(dhp, FW, sc)
        U1, s3 = lfl.prod_wide(lf_rows(co.gmL, NV), dhm, FF, DF + GUARD, FW)
        U2, s4 = lfl.prod_wide(lf_rows(co.gpL, NV), dhp, FF, DF + GUARD, FW)
        sc.prod += int(np.count_nonzero(s3) + np.count_nonzero(s4))
        out = out + V + rnd(U1 + U2, GUARD)
        return sat_w(out, DW, sc)

    def factors_B(self, co: RowCoef, t: Seg):
        """The x solve of the node system (1 + A_i + C_i) y_i - A_i y_(i-1) - C_i y_(i+1) = d_i, A = lam l s,
        C = lam r s of the row itself: the factors() recurrence from the top row down with a = A, b = C."""
        NX, NV = self.NX, self.NV
        s = lf_cols(t.s, NX)
        a = lfl.mul(lf_rows(co.ll, NV), s)
        b = lfl.mul(lf_rows(co.lr, NV), s)
        Pm = np.zeros((NX, NV), dtype=I64)
        Pe = np.zeros((NX, NV), dtype=I64)
        Bm = np.zeros((NX, NV), dtype=I64)
        Be = np.zeros((NX, NV), dtype=I64)
        CQ = np.zeros((NX, NV), dtype=I64)
        cq = np.zeros(NV, dtype=I64)
        for m in range(NX - 1, -1, -1):
            am, bm = lf_take(a, m), lf_take(b, m)
            omc = (I64(1) << I64(RF)) - cq
            Bc, s1 = lfl.prod(bm, omc, RF, PF)
            Af, s2 = lfl.to_fix(am, PF, PW)
            den = sat_w((I64(1) << I64(PF)) + Af + Bc, PW, self.sc, "piv")
            self.sc.piv += int(s1.sum() + s2.sum())
            P = lfl.div(ONE, lfl.from_fix(den, PF))
            Pm[m], Pe[m] = P
            Bm[m], Be[m] = lfl.mul(bm, P)
            cq, _ = lfl.to_fix(lfl.mul(am, P), RF, RF + 2)
            CQ[m] = cq
        return a, b, (Pm, Pe), (Bm, Be), CQ

    def xsolve_B(self, r: np.ndarray, fac) -> np.ndarray:
        """(I - th dt A1)^-1 r: xsolve_T's elimination and substitution with the datum itself as the right-hand
        side, and the substitution's result (phi) as the solution."""
        a, b, P, BP, CQ = fac
        NX, NV = self.NX, self.NV
        sc = self.sc
        rhs = sat_w(r, XW, sc)
        F = np.zeros_like(r)
        fi = np.zeros(NV, dtype=I64)
        for m in range(NX - 1, -1, -1):
            u1, s1 = lfl.prod(lf_take(P, m), rhs[m], DF, DF + GUARD)
            u2, s2 = lfl.prod(lf_take(BP, m), fi, DF, DF + GUARD)
            sc.prod += int(s1.sum() + s2.sum())
            fi = sat_w(rnd(u1 + u2, GUARD), XW, sc)
            F[m] = fi
        y = np.zeros_like(r)
        prev = np.zeros(NV, dtype=I64)
        for m in range(NX):
            cqp, _ = lfl.mac([(CQ[m], prev)], RF)
            prev = sat_w(F[m] + cqp, XW, sc)
            y[m] = prev
        return sat_w(y, DW, sc)

    def vsolve_B(self, r: np.ndarray, t: Seg) -> np.ndarray:
        """(I - th dt A2)^-1 r: the PCR of the node system (the builder's backward tables), the datum itself the
        right-hand side, the reduction's result the solution."""
        sc = self.sc
        de = sat_w(lfl.mac([(t.N0[None, :], sat_w(r, XW, sc))], NF)[0], XW, sc)
        for lev in range(t.KC.shape[0]):
            s = 1 << lev
            dm = np.zeros_like(de)
            dp = np.zeros_like(de)
            dm[:, s:] = de[:, :-s]
            dp[:, :-s] = de[:, s:]
            de = sat_w(lfl.mac([(t.KC[lev][None, :], de), (t.K1[lev][None, :], dm), (t.K2[lev][None, :], dp)], KF)[0],
                       XW, sc)
        return sat_w(de, DW, sc)

    def step_B(self, u: np.ndarray, co: RowCoef, t: Seg, fac, pay: Optional[np.ndarray] = None) -> np.ndarray:
        """The backward step (HV or Douglas, the forward step's passes with the backward operators), then the
        projection on the exercise value pay (per row, DF bits; None: none)."""
        sc = self.sc
        D0h = self.explicit_B(u, co, t)
        D2 = self.vsolve_B(self.xsolve_B(sat_w(2 * D0h, DW, sc), fac), t)
        Y = sat_w(u + D2, DW, sc)
        if t.hv:
            FYh = self.explicit_B(Y, co, t)
            E0 = sat_w(D0h + FYh - D2, DW, sc)
            Y = sat_w(Y + self.vsolve_B(self.xsolve_B(E0, fac), t), DW, sc)
        if pay is not None:
            Y = np.maximum(Y, pay[:, None])
        return Y


# ----------------------------------------------------------------------------------------------------
# the leverage: Dupire from the slices, the conditional mean, the combiner
# ----------------------------------------------------------------------------------------------------
LAM_MIN, LAM_MAX = LF(lf.LAM_MIN), LF(lf.LAM_MAX)
EPS = LF(lf.EPS_ROW)
G_FLOOR, LV_CAP = LF(lf.G_FLOOR), LF(lf.LV_CAP)
EX_LO, EX_HI = LF(1.0 - lf.EXTRAP_REL), LF(1.0 + lf.EXTRAP_REL)
LF_ZERO = (I64(0), I64(lfl.EZ))


@dataclass
class SlicesLF:
    """Each expiry's w, w', w'' at the grid's nodes, as the host sends them (LF)."""
    W: List[tuple]
    W1: List[tuple]
    W2: List[tuple]

    @staticmethod
    def from_slices(sl) -> "SlicesLF":
        """As the host sends them: 32-bit float words (23 significant bits), widened to LF."""
        H = lfl.from_float_host
        return SlicesLF([H(w) for w in sl.W], [H(w) for w in sl.W1], [H(w) for w in sl.W2])


def dupire(rom: Rom, sl: SlicesLF, n: int, a, invdT):
    """Local variance at every row at the point a (LF, in [0, 1]) of interval n (between expiry n-1, or
    t = 0, and expiry n); invdT = 1 / (T_n - T_(n-1)) (LF)."""
    NX = rom.g.NX
    z = (np.zeros(NX, dtype=I64), np.full(NX, lfl.EZ, dtype=I64))
    Wlo, W1lo, W2lo = (sl.W[n - 1], sl.W1[n - 1], sl.W2[n - 1]) if n > 0 else (z, z, z)
    Whi, W1hi, W2hi = sl.W[n], sl.W1[n], sl.W2[n]
    A = (np.full(NX, a[0], dtype=I64), np.full(NX, a[1], dtype=I64))
    dW = lfl.sub(Whi, Wlo)
    w = lfl.add(Wlo, lfl.mul(A, dW))
    w1 = lfl.add(W1lo, lfl.mul(A, lfl.sub(W1hi, W1lo)))
    w2 = lfl.add(W2lo, lfl.mul(A, lfl.sub(W2hi, W2lo)))
    wT = lfl.mul(dW, (np.full(NX, invdT[0], dtype=I64), np.full(NX, invdT[1], dtype=I64)))
    q = lfl.div(w1, w)
    u = lfl.sub((np.full(NX, ONE[0]), np.full(NX, ONE[1])), lfl.mul(rom.xh, q))
    g = lfl.sub(lfl.mul(u, u), lfl.scale2(lfl.mul(w1, q), -2))
    g = lfl.sub(g, lfl.scale2(lfl.mul(w1, w1), -4))
    g = lfl.add(g, lfl.scale2(w2, -1))
    g = lfl.maximum(g, G_FLOOR)
    s2 = lfl.div(lfl.maximum(wT, LF_ZERO), g)
    return lfl.minimum(s2, LV_CAP)


class Leverage:
    """The combiner: E[v|x] from the row sums, its extrapolation, the leverage and the row coefficients."""
    def __init__(self, rom: Rom, extrapolate: int):
        self.rom = rom
        self.back = extrapolate

    def coefficients(self, lam) -> RowCoef:
        rom = self.rom
        L = lfl.sqrt(lam)
        return RowCoef(lr=lfl.mul(lam, rom.r), ll=lfl.mul(lam, rom.l), gpL=lfl.mul(rom.gp, L),
                       gmL=lfl.mul(rom.gm, L), lam=lam)

    def unit(self, lam=ONE) -> RowCoef:
        """The leverage off: lam (1, or 1/c for a variance scaled by c: lsv_float.scaled) in every row."""
        NX = self.rom.g.NX
        return self.coefficients((np.full(NX, lam[0], dtype=I64), np.full(NX, lam[1], dtype=I64)))

    def combine(self, S0, S1, sig2, hist: list, f, sc: Sat):
        """The combiner as the engine runs it, after the step's last pass: vbar from this step's totals, E from
        the row sums, the trend over the last two steps times f (the program's word; zero: none), the leverage,
        the row coefficients.  Returns them and this step's E (for the history)."""
        NX = self.rom.g.NX
        s0 = lfl.from_fix(S0, DF)
        s1 = lfl.from_fix(S1, SF)
        vbar = lfl.div(lfl.from_fix(S1.sum(), SF), lfl.from_fix(S0.sum(), DF))
        ev = lfl.mul(EPS, vbar)
        E = lfl.div(lfl.add(s1, (np.full(NX, ev[0]), np.full(NX, ev[1]))),
                    lfl.add(s0, (np.full(NX, EPS[0]), np.full(NX, EPS[1]))))
        Em = E
        if len(hist) == 2 and f[0] != 0:
            Eb = hist[0]
            Em = lfl.add(E, lfl.mul((np.full(NX, f[0]), np.full(NX, f[1])), lfl.sub(E, Eb)))
            Em = lfl.minimum(lfl.maximum(Em, lfl.mul(E, EX_LO)), lfl.mul(E, EX_HI))
        lam = lfl.div(sig2, Em)
        lo, hi = lfl.lt(lam, LAM_MIN), lfl.lt(LAM_MAX, lam)
        sc.lev += int(np.count_nonzero((lo | hi) & (S0 > (1 << (DF - 30)))))
        lam = lfl.minimum(lfl.maximum(lam, LAM_MIN), LAM_MAX)
        return self.coefficients(lam), E, Em

    def combine_B(self, Ea, Eb, w, sig2) -> RowCoef:
        """The backward march's combiner: E between the two snapshots around the step's middle (w: the step's
        place between them), the leverage clamped (no flag: there is no density to tell rows with mass), the
        row coefficients."""
        NX = self.rom.g.NX
        W = (np.full(NX, w[0], dtype=I64), np.full(NX, w[1], dtype=I64))
        E = lfl.add(Ea, lfl.mul(W, lfl.sub(Eb, Ea)))
        lam = lfl.minimum(lfl.maximum(lfl.div(sig2, E), LAM_MIN), LAM_MAX)
        return self.coefficients(lam)


def payoff_row(rom: Rom, A0, dA, B0, dB, n: int, sc: Optional[Sat] = None) -> np.ndarray:
    """The exercise value at a backward step's end, A_n + B_n e^x per row (A_n = A0 + n dA, B_n = B0 + n dB, LF,
    the LF processor's PAY program), in the data format (DF fraction bits, saturated to DW)."""
    NX = rom.g.NX
    nn = lfl.from_fix(I64(n), 0)
    A = lfl.add(A0, lfl.mul(nn, dA))
    B = lfl.add(B0, lfl.mul(nn, dB))
    g = lfl.add((np.full(NX, A[0], dtype=I64), np.full(NX, A[1], dtype=I64)),
                lfl.mul((np.full(NX, B[0], dtype=I64), np.full(NX, B[1], dtype=I64)), rom.ex))
    v, sat = lfl.to_fix(g, DF, DW)
    if sc is not None:
        sc.data += int(np.count_nonzero(sat))
    return v


# ----------------------------------------------------------------------------------------------------
# prices
# ----------------------------------------------------------------------------------------------------
def node_prices(rom: Rom, S0: np.ndarray, sc: Sat):
    NX = rom.g.NX
    M = S0.astype(I64)
    below = np.concatenate([[0], np.cumsum(M)[:-1]]).astype(I64)
    above = np.concatenate([np.cumsum(M[::-1])[::-1][1:], [0]]).astype(I64)
    tP, s1 = lfl.prod(lf_take(rom.de, slice(0, NX - 1)), below[1:], DF, PRF)
    tC, s2 = lfl.prod(lf_take(rom.de, slice(0, NX - 1)), above[:-1], DF, PRF)
    sc.prod += int(s1.sum() + s2.sum())
    P = np.concatenate([[0], np.cumsum(tP)]).astype(I64)
    C = np.concatenate([np.cumsum(tC[::-1])[::-1], [0]]).astype(I64)
    return C, P


@dataclass
class QuoteFix:
    i0: int
    w: np.ndarray            # 4 weights, Q2.25
    call: bool
    mass: bool = False       # instead: the marginal's total mass (Q0.32), e.g. the second density's survivors


def make_quote(g: Grid, k: float, call: bool) -> QuoteFix:
    i0 = bracket(g.x, k)
    return QuoteFix(i0, fix(lagrange4(g.x[i0:i0 + 4], k), QWF, 27, "weight"), bool(call))


def make_mass_quote() -> QuoteFix:
    return QuoteFix(0, np.zeros(4, dtype=I64), False, mass=True)


def quote_price(C, P, q: QuoteFix, total: int = 0) -> int:
    """A quote's price from the node prices; a mass quote's: the total mass (S0 summed over the rows)."""
    if q.mass:
        v = (int(total) + (1 << (DF - RESF - 1))) >> (DF - RESF)
    else:
        src = C if q.call else P
        acc = sum(int(q.w[t]) * int(src[q.i0 + t]) for t in range(4))
        v = (acc + (1 << (QWF + PRF - RESF - 1))) >> (QWF + PRF - RESF)
    return max(0, min(v, (1 << 32) - 1))


# ----------------------------------------------------------------------------------------------------
# a march: the words the host sends, and the engine running them
# ----------------------------------------------------------------------------------------------------
@dataclass
class SegProg:
    """One segment as the host writes it."""
    hs: object                       # lsv_builder.HostSegment: nsteps, hv, e, mdt, thm
    k: int                           # slice interval: from expiry k-1 (t = 0 for k = 0) to expiry k
    a0: tuple                        # LF  lerp weight in that interval at the first step's midpoint
    da: tuple                        # LF  its change per step
    invdT: tuple                     # LF  1 / (T_k - T_(k-1))
    f: tuple                         # LF x3: the extrapolation factor at the first, the second, the later steps
    price: bool                      # price the quotes of this expiry at its end
    down: Optional[int] = None       # the second density's rows i <= down are absorbed after the segment's
    up: Optional[int] = None         # absorbing steps, and its rows i >= up (None: no barrier there)
    absorb_first: int = 1            # the absorbing steps: absorb_first, absorb_first + absorb_every, ...
    absorb_every: int = 1            # (1-based within the segment; 1, 1: every step)

    def absorbs(self, n: int) -> bool:
        """Is step n (0-based within the segment) an absorbing one?"""
        q = n + 1 - self.absorb_first
        return q >= 0 and q % self.absorb_every == 0


@dataclass
class SecondProg:
    """The second density: marched with the first one's leverage and tables (its own start, absorbed at the
    segments' barrier rows); with it the pricer prices it instead of the first."""
    i0: int                          # its start's x nodes i0, i0 + 1
    j0: int                          # and v nodes j0, j0 + 1
    m4: List[int]                    # the four start masses (DF), in the order of Program.m4


@dataclass
class Program:
    profile: str
    leverage: bool
    hp: object                       # lsv_builder.HostParams
    j0: int                          # the start's v nodes j0, j0 + 1 (the x nodes are the grid's)
    m4: List[int]                    # the four start masses (DF): (i0, j0), (i0, j0+1), (i0+1, j0), (i0+1, j0+1)
    segs: List[SegProg]
    slices: Optional[SlicesLF]       # every expiry's w, w', w'' at the profile's nodes (as the engine makes them)
    quotes: List[List[QuoteFix]]     # per priced segment
    smiles: Optional[List[List[int]]] = None   # per expiry 0 .. the last one used: its words (lfp.smile_words)
    second: Optional[SecondProg] = None
    snap: bool = False               # keep Em at each segment's absorbing steps (SegProg.absorbs) for a backward march
    lam_unit: tuple = ONE            # the leverage off: lam in every row (1/c with the variance scaled by c)


def barrier_rows(g: Grid, down: Optional[float], up: Optional[float]):
    """The rows absorbed for barriers at x = down (the nodes at or below it) and x = up (at or above it)."""
    rd = None if down is None else int(np.searchsorted(g.x, down, side="right")) - 1
    ru = None if up is None else int(np.searchsorted(g.x, up, side="left"))
    if rd is not None and not 0 <= rd < g.NX - 1:
        raise ValueError(f"lower barrier x = {down} is off the grid")
    if ru is not None and not 0 < ru < g.NX:
        raise ValueError(f"upper barrier x = {up} is off the grid")
    return rd, ru


def make_program(profile: str, p: lf.SvParams, sched: Sequence[af.Segment], T: Optional[Sequence[float]],
                 surf=None, quotes=None, extrapolate: int = 2, price_at: Optional[Sequence[int]] = None,
                 second_x0: Optional[float] = None, down: Optional[float] = None,
                 up: Optional[float] = None, ends: Optional[Sequence[float]] = None, snap: bool = False,
                 lam_unit: float = 1.0) -> Program:
    """The host's side: every word of a march from floats.  sched's segments after the damping one end on
    ends[0], ends[1], ... (years; default T[0], T[1], ...: one segment per expiry), each within one interval
    of the surface's expiries T; price_at: the segments' ends (indices into ends) whose quotes are priced
    (default all);
    surf: the desk surface (smiles.Surface) for the leverage, None for none.  The engine evaluates the smiles
    itself (lfp.SMILE), from each expiry's words, for the expiries the march's intervals reach.
    second_x0: march a second density from x = second_x0 (and price it instead of the first), absorbed at
    the barriers x = down, up (None: none; every segment the same: SegProg.down/up can differ per segment)."""
    import lsv_builder as bl
    rom = Rom.build(profile)
    g = rom.g
    m0 = initial_masses(rom, p.v0)
    j0 = int(np.nonzero(m0.any(axis=0))[0][0])
    m4 = [int(m0[rom.i0, j0]), int(m0[rom.i0, j0 + 1]), int(m0[rom.i0 + 1, j0]), int(m0[rom.i0 + 1, j0 + 1])]
    dts = [seg.dt for seg in sched for _ in range(seg.nsteps)]
    segs = []
    t = 0.0
    n = 0                                        # global step index
    price_set = set(range(len(sched) - 1)) if price_at is None else set(price_at)
    ivl = list(range(len(sched) - 1))            # each segment's interval of the surface (after the damping one)
    if ends is not None:
        if T is None or len(ends) != len(sched) - 1:
            raise ValueError("ends: one time per segment after the damping one, and the surface's expiries T")
        Ta = np.asarray(T, dtype=float)
        ivl = [int(np.searchsorted(Ta, e - 1e-9)) for e in ends]
        b = 0.0
        for e, k in zip(ends, ivl):
            if k >= len(Ta) or b < (Ta[k - 1] if k > 0 else 0.0) - 1e-9:
                raise ValueError(f"the segment ({b * 365:.3f} d, {e * 365:.3f} d) is not within one interval of "
                                 "the surface's expiries")
            b = e
    for si, seg in enumerate(sched):
        k = ivl[max(si - 1, 0)]                  # the damping segment lies in the first one's interval
        Tlo = T[k - 1] if (T is not None and k > 0) else 0.0
        Thi = T[k] if T is not None else 1.0
        H = lfl.from_float_host
        a0 = H((t + 0.5 * seg.dt - Tlo) / (Thi - Tlo))
        da = H(seg.dt / (Thi - Tlo))
        invdT = H(1.0 / (Thi - Tlo))
        fs = []
        for q in range(3):                       # the factor of the segment's step 0, 1, and 2 on
            gn = n + q
            if extrapolate == 0 or gn < 2 or q >= seg.nsteps:      # (a factor no step uses: zero)
                fs.append(LF_ZERO)
            else:
                fs.append(H(min(0.5 * dts[gn] / (dts[gn - 1] + dts[gn - 2]), lf.EXTRAP_MAX)))
        segs.append(SegProg(hs=bl.HostSegment.from_float(seg.dt, seg.theta, seg.nsteps, seg.mode == "hv"), k=k,
                            a0=a0, da=da, invdT=invdT, f=tuple(fs), price=si >= 1 and (si - 1) in price_set))
        t += seg.dt * seg.nsteps
        n += seg.nsteps
    words = None
    if surf is not None:
        import lfp
        kmax = max(sp.k for sp in segs)
        words = [lfp.smile_words(sm, g.x[0], g.x[-1]) for sm in surf.smiles[:kmax + 1]]
    # the slices are the engine's work: the model makes them when it runs the program (run_program)
    second = None
    if second_x0 is not None:
        rd, ru = barrier_rows(g, down, up)
        i2, j2, q2 = start_masses(g, p.v0, second_x0)
        if (rd is not None and i2 <= rd) or (ru is not None and i2 + 1 >= ru):
            raise ValueError("the second density starts on or beyond a barrier")
        second = SecondProg(i0=i2, j0=j2, m4=q2)
        for sp in segs:
            sp.down, sp.up = rd, ru
    if snap:                                     # the snapshots: every K-th step (american.snapshot_plan)
        if second is not None:
            raise ValueError("the snapshots take the second density's array: not both")
        import american
        plan = american.snapshot_plan(sched)
        for sp, f in zip(segs, plan.first):
            sp.absorb_first, sp.absorb_every = f, plan.every
    return Program(profile=profile, leverage=surf is not None, hp=bl.HostParams.from_model(p), j0=j0, m4=m4,
                   segs=segs, slices=None, quotes=quotes or [], smiles=words, second=second, snap=snap,
                   lam_unit=lfl.from_float_host(lam_unit))


@dataclass
class MarchOut:
    prices: List[List[int]]          # per priced segment, per quote: Q0.32
    S0: List[np.ndarray]             # the marginal at the end of every priced segment
    sat: Sat
    builder_err: int = 0
    masses: Optional[List[np.ndarray]] = None
    flags: dict = field(default_factory=dict)
    S0_end: Optional[np.ndarray] = None   # the marginal at the end of the march (what the engine leaves)
    price_sat: int = 0                    # products of the pricer that saturated (the engine's status bit 5)
    masses2: Optional[List[np.ndarray]] = None   # (keep) the second density at the priced segments' ends
    snaps: Optional[List[tuple]] = None   # (Program.snap) Em at the snapshot steps, LF per row: what M2 holds


def run_program(prog: Program, keep: bool = False) -> MarchOut:
    """The engine, bit for bit: build the tables, march, fit the leverage at every step, price."""
    import lsv_builder as bl
    rom = Rom.build(prog.profile)
    g = rom.g
    dp = Datapath(rom)
    b = bl.Builder(g)
    b.phase_v(prog.hp)
    m = np.zeros((g.NX, g.NV), dtype=I64)
    m[rom.i0, prog.j0], m[rom.i0, prog.j0 + 1], m[rom.i0 + 1, prog.j0], m[rom.i0 + 1, prog.j0 + 1] = prog.m4
    m2 = None                                    # the second density
    if prog.second is not None:
        s2 = prog.second
        m2 = np.zeros((g.NX, g.NV), dtype=I64)
        m2[s2.i0, s2.j0], m2[s2.i0, s2.j0 + 1], m2[s2.i0 + 1, s2.j0], m2[s2.i0 + 1, s2.j0 + 1] = s2.m4
    masses2 = []
    snaps: List[tuple] = []
    lev = Leverage(rom, 0)
    co = lev.unit(prog.lam_unit)
    if prog.leverage and prog.slices is None and prog.smiles:
        import lfp
        prog.slices = lfp.smile_slices(prog.smiles, rom)        # the engine's smile programs
    out_prices, out_S0, masses = [], [], []
    psc = Sat()                                  # the pricer's saturations (a status bit of their own)
    lfl.FLAGS.__init__()
    hist: list = []                              # E of the last two steps
    q = 0
    for sp in prog.segs:
        tab = b.segment(sp.hs)
        for n in range(sp.hs.nsteps):
            if prog.leverage:
                NX = g.NX
                a = lfl.add(sp.a0, lfl.mul(lfl.from_fix(I64(n), 0), sp.da))
                sig2 = dupire(rom, prog.slices, sp.k, a, sp.invdT)
                S0, S1 = dp.row_sums(m)
                co, E, Em = lev.combine(S0, S1, sig2, hist, sp.f[min(n, 2)], dp.sc)
                hist = (hist + [E])[-2:]
                if prog.snap and sp.absorbs(n) and len(snaps) < SNAP_SLOTS:
                    snaps.append(Em)
            fac = dp.factors(co, tab)
            m = dp.step(m, co, tab, fac)
            if m2 is not None:                   # the same step, then the barriers (at the absorbing steps)
                m2 = dp.step(m2, co, tab, fac)
                if sp.absorbs(n):
                    if sp.down is not None:
                        m2[:sp.down + 1] = 0
                    if sp.up is not None:
                        m2[sp.up:] = 0
        if sp.price:
            S0, _ = dp.row_sums(m)
            if m2 is not None:                   # the pricer prices the second density
                S0 = m2.sum(axis=1)
            out_S0.append(S0)
            if keep:
                masses.append(m.copy())
                if m2 is not None:
                    masses2.append(m2.copy())
            if q < len(prog.quotes):
                C, P = node_prices(rom, S0, psc)
                tot = int(S0.sum())
                out_prices.append([quote_price(C, P, qq, tot) for qq in prog.quotes[q]])
            q += 1
    return MarchOut(out_prices, out_S0, dp.sc, b.err, masses if keep else None,
                    dict(div0=lfl.FLAGS.div0, exp=lfl.FLAGS.exp, neg_sqrt=lfl.FLAGS.neg_sqrt),
                    S0_end=(m if m2 is None else m2).sum(axis=1), price_sat=psc.prod,
                    masses2=masses2 if (keep and m2 is not None) else None, snaps=snaps if prog.snap else None)


def march_program(mr: "lf.March", p: lf.SvParams, surf, quotes, leverage: bool = True, **kw) -> Program:
    """The program of one march of lf.plan(): on its own surface (surf.after(mr.first): its expiries from
    mr.first on), quotes[i] priced at expiry mr.expiries[i]; kw: make_program's (second_x0, down, up)."""
    sub = surf.after(mr.first)
    return make_program(mr.profile, p, mr.sched, sub.T, surf=sub if leverage else None, quotes=quotes,
                        extrapolate=mr.extrapolate, price_at=[n - mr.first for n in mr.expiries], **kw)


def price_chain(surf, p: lf.SvParams, k_by_expiry, call_by_expiry, leverage_on: bool = True):
    """The marches of lf.plan(), bit-accurate; prices as floats (Q0.32 / 2^32); nan for an expiry no march
    prices (lf.unpriced())."""
    T = surf.T
    out = [np.full(len(k_by_expiry[n]), np.nan) for n in range(len(T))]
    runs = []
    for mr in lf.plan(T, p=p, surf=surf if leverage_on else None):
        g = lf.make_grid(mr.profile)
        quotes = [[make_quote(g, k, c) for k, c in zip(k_by_expiry[n], call_by_expiry[n])] for n in mr.expiries]
        prog = march_program(mr, p, surf, quotes, leverage=leverage_on)
        res = run_program(prog)
        runs.append(res)
        for r, n in enumerate(mr.expiries):
            out[n] = np.array(res.prices[r], dtype=np.float64) / 2.0 ** RESF
    return out, runs


# ----------------------------------------------------------------------------------------------------
# the backward march: American exercise (american.py is its design in float64)
# ----------------------------------------------------------------------------------------------------
@dataclass
class BSegProg:
    """One segment of a backward march as the host writes it (american.BSeg in the engine's words)."""
    hs: object                       # lsv_builder.HostSegment: nsteps, hv, e, mdt, thm
    k: int                           # the surface's interval (Dupire)
    a0: tuple                        # LF: Dupire's point in it at the first step's middle ...
    da: tuple                        # ... and its change per step (negative)
    invdT: tuple
    w0: tuple                        # LF: the first step's middle between the snapshots sa and sb ...
    dw: tuple                        # ... and its change per step
    sa: int
    sb: int
    A0: tuple                        # LF: the exercise value A_n + B_n e^x at the n-th step's end
    dA: tuple
    B0: tuple
    dB: tuple


@dataclass
class BackwardProg:
    profile: str
    leverage: bool
    hp: object                       # lsv_builder.HostParams
    j0: int                          # the start's v nodes: the price weighs u at (i0, j0) .. (i0 + 1, j0 + 1) ...
    m4: List[int]                    # ... with the start's masses (DF), start_masses()
    segs: List[BSegProg]
    term: Tuple[tuple, tuple]        # LF: the payoff at T is max(A + B e^x, 0) (the PAY program at n = 0) ...
    brow: int                        # ... except at rows brow + 1 and brow + 2 (the blend window's middle) ...
    h: Tuple[int, int]               # ... which take these (DF bits)
    exercise: bool = True            # project on the exercise value after every step (False: European)
    smiles: Optional[List[List[int]]] = None
    slices: Optional[SlicesLF] = None
    lam_unit: tuple = ONE


@dataclass
class BackwardOut:
    u: np.ndarray                    # the value at t = 0 (DF bits): the option's times american.SCALE, units of D(T) F(T)
    price: int                       # sum of m4 times u at the start nodes (2 DF fraction bits)
    sat: Sat
    builder_err: int = 0
    flags: dict = field(default_factory=dict)


def run_backward(prog: BackwardProg, snaps: Sequence[tuple]) -> BackwardOut:
    """The engine's backward march, bit for bit; snaps: what the forward march left in M2 (MarchOut.snaps)."""
    import lsv_builder as bl
    rom = Rom.build(prog.profile)
    g = rom.g
    dp = Datapath(rom)
    b = bl.Builder(g)
    b.phase_v(prog.hp)
    lev = Leverage(rom, 0)
    if prog.leverage and prog.slices is None and prog.smiles:
        import lfp
        prog.slices = lfp.smile_slices(prog.smiles, rom)
    lfl.FLAGS.__init__()
    row = np.maximum(payoff_row(rom, prog.term[0], LF_ZERO, prog.term[1], LF_ZERO, 0, dp.sc), 0)
    row[prog.brow + 1], row[prog.brow + 2] = prog.h
    u = np.repeat(row[:, None], g.NV, axis=1).astype(I64)
    co = lev.unit(prog.lam_unit)
    for sp in prog.segs:
        tab = b.segment(sp.hs, backward=True)
        for n in range(sp.hs.nsteps):
            nn = lfl.from_fix(I64(n), 0)
            if prog.leverage:
                sig2 = dupire(rom, prog.slices, sp.k, lfl.add(sp.a0, lfl.mul(nn, sp.da)), sp.invdT)
                co = lev.combine_B(snaps[sp.sa], snaps[sp.sb], lfl.add(sp.w0, lfl.mul(nn, sp.dw)), sig2)
            pay = payoff_row(rom, sp.A0, sp.dA, sp.B0, sp.dB, n, dp.sc) if prog.exercise else None
            u = dp.step_B(u, co, tab, dp.factors_B(co, tab), pay)
    i0, j0 = rom.i0, prog.j0
    price = sum(int(m) * int(u[i, j]) for m, (i, j) in
                zip(prog.m4, ((i0, j0), (i0, j0 + 1), (i0 + 1, j0), (i0 + 1, j0 + 1))))
    return BackwardOut(u, price, dp.sc, b.err, dict(div0=lfl.FLAGS.div0, exp=lfl.FLAGS.exp,
                                                    neg_sqrt=lfl.FLAGS.neg_sqrt))


def terminal_words(g: Grid, k: float, call: bool, scale: float):
    """The payoff at T as the engine makes it: the forward quote's blend at k (make_quote's weights) is
    w.K - (sum w) e^x below its window, (sum w) e^x - w.K above it (calls), with its two middle rows exact."""
    q = make_quote(g, k, call)
    w = q.w.astype(np.float64) / float(1 << QWF)
    ex = np.exp(g.x)
    Ks = ex[q.i0:q.i0 + 4]
    H = lfl.from_float_host
    A, B = float(w @ Ks) * scale, float(w.sum()) * scale
    term = (H(-A), H(B)) if call else (H(A), H(-B))
    h = []
    for i in (q.i0 + 1, q.i0 + 2):
        v = sum(w[t] * (max(ex[i] - Ks[t], 0.0) if call else max(Ks[t] - ex[i], 0.0)) for t in range(4))
        h.append(int(math.floor(v * scale * (1 << DF) + 0.5)))
    return term, q.i0, (h[0], h[1])


def make_backward_program(profile: str, p: lf.SvParams, bsegs, surf, k: float, call: bool, exercise: bool = True,
                          scale: float = 1.0 / 16.0, lam_unit: float = 1.0) -> BackwardProg:
    """The host's side of a backward march: american.BSeg segments (set_exercise done, with the scale) in the
    engine's words; surf: the march's surface (surf.after(first)) for the leverage, None for none."""
    import lsv_builder as bl
    rom = Rom.build(profile)
    g = rom.g
    H = lfl.from_float_host
    segs = [BSegProg(hs=bl.HostSegment.from_float(s.dt, s.theta, s.nsteps, s.mode == "hv"), k=s.k, a0=H(s.a0),
                     da=H(s.da), invdT=H(s.invdT), w0=H(s.w0), dw=H(s.dw), sa=s.sa, sb=s.sb, A0=H(s.A0), dA=H(s.dA),
                     B0=H(s.B0), dB=H(s.dB)) for s in bsegs]
    term, brow, h = terminal_words(g, k, call, scale)
    words = None
    if surf is not None:
        import lfp
        kmax = max(sp.k for sp in segs)
        words = [lfp.smile_words(sm, g.x[0], g.x[-1]) for sm in surf.smiles[:kmax + 1]]
    i0, j0, m4 = start_masses(g, p.v0)
    return BackwardProg(profile=profile, leverage=surf is not None, hp=bl.HostParams.from_model(p), j0=j0, m4=m4,
                        segs=segs, term=term, brow=brow, h=h, exercise=exercise, smiles=words,
                        lam_unit=H(lam_unit))


def check_second(surf, sv: lf.SvParams, verbose: bool = True) -> bool:
    """The second density, integer against float64 (products.march_pair): started at 0 with no barrier it is the
    first density bit for bit; from a bumped start, and absorbed at barrier rows that move per segment, on a
    march whose last segment ends between two expiries (make_program's ends), its prices and mass agree."""
    import products as pm
    ok = True
    g = lf.make_grid("fine")
    sl = surf.slices(g.x)
    T = surf.T
    ks = np.array([-0.2, -0.1, -0.03, 0.0, 0.03, 0.1, 0.2])
    calls = ks >= 0
    for name, x0, down, up, tend in (("no barrier from 0", 0.0, None, None, None),
                                     ("bumped start", math.log(1.01), None, None, None),
                                     ("moving barriers, a maturity between expiries", math.log(0.98), -0.1, 0.15,
                                      0.5 * (T[2] + T[3]))):
        ends = list(T[:3]) + ([tend] if tend is not None else [])
        sch = lf.schedule(ends, 60, min_steps=1, first_min=10, damp_dt_max=lf.damping_cap(g, sv, sl, (0.0, x0)))
        n = len(ends)
        quotes = [[make_quote(g, k, c) for k, c in zip(ks, calls)] + [make_mass_quote()] for _ in range(n)]
        base = run_program(make_program("fine", sv, sch, T, surf=surf, quotes=quotes, ends=ends))
        prog = make_program("fine", sv, sch, T, surf=surf, quotes=quotes, second_x0=x0, down=down, up=up, ends=ends)
        for si, sp in enumerate(prog.segs):              # the rows move one row inwards per segment
            sp.down = None if sp.down is None else sp.down + si // 2
            sp.up = None if sp.up is None else sp.up - si // 2
        out = run_program(prog)
        if name.startswith("no barrier"):
            good = out.prices == base.prices and np.array_equal(out.S0_end, base.S0_end)
            if verbose:
                print(f"  second density {name}: the first's, bit for bit: {good}")
            ok &= good
            continue
        sec = pm.Second(start=lf.initial_masses(g, sv.v0, x0), down=[sp.down for sp in prog.segs],
                        up=[sp.up for sp in prog.segs])
        pair = pm.march_pair(g, sv, sch, sl, sec)
        wp = wm = 0.0
        for e in range(n):
            C, P = lf.node_prices(g, pair.snaps2[e])
            want = lf.quote_prices(g, C, P, ks, calls)
            got = np.array(out.prices[e][:-1]) / 2.0 ** RESF
            wp = max(wp, float(np.abs(got - want).max()))
            wm = max(wm, abs(out.prices[e][-1] / 2.0 ** RESF - float(pair.snaps2[e].sum())))
        good = wp < 1e-6 and wm < 1e-5 and out.sat.total() == 0
        ok &= good
        if verbose:
            print(f"  second density, {name}: integer - float64 worst price {wp:.1e}, mass {wm:.1e}; survivors "
                  + " ".join(f"{r[-1] / 2.0 ** RESF:.4f}" for r in out.prices) + f"; saturations {out.sat.total()}"
                  f"  {'ok' if good else 'OFF'}")
    return ok


def check_backward(surf, sv: lf.SvParams, factors=None, cases=None, verbose: bool = True, steps: int = 120) -> bool:
    """The backward march, integer against float64 (american.py): the fine march with its snapshots, then
    American and European puts and calls at several strikes of two expiries (factors(T): a(t), b(t); default
    flat r 5 %, q 1 %).  Prices agree to a few 1e-7 of the forward, and the snapshots are float64's Em."""
    import american as am
    ok = True
    T = surf.T
    mr = [m for m in lf.plan(T, p=sv, surf=surf) if m.name == "fine"][0]
    g = lf.make_grid("fine")
    sub = surf.after(mr.first)
    sl = sub.slices(g.x)
    zs = ((-1.2, False), (0.0, False), (0.8, False), (0.0, True), (-0.9, True))
    picks = [mr.expiries[1], mr.expiries[-1]] if cases is None else list(cases)
    sds = {n: math.sqrt(float(surf.w(n, np.array([0.0]))[0])) for n in picks}
    quotes = [[make_quote(g, z * sds[n], c) for z, c in zs] if n in sds else [make_quote(g, 0.0, False)]
              for n in mr.expiries]
    prog = march_program(mr, sv, surf, quotes, snap=True)
    out = run_program(prog)
    fw = am.forward(g, sv, mr.sched, sl, mr.extrapolate)
    Ei = np.array([lfl.to_float(e) for e in out.snaps])
    # in the rows that hold more than 1e-4 (E's agreement falls with a row's mass: the row sums' fixed point, 6e-4 at
    # 1e-7), not the two edge rows (their leverage multiplies nothing: they have no x coefficients)
    held = fw.snaps.S0 > 1e-4
    held[:, [0, -1]] = False
    rel = np.abs(Ei - fw.snaps.E) / np.abs(fw.snaps.E)
    dsn = float(rel[held].max())
    good = len(out.snaps) == len(fw.snaps.E) and dsn < 2e-5
    ok &= good
    if verbose:
        print(f"  snapshots: {len(out.snaps)} (float64 {len(fw.snaps.E)}), Em integer / float64 - 1 in the rows holding "
              f"more than 1e-4: {dsn:.1e}  {'ok' if good else 'OFF'}")
    if factors is None:
        factors = (lambda Tn: am.flat_factors(0.05, 0.01, Tn))
    for n in picks:
        Tn = T[n]
        sd = sds[n]
        fq = out.prices[mr.expiries.index(n)]
        for q, (z, call) in enumerate(zs):
            k = z * sd
            bs = am.backward_schedule(Tn, sub.T, fw.snaps.times, (), steps)
            for ex in (True, False):
                am.set_exercise(bs, math.exp(k), call, factors(Tn), scale=am.SCALE)
                bp = make_backward_program("fine", sv, bs, sub, k, call, exercise=ex, scale=am.SCALE)
                bo = run_backward(bp, out.snaps)
                got = bo.price / float(1 << (2 * DF)) / am.SCALE
                am.set_exercise(bs, math.exp(k), call, factors(Tn), scale=1.0)
                want = am.backward(g, sv, bs, sl, fw.snaps, am.blend_payoff(g, k, call), exercise=ex).price
                fwd = fq[q] / float(1 << RESF)         # (another time grid: within the steps' error)
                good = abs(got - want) < 1e-7 and bo.sat.total() == 0 and (ex or abs(got - fwd) < 1.5e-5)
                ok &= good
                if verbose:
                    print(f"  T {Tn * 365:6.2f} d {'call' if call else 'put '} k {k:+.4f} {'American' if ex else 'European'}: "
                          f"integer {got:.8f} float64 {want:.8f} ({got - want:+.1e})"
                          + ("" if ex else f"; the integer forward march's quote {fwd:.8f} ({got - fwd:+.1e})")
                          + f"; saturations {bo.sat.total()}  {'ok' if good else 'OFF'}", flush=True)
    return ok


if __name__ == "__main__":
    import time
    import smiles
    data = os.path.normpath(os.path.join(_HERE, "..", "data"))
    for name, sv in lf.SURFACES.items():
        path = os.path.join(data, name)
        if not os.path.exists(path):
            continue
        t0 = time.time()
        surf = smiles.load(path)
        ks, cs = [], []
        for n in range(len(surf.T)):
            qs = [q for q in surf.quotes if q.n == n]
            ks.append(np.array([q.k for q in qs]))
            cs.append(np.array([q.call for q in qs]))
        fx, sats = price_chain(surf, sv, ks, cs)
        fl = lf.price_chain(surf, sv, ks, cs)
        dprice, div = 0.0, 0.0
        for n in range(len(surf.T)):
            dprice = max(dprice, float(np.abs(fx[n] - fl[n]).max()))
            ivx = smiles.implied_vol(fx[n], ks[n], surf.T[n], cs[n])
            ivf = smiles.implied_vol(fl[n], ks[n], surf.T[n], cs[n])
            div = max(div, float(np.nanmax(np.abs(ivx - ivf))) * 100)
        sat = sum(s.sat.total() for s in sats)
        lev = sum(s.sat.lev for s in sats)
        print(f"{name}: integer model against float64: worst price {dprice:.2e}, worst iv {div:.4f} vol points; "
              f"saturations {sat}, leverage at its bounds in rows with mass {lev}  ({time.time() - t0:.0f} s)")
    t0 = time.time()
    good = check_second(smiles.load(os.path.join(data, "surface_btc_2026-10-11.json")),
                        lf.SURFACES["surface_btc_2026-10-11.json"])
    print(f"second density ({time.time() - t0:.0f} s): {'PASS' if good else 'FAIL'}")
    for name in ("surface_btc_2026-10-11.json", "surface_spy_2026-10-16.json"):
        t0 = time.time()
        gb = check_backward(smiles.load(os.path.join(data, name)), lf.SURFACES[name], verbose=False)
        print(f"{name}: the backward march (American exercise) against float64 ({time.time() - t0:.0f} s): "
              f"{'PASS' if gb else 'FAIL'}")
        good &= gb
    sys.exit(0 if good else 1)
