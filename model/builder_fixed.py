"""Bit-accurate model of the on-chip table builder (rtl/pde/pde_builder.v).

The builder turns four model scalars and one schedule entry into every
coefficient the datapath multiplies by, using only integer multiplies and
three restoring dividers.  This file is its specification: the RTL has to
reproduce every table word exactly.

Inputs from the host
    per solve     s2 = sigma^2, kth = kappa*theta, kap = kappa, rs = rho*sigma
    per segment   e, mdt = dt * 2^e in [0.5, 1), thm = theta_adi * mdt

Phases
    V   (once per solve)    rows of the v operator: a2_j, c2_j, rho*sigma*v*d/dv
    E   (per segment)       explicit tables: vdt, Ea, Ec, Mm, Mp ; s_j = v_j*thm
    N   (per segment)       normalise I - th*dt*A2 : N0, al, ga
    L   (per segment, x6)   PCR level tables KC, K1, K2 and the reduced al, ga
    X   (per segment)       normalised Thomas factors P, Q, CP for all (i, j)

Python ints are used throughout (some intermediate products exceed 64 bits).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

import numpy as np

import fixed as fx
from adi_fixed import GridRom, SegTables, block_exponent
from grid import Grid

# ---- builder formats --------------------------------------------------
PW = 27       # host scalar word
PFR = 21      # s2, kth, kap, rs            Q5.21
MDF = 25      # mdt, thm                    Q1.25
VGF = 22      # v_j                         Q4.22
WAF = 16      # wa, wc                      Q10.16
HF = 18       # hm, hp, idm, idp            Q8.18
VHF = 21      # v*hm, v*hp                  Q5.21
DRF = 17      # drift = kth - kap*v         Q9.17
A2W, A2F = 36, 21   # a2, c2                Q14.21
RSW, RSF = 36, 25   # rs*v*hm, rs*v*hp      Q10.25
SVF = 23      # s_j = v_j * thm             Q4.23
BF = 28       # A, C, B, den fraction bits
QF = 30       # divider quotient: Q2.30, 32 bits
QW = 32
DENW = 46     # denominator word (unsigned)


def rnd(x: int, s: int) -> int:
    return (x + (1 << (s - 1))) >> s if s > 0 else x


def div3(n1: int, n2: int, n3: int, d: int):
    """The tri-divider: floor(n * 2^BF / d) for three numerators (QF fraction
    bits each) sharing one denominator (BF fraction bits).  Quotients are
    QW-bit unsigned; the hardware saturates if one does not fit."""
    assert d > 0
    out = []
    for n in (n1, n2, n3):
        q = (n << BF) // d
        out.append(min(q, (1 << QW) - 1))
    return out


@dataclass
class VRom:
    """v-grid geometry, one row per v index (all PW-bit signed words)."""
    v: List[int]
    wa: List[int]
    wc: List[int]
    hm: List[int]
    hp: List[int]
    idm: List[int]
    idp: List[int]
    vhm: List[int]
    vhp: List[int]

    @staticmethod
    def from_grid(g: Grid) -> "VRom":
        NV = g.NV
        v, dm, dp = g.v, g.dvm, g.dvp
        wa = np.zeros(NV); wc = np.zeros(NV)
        hm = np.zeros(NV); hp = np.zeros(NV)
        idm = np.zeros(NV); idp = np.zeros(NV)
        for j in range(1, NV - 1):
            wa[j] = v[j] / (dm[j] * (dm[j] + dp[j]))
            wc[j] = v[j] / (dp[j] * (dm[j] + dp[j]))
            hm[j] = g.hm[j]
            hp[j] = g.hp[j]
            idm[j] = 1.0 / dm[j]
            idp[j] = 1.0 / dp[j]
        # v = 0 : u_t = kappa*theta*u_v by a forward difference -> "central" row with hp = 1/dv
        hp[0] = 1.0 / dp[0]
        # v = v_max : Neumann through a ghost node, no drift term
        wa[NV - 1] = v[NV - 1] / (dm[NV - 1] ** 2)
        vh_m = g.v * g.hm
        vh_p = g.v * g.hp

        def q(a, F, name):
            return [int(x) for x in fx.to_fix(a, F, w=PW, name=name)]

        return VRom(v=q(v, VGF, "v"), wa=q(wa, WAF, "wa"), wc=q(wc, WAF, "wc"),
                    hm=q(hm, HF, "hm"), hp=q(hp, HF, "hp"), idm=q(idm, HF, "idm"), idp=q(idp, HF, "idp"),
                    vhm=q(vh_m, VHF, "vhm"), vhp=q(vh_p, VHF, "vhp"))


@dataclass
class HostParams:
    """What the host sends per solve (PW-bit signed, PFR fraction bits)."""
    s2: int
    kth: int
    kap: int
    rs: int

    @staticmethod
    def from_model(kappa: float, theta: float, sigma: float, rho: float) -> "HostParams":
        def q(x, name):
            return int(fx.to_fix(x, PFR, w=PW, name=name))
        return HostParams(s2=q(sigma * sigma, "sigma^2"), kth=q(kappa * theta, "kappa*theta"),
                          kap=q(kappa, "kappa"), rs=q(rho * sigma, "rho*sigma"))


@dataclass
class HostSegment:
    """One schedule entry as the host sends it."""
    nsteps: int
    hv: bool
    e: int
    mdt: int      # dt * 2^e          Q1.25
    thm: int      # theta * dt * 2^e  Q1.25
    sample: bool = True
    lmd: int = 0  # lam * dt * 2^e / 3  Q7.20 (jump unit; zero: no jumps in this segment)

    @staticmethod
    def from_float(dt: float, theta: float, nsteps: int, hv: bool, sample: bool = True,
                   lam: float = 0.0) -> "HostSegment":
        e = block_exponent(dt)
        m = dt * (1 << e)
        lmd = 0
        if lam:
            from jump_fixed import lmd_word
            lmd = lmd_word(lam, dt, e)
        return HostSegment(nsteps=nsteps, hv=hv, e=e,
                           mdt=int(fx.to_fix(m, MDF, w=PW, name="mdt")),
                           thm=int(fx.to_fix(theta * m, MDF, w=PW, name="thm")), sample=sample, lmd=lmd)


class Builder:
    def __init__(self, g: Grid, rom: GridRom | None = None, vrom: VRom | None = None):
        self.g = g
        self.rom = rom if rom is not None else GridRom.from_grid(g)
        self.vrom = vrom if vrom is not None else VRom.from_grid(g)
        self.err = 0          # sticky error flag: a table word saturated or a pivot was <= 0
        self.a2: List[int] = []
        self.c2: List[int] = []
        self.rsvm: List[int] = []
        self.rsvp: List[int] = []

    def _den(self, x: int) -> int:
        """Clamp a divider denominator to [1, 2^DENW - 1]; outside means the
        matrix was not diagonally dominant (never happens for valid input)."""
        if x <= 0:
            self.err = 1
            return 1
        if x >= (1 << DENW):
            self.err = 1
            return (1 << DENW) - 1
        return x

    def _satu(self, x: int, w: int) -> int:
        """Clamp to an unsigned w-bit word."""
        if x < 0:
            self.err = 1
            return 0
        if x >= (1 << w):
            self.err = 1
            return (1 << w) - 1
        return x

    def _div3(self, n1: int, n2: int, n3: int, d: int):
        q = div3(n1, n2, n3, d)
        if max(n1, n2, n3) >= (d << (QW - BF)):
            self.err = 1
        return q

    def _sat(self, x: int, w: int) -> int:
        hi = (1 << (w - 1)) - 1
        lo = -(1 << (w - 1))
        if x > hi:
            self.err = 1
            return hi
        if x < lo:
            self.err = 1
            return lo
        return x

    # ---- phase V -------------------------------------------------------
    def phase_v(self, hp: HostParams):
        r = self.vrom
        NV = self.g.NV
        self.a2, self.c2, self.rsvm, self.rsvp = [], [], [], []
        for j in range(NV):
            sa = rnd(hp.s2 * r.wa[j], PFR + WAF - A2F)
            sc = rnd(hp.s2 * r.wc[j], PFR + WAF - A2F)
            kv = hp.kap * r.v[j]                                   # F = PFR + VGF
            drift = self._sat(rnd((hp.kth << VGF) - kv, PFR + VGF - DRF), PW)
            sh = DRF + HF - A2F
            da = rnd(drift * r.hm[j], sh)
            dc = rnd(drift * r.hp[j], sh)
            ua = rnd(drift * r.idm[j], sh)
            uc = rnd(drift * r.idp[j], sh)
            ac = sa + da
            cc = sc + dc
            if ac >= 0 and cc >= 0:
                a2, c2 = ac, cc
            elif drift >= 0:
                a2, c2 = sa, sc + uc
            else:
                a2, c2 = sa - ua, sc
            self.a2.append(self._sat(a2, A2W))
            self.c2.append(self._sat(c2, A2W))
            self.rsvm.append(self._sat(rnd(hp.rs * r.vhm[j], PFR + VHF - RSF), RSW))
            self.rsvp.append(self._sat(rnd(hp.rs * r.vhp[j], PFR + VHF - RSF), RSW))

    # ---- phases E, N, L, X ----------------------------------------------
    def segment(self, hs: HostSegment) -> SegTables:
        g, r = self.g, self.vrom
        NX, NV = g.NX, g.NV
        CW, TW, KW = fx.CW, fx.TW, fx.KW
        e = hs.e

        # E: explicit tables
        vdt = [self._sat(rnd(r.v[j] * hs.mdt, VGF + MDF - fx.VF), CW) for j in range(NV)]
        Ea = [self._sat(rnd(self.a2[j] * hs.mdt, A2F + MDF - fx.EF), CW) for j in range(NV)]
        Ec = [self._sat(rnd(self.c2[j] * hs.mdt, A2F + MDF - fx.EF), CW) for j in range(NV)]
        Mm = [self._sat(rnd(self.rsvm[j] * hs.mdt, RSF + MDF - fx.MF), CW) for j in range(NV)]
        Mp = [self._sat(rnd(self.rsvp[j] * hs.mdt, RSF + MDF - fx.MF), CW) for j in range(NV)]
        sv = [self._sat(rnd(r.v[j] * hs.thm, VGF + MDF - SVF), PW) for j in range(NV)]

        # N: normalise the v matrix
        one_b = 1 << BF
        one_q = 1 << QF
        N0 = []
        al = []
        ga = []
        for j in range(NV):
            A = max(rnd(self.a2[j] * hs.thm, A2F + MDF - BF + e), 0)
            C = max(rnd(self.c2[j] * hs.thm, A2F + MDF - BF + e), 0)
            B = self._den(one_b + A + C)
            n0q, alq, gaq = self._div3(one_q, A << (QF - BF), C << (QF - BF), B)
            N0.append(self._sat(rnd(n0q, QF - fx.NF), KW))
            al.append(alq)
            ga.append(gaq)

        # L: PCR levels
        levels = int(np.log2(NV))
        KC = np.zeros((levels, NV), dtype=np.int64)
        K1 = np.zeros((levels, NV), dtype=np.int64)
        K2 = np.zeros((levels, NV), dtype=np.int64)
        for lev in range(levels):
            s = 1 << lev
            al_n = [0] * NV
            ga_n = [0] * NV
            for j in range(NV):
                alm, gam = (al[j - s], ga[j - s]) if j >= s else (0, 0)
                alp, gap = (al[j + s], ga[j + s]) if j + s < NV else (0, 0)
                t = al[j] * gam + ga[j] * alp                       # F = 2*QF
                dd = self._den(one_b - rnd(t, 2 * QF - BF))
                kcq, k1q, k2q = self._div3(one_q, al[j], ga[j], dd)
                KC[lev, j] = self._sat(rnd(kcq, QF - fx.KF), KW)
                K1[lev, j] = self._sat(rnd(k1q, QF - fx.KF), KW)
                K2[lev, j] = self._sat(rnd(k2q, QF - fx.KF), KW)
                al_n[j] = self._satu(rnd(k1q * alm, QF), QW)
                ga_n[j] = self._satu(rnd(k2q * gap, QF), QW)
            al, ga = al_n, ga_n

        # X: Thomas factors, raster order, recurrence in i for each j
        P = np.zeros((NX, NV), dtype=np.int64)
        Q = np.zeros((NX, NV), dtype=np.int64)
        CP = np.zeros((NX, NV), dtype=np.int64)
        cp_prev = [0] * NV
        one_t = 1 << fx.TF
        for i in range(NX):
            li = int(self.rom.l[i])
            ri = int(self.rom.r[i])
            shx = SVF + fx.LF0 + int(self.rom.lsh[i]) - BF + e      # the row's binary point
            for j in range(NV):
                # clamped to [0, 2^DENW): beyond that the denominator would clamp anyway
                A = self._satu(max(rnd(sv[j] * li, shx), 0), DENW)
                C = self._satu(max(rnd(sv[j] * ri, shx), 0), DENW)
                den = self._den(one_b + C + rnd(A * (one_t - cp_prev[j]), fx.TF))
                pq, qq, cq = self._div3(one_q, A << (QF - BF), C << (QF - BF), den)
                P[i, j] = self._sat(rnd(pq, QF - fx.TF), TW)
                Q[i, j] = self._sat(rnd(qq, QF - fx.TF), TW)
                CP[i, j] = self._sat(rnd(cq, QF - fx.TF), TW)
                cp_prev[j] = int(CP[i, j])

        return SegTables(
            nsteps=hs.nsteps, hv=hs.hv, e=e,
            vdt=np.array(vdt, dtype=np.int64), Ea=np.array(Ea, dtype=np.int64), Ec=np.array(Ec, dtype=np.int64),
            Mm=np.array(Mm, dtype=np.int64), Mp=np.array(Mp, dtype=np.int64),
            P=P, Q=Q, CP=CP, N0=np.array(N0, dtype=np.int64), KC=KC, K1=K1, K2=K2, lmd=hs.lmd)


def host_schedule(sched, lam: float = 0.0) -> List[HostSegment]:
    """Convert a float schedule (adi_float.Segment list) to host words;
    lam > 0 switches the jump term on in every segment."""
    return [HostSegment.from_float(s.dt, s.theta, s.nsteps, s.mode == "hv", lam=lam) for s in sched]


if __name__ == "__main__":
    import time
    import adi_float as af
    from adi_fixed import Datapath, tables_from_float
    from exp_common import EXPIRIES_D, SETS

    g = Grid()
    T = np.array(EXPIRIES_D) / 365.0
    sched = af.schedule_for(T)
    hsched = host_schedule(sched)
    names = ("vdt", "Ea", "Ec", "Mm", "Mp", "P", "Q", "CP", "N0", "KC", "K1", "K2")
    for name, (pd, _) in SETS.items():
        p = af.Params(**pd)
        b = Builder(g)
        t0 = time.time()
        b.phase_v(HostParams.from_model(**pd))
        segs = [b.segment(h) for h in hsched]
        tb = time.time() - t0
        ref = [tables_from_float(g, p, s) for s in sched]
        worst = {n: 0 for n in names}
        for a, r_ in zip(segs, ref):
            for n in names:
                worst[n] = max(worst[n], int(np.abs(getattr(a, n) - getattr(r_, n)).max()))
        _, fl = af.solve(g, p, sched)
        dp = Datapath(g)
        snaps = dp.solve(segs)
        err = max(np.abs(fx.to_float(a, fx.DF) - f).max() for a, f in zip(snaps, fl))
        print(f"{name:9s} table LSB diffs vs float-rounded: " + " ".join(f"{n}:{worst[n]}" for n in names))
        print(f"{'':9s} max |fixed(builder tables) - float| = {err:.2e}  builder err flag = {b.err}  "
              f"datapath saturations = {dp.sc.count}  (builder model {tb:.1f}s)")
