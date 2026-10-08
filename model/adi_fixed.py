"""Bit-accurate integer model of the PDE engine datapath.

Every function here is the specification the RTL is checked against, bit for
bit: same operand widths, same rounding, same saturation.  The model is
vectorised over the grid, which is legitimate because each hardware kernel
is a pure function of the values it reads (raster order changes nothing).

Tables can come from two places:
  * `tables_from_float`  - float64 tables rounded to the coefficient formats
                           (what a host-side generator would upload), or
  * `builder_fixed`      - the bit-accurate model of the on-chip table builder.
The datapath does not care which.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence

import numpy as np

import adi_float as af
from fixed import (DF, DW, EF, EXP_MAX, GF0, KF, KW, LF0, MF, NF, SF, TF, TW, VF, WIDE_GSH, WIDE_LSH, XF,
                   SatCounter, rnd, row_shift, to_fix, to_float)
from grid import Grid

I64 = np.int64


@dataclass
class GridRom:
    """Parameter-independent weights, one row per x index.

    Row i holds l, r with LF0 + lsh[i] fraction bits and gm, gp with
    GF0 + gsh[i] (see "row shifts" in fixed.py)."""
    l: np.ndarray
    r: np.ndarray
    gm: np.ndarray
    gp: np.ndarray
    lsh: np.ndarray
    gsh: np.ndarray

    @staticmethod
    def from_grid(g: Grid) -> "GridRom":
        NX = g.NX
        if g.name == "wide":                     # the formats of the first version, in every row
            lsh = np.full(NX, WIDE_LSH, dtype=np.int64)
            gsh = np.full(NX, WIDE_GSH, dtype=np.int64)
        else:
            lsh = np.array([row_shift(max(g.l[i], g.r[i]), LF0) for i in range(NX)], dtype=np.int64)
            gsh = np.array([row_shift(max(abs(g.gm[i]), abs(g.gp[i])), GF0) for i in range(NX)], dtype=np.int64)
        ls = np.exp2(lsh.astype(float))
        gs = np.exp2(gsh.astype(float))
        return GridRom(l=to_fix(g.l * ls, LF0, name="l"), r=to_fix(g.r * ls, LF0, name="r"),
                       gm=to_fix(g.gm * gs, GF0, name="gm"), gp=to_fix(g.gp * gs, GF0, name="gp"),
                       lsh=lsh, gsh=gsh)


@dataclass
class SegTables:
    """Everything one schedule segment needs."""
    nsteps: int
    hv: bool            # True: 4-pass Hundsdorfer-Verwer step, False: 2-pass Douglas step
    e: int              # block exponent of the explicit tables (they hold value * 2^e)
    vdt: np.ndarray     # [NV]      VF
    Ea: np.ndarray      # [NV]      EF
    Ec: np.ndarray      # [NV]      EF
    Mm: np.ndarray      # [NV]      MF
    Mp: np.ndarray      # [NV]      MF
    P: np.ndarray       # [NX, NV]  TF
    Q: np.ndarray       # [NX, NV]  TF
    CP: np.ndarray      # [NX, NV]  TF
    N0: np.ndarray      # [NV]      NF
    KC: np.ndarray      # [L, NV]   KF
    K1: np.ndarray      # [L, NV]   KF
    K2: np.ndarray      # [L, NV]   KF
    lmd: int = 0        # jump scale lam*dt*2^e/3 (Q7.20); zero: a Heston segment


def block_exponent(dt: float) -> int:
    """e such that dt * 2^e lies in [0.5, 1), clipped to the supported range."""
    assert 0.0 < dt < 1.0, "time step must be below one year"
    e = -int(np.floor(np.log2(dt))) - 1
    assert 0 <= e <= EXP_MAX, f"dt={dt} needs block exponent {e} outside 0..{EXP_MAX}"
    return e


def tables_from_float(g: Grid, p: af.Params, seg: af.Segment) -> SegTables:
    e = block_exponent(seg.dt)
    vdt, Ea, Ec, Mm, Mp = af.explicit_tables(g, p, seg.dt * (1 << e))
    P, Q, CP = af.thomas_x_tables(g, seg.theta * seg.dt)
    N0, KC, K1, K2 = af.pcr_v_tables(g, p, seg.theta * seg.dt)
    return SegTables(
        nsteps=seg.nsteps, hv=(seg.mode == "hv"), e=e,
        vdt=to_fix(vdt, VF, name="vdt"), Ea=to_fix(Ea, EF, name="Ea"), Ec=to_fix(Ec, EF, name="Ec"),
        Mm=to_fix(Mm, MF, name="Mm"), Mp=to_fix(Mp, MF, name="Mp"),
        P=to_fix(P, TF, w=TW, name="P"), Q=to_fix(Q, TF, w=TW, name="Q"), CP=to_fix(CP, TF, w=TW, name="CP"),
        N0=to_fix(N0, NF, w=KW, name="N0"), KC=to_fix(KC, KF, w=KW, name="KC"),
        K1=to_fix(K1, KF, w=KW, name="K1"), K2=to_fix(K2, KF, w=KW, name="K2"))


# ----------------------------------------------------------------------
# kernels (integer)
# ----------------------------------------------------------------------
class Datapath:
    def __init__(self, g: Grid, rom: GridRom | None = None, jump=None):
        """jump: a jump_fixed.JumpUnit whose kernel has been built, or None (a
        build without the jump unit: segments run as Heston whatever lmd says)."""
        self.g = g
        self.rom = rom if rom is not None else GridRom.from_grid(g)
        self.sc = SatCounter()
        self.jump = jump

    # --- explicit stencil: dt * F(U) -----------------------------------
    def explicit(self, U: np.ndarray, t: SegTables) -> np.ndarray:
        sat = self.sc.sat
        rom = self.rom
        Z = np.zeros_like(U)
        up = Z.copy(); dn = Z.copy()
        up[1:] = U[:-1]            # u[i-1][j]  (zero outside the array)
        dn[:-1] = U[1:]            # u[i+1][j]
        Dm = sat(up - U)
        Dp = sat(dn - U)
        l = rom.l[:, None]; r = rom.r[:, None]
        gm = rom.gm[:, None]; gp = rom.gp[:, None]
        # the row's own shift first (floor), then one rounding: the same as rounding once
        X = sat(rnd((l * Dm + r * Dp) >> rom.lsh[:, None], LF0 + DF - XF))   # -> XF fraction bits
        G = sat(rnd((gm * Dm + gp * Dp) >> rom.gsh[:, None], GF0))          # -> DF fraction bits
        Gl = Z.copy(); Gr = Z.copy()
        Gl[:, 1:] = G[:, :-1]
        Gr[:, :-1] = G[:, 1:]
        dGm = sat(Gl - G)
        dGp = sat(Gr - G)
        Ul = Z.copy(); Ur = Z.copy()
        Ul[:, 1:] = U[:, :-1]
        Ur[:, :-1] = U[:, 1:]
        dUm = sat(Ul - U)
        dUp = sat(Ur - U)
        t1 = (t.vdt[None, :] * X) >> I64(VF + XF - SF)
        t2 = (t.Mm[None, :] * dGm + t.Mp[None, :] * dGp) >> I64(MF + DF - SF)
        t3 = (t.Ea[None, :] * dUm + t.Ec[None, :] * dUp) >> I64(EF + DF - SF)
        S = t1 + t2 + t3
        return sat(rnd(S, SF - DF + t.e))

    # --- x direction: normalised Thomas, all NV lines interleaved --------
    def fwd_x(self, D: np.ndarray, t: SegTables) -> np.ndarray:
        sat = self.sc.sat
        F = np.zeros_like(D)
        f = np.zeros(D.shape[1], dtype=I64)
        for i in range(D.shape[0]):
            f = sat(rnd(t.P[i] * D[i] + t.Q[i] * f, TF))
            F[i] = f
        return F

    def bwd_x(self, F: np.ndarray, t: SegTables) -> np.ndarray:
        sat = self.sc.sat
        Y = np.zeros_like(F)
        y = np.zeros(F.shape[1], dtype=I64)
        for i in range(F.shape[0] - 1, -1, -1):
            y = sat(F[i] + rnd(t.CP[i] * y, TF))
            Y[i] = y
        return Y

    # --- v direction: streaming parallel cyclic reduction ----------------
    def pcr_v(self, D: np.ndarray, t: SegTables) -> np.ndarray:
        sat = self.sc.sat
        de = sat(rnd(t.N0[None, :] * D, NF))
        for lev in range(t.KC.shape[0]):
            s = 1 << lev
            dm = np.zeros_like(de); dp = np.zeros_like(de)
            dm[:, s:] = de[:, :-s]
            dp[:, :-s] = de[:, s:]
            de = sat(rnd(t.KC[lev][None, :] * de + t.K1[lev][None, :] * dm + t.K2[lev][None, :] * dp, KF))
        return de

    # --- one time step, pass for pass ------------------------------------
    # With jumps (t.lmd != 0) the jump unit runs before pass A and before
    # pass C and leaves lam*dt*J(.) in array B:
    #     sweep 0   B <- J(U)              pass A   B <- D0 = stencil(U) + B
    #     sweep 1   B <- B + J(Y)          pass C   E0 = (B + stencil(Y))/2 - D2
    def jumps_on(self, t: SegTables) -> bool:
        return self.jump is not None and t.lmd != 0

    def step(self, U: np.ndarray, t: SegTables) -> np.ndarray:
        return self.step_trace(U, t)["U"]

    def step_trace(self, U: np.ndarray, t: SegTables) -> dict:
        """One time step; returns what each array holds after each pass
        (X_y: array y after pass or sweep X) and the new field as "U"."""
        sat = self.sc.sat
        jon = self.jumps_on(t)
        tr = {}
        D0 = self.explicit(U, t)                       # pass A
        if jon:
            J0 = self.jump.apply(U, t.lmd, t.e)
            tr["J0_b"] = J0
            D0 = sat(D0 + J0)
        Fw = self.fwd_x(D0, t)
        tr["A_b"], tr["A_c"] = D0, Fw
        D2 = self.pcr_v(self.bwd_x(Fw, t), t)          # pass B
        Y = sat(U + D2)
        tr["B_a"], tr["B_c"] = Y, D2
        tr["U"] = Y
        if t.hv:
            Bp = D0
            if jon:
                Bp = sat(D0 + self.jump.apply(Y, t.lmd, t.e))
                tr["J1_b"] = Bp
            FY = self.explicit(Y, t)                   # pass C
            E0 = sat(rnd(Bp + FY, 1) - D2)
            Fw = self.fwd_x(E0, t)
            tr["C_c"] = Fw
            E2 = self.pcr_v(self.bwd_x(Fw, t), t)      # pass D
            tr["D_a"] = sat(Y + E2)
            tr["U"] = tr["D_a"]
        return tr

    def payoff(self) -> np.ndarray:
        return to_fix(self.g.payoff(), DF, w=DW, name="payoff")

    def solve(self, segs: Sequence[SegTables]) -> List[np.ndarray]:
        U = self.payoff()
        snaps = []
        for t in segs:
            for _ in range(t.nsteps):
                U = self.step(U, t)
            snaps.append(U.copy())
        return snaps


if __name__ == "__main__":
    import time
    from exp_common import EXPIRIES_D, SETS

    g = Grid()
    T = np.array(EXPIRIES_D) / 365.0
    sched = af.schedule_for(T)
    for name, (pd, _) in SETS.items():
        p = af.Params(**pd)
        _, fl = af.solve(g, p, sched)
        dp = Datapath(g)
        t0 = time.time()
        fx = dp.solve([tables_from_float(g, p, s) for s in sched])
        err = max(np.abs(to_float(a, DF) - b).max() for a, b in zip(fx, fl))
        print(f"{name:9s} max |fixed - float| over all snapshots = {err:.2e}   "
              f"saturations = {dp.sc.count}   ({time.time() - t0:.1f}s)")
