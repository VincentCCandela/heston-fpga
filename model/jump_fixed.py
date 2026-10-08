"""Bit-accurate model of the jump unit (rtl/pde/pde_jump.v): the part of the
PDE engine that turns Heston into Bates.

What it computes is bates_float.jump_apply, scaled by lam*dt:

    J[i][j] = lam dt sum_m ghat[i][m] kappa_m[j]

in three pieces.

1. Kernel builder (once per solve).  For every pair (i, m) two evaluations of
       k(a) = delta R(|a + mu| / delta) + (a + mu)^+ - a^+
   at a = z_i - z_m and a = z_i - mid_m, with R from a 1024-entry table and
   linear interpolation, combined by Simpson's rule into one 20-bit
   coefficient  C[i][m] = 3 ghat[i][m] 2^(jsh - 2).  The host picks the
   block shift jsh so that the coefficients use their word (|C| < 1 is
   guaranteed by |ghat| <= E|Y|).  The 128 x 128 coefficients live in one
   small RAM per lane.

2. Sweep (once or twice per time step).  The field is read column by column
   (v index slow), so the slope changes kappa_m come out of three
   consecutive samples, and M lanes each accumulate one output row
       acc_i = sum_m C[i][m] kappa_m          (exact: 54-bit accumulators)
   128 / M rounds cover all rows.

3. Output scale.  acc * (lam dt 2^e / 3) >> (e + jsh), rounded to the
   datapath format and stored in array B, where the ADI passes pick it up.

Every function here is the specification the RTL is checked against.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.special import ndtr

import fixed as fx
from grid import Grid

I64 = np.int64


def _rnd(x, s: int):
    return fx.rnd(x, s) if s > 0 else x


# ----------------------------------------------------------------------
# R table: R(t) = phi(t) - t Phi(-t) at t = n / 128, n = 0..1023, and the
# first differences used for linear interpolation
# ----------------------------------------------------------------------
def r_table():
    n = np.arange((1 << fx.RT_LN) + 1, dtype=np.float64)
    t = n / float(1 << fx.RT_STEP)
    r = np.exp(-0.5 * t * t) / np.sqrt(2.0 * np.pi) - t * ndtr(-t)
    rt = np.rint(r * float(1 << fx.RTF)).astype(np.int64)
    rt[-1] = 0                                           # R(8) = 1e-17: the table ends at zero
    rd = rt[:-1] - rt[1:]
    assert rd.min() >= 0 and rd.max() < (1 << fx.RDW) and rt.max() < (1 << (fx.RTF - 1))
    return rt[:-1].copy(), rd


RT, RD = r_table()


@dataclass
class JumpRom:
    """x-grid geometry for the jump unit, one row per x index."""
    zn: np.ndarray      # node position            Q3.24
    zmid: np.ndarray    # midpoint to the right    Q3.24
    om: np.ndarray      # omega = 2 dm / (dm+dp)   Q2.16 (zero in rows 0 and NX-1)
    idm: np.ndarray     # 1/dm  with IF0 + ksh fraction bits (zero in rows 0 and NX-1)
    idp: np.ndarray     # 1/dp  with IF0 + ksh fraction bits (zero in row NX-1)
    ksh: np.ndarray     # row shift, 0..7

    @staticmethod
    def from_grid(g: Grid) -> "JumpRom":
        ksh = np.array([fx.row_shift(max(g.idm[i], g.idp[i]), fx.IF0) for i in range(g.NX)], dtype=np.int64)
        sc = np.exp2(ksh.astype(float))
        om = np.rint(g.omega * float(1 << fx.JOF)).astype(np.int64)
        assert om.min() >= 0 and om.max() < (1 << (fx.JOF + 2))
        return JumpRom(zn=fx.to_fix(g.x, fx.JZF, name="z"), zmid=fx.to_fix(g.xmid, fx.JZF, name="zmid"), om=om,
                       idm=fx.to_fix(g.idm * sc, fx.IF0, name="idm"), idp=fx.to_fix(g.idp * sc, fx.IF0, name="idp"),
                       ksh=ksh)


# limits the host enforces (the hardware saturates and raises a flag beyond them)
DELTA_MIN, DELTA_MAX = 0.004, 0.5
MU_MAX = 0.75


def mean_abs_jump(mu: float, delta: float) -> float:
    t = mu / delta
    return float(delta * (2.0 * np.exp(-0.5 * t * t) / np.sqrt(2.0 * np.pi) + t * (2.0 * ndtr(t) - 1.0)))


@dataclass
class JumpWords:
    """What the host writes per solve."""
    mu: int       # mu_J        Q3.24
    idl: int      # 1 / delta   Q9.18
    dl: int       # delta       Q1.24
    jsh: int      # coefficient block shift: C = 3 ghat 2^(jsh - 2) in Q1.19

    @staticmethod
    def from_model(mu: float, delta: float) -> "JumpWords":
        if not DELTA_MIN <= delta <= DELTA_MAX:
            raise ValueError(f"jump size deviation {delta} outside [{DELTA_MIN}, {DELTA_MAX}]")
        if abs(mu) > MU_MAX:
            raise ValueError(f"mean jump size {mu} outside +-{MU_MAX}")
        bound = 3.0 * mean_abs_jump(mu, delta) * 1.001 + 1e-5      # |3 ghat| stays below this
        jsh = int(np.floor(-np.log2(bound))) + 2
        if jsh < 0:
            raise ValueError("jump sizes too large for the coefficient format")
        return JumpWords(mu=int(np.rint(mu * (1 << fx.JZF))), idl=int(np.rint((1 << fx.JIF) / delta)),
                         dl=int(np.rint(delta * (1 << fx.JDF))), jsh=min(jsh, fx.JSH_MAX))


def lmd_word(lam: float, dt: float, e: int) -> int:
    """Per-segment jump scale lam * dt * 2^e / 3 in Q7.20 (zero switches the jumps off)."""
    x = lam * dt * float(1 << e) / 3.0
    q = int(np.rint(x * (1 << fx.JLF)))
    if not 0 <= q < (1 << 26):
        raise ValueError(f"lam * dt * 2^e / 3 = {x:.4g} does not fit Q7.{fx.JLF}")
    return q


# Scaling of the result.  With S = sum_m ghat kappa_m:
#   C        = 3 ghat 2^(JKF - JSH_MAX + jsh)                 (= 3 ghat 2^(jsh - 2) in Q1.19)
#   acc      = 3 2^(JKF - JSH_MAX + jsh + JAF) S
#   a        = acc >> (JCF + JAF - JSF)
#   a * lmd  = 2^(JKF - JSH_MAX + JSF - JCF + JLF + jsh + e) lam dt S
# and the datapath wants lam dt S 2^DF: shift right by (e + jsh) + OUT_SH.
OUT_SH = fx.JKF - fx.JSH_MAX + fx.JSF - fx.JCF + fx.JLF - fx.DF
assert fx.JKF - fx.JSH_MAX == fx.JCF - 2 and OUT_SH == 17


# ---- timing of rtl/pde/pde_jump.v (checked against the RTL by tb/run_pde_jump.py) ----
def build_cycles(g: Grid) -> int:
    """Clock cycles of a kernel build: two evaluations per coefficient, two
    clocks to fetch z_i per row, and the pipeline latency."""
    return g.NX * (2 * g.NX + 2) + 23


def sweep_cycles(g: Grid, lnl: int) -> int:
    """Clock cycles of one sweep with 2^lnl lanes."""
    return g.NX * g.NX * g.NV // (1 << lnl) + (1 << lnl) + 20


# One time step of rtl/pde/pde_core.v on the 128 x 64 grid, from the start pulse
# to the done pulse (engine_model.CYC_STEP_* are these plus one clock of the
# engine's own handshake).
CORE_STEP_HV = 33166
CORE_STEP_DOUGLAS = 16584


def step_cycles(g: Grid, hv: bool, jump: bool, lnl: int) -> int:
    """Clock cycles of one time step of the core: a Bates step adds one sweep
    (Douglas) or two (Hundsdorfer-Verwer), each with one clock of handshake."""
    assert (g.NX, g.NV) == (128, 64)
    n = CORE_STEP_HV if hv else CORE_STEP_DOUGLAS
    if jump:
        n += (2 if hv else 1) * (sweep_cycles(g, lnl) + 1)
    return n


class JumpUnit:
    def __init__(self, g: Grid, rom: JumpRom | None = None):
        self.g = g
        self.rom = rom if rom is not None else JumpRom.from_grid(g)
        self.C = np.zeros((g.NX, g.NX), dtype=I64)
        self.jsh = 0
        self.err = 0            # a coefficient saturated (jsh too large) or an operand left its format
        self.sat = 0            # saturations in the sweep (kappa, lane sum, result)

    # ---- kernel builder ---------------------------------------------------
    def keval(self, a: np.ndarray, w: JumpWords) -> np.ndarray:
        """k(a) in Q4.28 for a in Q4.24 (any shape)."""
        a = np.asarray(a, dtype=I64)
        s = a + I64(w.mu)
        lim = I64((1 << 26) - 1)
        s27 = np.clip(s, -lim - 1, lim)                               # |s| >= 4 is far outside the table
        tp = s27 * I64(w.idl)                                         # fraction JZF + JIF
        ta = (np.abs(tp) + (I64(1) << I64(fx.JZF + fx.JIF - fx.JTF - 1))) >> I64(fx.JZF + fx.JIF - fx.JTF)
        fb = fx.JTF - fx.RT_STEP                                      # interpolation fraction bits
        big = (ta >> I64(fx.RT_LN + fb)) != 0                         # |t| >= 8
        n = (ta >> I64(fb)) & I64((1 << fx.RT_LN) - 1)
        f = ta & I64((1 << fb) - 1)
        rv = RT[n] - ((RD[n] * f + (I64(1) << I64(fb - 1))) >> I64(fb))
        rv = np.where(big, 0, rv)
        dr = _rnd(I64(w.dl) * rv, fx.JDF + fx.RTF - fx.JKF)
        p = np.maximum(s, 0) - np.maximum(a, 0)
        return dr + (p << I64(fx.JKF - fx.JZF))

    def build(self, w: JumpWords) -> np.ndarray:
        """Fill the coefficient store.  Returns C[i, m] (20-bit signed)."""
        rom, N = self.rom, self.g.NX
        zi = rom.zn[:, None]
        k0 = self.keval(zi - rom.zn[None, :], w)
        kp = self.keval(zi - rom.zmid[None, :], w)
        km = np.zeros_like(kp)
        km[:, 1:] = kp[:, :-1]
        lim = I64((1 << (fx.JKW - 1)) - 1)
        d = _rnd(km - kp, fx.JKF - fx.JAF)
        if ((d > lim) | (d < -lim - 1))[:, 1:N - 1].any():
            self.err = 1
        d = np.clip(d, -lim - 1, lim)
        tg = k0 + 2 * kp + _rnd(rom.om[None, :] * d, fx.JOF + fx.JAF - fx.JKF)
        tg[:, 0] = (3 * w.mu) << (fx.JKF - fx.JZF)
        tg[:, N - 1] = 0
        c = _rnd(tg << I64(w.jsh), fx.JSH_MAX)                        # Q1.19 of 3 ghat 2^(jsh - 2)
        hi = I64((1 << (fx.JCW - 1)) - 1)
        if ((c > hi) | (c < -hi - 1)).any():
            self.err = 1
        self.C = np.clip(c, -hi - 1, hi)
        self.jsh = w.jsh
        return self.C

    # ---- sweep --------------------------------------------------------------
    def curvature(self, U: np.ndarray) -> np.ndarray:
        """kappa[m, j] in Q2.25."""
        rom = self.rom
        Z = np.zeros_like(U)
        up = Z.copy(); dn = Z.copy()
        up[1:] = U[:-1]
        dn[:-1] = U[1:]
        hi = I64(fx.DMAX)
        Dm = np.clip(up - U, -hi - 1, hi)                 # row 0 / row NX-1 meet zero weights
        Dp = np.clip(dn - U, -hi - 1, hi)
        ks = (rom.idm[:, None] * Dm + rom.idp[:, None] * Dp) >> rom.ksh[:, None]
        k = _rnd(ks, fx.IF0 + fx.DF - fx.JAF)
        lim = I64((1 << (fx.JKW - 1)) - 1)
        self.sat += int(np.count_nonzero((k > lim) | (k < -lim - 1)))
        return np.clip(k, -lim - 1, lim)

    def apply(self, U: np.ndarray, lmd: int, e: int) -> np.ndarray:
        """lam*dt*(E[U(z + Y)] - U) in the datapath format (DW bits, DF fraction bits)."""
        kap = self.curvature(U)
        acc = self.C @ kap                                 # exact: |acc| < 2^53
        a = _rnd(acc, fx.JCF + fx.JAF - fx.JSF)
        lim = I64((1 << (fx.JSW - 1)) - 1)
        self.sat += int(np.count_nonzero((a > lim) | (a < -lim - 1)))
        a = np.clip(a, -lim - 1, lim)
        # 36 x 27 bit product: |a| < 2^35 and lmd < 2^26, so int64 holds it
        p = (a * I64(lmd)) >> I64(e + self.jsh)
        v = _rnd(p, OUT_SH)
        self.sat += int(np.count_nonzero((v > fx.DMAX) | (v < fx.DMIN)))
        return np.clip(v, fx.DMIN, fx.DMAX)




if __name__ == "__main__":
    # self-check against the float operator
    import bates_float as bj

    print(f"R table: {len(RT)} entries, R(0) = {RT[0]} / 2^{fx.RTF}, largest difference {RD.max()}")
    for prof in ("wide", "short"):
        g = Grid.profile(prof)
        rom = JumpRom.from_grid(g)
        rng = np.random.default_rng(1)
        for mu, delta in ((-0.03, 0.06), (-0.10, 0.15), (0.0, 0.004), (0.3, 0.5), (-0.75, 0.5), (0.01, 0.03)):
            w = JumpWords.from_model(mu, delta)
            ju = JumpUnit(g, rom)
            C = ju.build(w)
            G3 = bj.jump_coeffs3(g, mu, delta)
            scale = float(1 << (fx.JCF + w.jsh - 2))
            cerr = np.abs(C / scale - G3).max() / 3.0
            # a smooth test field: a put-like profile in x, modulated in v
            z = g.x[:, None]
            Uf = np.maximum(1.0 - np.exp(z), 0.0) * 0 + (1.0 / (1.0 + np.exp(z / 0.05))) * (1.0 + 0.1 * np.cos(g.v[None, :]))
            U = fx.to_fix(Uf, fx.DF, w=fx.DW)
            lam, dt = 12.0, 0.004
            e = 7
            lmd = lmd_word(lam, dt, e)
            J = ju.apply(U, lmd, e)
            Jf = lam * dt * bj.jump_apply(g, G3, fx.to_float(U, fx.DF))
            jerr = np.abs(fx.to_float(J, fx.DF) - Jf).max()
            print(f"{prof:5s} mu {mu:+.3f} delta {delta:.3f}: jsh {w.jsh:2d}, max |C| {np.abs(C).max():6d}, "
                  f"coefficient error {cerr:.1e}, |J - float| {jerr:.1e} (|J| up to {np.abs(Jf).max():.1e}), "
                  f"err {ju.err} sat {ju.sat}")
            assert not ju.err and not ju.sat and jerr < 2e-7
