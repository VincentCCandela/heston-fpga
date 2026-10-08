"""Fixed-point formats and helpers.

One source of truth for every binary point in the design.  The RTL gets the
same numbers through rtl/pde/gen/pde_defs.vh, which model/gen_rtl.py writes
from this file - change a format here, re-run the generator, re-run the
testbenches.

Convention: an integer n in a format with F fractional bits stands for the
real number n / 2**F.  All words are two's complement.

Data path
    DW = 36, DF = 34   U, increments, d_x differences      range [-2, 2)
    XF = 27            X = (1/2)(u_xx - u_x) intermediate  range [-256, 256)
Explicit-operator coefficients (CW = 27 bits)
    LF0 = 8  + lsh_i   l, r        x-operator weights      see "row shifts"
    GF0 = 17 + gsh_i   gm, gp      d/dx weights
    VF  = 23   vdt         v_j * dt * 2^e                  range +-8
    EF  = 12   Ea, Ec      dt * 2^e * A2 weights           range +-16384
    MF  = 20   Mm, Mp      rho*sigma*v*dt*2^e*d/dv weights range +-64
Implicit-solve coefficients (they only ever multiply increments)
    TW  = 27, TF = TW-2    P, Q, CP   Thomas factors       range +-2
    KW  = 18, NF = KW-2    N0         PCR row prescale     range +-2
              KF = KW-3    KC, K1, K2 PCR level factors    range +-4

Row shifts.  On a sinh grid the x weights span four orders of magnitude
(l = 154651 at the centre of the "short" grid, 9 at its ends), more than one
binary point can serve.  So every x row carries two 3-bit shifts in the grid
ROM: its l, r are stored with LF0 + lsh_i fraction bits and its gm, gp with
GF0 + gsh_i, and the datapath shifts the row's products back by that much.
The "wide" grid uses lsh = 5, gsh = 3 in every row: that is LF = 13, GF = 20,
the formats of the first version of this design, so its results are
unchanged bit for bit.  The jump operator's 1/dx weights work the same way
(IF0 + ksh_i).

EF is sized for the largest vol-of-vol the host can send (sigma^2 < 32):
on the default v grid the largest A2 weight is about 393 * sigma^2, i.e.
up to 12600.  (With EF = 13 the tables clipped at sigma ~ 4.6, which is
where a calibration to short-dated BTC options actually ends up.)

Jump unit (model/jump_fixed.py)
    JZF = 24   z_m, midpoints, mu_J        Q3.24, 27 bits
    JIF = 18   1/delta                     Q9.18, 27 bits   (delta >= 1/256)
    JDF = 24   delta                       Q1.24
    JTF = 17   t = (a + mu)/delta          table step 2^-7, 10 fraction bits
    RTF = 24   R table                     1024 entries on [0, 8)
    JKF = 28   k_i(y)                      Q4.28
    JOF = 16   omega_m                     Q2.16
    JCW = 20, JCF = 19   coefficients 3*ghat*2^(jsh-2)      Q1.19
    JKW = 27, JAF = 25   kappa (slope changes)             Q2.25
    IF0 = 16 + ksh_i     1/dm, 1/dp                        see "row shifts"
    JLF = 20   lam*dt*2^e/3                Q7.20
    JSF = 33   lane sum handed to the output multiplier    Q3.33
"""
from __future__ import annotations

import numpy as np

DW, DF = 36, 34
XF = 27
CW = 27
LF0, GF0 = 8, 17   # base binary points of the x weights; a row adds its shift (0..ROW_SH_MAX)
ROW_SH_MAX = 7
WIDE_LSH, WIDE_GSH = 5, 3          # "wide" grid: every row at LF = 13, GF = 20
LF, GF = LF0 + WIDE_LSH, GF0 + WIDE_GSH
VF, EF, MF = 23, 12, 20
TW = 27
TF = TW - 2
KW = 18
NF = KW - 2
KF = KW - 3
SF = 44            # binary point of the explicit-sum accumulator
EXP_MAX = 15       # largest per-segment block exponent e

# jump unit
JZF = 24
JIF = 18
JDF = 24
JTF = 17
RT_LN = 10         # log2 of the R table length
RT_STEP = 7        # table step 2^-7
RTF = 24
RDW = 16           # width of the table's first differences
JKF = 28
JKW_K = 32         # k word: Q4.28
JOF = 16
JCW, JCF = 20, 19
JKW, JAF = 27, 25
IF0 = 16
JLF = 20
JSW, JSF = 36, 33
JSH_MAX = 11       # largest coefficient scaling shift jsh
ACCW = JCW + JKW + 7   # lane accumulator: exact sum of 128 products

DMAX = (1 << (DW - 1)) - 1
DMIN = -(1 << (DW - 1))
CMAX = (1 << (CW - 1)) - 1
CMIN = -(1 << (CW - 1))


class SatCounter:
    """Counts saturation events so tests can assert there were none."""
    def __init__(self):
        self.count = 0

    def sat(self, x, w: int = DW):
        hi = (1 << (w - 1)) - 1
        lo = -(1 << (w - 1))
        x = np.asarray(x)
        over = (x > hi) | (x < lo)
        n = int(np.count_nonzero(over))
        if n:
            self.count += n
            x = np.clip(x, lo, hi)
        return x


def rnd(x, s: int):
    """Round-half-up arithmetic right shift: floor(x / 2^s + 1/2)."""
    if s == 0:
        return x
    return (x + (np.int64(1) << np.int64(s - 1))) >> np.int64(s)


def row_shift(maxabs: float, F0: int, w: int = CW) -> int:
    """Largest extra shift s <= ROW_SH_MAX such that maxabs * 2^(F0 + s) fits a signed w-bit word."""
    hi = (1 << (w - 1)) - 1
    if maxabs * float(1 << F0) > hi:
        raise OverflowError(f"value {maxabs:.6g} does not fit Q{w - F0}.{F0}")
    s = 0
    while s < ROW_SH_MAX and np.rint(maxabs * float(1 << (F0 + s + 1))) <= hi:
        s += 1
    return s


def to_fix(a, F: int, w: int = CW, name: str = "") -> np.ndarray:
    """Quantise a float array to w-bit two's complement with F fraction bits."""
    q = np.rint(np.asarray(a, dtype=np.float64) * float(1 << F)).astype(np.int64)
    hi = (1 << (w - 1)) - 1
    lo = -(1 << (w - 1))
    if (q > hi).any() or (q < lo).any():
        raise OverflowError(f"{name}: value {np.abs(np.asarray(a)).max():.6g} does not fit Q{w - F}.{F}")
    return q


def to_float(q, F: int) -> np.ndarray:
    return np.asarray(q, dtype=np.float64) / float(1 << F)


def hexword(v: int, w: int) -> str:
    """Two's complement hex string of a w-bit word (for $readmemh images)."""
    return format(int(v) & ((1 << w) - 1), f"0{(w + 3) // 4}x")
