"""Bit-accurate model of the LSV engine's table builder.

The host sends four numbers per march (xi^2, kappa theta, kappa, rho xi)
and three per segment (e, dt 2^e, th dt 2^e); the builder makes every
v-direction table the datapath multiplies by, with integer multiplies and
the PDE engine's divider (three numerators over one denominator,
builder_fixed.div3).  It is model/builder_fixed.py's phases V, E, N and L,
for 32 v nodes, with these outputs:

    V   (once per march)   a2_j, c2_j: the v operator's rows (central where both weights are >= 0, the drift
                           upwind otherwise), rho xi v_j hm_j and rho xi v_j hp_j
    E   (per segment)      vdt_j = v_j dt 2^e                (LF)    x fluxes
                           s_j = th dt v_j                     (LF)    x solve
                           Ea_j, Ec_j = a2_j, c2_j dt 2^e      Q15.12  v fluxes
                           Kp_j, Km_j = +-rho xi v_j h dt 2^e  Q5.22   mixed fluxes
                           al_m = th dt c2_m, be_m = th dt a2_(m+1)  (LF)  the v solve's interface system
    N   (per segment)      that system normalised: N0 = 1/B, alpha = al/B, gamma = be/B, B = 1 + al + be
    L   (per segment, x5)  its cyclic reduction: KC, K1, K2 per level (27 bits, 24 fraction bits)

Python integers throughout (some products exceed 64 bits).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

import numpy as np

import lfloat as lfl
import lsv_fixed as fx
import lsv_float as lf
from builder_fixed import (A2F, A2W, BF, DENW, DRF, HF, MDF, PFR, PW, QF, QW, RSF, RSW, VGF, VHF, WAF, VRom, div3,
                           rnd)
from grid import Grid


@dataclass
class HostParams:
    """Per march: xi^2, kappa theta, kappa, rho xi, Q5.21 (27-bit words)."""
    s2: int
    kth: int
    kap: int
    rx: int

    @staticmethod
    def from_model(p: lf.SvParams) -> "HostParams":
        def q(x, name):
            v = int(np.floor(x * (1 << PFR) + 0.5))
            if not -(1 << (PW - 1)) <= v < (1 << (PW - 1)):
                raise OverflowError(f"{name} = {x} does not fit Q{PW - PFR}.{PFR}")
            return v
        return HostParams(s2=q(p.xi * p.xi, "xi^2"), kth=q(p.kappa * p.theta, "kappa theta"), kap=q(p.kappa, "kappa"),
                          rx=q(p.rho * p.xi, "rho xi"))


@dataclass
class HostSegment:
    """Per segment: block exponent e, mdt = dt 2^e and thm = th dt 2^e (Q1.25)."""
    nsteps: int
    hv: bool
    e: int
    mdt: int
    thm: int

    @staticmethod
    def from_float(dt: float, theta: float, nsteps: int, hv: bool) -> "HostSegment":
        e = fx.block_exponent(dt)
        m = dt * (1 << e)
        return HostSegment(nsteps=nsteps, hv=hv, e=e, mdt=int(np.floor(m * (1 << MDF) + 0.5)),
                           thm=int(np.floor(theta * m * (1 << MDF) + 0.5)))


class Builder:
    def __init__(self, g: Grid):
        self.g = g
        self.vrom = VRom.from_grid(g)
        self.err = 0
        self.a2: List[int] = []
        self.c2: List[int] = []
        self.rxvm: List[int] = []
        self.rxvp: List[int] = []

    def _sat(self, x: int, w: int) -> int:
        hi = (1 << (w - 1)) - 1
        if x > hi or x < -hi - 1:
            self.err = 1
            return max(min(x, hi), -hi - 1)
        return x

    def _den(self, x: int) -> int:
        if x <= 0 or x >= (1 << DENW):
            self.err = 1
            return min(max(x, 1), (1 << DENW) - 1)
        return x

    def _satu(self, x: int, w: int) -> int:
        if x < 0 or x >= (1 << w):
            self.err = 1
            return min(max(x, 0), (1 << w) - 1)
        return x

    def _div3(self, n1: int, n2: int, n3: int, d: int):
        if max(n1, n2, n3) >= (d << (QW - BF)):
            self.err = 1
        return div3(n1, n2, n3, d)

    # ---- V ---------------------------------------------------------------------------------------------
    def phase_v(self, hp: HostParams):
        r = self.vrom
        self.a2, self.c2, self.rxvm, self.rxvp = [], [], [], []
        for j in range(self.g.NV):
            sa = rnd(hp.s2 * r.wa[j], PFR + WAF - A2F)
            sc = rnd(hp.s2 * r.wc[j], PFR + WAF - A2F)
            drift = self._sat(rnd((hp.kth << VGF) - hp.kap * r.v[j], PFR + VGF - DRF), PW)
            sh = DRF + HF - A2F
            da = rnd(drift * r.hm[j], sh)
            dc = rnd(drift * r.hp[j], sh)
            ua = rnd(drift * r.idm[j], sh)
            uc = rnd(drift * r.idp[j], sh)
            ac, cc = sa + da, sc + dc
            if ac >= 0 and cc >= 0:
                a2, c2 = ac, cc
            elif drift >= 0:
                a2, c2 = sa, sc + uc
            else:
                a2, c2 = sa - ua, sc
            self.a2.append(self._sat(a2, A2W))
            self.c2.append(self._sat(c2, A2W))
            self.rxvm.append(self._sat(rnd(hp.rx * r.vhm[j], PFR + VHF - RSF), RSW))
            self.rxvp.append(self._sat(rnd(hp.rx * r.vhp[j], PFR + VHF - RSF), RSW))

    # ---- E, N, L ---------------------------------------------------------------------------------------
    def segment(self, hs: HostSegment, backward: bool = False) -> fx.Seg:
        """The segment's tables; backward: the v solve's of the node system I - th dt A2 (the PDE engine's: node
        m coupled to m - 1 by th dt a2_m and to m + 1 by th dt c2_m) instead of the interface system's."""
        r = self.vrom
        NV = self.g.NV
        e = hs.e
        v = np.array(r.v, dtype=np.int64)
        vdt = lfl.from_fix(v * hs.mdt, VGF + MDF)
        s = lfl.from_fix(v * hs.thm, VGF + MDF + e)
        Ea = np.array([self._sat(rnd(a * hs.mdt, A2F + MDF - fx.EF), fx.EW) for a in self.a2], dtype=np.int64)
        Ec = np.array([self._sat(rnd(c * hs.mdt, A2F + MDF - fx.EF), fx.EW) for c in self.c2], dtype=np.int64)
        Kp = np.array([self._sat(rnd(x * hs.mdt, RSF + MDF - fx.KPF), fx.KPW) for x in self.rxvp], dtype=np.int64)
        Km = np.array([self._sat(-rnd(x * hs.mdt, RSF + MDF - fx.KPF), fx.KPW) for x in self.rxvm], dtype=np.int64)
        # the v solve's interface system: al_m = th dt c2_m, be_m = th dt a2_(m+1); the top one is empty
        if backward:
            alp = [max(a * hs.thm, 0) for a in self.a2]                   # node m's coupling to m - 1 ...
            bep = [max(c * hs.thm, 0) for c in self.c2]                   # ... and to m + 1
        else:
            alp = [max(c * hs.thm, 0) for c in self.c2[:-1]] + [0]       # F = A2F + MDF, times 2^e
            bep = [max(a * hs.thm, 0) for a in self.a2[1:]] + [0]
        al = lfl.from_fix(np.array(alp, dtype=np.int64), A2F + MDF + e)       # c2 < 2^35, thm < 2^26: < 2^61
        be = lfl.from_fix(np.array(bep, dtype=np.int64), A2F + MDF + e)
        # N: B = 1 + al + be, N0 = 1/B, alpha = al/B, gamma = be/B
        one_b = 1 << BF
        one_q = 1 << QF
        N0, alq, gaq = [], [], []
        for m in range(NV):
            A = rnd(alp[m], A2F + MDF - BF + e)
            C = rnd(bep[m], A2F + MDF - BF + e)
            B = self._den(one_b + A + C)
            n0q, aq, gq = self._div3(one_q, A << (QF - BF), C << (QF - BF), B)
            N0.append(self._sat(rnd(n0q, QF - fx.NF), fx.KW))
            alq.append(aq if m > 0 else 0)          # interface 0 has none below it (lsv_float.vflux_tables)
            gaq.append(gq)
        # L: cyclic reduction, 5 levels
        levels = int(np.log2(NV))
        KC = np.zeros((levels, NV), dtype=np.int64)
        K1 = np.zeros((levels, NV), dtype=np.int64)
        K2 = np.zeros((levels, NV), dtype=np.int64)
        for lev in range(levels):
            st = 1 << lev
            al_n = [0] * NV
            ga_n = [0] * NV
            for m in range(NV):
                alm, gam = (alq[m - st], gaq[m - st]) if m >= st else (0, 0)
                alpp, gapp = (alq[m + st], gaq[m + st]) if m + st < NV else (0, 0)
                t = alq[m] * gam + gaq[m] * alpp
                dd = self._den(one_b - rnd(t, 2 * QF - BF))
                kcq, k1q, k2q = self._div3(one_q, alq[m], gaq[m], dd)
                KC[lev, m] = self._sat(rnd(kcq, QF - fx.KF), fx.KW)
                K1[lev, m] = self._sat(rnd(k1q, QF - fx.KF), fx.KW)
                K2[lev, m] = self._sat(rnd(k2q, QF - fx.KF), fx.KW)
                al_n[m] = self._satu(rnd(k1q * alm, QF), QW)
                ga_n[m] = self._satu(rnd(k2q * gapp, QF), QW)
            alq, gaq = al_n, ga_n
        return fx.Seg(nsteps=hs.nsteps, hv=hs.hv, e=e, vdt=vdt, s=s, Ea=Ea, Ec=Ec, Kp=Kp, Km=Km, al=al, be=be,
                      N0=np.array(N0, dtype=np.int64), KC=KC, K1=K1, K2=K2)
