"""Bit-accurate model of the particle-filter engine (rtl/pf/pf_engine.v).

Problem: track the Heston variance v_t from a stream of returns.

    y_k   = r_k / sqrt(dt_k)                     observation (annualised return)
    y_k  ~  N(0, v_k)                            likelihood
    dh    = [(kappa*theta - sigma^2/2)/v - kappa] dt + sigma/sqrt(v) dW,   h = ln v
            with dW correlated (rho) to the return shock y/sqrt(v)

State per particle: l = -(1/2) log2 v, so 2^l = 1/sqrt(v) and 2^(2l) = 1/v
come out of a table plus a shift - no divider, no logarithm in the loop.

Per observation the host supplies four words
    LY = log2( y^2 / (2 ln 2) )                                    Q8.24
    B  = c1 + c2*y,  c1 = -(kappa*theta - sigma^2/2) dt / (2 ln 2),
                     c2 = -sigma*rho*sqrt(dt) / (2 ln 2)           Q1.31
    C0 = kappa*dt / (2 ln 2)                                       l LSBs (2^-31)
    C3 = sigma*sqrt((1 - rho^2) dt) / (2 ln 2)                     Q0.32
and the update is

    weight      log2 w = l - 2^(LY + 2l)            (then minus the block maximum)
    propagate   l'     = l + C0 + B*2^(2l) + C3*2^l*zeta,   zeta ~ N(0,1)

Architecture: P processing elements, each with NPE particles, local
systematic resampling, and a ring exchange of M particles per step
(resampling with non-proportional allocation, Bolic/Djuric/Hong 2005).
Passes per observation, all PEs in lockstep:

    W1   log-weights, block maximum
    W2   weights, cumulative sums, moments
    R    resampling walk + propagation, written to the other buffer

Jumps (Bates).  A return that a jump produced says next to nothing about
the variance, but a filter that knows only the diffusion has to explain it
with variance and collapses onto its most extreme particles.  With jumps
enabled the weight is the two-component mixture

    w = 2^(lw - lwmax) + 2^(LJ - lwmax),     lwmax = max(block maximum, LJ)

where LJ = log2 of the jump component's likelihood relative to the
diffusive one, the same for every particle (the jump's own spread dwarfs
v*dt for bars of minutes); the host computes it per observation.  The
resampling walk then splits every particle's weight into its diffusive and
its jump share, so an offspring is drawn together with its branch at no
extra random numbers, and the jump branch propagates without the leverage
term: with (BJ, C3J) = (c1, sigma*sqrt(dt)/(2 ln 2)) in place of (B, C3).
With jumps off the filter is the Heston filter, bit for bit.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

import numpy as np
from scipy.stats import norm

# ---- formats ------------------------------------------------------------
LW_, LF_ = 36, 31          # state l                         Q5.31
EF = 24                    # exponent-domain fraction bits
PB = 11                    # pow2 table index bits
TM = 17                    # pow2 mantissa: [2^17, 2^18)
QW_ = 31                   # q = 2^(LY + 2l)                 Q7.24, saturating
W0F = 24                   # w0 = 2^(lw - lwmax)             Q1.24
GF = 17                    # group weight                    max PE in [2^17, 2^18)
ML = 12                    # l >> ML for the moment sums     Q5.19
SQS = 21                   # (l24^2) >> SQS                  Q10.17
ZF = 12                    # zeta                            Q3.12
UW = 16                    # bits of the systematic-resampling offset
LMIN = -2 << LF_           # clamp: v <= 16
LMAX = 8 << LF_            #        v >= 2^-16
MEAN_SH = 7                # mean  = (M1 << 7) / W           Q5.26
M2_SH = 5                  # m2    = (M2 << 5) / W           Q10.22

MASK32 = 0xFFFFFFFF


def pow2_table() -> np.ndarray:
    k = np.arange(1 << PB)
    t = np.rint(2.0 ** ((k + 0.5) / (1 << PB)) * (1 << TM)).astype(np.int64)
    return np.minimum(t, (1 << (TM + 1)) - 1)


def icdf_table() -> np.ndarray:
    """E[|Z|] over each (octave, sub-segment) cell, Q3.12, 16 octaves x 64 cells.

    t = (31-bit uniform)/2^31, |Z| = Phi^-1(1 - t/2).  Octave k < 15 is
    t in [2^-(k+1), 2^-k); octave 15 lumps everything below 2^-15.
    """
    tab = np.zeros(1024, dtype=np.int64)

    def seg_integral(a, b):          # integral of Phi^-1(1 - t/2) dt over [a, b]
        pa, pb = 1.0 - a / 2.0, 1.0 - b / 2.0
        return 2.0 * (norm.pdf(norm.ppf(pb)) - norm.pdf(norm.ppf(pa)))

    for k in range(16):
        for s in range(64):
            if k < 15:
                a = 2.0 ** -(k + 1) * (1.0 + s / 64.0)
                b = 2.0 ** -(k + 1) * (1.0 + (s + 1) / 64.0)
                m = seg_integral(a, b) / (b - a)
            else:
                # leading one at bit 15, or no leading one in the top 16 bits
                a1 = 2.0 ** -16 * (1.0 + s / 64.0); b1 = 2.0 ** -16 * (1.0 + (s + 1) / 64.0)
                a2 = 2.0 ** -16 * (s / 64.0);       b2 = 2.0 ** -16 * ((s + 1) / 64.0)
                i2 = seg_integral(max(a2, 1e-300), b2)
                m = (seg_integral(a1, b1) + i2) / ((b1 - a1) + (b2 - a2))
            tab[(k << 6) | s] = int(round(m * (1 << ZF)))
    return tab


POW2 = pow2_table()
ICDF = icdf_table()


class Taus88:
    """Tausworthe generator (L'Ecuyer 1996), 32 bits per step."""
    def __init__(self, s1: int, s2: int, s3: int):
        self.s1, self.s2, self.s3 = s1 & MASK32, s2 & MASK32, s3 & MASK32

    @staticmethod
    def seeds(seed: int, p: int) -> Tuple[int, int, int]:
        """Per-PE seeds; the OR keeps each word above its minimum."""
        k = p + 1
        s1 = ((seed ^ (0x9E3779B9 * k)) & MASK32) | 0x00000100
        s2 = ((seed ^ (0x85EBCA6B * k)) & MASK32) | 0x00001000
        s3 = ((seed ^ (0xC2B2AE35 * k)) & MASK32) | 0x00010000
        return s1, s2, s3

    def block(self, n: int) -> np.ndarray:
        """n consecutive outputs as an int64 array."""
        return np.array([self.next() for _ in range(n)], dtype=np.int64)

    def next(self) -> int:
        s1, s2, s3 = self.s1, self.s2, self.s3
        s1 = (((s1 & 0xFFFFFFFE) << 12) & MASK32) ^ ((((s1 << 13) & MASK32) ^ s1) >> 19)
        s2 = (((s2 & 0xFFFFFFF8) << 4) & MASK32) ^ ((((s2 << 2) & MASK32) ^ s2) >> 25)
        s3 = (((s3 & 0xFFFFFFF0) << 17) & MASK32) ^ ((((s3 << 3) & MASK32) ^ s3) >> 11)
        self.s1, self.s2, self.s3 = s1, s2, s3
        return s1 ^ s2 ^ s3


def gauss_from_u32(u: int) -> int:
    """32 uniform bits -> zeta in Q3.12 (signed)."""
    sign = (u >> 31) & 1
    top = (u >> 15) & 0xFFFF                 # u[30:15]
    if top == 0:
        k = 15
        sub = (u >> 9) & 0x3F                # u[14:9]
    else:
        k = 16 - top.bit_length()            # leading zeros in the 16-bit field
        sub = (u >> (24 - k)) & 0x3F         # six bits below the leading one
    m = int(ICDF[(k << 6) | sub])
    return -m if sign else m


_BITLEN16 = np.array([int(i).bit_length() for i in range(1 << 16)], dtype=np.int64)


def gauss_vec(u: np.ndarray) -> np.ndarray:
    """Vectorised gauss_from_u32 (identical results)."""
    sign = (u >> 31) & 1
    top = (u >> 15) & 0xFFFF
    k = np.where(top == 0, 15, 16 - _BITLEN16[top])
    sub = np.where(top == 0, (u >> 9) & 0x3F, (u >> (24 - k)) & 0x3F)
    m = ICDF[(k << 6) | sub]
    return np.where(sign == 1, -m, m)


def pow2_split(x: int) -> Tuple[int, int]:
    """x with EF fraction bits -> (mantissa in [2^17, 2^18), exponent n); 2^x ~ m * 2^(n-17)."""
    n = x >> EF
    f = (x >> (EF - PB)) & ((1 << PB) - 1)
    return int(POW2[f]), n


def shift_sat(m: int, sh: int, width: int) -> int:
    """m * 2^sh as an unsigned `width`-bit word (floor for sh < 0, saturating)."""
    if sh >= 0:
        if sh >= width:
            return (1 << width) - 1
        v = m << sh
        return v if v < (1 << width) else (1 << width) - 1
    return m >> (-sh) if -sh < 64 else 0


# vectorised versions used by the model's inner loops ----------------------
def _pow2_split_vec(x: np.ndarray):
    n = x >> np.int64(EF)
    f = (x >> np.int64(EF - PB)) & np.int64((1 << PB) - 1)
    return POW2[f], n


def _shift_sat_vec(m: np.ndarray, sh: np.ndarray, width: int) -> np.ndarray:
    out = np.zeros_like(m)
    pos = sh >= 0
    big = pos & (sh >= 40)
    shl = np.where(pos & ~big, sh, 0)
    v = m << shl
    lim = np.int64((1 << width) - 1)
    out = np.where(pos, np.where(big | (v > lim), lim, v), 0)
    neg = ~pos
    shr = np.where(neg, np.minimum(-sh, 62), 0)
    out = np.where(neg, m >> shr, out)
    return out


@dataclass
class Obs:
    ly: int      # Q8.24 signed
    b: int       # Q1.31 signed
    c0: int      # l LSBs, signed 32-bit
    c3: int      # Q0.32 unsigned
    # jump words, used only when the engine runs with jumps on
    lj: int = 0  # Q8.24 signed : log2 of the jump likelihood relative to the diffusive weight
    bj: int = 0  # Q1.31 signed : B without the leverage term
    c3j: int = 0  # Q0.32       : C3 with the full variance noise


@dataclass
class PfConfig:
    P: int = 4            # processing elements
    LNP: int = 10         # log2(particles per PE)
    LNM: int = 7          # log2(particles exchanged per step); < LNP
    seed: int = 0x1234ABCD
    JUMPS: bool = False   # the build has the jump logic (rtl/pf/pf_engine.v, parameter JUMPS)

    @property
    def NPE(self) -> int:
        return 1 << self.LNP

    @property
    def M(self) -> int:
        return 1 << self.LNM


@dataclass
class PfOut:
    mean: int        # Q5.26 signed : posterior mean of l
    m2: int          # Q10.22       : posterior mean of l^2
    wsum: int        # sum of weights (diagnostic)


def sdiv_trunc(num: int, den: int) -> int:
    """Division truncating toward zero (what the sequential divider does)."""
    q = abs(num) // den
    return -q if num < 0 else q


class PfEngine:
    def __init__(self, cfg: PfConfig):
        self.cfg = cfg
        P, N = cfg.P, cfg.NPE
        self.rng = [Taus88(*Taus88.seeds(cfg.seed, p)) for p in range(P)]
        self.l = np.zeros((P, N), dtype=np.int64)        # logical particle sets (imports already in place)
        self.G = np.full(P, 1 << GF, dtype=np.int64)     # group weight of each PE's own particles
        self.Gimp = np.full(P, 1 << GF, dtype=np.int64)  # group weight of each PE's imported particles
        self.slow = False                                 # True: scalar reference path (same results)
        self.degenerate = 0                               # observations where every weight was zero
        self.cycles = 0                                   # clock cycles the hardware takes (see obs_cycles)
        self.jumps = False                                # MODE bit 0: use the jump words of the observations
        self.njump = 0                                    # offspring drawn on the jump branch (diagnostic)

    # ---- propagation arithmetic for one particle -------------------------
    @staticmethod
    def _propagate(l: int, zeta: int, ob: Obs, init: bool, jump: bool = False) -> int:
        b, c3 = (ob.bj, ob.c3j) if jump else (ob.b, ob.c3)
        g = (c3 * zeta) >> (32 + ZF - LF_)                      # Q?.31
        if init:
            d1 = 0
            d2 = g
        else:
            le = l >> (LF_ - EF)
            m1, n1 = pow2_split(le)
            m2, n2 = pow2_split(2 * le)
            d1 = (b * m2) >> (TM - n2)
            d2 = (g * m1) >> (TM - n1)
        ln = l + ob.c0 + d1 + d2
        return min(max(ln, LMIN), LMAX)

    @staticmethod
    def _propagate_vec(l: np.ndarray, zeta: np.ndarray, ob: Obs, jump=None) -> np.ndarray:
        """Vectorised _propagate (init = False); every product fits in int64.
        jump: boolean array, the offspring on the jump branch (None: none)."""
        if jump is None:
            b, c3 = np.int64(ob.b), np.int64(ob.c3)
        else:
            b = np.where(jump, np.int64(ob.bj), np.int64(ob.b))
            c3 = np.where(jump, np.int64(ob.c3j), np.int64(ob.c3))
        g = (c3 * zeta) >> np.int64(32 + ZF - LF_)
        le = l >> np.int64(LF_ - EF)
        m1, n1 = _pow2_split_vec(le)
        m2, n2 = _pow2_split_vec(2 * le)
        d1 = (b * m2) >> (np.int64(TM) - n2)
        d2 = (g * m1) >> (np.int64(TM) - n1)
        return np.clip(l + np.int64(ob.c0) + d1 + d2, LMIN, LMAX)

    def init(self, l0: int, s0: int):
        """Draw the prior: l = l0 + s0*zeta.  l0 in l LSBs (Q5.31), s0 Q0.32."""
        cfg = self.cfg
        ob = Obs(ly=0, b=0, c0=0, c3=s0)
        newl = np.zeros_like(self.l)
        for p in range(cfg.P):
            self.rng[p].next()                                   # the resampling offset draw (unused)
            for m in range(cfg.NPE):
                z = gauss_from_u32(self.rng[p].next())
                newl[p, m] = self._propagate(l0, z, ob, True)
        self._exchange(newl)
        self.G[:] = 1 << GF
        self.Gimp[:] = 1 << GF
        self.cycles = init_cycles(cfg)

    def _exchange(self, newl: np.ndarray):
        """PE p's first M outputs go to PE p+1's slots [0, M)."""
        M = self.cfg.M
        out = newl.copy()
        out[:, :M] = np.roll(newl[:, :M], 1, axis=0)
        self.l = out

    def step(self, ob: Obs) -> PfOut:
        cfg = self.cfg
        P, N, M = cfg.P, cfg.NPE, cfg.M
        l = self.l
        jon = self.jumps and cfg.JUMPS
        # ---- W1: log-weights and block maximum ---------------------------
        le = l >> np.int64(LF_ - EF)
        mq, nq = _pow2_split_vec(np.int64(ob.ly) + 2 * le)
        q = _shift_sat_vec(mq, nq + np.int64(EF - TM), QW_)
        lw = le - q
        lwmax = int(lw.max())
        # ---- jump component: one weight for all particles -----------------
        j0 = 0
        if jon:
            lwmax = max(lwmax, ob.lj)
            mj, nj = pow2_split(ob.lj - lwmax)
            j0 = shift_sat(mj, nj + W0F - TM, W0F + 2)
        jg = (np.int64(j0) * self.G) >> np.int64(GF)          # jump share of an own particle's weight
        jgimp = (np.int64(j0) * self.Gimp) >> np.int64(GF)    # ... of an imported particle's
        # ---- W2: weights, cumulative sums, moments -----------------------
        mw, nw = _pow2_split_vec(lw - np.int64(lwmax))
        w0 = _shift_sat_vec(mw, nw + np.int64(W0F - TM), W0F + 2) + np.int64(j0)
        gsel = np.repeat(self.G[:, None], N, axis=1)
        gsel[:, :M] = self.Gimp[:, None]
        w = (w0 * gsel) >> np.int64(GF)
        c = np.cumsum(w, axis=1)
        S = c[:, -1].copy()
        l24 = l >> np.int64(ML)
        lsq = (l24 * l24) >> np.int64(SQS)
        m1 = sum(int(x) for x in (w * l24).sum(axis=1))
        m2 = sum(int(x) for x in (w * lsq).sum(axis=1))
        wsum = sum(int(x) for x in S)
        if wsum == 0:                      # every weight underflowed: report zero, keep going
            mean, m2q = 0, 0
            self.degenerate += 1
        else:
            mean = sdiv_trunc(m1 << MEAN_SH, wsum)
            m2q = (m2 << M2_SH) // wsum
        # ---- group weights for the next step -----------------------------
        smax = int(S.max())
        msb = smax.bit_length() - 1
        if smax == 0:
            Gn = np.full(P, 1 << GF, dtype=np.int64)
        else:
            Gn = (S >> np.int64(msb - GF)) if msb >= GF else (S << np.int64(GF - msb))
        # ---- R: systematic resampling + propagation ----------------------
        newl = np.zeros_like(l)
        jmax = 0                                         # furthest any element's walk has to go
        for p in range(P):
            u = self.rng[p].next() >> (32 - UW)
            # thresholds (m + U) * S and keys c_j * N, both scaled by 2^UW: at most 62 bits
            thr = (np.arange(N, dtype=np.int64) * np.int64(1 << UW) + np.int64(u)) * S[p]
            key = c[p] << np.int64(cfg.LNP + UW)
            # the last jg (or jgimp) of a particle's weight is its jump share: an
            # offspring whose threshold lands there takes the jump branch
            jshare = np.full(N, jg[p], dtype=np.int64)
            jshare[:M] = jgimp[p]
            jkey = (c[p] - jshare) << np.int64(cfg.LNP + UW)
            if self.slow:
                # two-pointer walk, one particle at a time: literally what the hardware does
                j = 0
                for m in range(N):
                    while key[j] < thr[m]:
                        j += 1
                    z = gauss_from_u32(self.rng[p].next())
                    jb = bool(thr[m] > jkey[j])
                    self.njump += jb
                    newl[p, m] = self._propagate(int(l[p, j]), z, ob, False, jb)
                jmax = max(jmax, j)
            else:
                anc = np.searchsorted(key, thr, side="left")
                z = gauss_vec(self.rng[p].block(N))
                jb = thr > jkey[anc]
                self.njump += int(np.count_nonzero(jb))
                newl[p] = self._propagate_vec(l[p, anc], z, ob, jb if jon else None)
                jmax = max(jmax, int(anc[-1]))
        self.cycles += obs_cycles(cfg, jmax, wsum == 0, jon)
        self._exchange(newl)
        self.Gimp = np.roll(Gn, 1)
        self.G = Gn
        return PfOut(mean=mean, m2=m2q, wsum=wsum)


# ----------------------------------------------------------------------
# timing of rtl/pf/pf_engine.v (what its CYCLES register reports)
# ----------------------------------------------------------------------
DIV_CLOCKS = 81            # one 80-bit sequential division
JUMP_EXTRA = 6             # jump weight: table look-up and the multiplier's latency


def init_cycles(cfg: PfConfig) -> int:
    """Prior draw: one pass that emits a particle every clock."""
    return cfg.NPE + 23


def obs_cycles(cfg: PfConfig, jmax: int, degenerate: bool, jumps: bool = False) -> int:
    """One observation.  W1 and W2 take NPE clocks each plus pipeline
    flushes, the reductions P clocks each.  The resampling walk either
    emits a particle or steps to the next cumulative sum every clock, so it
    lasts NPE + jmax clocks, jmax being the last ancestor index of the
    slowest element - the one data-dependent term.  The two result divisions
    run in parallel with the walk and only matter for small NPE.  With jumps
    on, the jump weight and its P group shares cost P + JUMP_EXTRA clocks."""
    n, p = cfg.NPE, cfg.P
    walk = n + (0 if degenerate else jmax) + 21
    tail = walk if degenerate else max(walk, 2 * DIV_CLOCKS + 2)
    return 2 * n + 2 * p + 31 + tail + ((p + JUMP_EXTRA) if jumps else 0)


# ----------------------------------------------------------------------
# host-side helpers
# ----------------------------------------------------------------------
LN2X2 = 2.0 * np.log(2.0)


def to_l(v: float) -> int:
    """variance -> state word (Q5.31)."""
    return int(round(-0.5 * np.log2(v) * (1 << LF_)))


def l_to_v(mean_q: int) -> float:
    """posterior mean of l (Q5.26) -> the variance it corresponds to."""
    return float(2.0 ** (-2.0 * mean_q / (1 << 26)))


def jump_loglik(r: float, dt: float, theta: float, lam: float, mu: float, delta: float) -> float:
    """log2 of the jump component's likelihood in the units of the diffusive
    weight 2^lw = sqrt(2 pi dt) N(r; 0, v dt), per unit of prior odds:

        LJ = log2( pJ / (1 - pJ) * sqrt(2 pi dt) * N(r; mu, delta^2 + theta*dt) ),  pJ = 1 - exp(-lam dt)

    The jump component's variance uses the long-run variance theta in place
    of each particle's own: the difference is theta*dt against delta^2,
    nothing for bars of minutes."""
    pj = -np.expm1(-lam * dt)
    if pj <= 0.0:
        return -128.0
    s2 = delta * delta + theta * dt
    ln = np.log(pj) - np.log1p(-pj) + 0.5 * np.log(dt / s2) - 0.5 * (r - mu) ** 2 / s2
    return float(ln / np.log(2.0))


def make_obs(r: float, dt: float, kappa: float, theta: float, sigma: float, rho: float,
             jumps=None) -> Obs:
    """One return r over dt years -> the words the engine wants.
    jumps = (lam, mu, delta) also fills the three jump words."""
    y = r / np.sqrt(dt)
    yc = y * y / LN2X2
    ly = -128.0 if yc < 2.0 ** -127 else max(np.log2(yc), -128.0)
    ly_q = int(np.clip(np.rint(ly * (1 << EF)), -(1 << 31), (1 << 31) - 1))
    c1 = -(kappa * theta - 0.5 * sigma * sigma) * dt / LN2X2
    c2 = -sigma * rho * np.sqrt(dt) / LN2X2
    b_q = int(np.clip(np.rint((c1 + c2 * y) * (1 << 31)), -(1 << 31), (1 << 31) - 1))
    c0_q = int(np.rint(kappa * dt / LN2X2 * (1 << LF_)))
    c3_q = int(np.clip(np.rint(sigma * np.sqrt((1.0 - rho * rho) * dt) / LN2X2 * (1 << 32)), 0, (1 << 32) - 1))
    ob = Obs(ly=ly_q, b=b_q, c0=c0_q, c3=c3_q)
    if jumps is not None:
        lam, mu, delta = jumps
        lj = max(min(jump_loglik(r, dt, theta, lam, mu, delta), 127.0), -128.0)
        ob.lj = int(np.clip(np.rint(lj * (1 << EF)), -(1 << 31), (1 << 31) - 1))
        ob.bj = int(np.clip(np.rint(c1 * (1 << 31)), -(1 << 31), (1 << 31) - 1))
        ob.c3j = int(np.clip(np.rint(sigma * np.sqrt(dt) / LN2X2 * (1 << 32)), 0, (1 << 32) - 1))
    return ob


if __name__ == "__main__":
    # table sanity: the discretised Gaussian should have unit variance, the
    # pow2 table should be accurate to half a step
    p = np.zeros(1024)
    for k in range(16):
        p[(k << 6):(k << 6) + 64] = (2.0 ** -(k + 1) if k < 15 else 2.0 ** -15) / 64.0
    zz = ICDF / float(1 << ZF)
    print(f"ICDF table: sum p = {p.sum():.6f}, E|Z| = {(p * zz).sum():.5f} (exact {np.sqrt(2 / np.pi):.5f}), "
          f"E[Z^2] = {(p * zz * zz).sum():.5f}, max |Z| = {zz.max():.3f}")
    k = np.arange(1 << PB)
    rel = POW2 / (2.0 ** ((k + 0.5) / (1 << PB)) * (1 << TM)) - 1.0
    print(f"pow2 table: {1 << PB} entries, max rel. rounding error {np.abs(rel).max():.1e}, "
          f"cell half-width {np.log(2) / (1 << (PB + 1)):.1e}")
    g = Taus88(*Taus88.seeds(0x1234ABCD, 0))
    zs = np.array([gauss_from_u32(g.next()) for _ in range(200000)]) / float(1 << ZF)
    print(f"taus88 + ICDF, 200k draws: mean {zs.mean():+.4f}, var {zs.var():.4f}, "
          f"kurtosis {((zs - zs.mean()) ** 4).mean() / zs.var() ** 2:.3f}")
    assert abs((p * zz * zz).sum() - 1.0) < 1e-3 and np.abs(rel).max() < 1e-5, "table self-check failed"
    assert abs(zs.mean()) < 0.01 and abs(zs.var() - 1.0) < 0.02, "random number self-check failed"
