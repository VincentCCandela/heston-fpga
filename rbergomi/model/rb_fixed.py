"""Bit-accurate model of the rough Bergomi Monte Carlo engine (rbergomi/rtl/rb_engine.v).

The engine runs kernel.py's scheme in log2 units,

    Yh = (eta / ln 2) Y          so that V = xi0 2^(Yh - (ln 2/2) Var Yh)
    X  = log2(F_t / F_0)

and per path and step (cell i of segment s):

    xi1, xi2, xi3                 three Gaussians from three Tausworthe generators (table method)
    L     = B_i + Yh              B_i = log2(xi0bar_i h_i / N_s) - (ln 2 / 2) Var(Yh at t_{i-1})   (host word)
    e     = 2^(L/2)               = sqrt(V h / N_s)
    q     = 2^(L - CQ_s)          = V h / (2 ln 2)               CQ_s = log2(2 ln 2) - log2 N_s
    g     = r1 xi1 + r3 xi3 + m_s (xi1^2 - 1)                   r1 = rho / ln 2,  r3 = sqrt(1 - rho^2) / ln 2
    X    <- X + e g - q
    H_l   = d_l G_l               l = 0 .. NF-1
    Yh   <- c1 xi1 + c2 xi2 + sum_l H_l
    G_l  <- H_l + a_l xi1

(c1, c2, a_l are kernel.py's coefficients times eta / ln 2; m_s = r1 beta_s
is the leverage term of rb_float, N_s = 1 + 2 (rho beta_s)^2 its variance;
m_s = 0 and CQ_s = log2(2 ln 2) is the textbook left-point step.  xi1^2 - 1
comes from a second table at xi1's address.)

Path statistics.  Every path also keeps, over a window that starts at
t = 0 or at the start of any segment the host marks (win_s), the forward
at the window's start, the running maximum and minimum of X over the
window's dates (its start and every step's end) and the sum of
2^(X - Xw) over the steps of the window (the Asian fixings):

    Xw, Mx, Mn  <- X before the step, S <- 0          at a window's first step
    Mx <- max(Mx, X),  Mn <- min(Mn, X),  D = X - Xw,  S <- S + 2^D

At the end of segment s every path hands the histogram unit one value,
the key the host chose (key_s): D (the forward, or with a window the
forward-start return), Mx - Xw, Mn - Xw (lookbacks, touches), or the
average 2^-ms_s S in linear units (Asian).  The path is knocked out when
its window has reached a barrier (up_s: Mx - Xw >= bu_s, dn_s: Mn - Xw <=
bd_s); knocked paths go to the histogram nseg + s (MODE bit 1) or are
left out.  Histogram s's bin b = floor((key - x0_s) 2^sh_s), clamped to
[0, NB-1], counts the path and sums f = 2^key (key 3: f = key itself).
After the last path the engine turns every histogram into running sums
from the bottom, so that for the edge k_j = x0 + j 2^-sh (j = 1 .. NB-1)

    put(k_j) = E[(1 - 2^(X - k_j))^+] = (cnt[j-1] - 2^-k_j S[j-1]) / N

exactly - for the paths simulated - with no binning error; strikes
between two edges are interpolated by the host (section 4 of the design
notes).  Calls follow from the same sums; the last entry holds N and the
sum of all f (E[F_T/F_0] = 1 checks the martingale property).  The same
holds for every key, and for the knocked and the surviving paths
separately (docs/design.md section 3.8).

Gaussians.  Each lane has three Tausworthe generators (taus88, L'Ecuyer
1996, as in the particle filter); a 32-bit word becomes a Gaussian by one
table look-up: the sign bit, the number of leading zeros of the next 24
bits (an octave of the tail) and the six bits after the leading one (a
cell) select the conditional mean of |Z| over that cell.  24 octaves reach
P(|Z| > z) = 2^-24, z = 5.9: E[exp(c Z)] is then right to 2e-5 for c = 2,
where the particle filter's 16-octave table is off by 1e-3 (model/exp_gauss.py).
With antithetic pairs on, odd paths take the previous path's draws negated.

Paths are processed in batches of P lanes x M slots; every path of a batch
goes through every segment, its state (X, Yh, G) in the lane's RAM, and
the next batch starts from zero.  The engine's clock count is a function
of the schedule only (solve_cycles).

Integer conventions as in model/fixed.py: a w-bit word with F fraction
bits stands for n / 2^F; every narrowing rounds half up; every value that
can overflow is saturated and counted (status flags).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import NormalDist
from typing import List, Optional, Sequence

import numpy as np

from kernel import Schedule, leverage_beta, scheme_coefs, scheme_variance
from rb_float import RbParams, xi0_cells

# ---- formats ------------------------------------------------------------
GZF = 12               # Gaussian xi: Q3.12, magnitude 15 bits, |xi| <= 5.95
GZW = 16               # ... as a signed word
NOCT = 24              # octaves of the Gaussian table (tail to P = 2^-24)
CB = 6                 # cell bits per octave
GAW = 11               # table address bits: {octave[4:0], cell[5:0]}
CW = 27                # coefficient words c1, c2, a_l, d_l
CF = 23                # c1, c2, a_l: Q4.23
DF = 25                # d_l: Q1.25 (0 <= d <= 1)
RW, RF = 18, 16        # r1, r3: Q2.16
YF = 21                # binary point of G_l, Yh, B, L
GW = 27                # G_l: Q6.21 (a multiplier operand)
YW = 30                # Yh: Q9.21
BW = 28                # B: Q7.21
LW = 31                # L = B + Yh: Q10.21
L_MAX = 5 << YF        # L is clamped to [L_MIN, L_MAX]: V h <= 32 (above: flagged)
L_MIN = -64 << YF      # V h >= 2^-64 (below: e and q are zero anyway; not flagged)
GGW, GGF = 27, 19      # g = r1 xi1 + r3 xi3 + m (xi1^2 - 1): Q7.19
MBW, MBF = 18, 16      # m = rho beta / ln 2: Q2.16
SQW, SQF = 18, 11      # xi1^2 - 1 from its own table: Q6.11
XW, XF = 36, 30        # X: Q6.30
PB, TM = 11, 17        # 2^x table: 2048 entries, mantissa in [2^17, 2^18)
CQ = int(round(math.log2(2.0 * math.log(2.0)) * (1 << YF)))   # q = 2^(L - CQ) without the leverage term
CQSW = 24              # CQ_s: Q2.21
QS_MAX = 20            # largest left shift of q's mantissa (q < 2^7 in X units; X saturates long before)
FW, FF = 32, 24        # f = 2^X: Q8.24 unsigned
CNTW, S1W = 32, 56     # histogram: path count, sum of f
LNB = 8                # log2 bins per histogram
NB = 1 << LNB
LNSEG = 4              # up to 16 segments (expiries)
NSEG_MAX = 1 << LNSEG
LNSTEP = 10            # up to 1024 steps per solve
NSTEP_MAX = 1 << LNSTEP
SEG_STEPS_MAX = NSTEP_MAX - 1   # per segment: nsteps[9:0] of its first word
X0F = 26               # x0 register: Q6.26 (the engine appends four zero bits)
NF_MAX = 16            # address space reserved per segment for d_l and a_l
SSW = 42               # Asian sum S: unsigned, units of f (2^-FF); 1024 fixings below 2^8 cannot overflow it
KEY_FWD, KEY_MAX, KEY_MIN, KEY_AVG = 0, 1, 2, 3     # what a segment's histogram receives (key_s)
KEYS = ("fwd", "max", "min", "avg")

MASK32 = 0xFFFFFFFF
LN2 = math.log(2.0)


# ---- tables -------------------------------------------------------------
_ND = NormalDist()


def _tail_pdf(t: float) -> float:
    """phi(z) at z = Phi^-1(1 - t/2), the |Z| quantile of two-sided tail probability t; 0 at t = 0."""
    if t <= 0.0:
        return 0.0
    return _ND.pdf(-_ND.inv_cdf(0.5 * t))


def icdf_table() -> np.ndarray:
    """E|Z| over each (octave, cell), Q3.12.  t = (31-bit uniform) / 2^31,
    |Z| = Phi^-1(1 - t/2).  Octave k < NOCT-1 is t in [2^-(k+1), 2^-k); the
    last octave lumps everything below 2^-(NOCT-1).  The integral of |Z| over
    [a, b] in t is 2 (phi(z(b)) - phi(z(a)))."""
    tab = np.zeros(1 << GAW, dtype=np.int64)
    nc = 1 << CB

    def mean(a, b):
        return 2.0 * (_tail_pdf(b) - _tail_pdf(a))

    for k in range(NOCT):
        for s in range(nc):
            a = 2.0 ** -(k + 1) * (1.0 + s / nc)
            b = 2.0 ** -(k + 1) * (1.0 + (s + 1) / nc)
            if k < NOCT - 1:
                m = mean(a, b) / (b - a)
            else:
                a2, b2 = 2.0 ** -NOCT * s / nc, 2.0 ** -NOCT * (s + 1) / nc
                m = (mean(a, b) + mean(a2, b2)) / ((b - a) + (b2 - a2))
            tab[(k << CB) | s] = int(round(m * (1 << GZF)))
    return tab


def icdf_probs() -> np.ndarray:
    """Probability of each table cell (for the self-check)."""
    p = np.zeros(1 << GAW)
    nc = 1 << CB
    for k in range(NOCT):
        w = 2.0 ** -(k + 1) / nc
        if k == NOCT - 1:
            w += 2.0 ** -NOCT / nc
        p[k << CB:(k << CB) + nc] = w
    return p


def pow2_table() -> np.ndarray:
    """Mantissa of 2^x for the PB fraction bits below the binary point: 2^((k + 1/2) / 2^PB) 2^TM."""
    k = np.arange(1 << PB)
    t = np.rint(2.0 ** ((k + 0.5) / (1 << PB)) * (1 << TM)).astype(np.int64)
    return np.minimum(t, (1 << (TM + 1)) - 1)


def sq_table(icdf: np.ndarray) -> np.ndarray:
    """xi^2 - 1 for every entry of the Gaussian table, Q6.11 (the sign of xi does not matter)."""
    m = icdf.astype(np.int64)
    return rnd(m * m - (1 << (2 * GZF)), 2 * GZF - SQF)


ICDF = icdf_table()
POW2 = pow2_table()


# ---- random numbers -----------------------------------------------------
def _taus_steps():
    def c1(s):
        return (((s & 0xFFFFFFFE) << 12) & MASK32) ^ ((((s << 13) & MASK32) ^ s) >> 19)

    def c2(s):
        return (((s & 0xFFFFFFF8) << 4) & MASK32) ^ ((((s << 2) & MASK32) ^ s) >> 25)

    def c3(s):
        return (((s & 0xFFFFFFF0) << 17) & MASK32) ^ ((((s << 3) & MASK32) ^ s) >> 11)
    return c1, c2, c3


TAUS_STEP = _taus_steps()


class Taus88:
    """One generator, scalar: the reference for the vectorised bank."""
    def __init__(self, s1: int, s2: int, s3: int):
        self.s = [s1 & MASK32, s2 & MASK32, s3 & MASK32]

    def next(self) -> int:
        self.s = [f(x) for f, x in zip(TAUS_STEP, self.s)]
        return self.s[0] ^ self.s[1] ^ self.s[2]


def seeds(seed: int, gen: int):
    """Seeds of generator `gen` (= 3 * lane + {0, 1, 2}); the OR keeps each
    component above its minimum."""
    k = gen + 1
    s1 = ((seed ^ (0x9E3779B9 * k)) & MASK32) | 0x00000100
    s2 = ((seed ^ (0x85EBCA6B * k)) & MASK32) | 0x00001000
    s3 = ((seed ^ (0xC2B2AE35 * k)) & MASK32) | 0x00010000
    return s1, s2, s3


def _gf2_apply(images: np.ndarray, X: np.ndarray) -> np.ndarray:
    """The GF(2)-linear map with A e_b = images[b], applied to every 32-bit state in X."""
    out = np.zeros_like(X)
    for b in range(32):
        on = ((X >> np.uint32(b)) & np.uint32(1)).astype(bool)
        out[on] ^= images[b]
    return out


class Taus88Bank:
    """Many taus88 generators, many draws at a time.

    Every component is linear over GF(2): after j steps the state is
    A^j s, i.e. the XOR of the columns A^j e_b for the set bits b of s.
    The columns for j = 1 .. JB are tabulated once, so JB consecutive
    outputs of any number of generators take 32 vectorised XORs per
    component instead of JB sequential steps."""
    JB = 8192
    _cols = None

    @classmethod
    def _tables(cls):
        """Row j, column b: the state after j + 1 steps from e_b.  The first
        64 rows step the 32 unit states together; after that the rows double:
        rows m .. 2m-1 are A^m (row m-1's columns) applied to rows 0 .. m-1.
        A few thousand vectorised operations instead of 786 432 calls of the
        scalar step (which the interpreter once failed in, intermittently;
        rbergomi/docs/design.md 9)."""
        if cls._cols is None:
            cols = []
            for f in TAUS_STEP:
                tab = np.zeros((cls.JB, 32), dtype=np.uint32)
                st = np.left_shift(np.uint64(1), np.arange(32, dtype=np.uint64))
                m = min(64, cls.JB)
                for j in range(m):
                    st = f(st)
                    tab[j] = st
                while m < cls.JB:
                    n = min(m, cls.JB - m)
                    tab[m:m + n] = _gf2_apply(tab[m - 1], tab[:n])
                    m += n
                cols.append(tab)
            cls._cols = cols
        return cls._cols

    def __init__(self, states: Sequence[Sequence[int]]):
        """states: one (s1, s2, s3) per generator."""
        self.s = np.array(states, dtype=np.uint64).T.astype(np.uint32)     # (3, G)

    def draw(self, n: int) -> np.ndarray:
        """The next n outputs of every generator, (G, n) uint32."""
        cols = self._tables()
        G = self.s.shape[1]
        out = np.empty((G, n), dtype=np.uint32)
        pos = 0
        while pos < n:
            m = min(self.JB, n - pos)
            acc = np.zeros((G, m), dtype=np.uint32)
            for c in range(3):
                comp = np.zeros((G, m), dtype=np.uint32)
                st = self.s[c]
                for b in range(32):
                    on = ((st >> np.uint32(b)) & np.uint32(1)).astype(bool)
                    if on.any():
                        comp[on] ^= cols[c][None, :m, b]
                acc ^= comp
                self.s[c] = comp[:, m - 1]
            out[:, pos:pos + m] = acc
            pos += m
        return out


_BITLEN24 = None


def gauss_vec(u: np.ndarray) -> np.ndarray:
    """32 uniform bits -> xi, Q3.12 signed.  sign = u[31]; octave k = leading
    zeros of u[30:7] (NOCT-1 if there is no one above bit 7); cell = the six
    bits below the leading one (u[6:1] in the last octave)."""
    global _BITLEN24
    u = u.astype(np.int64)
    sign = (u >> 31) & 1
    top = (u >> (31 - NOCT)) & ((1 << NOCT) - 1)                  # u[30:7]
    bl = np.zeros_like(top)
    nz = top > 0
    bl[nz] = np.floor(np.log2(top[nz].astype(np.float64))).astype(np.int64) + 1   # exact for < 2^24
    k = np.where(top == 0, NOCT - 1, NOCT - bl)
    k = np.minimum(k, NOCT - 1)
    cell = (u >> (24 - k)) & ((1 << CB) - 1)
    m = ICDF[(k << CB) | cell]
    return np.where(sign == 1, -m, m)


def gauss_addr_vec(u: np.ndarray) -> np.ndarray:
    """The table address {octave, cell} of a 32-bit word (for the xi^2 - 1 table)."""
    u = u.astype(np.int64)
    top = (u >> (31 - NOCT)) & ((1 << NOCT) - 1)
    bl = np.zeros_like(top)
    nz = top > 0
    bl[nz] = np.floor(np.log2(top[nz].astype(np.float64))).astype(np.int64) + 1
    k = np.minimum(np.where(top == 0, NOCT - 1, NOCT - bl), NOCT - 1)
    return (k << CB) | ((u >> (24 - k)) & ((1 << CB) - 1))


def gauss_scalar(u: int) -> int:
    sign = (u >> 31) & 1
    top = (u >> (31 - NOCT)) & ((1 << NOCT) - 1)
    k = NOCT - 1 if top == 0 else min(NOCT - top.bit_length(), NOCT - 1)
    cell = (u >> (24 - k)) & ((1 << CB) - 1)
    m = int(ICDF[(k << CB) | cell])
    return -m if sign else m


# ---- arithmetic helpers (vectorised, int64) ----------------------------
class Flags:
    """Saturation counters; any non-zero count raises the matching status bit."""
    def __init__(self):
        self.y = 0          # Yh or a G_l saturated                       status bit 2
        self.x = 0          # X saturated, or L above L_MAX              status bit 2
        self.f = 0          # f = 2^key too large for Q8.24 (key >= 8)   status bit 4
        self.overrun = 0    # a segment too short for the histogram unit status bit 3
        self.p = 0          # a path's key saturated (path statistics)   status bit 5

    def status(self) -> int:
        return (4 if (self.y or self.x) else 0) | (8 if self.overrun else 0) | (16 if self.f else 0) | \
            (32 if self.p else 0)


def rnd(x, s: int):
    """Round half up, arithmetic: floor(x / 2^s + 1/2), s >= 1."""
    return (x + (np.int64(1) << np.int64(s - 1))) >> np.int64(s)


def rnd_var(x, s):
    """rnd with a per-element shift s >= 1 (clamped at 47: |x| < 2^46 gives 0 beyond)."""
    s = np.minimum(np.asarray(s, dtype=np.int64), 47)
    return (x + (np.int64(1) << (s - 1))) >> s


def sat(x, w: int, count: list):
    hi = (1 << (w - 1)) - 1
    lo = -(1 << (w - 1))
    over = (x > hi) | (x < lo)
    n = int(np.count_nonzero(over))
    if n:
        count[0] += n
        x = np.clip(x, lo, hi)
    return x


def pow2_parts(x, frac_bits: int):
    """x with frac_bits fraction bits -> (mantissa in [2^TM, 2^(TM+1)), integer part n):
    2^x ~ mantissa 2^(n - TM)."""
    n = x >> np.int64(frac_bits)
    idx = (x >> np.int64(frac_bits - PB)) & np.int64((1 << PB) - 1)
    return POW2[idx], n


def pow2_f(x):
    """2^x for x in X units (Q6.30) as an unsigned Q8.24 word, as the histogram unit and the Asian
    sum compute it: the 2^x table's mantissa shifted (right shifts rounded), all ones from x >= 8 on,
    and exactly 1 at x = 0.  The table holds each cell's midpoint, 2^(1/4096) = 1 + 1.7e-4 for the
    first: an error that averages out over the values a continuous X takes, but not for the running
    extremes, whose paths that never rose (or fell) from the window's start all have the key 0.
    Returns (f, mask of the saturated ones)."""
    mf, n = pow2_parts(x, XF)
    fs = n + (FF - TM)
    f = np.where(fs >= 0, mf << np.clip(fs, 0, FW - TM - 1), rnd_var(mf, np.maximum(-fs, 1)))
    big = n >= FW - FF
    return np.where(big, (1 << FW) - 1, np.where(x == 0, 1 << FF, f)), big


def sat_mask(x, w: int):
    """x saturated to a signed w-bit word, and the mask of the saturated elements."""
    hi = (1 << (w - 1)) - 1
    lo = -(1 << (w - 1))
    over = (x > hi) | (x < lo)
    return np.clip(x, lo, hi), over


SQ = sq_table(ICDF)


# ---- engine words -------------------------------------------------------
@dataclass
class SegWords:
    """The words of one segment, as the host writes them."""
    nsteps: int
    sh: int                     # histogram bin width 2^-sh in log2 units (0..15)
    x0: int                     # lower edge of bin 0 (and of the histogram's exact range), Q6.26
    c1: int                     # Q4.23
    c2: int
    d: List[int]                # NF words, Q1.25
    a: List[int]                # NF words, Q4.23
    mb: int = 0                 # leverage term m_s = rho beta_s / ln 2, Q2.16 (0: left-point step)
    cqs: int = CQ               # q = 2^(L - cqs), Q2.21
    # path statistics (segment word 6 = {ms[11:8], dn[4], up[3], win[2], key[1:0]}, 7 = bu, 8 = bd)
    key: int = KEY_FWD          # what the histogram receives: KEY_FWD, KEY_MAX, KEY_MIN or KEY_AVG
    win: bool = False           # a new window starts at this segment's first step
    up: bool = False            # knocked out once Mx - Xw >= bu
    dn: bool = False            # knocked out once Mn - Xw <= bd
    bu: int = 0                 # barriers relative to the window's start, log2 units, Q6.26
    bd: int = 0
    ms: int = 0                 # KEY_AVG: the key is S 2^-ms (0..15)

    @property
    def path_word(self) -> int:
        return (self.ms << 8) | (int(self.dn) << 4) | (int(self.up) << 3) | (int(self.win) << 2) | self.key

    @property
    def tracks(self) -> bool:
        """Does this segment need the path statistics (the engine always keeps them; the model skips
        them when no segment uses them, which gives the same histograms)."""
        return self.key != KEY_FWD or self.win or self.up or self.dn


@dataclass
class RbConfig:
    """A build: P lanes, NF history factors, M = 2^LNM paths per lane and batch."""
    P: int = 6
    NF: int = 8
    LNM: int = 5

    @property
    def M(self) -> int:
        return 1 << self.LNM

    @property
    def batch(self) -> int:
        return self.P * self.M


@dataclass
class EngineInput:
    segs: List[SegWords]
    B: List[int]                # one per step, Q7.21
    r1: int                     # Q2.16
    r3: int
    nbatch: int
    seed: int = 0x1234ABCD
    anti: bool = False
    ki: bool = False            # MODE bit 1: knocked paths go to histogram nseg + s (at most 8 segments)

    @property
    def nstep(self) -> int:
        return sum(s.nsteps for s in self.segs)

    @property
    def nslot(self) -> int:
        """histograms the solve fills: one per segment, twice as many with knocked-path histograms"""
        return len(self.segs) * (2 if self.ki else 1)


@dataclass
class EngineOutput:
    cnt: np.ndarray             # (nslot, NB) running sums of the path counts, int64
    s1: np.ndarray              # (nslot, NB) running sums of f (units 2^-FF), Python-int-safe int64
    status: int
    cycles: int
    flags: Flags
    state: dict = field(default_factory=dict)   # last batch, final state: X, Y (P, M), G (P, M, NF);
                                                # with path statistics also Mx, Mn, Xw, S, St (P, M)


# ---- timing of rtl/rb_engine.v ------------------------------------------
GAP = 3                 # clocks between two segments: the next segment's words are read and loaded
LANE_LAT = 10           # issue -> state written back (a slot comes round again after M > LANE_LAT clocks)
PST_LAT = 12            # issue -> path statistics written back (their RAM is read at c9 and written at c12)
BUF_LAT = 13            # issue -> the path's key written to the expiry buffer (c13)
PW_LAT = 13             # the segment's path words reach the lanes this many clocks late, with the path-step
                        # at c12 (the engine delays them once for all lanes)
ACC_LAG = 1             # last-step buffer writes start -> the histogram unit is started
ACC_PIPE = 3            # histogram unit: buffer read -> entry written
DRAIN_CLK = 20          # last issue cycle -> histogram unit idle, less (P-1) M: 2 - M + BUF_LAT + ACC_LAG
                        # + 1 + M + ACC_PIPE (lane 0's buffer is read last-step-start + 16 on), see solve_cycles
FIXED_CLK = 6           # command -> clear, clear handshake, prefix handshake, done


def emission_gap(cfg: RbConfig, nsteps: Sequence[int]) -> int:
    """Shortest distance, in clocks, between the starts of two emissions (the
    last step of one segment and the last step of the next, cyclically: the
    last segment of a batch is followed by the first of the next)."""
    return min(GAP + n * cfg.M for n in nsteps)


def overrun(cfg: RbConfig, nsteps: Sequence[int], nbatch: int) -> bool:
    """The histogram unit reads P*M paths per emission, one per clock; an
    emission that starts sooner after the previous one is an overrun (the
    engine flags it and ignores that emission).  With every segment at
    least P steps long it cannot happen."""
    if nbatch * len(nsteps) <= 1:
        return False
    gaps = [GAP + n * cfg.M for n in nsteps[1:]]
    if nbatch > 1:
        gaps.append(GAP + nsteps[0] * cfg.M)
    return min(gaps) < cfg.P * cfg.M


def solve_cycles(cfg: RbConfig, nsteps: Sequence[int], nbatch: int, ki: bool = False) -> int:
    """Clock cycles from the start command to done, exactly (the CYCLES register):

        clear      nslot * NB, plus 2 for the command and the handshake
        run        nbatch * sum over segments of (GAP + nsteps * M)
        drain      (P - 1) M + 20: the last emission reaches the histogram unit and is read, P*M paths
        prefix     nslot * NB, plus 4 for the handshake, the pipeline and done

    nslot = nseg, or 2 nseg with knocked-path histograms (ki)."""
    nslot = len(nsteps) * (2 if ki else 1)
    run = nbatch * sum(GAP + n * cfg.M for n in nsteps)
    return 2 * nslot * NB + run + (cfg.P - 1) * cfg.M + DRAIN_CLK + FIXED_CLK


# ---- the engine ---------------------------------------------------------
class RbEngine:
    def __init__(self, cfg: RbConfig):
        self.cfg = cfg

    def run(self, inp: EngineInput, chunk: int = 64, keep_paths: bool = False,
            keep_gauss: bool = False, stats: Optional[bool] = None) -> EngineOutput:
        """stats: keep the path statistics - None: only when a segment uses them (the histograms are the
        same either way), True: always, as the engine does (the RTL tests compare their final state)."""
        cfg = self.cfg
        P, M, NF = cfg.P, cfg.M, cfg.NF
        nseg = len(inp.segs)
        if not (1 <= nseg <= NSEG_MAX) or not (1 <= inp.nstep <= NSTEP_MAX) or len(inp.B) != inp.nstep \
                or any(not 1 <= sw.nsteps <= SEG_STEPS_MAX for sw in inp.segs):
            raise ValueError("schedule out of range")
        if inp.anti and M % 2:
            raise ValueError("antithetic pairs need an even M")
        if inp.ki and nseg > NSEG_MAX // 2:
            raise ValueError(f"knocked-path histograms take a second set of slots: at most {NSEG_MAX // 2} segments")
        for sw in inp.segs:
            if len(sw.d) != NF or len(sw.a) != NF:
                raise ValueError(f"every segment needs {NF} factor words")
            if not (0 <= sw.key <= 3 and 0 <= sw.ms <= 15):
                raise ValueError("path word out of range")
        track = any(sw.tracks for sw in inp.segs) if stats is None else stats
        flags = Flags()
        fy, fx, ff, fp = [0], [0], [0], [0]
        nstep = inp.nstep
        nsteps = [s.nsteps for s in inp.segs]
        seg_of = np.repeat(np.arange(nseg), nsteps)
        last_of = np.zeros(nstep, dtype=bool)
        last_of[np.cumsum(nsteps) - 1] = True
        win_of = np.zeros(nstep, dtype=bool)                 # a window starts: the batch's first step, and
        win_of[0] = True                                     # the first step of every segment with win set
        for s_, start in enumerate(np.cumsum([0] + nsteps[:-1])):
            win_of[start] |= inp.segs[s_].win
        mh = M // 2 if inp.anti else M              # draws per generator per step and batch
        bank = Taus88Bank([seeds(inp.seed, g) for g in range(3 * P)])
        nslot = inp.nslot
        cnt = np.zeros((nslot, NB), dtype=np.int64)
        s1 = np.zeros((nslot, NB), dtype=np.int64)
        B = np.asarray(inp.B, dtype=np.int64)
        d = np.array([sw.d for sw in inp.segs], dtype=np.int64)          # (nseg, NF)
        a = np.array([sw.a for sw in inp.segs], dtype=np.int64)
        c1 = np.array([sw.c1 for sw in inp.segs], dtype=np.int64)
        c2 = np.array([sw.c2 for sw in inp.segs], dtype=np.int64)
        x0 = np.array([sw.x0 for sw in inp.segs], dtype=np.int64) << np.int64(XF - X0F)
        sh = np.array([sw.sh for sw in inp.segs], dtype=np.int64)
        mb = np.array([sw.mb for sw in inp.segs], dtype=np.int64)
        cqs = np.array([sw.cqs for sw in inp.segs], dtype=np.int64)
        bu = np.array([sw.bu for sw in inp.segs], dtype=np.int64) << np.int64(XF - X0F)
        bd = np.array([sw.bd for sw in inp.segs], dtype=np.int64) << np.int64(XF - X0F)
        r1, r3 = np.int64(inp.r1), np.int64(inp.r3)
        XMAX = (1 << (XW - 1)) - 1
        state = {}
        paths_X, paths_K, paths_N = ([], [], []) if keep_paths else (None, None, None)
        gauss = [] if keep_gauss else None
        for b0 in range(0, inp.nbatch, chunk):
            nb = min(chunk, inp.nbatch - b0)
            # draws: generator 3p+j, in the order (batch, step, slot)
            u = bank.draw(nb * nstep * mh).reshape(P, 3, nb, nstep, mh)
            X = np.zeros((nb, P, M), dtype=np.int64)
            Y = np.zeros((nb, P, M), dtype=np.int64)
            G = np.zeros((nb, P, M, NF), dtype=np.int64)
            if track:
                Mx = np.zeros((nb, P, M), dtype=np.int64)
                Mn = np.zeros((nb, P, M), dtype=np.int64)
                Xw = np.zeros((nb, P, M), dtype=np.int64)
                S = np.zeros((nb, P, M), dtype=np.int64)
                St = np.zeros((nb, P, M), dtype=bool)
            if keep_paths:
                Xe = np.zeros((nseg, nb, P, M), dtype=np.int64)
                Ke = np.zeros((nseg, nb, P, M), dtype=np.int64)
                Ne = np.zeros((nseg, nb, P, M), dtype=bool)
            Ze = np.zeros((3, nb, P, M, nstep), dtype=np.int64) if keep_gauss else None
            for i in range(nstep):
                s = seg_of[i]
                ui = u[:, :, :, i, :]                                    # (P, 3, nb, mh)
                z = gauss_vec(ui.reshape(-1)).reshape(P, 3, nb, mh).transpose(1, 2, 0, 3)   # (3, nb, P, mh)
                sq = SQ[gauss_addr_vec(ui[:, 0].reshape(-1))].reshape(P, nb, mh).transpose(1, 0, 2)
                if inp.anti:                                             # odd slots: the even slot negated
                    zz = np.empty((3, nb, P, M), dtype=np.int64)
                    zz[..., 0::2] = z
                    zz[..., 1::2] = -z
                    z = zz
                    sq = np.repeat(sq, 2, axis=2)
                x1, x2, x3 = z[0], z[1], z[2]
                if keep_gauss:
                    Ze[..., i] = z
                # ---- the forward, with the variance at the start of the step
                L = np.maximum(B[i] + Y, L_MIN)
                hi = L > L_MAX
                if hi.any():
                    fx[0] += int(np.count_nonzero(hi))
                    L = np.minimum(L, L_MAX)
                me, ne = pow2_parts(L, YF + 1)                           # e = 2^(L/2) = me 2^(ne - TM)
                mq, nq = pow2_parts(L - cqs[s], YF)                      # q = 2^(L - CQ_s)
                g = rnd(r1 * x1 + r3 * x3 + ((mb[s] * sq) << np.int64(RF + GZF - MBF - SQF)), RF + GZF - GGF)
                g = sat(g, GGW, fx)
                eg = rnd_var(me * g, TM + GGF - XF - ne)                  # right shift by 6 - ne >= 4
                qs = nq + (XF - TM)
                qx = np.where(qs >= 0, mq << np.clip(qs, 0, QS_MAX), rnd_var(mq, np.maximum(-qs, 1)))
                Xo = X
                X = sat(X + eg - qx, XW, fx)
                # ---- Yh and the history
                Hh = sat(rnd(d[s] * G, DF), GW, fy)                      # |d| <= 1: no growth (d > 1 is clamped)
                Y = rnd(c1[s] * x1, CF + GZF - YF) + rnd(c2[s] * x2, CF + GZF - YF) + Hh.sum(axis=3)
                Y = sat(Y, YW, fy)
                inj = rnd(a[s] * x1[..., None], CF + GZF - YF)
                G = sat(Hh + inj, GW, fy)
                # ---- path statistics over the window (the lane's c10 .. c12)
                if track:
                    if win_of[i]:                                        # the window starts at X before the step
                        Mx, Mn, Xw = Xo.copy(), Xo.copy(), Xo.copy()
                        S = np.zeros_like(S)
                        St = np.zeros_like(St)
                    Mx = np.maximum(Mx, X)
                    Mn = np.minimum(Mn, X)
                    D, dsat = sat_mask(X - Xw, XW)
                    fD, fbig = pow2_f(D)
                    S = S + fD                                           # < 1024 * 2^32: no overflow in SSW bits
                    St = St | dsat | fbig                                # a fixing of this window was clamped
                if last_of[i]:
                    sw = inp.segs[s]
                    # ---- the key and the knock-out of every path (c12)
                    if track:
                        kMx, kMxs = sat_mask(Mx - Xw, XW)
                        kMn, kMns = sat_mask(Mn - Xw, XW)
                        kAr = (S << np.int64(XF - FF)) >> np.int64(sw.ms)
                        kAs = kAr > XMAX
                        kA = np.minimum(kAr, XMAX)
                        kv = (D, kMx, kMn, kA)[sw.key]
                        ks = (dsat, kMxs, kMns, kAs | St)[sw.key]
                        fp[0] += int(np.count_nonzero(ks))
                        kn = np.zeros(X.shape, dtype=bool)
                        if sw.up:
                            kn |= kMx >= bu[s]
                        if sw.dn:
                            kn |= kMn <= bd[s]
                    else:
                        kv, kn = X, np.zeros(X.shape, dtype=bool)
                    # ---- histogram of segment s, and nseg + s for the knocked paths
                    rel = (kv - x0[s]) >> (np.int64(XF) - sh[s])
                    bins = np.clip(rel, 0, NB - 1).reshape(-1)
                    if sw.key == KEY_AVG:                                # linear key: f is the key itself
                        f = np.maximum(kv, 0) >> np.int64(XF - FF)
                        big = np.zeros(kv.shape, dtype=bool)
                    else:
                        f, big = pow2_f(kv)
                    f, big, knf = f.reshape(-1), big.reshape(-1), kn.reshape(-1)
                    for slot, m_ in ((s, ~knf), (s + nseg, knf if inp.ki else None)):
                        if m_ is None or not m_.any():
                            continue
                        ff[0] += int(np.count_nonzero(big & m_))
                        cnt[slot] += np.bincount(bins[m_], minlength=NB)
                        s1[slot] += _exact_bin_sums(bins[m_], f[m_])
                    if keep_paths:
                        Xe[s], Ke[s], Ne[s] = X, kv, kn
            if keep_paths:
                paths_X.append(Xe.reshape(nseg, -1))
                paths_K.append(Ke.reshape(nseg, -1))
                paths_N.append(Ne.reshape(nseg, -1))
            if keep_gauss:
                gauss.append(Ze.reshape(3, -1, nstep))
            state = dict(X=X[-1].copy(), Y=Y[-1].copy(), G=G[-1].copy())
            if track:
                state.update(Mx=Mx[-1].copy(), Mn=Mn[-1].copy(), Xw=Xw[-1].copy(), S=S[-1].copy(), St=St[-1].copy())
        flags.y, flags.x, flags.f, flags.p = fy[0], fx[0], ff[0], fp[0]
        flags.overrun = int(overrun(cfg, nsteps, inp.nbatch))
        out = EngineOutput(cnt=np.cumsum(cnt, axis=1), s1=np.cumsum(s1, axis=1), status=2 | flags.status(),
                           cycles=solve_cycles(cfg, nsteps, inp.nbatch, inp.ki), flags=flags, state=state)
        if keep_paths:
            out.state["paths_X"] = np.concatenate(paths_X, axis=1)          # (nseg, npaths), path = (b, p, m)
            out.state["paths_key"] = np.concatenate(paths_K, axis=1)        # the key each path handed in
            out.state["paths_knocked"] = np.concatenate(paths_N, axis=1)
        if keep_gauss:
            out.state["xi"] = np.concatenate(gauss, axis=1)                 # (3, npaths, nstep), Q3.12
        return out


def _exact_bin_sums(bins: np.ndarray, f: np.ndarray) -> np.ndarray:
    """Integer sums of f per bin (np.bincount with weights would go through float64)."""
    order = np.argsort(bins, kind="stable")
    bs, fs = bins[order], f[order]
    out = np.zeros(NB, dtype=np.int64)
    if len(bs):
        starts = np.flatnonzero(np.r_[True, bs[1:] != bs[:-1]])
        sums = np.add.reduceat(fs, starts)
        out[bs[starts]] = sums
    return out


# ---- what the host sends: floats -> words --------------------------------
def to_fix(v: float, F: int, w: int, name: str = "") -> int:
    q = int(round(v * (1 << F)))
    hi = (1 << (w - 1)) - 1
    if not (-hi - 1 <= q <= hi):
        raise OverflowError(f"{name} = {v:.6g} does not fit Q{w - F}.{F}")
    return q


@dataclass
class PathSpec:
    """What one expiry's histogram receives, in the host's terms.

    stat     "fwd": F_T / F_w, the forward relative to the window's start (F_0, or with a window the
                    forward at the previous expiry: a forward-start option's return);
             "max", "min": the largest and smallest F / F_w over the window's dates (its start and
                    every step's end): lookbacks and touches;
             "avg": the arithmetic average of F / F_w over the window's steps (Asian fixings).
    window   a new window starts at the previous expiry (this segment's start) instead of carrying on.
    up, down knock-out barriers, as ratios to F_w, on the same dates; paths that reach one go to the
             knocked-path histogram (EngineInput.ki) or are left out."""
    stat: str = "fwd"
    window: bool = False
    up: Optional[float] = None
    down: Optional[float] = None


@dataclass
class HostPlan:
    """Everything the host derives from (schedule, parameters) besides the words."""
    sch: Schedule
    var_y: np.ndarray           # Var Yh at t_0..t_n for the quantised coefficients (log2 units)
    soe_err: float
    width: np.ndarray           # bin width per segment, in key units (log2 units, or linear for "avg")
    x0: np.ndarray              # lower histogram edge per segment, key units (as quantised)
    total_var: np.ndarray       # int xi0 dt to each expiry
    key: np.ndarray = None      # per segment: KEY_FWD .. KEY_AVG
    wstart: np.ndarray = None   # per segment: the segment whose start began its window
    nfix: np.ndarray = None     # per segment: steps from the window's start to its end (Asian fixings)
    ms: np.ndarray = None       # per segment: Asian scale, key = 2^-ms S
    win_var: np.ndarray = None  # per segment: int xi0 dt over its window
    ki: bool = False            # knocked paths in the histograms nseg .. 2 nseg - 1

    def edges(self, s: int) -> np.ndarray:
        """The edges j = 1 .. NB-1 of segment s's histograms as ratios to F_w (strikes, barriers)."""
        k = self.x0[s] + np.arange(1, NB) * self.width[s]
        if self.key is not None and self.key[s] == KEY_AVG:
            return k * 2.0 ** int(self.ms[s]) / float(self.nfix[s])
        return 2.0 ** k

    def f_scale(self, s: int) -> float:
        """Sums of f (units 2^-FF) -> sums of the statistic as a ratio to F_w."""
        sc = 1.0 / float(1 << FF)
        if self.key is not None and self.key[s] == KEY_AVG:
            sc *= 2.0 ** int(self.ms[s]) / float(self.nfix[s])
        return sc


def hist_range(total_var: float, sd_lo: float = 9.0, sd_hi: float = 6.0):
    """(sh, x0) for an expiry with total variance w: 256 bins of width 2^-sh
    covering at least [-sd_lo, +sd_hi] standard deviations of X around its
    mean -w/2 (in log2 units); the left side is longer because rho < 0 makes
    the left tail the heavy one."""
    sd = math.sqrt(max(total_var, 1e-12)) / LN2
    span = (sd_lo + sd_hi) * sd
    sh = int(math.floor(math.log2(NB / span)))
    sh = max(0, min(15, sh))
    width = 2.0 ** -sh
    centre = -0.5 * total_var / LN2
    lo = centre - sd_lo * sd
    # the grid of edges is x0 + j width; put x0 on a multiple of the width below lo
    x0 = math.floor(lo / width) * width
    if x0 + NB * width < centre + sd_hi * sd:          # power-of-two width: keep both ends covered
        x0 = centre - 0.5 * NB * width
        x0 = math.floor(x0 / width) * width
    return sh, max(x0, -float(1 << (XW - XF - 1)))      # X itself never goes below -32


def make_words(sch: Schedule, p: RbParams, cfg: RbConfig, nbatch: int, seed: int = 0x1234ABCD,
               anti: bool = True, hist=None, lev: float = 1.0, path=None, ki: bool = False) -> (EngineInput, HostPlan):
    """The engine's words for a schedule and a parameter set.

    The compensator in B_i uses the variance of the scheme the engine runs -
    from the rounded coefficients it is sent - so E[V] = xi0 holds for the
    engine's own arithmetic, not only for the continuous model.  Likewise
    N_s is the variance of g ln 2 for the rounded r1, r3, m_s: every step's
    increment of ln F has variance V h for the words actually sent.
    lev: factor on the leverage term (1: rb_float's scheme, 0: the
    left-point step).  hist: optional list of (sh, x0 in key units) per
    segment.  path: optional list of PathSpec per segment (what each
    histogram receives); ki: knocked paths into a second set of histograms."""
    if sch.nseg > NSEG_MAX or sch.nstep > NSTEP_MAX or max(sch.nsteps) > SEG_STEPS_MAX:
        raise ValueError(f"schedule too long for the engine: at most {NSEG_MAX} expiries, {NSTEP_MAX} steps, "
                         f"{SEG_STEPS_MAX} in one expiry")
    co = scheme_coefs(sch, p.H, cfg.NF, lg=p.lg)
    k = p.eta / LN2
    c1 = [to_fix(k * v, CF, CW, "c1") for v in co.c1]
    c2 = [to_fix(k * v, CF, CW, "c2") for v in co.c2]
    dq = [[to_fix(v, DF, CW, "d") for v in row] for row in co.d]
    aq = [[to_fix(k * v, CF, CW, "a") for v in row] for row in co.a]
    # variance of Yh for the rounded words
    f = float(1 << CF)
    var = scheme_variance(sch, np.array(c1) / f, np.array(c2) / f, np.array(dq) / float(1 << DF), np.array(aq) / f)
    r1 = to_fix(p.rho / LN2, RF, RW, "r1")
    r3 = to_fix(math.sqrt(max(1.0 - p.rho * p.rho, 0.0)) / LN2, RF, RW, "r3")
    beta = lev * leverage_beta(sch.h, p.H, p.eta)
    mb = [to_fix(p.rho * b / LN2, MBF, MBW, "m") for b in beta]
    rf = float(1 << RF)
    nrm = np.array([LN2 ** 2 * ((r1 / rf) ** 2 + (r3 / rf) ** 2 + 2.0 * (m / float(1 << MBF)) ** 2) for m in mb])
    cqs = [to_fix(math.log2(2.0 * LN2) - math.log2(n), YF, CQSW, "CQ_s") for n in nrm]
    xi = xi0_cells(sch, p.xi0)
    hs = sch.step_h
    Bf = np.log2(xi * hs) - np.log2(nrm[sch.step_seg]) - 0.5 * LN2 * var[:-1]
    B = [to_fix(v, YF, BW, "B") for v in Bf]
    tv = np.cumsum(np.bincount(sch.step_seg, weights=xi * hs, minlength=sch.nseg))
    pw = path_words(sch, path, tv)
    if ki and sch.nseg > NSEG_MAX // 2:
        raise ValueError(f"knocked-path histograms: at most {NSEG_MAX // 2} expiries in a solve")
    segs, widths, x0s = [], [], []
    for s in range(sch.nseg):
        w = pw[s]
        sh, x0 = hist[s] if hist is not None else path_hist_range(w["key"], w["win_var"], w["nfix"], w["ms"])
        x0q = to_fix(x0, X0F, 32, "x0")
        segs.append(SegWords(nsteps=sch.nsteps[s], sh=sh, x0=x0q, c1=c1[s], c2=c2[s], d=dq[s], a=aq[s],
                             mb=mb[s], cqs=cqs[s], key=w["key"], win=w["win"], up=w["up"], dn=w["dn"],
                             bu=w["bu"], bd=w["bd"], ms=w["ms"]))
        widths.append(2.0 ** -sh)
        x0s.append(x0q / float(1 << X0F))
    inp = EngineInput(segs=segs, B=B, r1=r1, r3=r3, nbatch=nbatch, seed=seed, anti=anti, ki=ki)
    col = lambda name: np.array([w[name] for w in pw])
    return inp, HostPlan(sch=sch, var_y=var, soe_err=co.soe.max_rel_err, width=np.array(widths),
                         x0=np.array(x0s), total_var=tv, key=col("key"), wstart=col("wstart"), nfix=col("nfix"),
                         ms=col("ms"), win_var=col("win_var"), ki=ki)


def path_words(sch: Schedule, path, tv) -> list:
    """Per segment: the path words for PathSpecs (None: the forward at every expiry, no windows, no
    barriers - the European histograms), and what the host needs to read the histograms back."""
    if path is None:
        path = [PathSpec()] * sch.nseg
    if len(path) != sch.nseg:
        raise ValueError("one PathSpec per expiry")
    out = []
    ws = 0
    for s, ps in enumerate(path):
        if ps.stat not in KEYS:
            raise ValueError(f"unknown statistic {ps.stat!r} (one of {KEYS})")
        if ps.window and s > 0:
            ws = s
        nfix = int(sum(sch.nsteps[ws:s + 1]))
        key = KEYS.index(ps.stat)
        ms = int(math.ceil(math.log2(nfix))) if key == KEY_AVG else 0       # key = A nfix 2^-ms in (A/2, A]
        bar = []
        for lvl, name in ((ps.up, "up"), (ps.down, "down")):
            if lvl is not None and not lvl > 0.0:
                raise ValueError(f"the {name} barrier must be a positive ratio")
            bar.append(0 if lvl is None else to_fix(math.log2(lvl), X0F, 32, name + " barrier"))
        out.append(dict(key=key, win=bool(ps.window and s > 0), up=ps.up is not None, dn=ps.down is not None,
                        bu=bar[0], bd=bar[1], ms=ms, wstart=ws, nfix=nfix,
                        win_var=float(tv[s] - (tv[ws - 1] if ws > 0 else 0.0))))
    return out


def path_hist_range(key: int, win_var: float, nfix: int = 1, ms: int = 0):
    """(sh, x0) for a segment's key: 256 bins over the bulk of its values (the window's total variance
    w sets the scale), as hist_range does for the forward.  The running maximum is at least 0 and
    the minimum at most 0, with an atom there (paths that never rise, or fall, above the start):
    0 is put on an edge inside the range.  The Asian key is linear, A nfix 2^-ms with A near 1."""
    if key == KEY_FWD:
        return hist_range(win_var)
    sd = math.sqrt(max(win_var, 1e-12)) / LN2
    if key in (KEY_MAX, KEY_MIN):
        span = 9.0 * sd
        sh = max(0, min(15, int(math.floor(math.log2((NB - 4) / span)))))
        w = 2.0 ** -sh
        return sh, (-2.0 * w if key == KEY_MAX else -(NB - 3) * w)
    sa = math.sqrt(max(win_var, 1e-12) / 3.0)                  # sd of ln A for an average over the window
    scale = nfix * 2.0 ** -ms
    lo, hi = math.exp(-8.0 * sa) * scale, math.exp(7.0 * sa) * scale
    sh = max(0, min(15, int(math.floor(math.log2((NB - 4) / (hi - lo))))))
    w = 2.0 ** -sh
    return sh, math.floor(lo / w) * w - 2.0 * w


# ---- what the host reads back: words -> prices ---------------------------
def edge_prices(out: EngineOutput, plan: HostPlan, s: int):
    """(k, put) at the exact edges j = 1..NB-1 of expiry s, k = ln(K/F_0)."""
    n = float(out.cnt[s, -1])
    j = np.arange(1, NB)
    k2 = plan.x0[s] + j * plan.width[s]                  # log2 units
    put = (out.cnt[s, j - 1] - 2.0 ** -k2 * out.s1[s, j - 1] / float(1 << FF)) / n
    return k2 * LN2, put


def mean_forward(out: EngineOutput, s: int) -> float:
    """E[F_T / F_0] of the simulated paths (1 for a martingale)."""
    return float(out.s1[s, -1]) / float(1 << FF) / float(out.cnt[s, -1])


if __name__ == "__main__":
    # tables and random numbers
    p = icdf_probs()
    z = ICDF / float(1 << GZF)
    var = float((p * z * z).sum())
    k4 = float((p * z ** 4).sum())
    e2 = float((p * np.cosh(2.0 * z)).sum()) / math.exp(2.0) - 1.0
    print(f"Gaussian table: {NOCT} octaves x {1 << CB} cells, sum p = {p.sum():.9f}, E[Z^2] - 1 = {var - 1:+.1e}, "
          f"E[Z^4] - 3 = {k4 - 3:+.1e}, E[exp(2Z)] / e^2 - 1 = {e2:+.1e}, max |Z| = {z.max():.3f}")
    ok = abs(p.sum() - 1.0) < 1e-12 and abs(var - 1.0) < 2e-5 and abs(e2) < 1e-4
    kk = np.arange(1 << PB)
    rel = POW2 / (2.0 ** ((kk + 0.5) / (1 << PB)) * (1 << TM)) - 1.0
    print(f"2^x table: {1 << PB} entries, max relative rounding {np.abs(rel).max():.1e}")
    ok &= np.abs(rel).max() < 1e-5
    # the vectorised generator bank against the scalar generator
    sd = [seeds(0xDEADBEEF, g) for g in range(5)]
    bank = Taus88Bank(sd)
    got = bank.draw(20000)
    ref = np.array([[Taus88(*s).next() for _ in range(1)] for s in sd])
    gens = [Taus88(*s) for s in sd]
    ref = np.array([[g.next() for _ in range(20000)] for g in gens], dtype=np.uint32)
    print(f"taus88 bank: {got.size} draws, {'identical to' if np.array_equal(got, ref) else 'DIFFERENT FROM'} "
          f"the scalar generator")
    ok &= np.array_equal(got, ref)
    xs = gauss_vec(got.reshape(-1))
    xs_ref = np.array([gauss_scalar(int(v)) for v in got.reshape(-1)[:20000]])
    ok &= np.array_equal(xs[:20000], xs_ref)
    zz = xs / float(1 << GZF)
    print(f"Gaussians from the bank: mean {zz.mean():+.4f}, var {zz.var():.4f} ({zz.size} draws); "
          f"vectorised and scalar mapping {'agree' if np.array_equal(xs[:20000], xs_ref) else 'DISAGREE'}")
    ok &= abs(zz.mean()) < 0.02 and abs(zz.var() - 1.0) < 0.03
    print("PASS" if ok else "FAIL")
    raise SystemExit(0 if ok else 1)
