"""The LSV engine's small floating-point format ("LF"), bit-exact, vectorised.

Leverage, local variance and the coefficients built from them span ten
orders of magnitude: L^2 from 1e-3 to 4096, the grid weights from a few
units in the wings to 6e5 at the money of the fine grid.  Fixed point cannot
carry them, so they travel as a 27-bit signed mantissa with an exponent:

    value = m * 2^e,   2^25 <= |m| < 2^26 when normalised,   zero: m = 0, e = EZ

The data (masses, increments) stay fixed point; a coefficient meets a datum
in prod(): an exact integer product, then one rounding.

Every operation here is defined by integer arithmetic only, so the RTL can
reproduce it bit for bit:
    norm      count the leading bits, shift to 26 significant bits rounding half up (a carry out of the
              rounding renormalises by one bit)
    mul       exact 52-bit mantissa product, then norm
    add       align both operands to the larger exponent with G_ADD guard bits (arithmetic shift right,
              i.e. floor; an operand more than MW + G_ADD positions below contributes nothing), add, norm
    div       floor(|a| 2^27 / |b|) (a restoring divider's quotient), signed, then norm
    sqrt      floor of the square root of the mantissa (exponent made even first) shifted up by 26, then norm
    to_fix    round half up to F fraction bits, saturated to W bits
Comparisons are exact through float64 (27-bit mantissas fit).

Arrays are numpy int64 pairs (m, e); scalars work the same way.
"""
from __future__ import annotations

import numpy as np

MW = 27                  # mantissa word, signed
MB = MW - 1              # significant bits of a normalised |m|: 2^(MB-1) <= |m| < 2^MB
G_ADD = 4                # guard bits of the adder's alignment
EZ = -512                # exponent of zero
EMAX = 255               # exponents beyond +-EMAX saturate (with a flag)
I64 = np.int64


class Flags:
    """Sticky flags of the LF operations (a model of the status register's bits)."""
    def __init__(self):
        self.div0 = 0        # division by zero
        self.exp = 0         # exponent out of range
        self.neg_sqrt = 0    # square root of a negative number


FLAGS = Flags()


def _a(x):
    return np.asarray(x, dtype=I64)


def bitlen(x):
    """Number of bits of x >= 0 (0 for 0), exact for int64."""
    y = _a(x).copy()
    n = np.zeros(y.shape, dtype=I64)
    for s in (32, 16, 8, 4, 2, 1):
        big = y >= (I64(1) << I64(s))
        n += np.where(big, s, 0)
        y = np.where(big, y >> I64(s), y)
    return n + (y > 0)


def rnd(x, s):
    """Round half up: floor(x / 2^s + 1/2) for s >= 0 (s may be an array)."""
    x = _a(x)
    s = _a(s)
    half = np.where(s > 0, I64(1) << np.maximum(s - 1, 0), 0)
    return (x + half) >> s


def norm(x, e):
    """(x, e) with |x| < 2^62 -> normalised LF (m, e')."""
    x = _a(x)
    e = _a(e)
    n = bitlen(np.abs(x))
    sh = n - MB
    m = np.where(sh > 0, rnd(x, np.maximum(sh, 0)), x << np.maximum(-sh, 0))
    e2 = e + sh
    carry = np.abs(m) >= (I64(1) << I64(MB))
    m = np.where(carry, m >> 1, m)
    e2 = e2 + carry
    zero = x == 0
    over = (~zero) & (np.abs(e2) > EMAX)
    if np.any(over):
        FLAGS.exp += int(np.count_nonzero(over))
        big = (~zero) & (e2 > EMAX)
        small = (~zero) & (e2 < -EMAX)
        m = np.where(big, np.where(m < 0, -((I64(1) << I64(MB)) - 1), (I64(1) << I64(MB)) - 1), m)
        e2 = np.where(big, EMAX, e2)
        m = np.where(small, 0, m)
        zero = zero | small
    return np.where(zero, 0, m), np.where(zero, EZ, e2)


def from_fix(x, F):
    """LF of the fixed-point x * 2^-F."""
    return norm(x, -_a(F))


def from_float(v):
    """LF nearest (half up) to the float64 v: the host's conversion."""
    v = np.asarray(v, dtype=np.float64)
    fr, ex = np.frexp(v)                       # v = fr 2^ex, 0.5 <= |fr| < 1
    m = np.floor(fr * float(1 << (MB + 8)) + 0.5).astype(I64)     # 34 bits, then normalise with rounding
    return norm(m, ex.astype(I64) - (MB + 8))


HMW = 24                 # the host's float word: 24-bit signed mantissa, 8-bit signed exponent (32 bits)


def from_float_host(v):
    """The host's 32-bit float word nearest (half up) to v, as LF: 23 significant bits (|m| in [2^22, 2^23)),
    which the engine widens to LF by appending three zero bits."""
    m, e = from_float(v)
    m, e = _a(m), _a(e)
    r = rnd(m, MB - (HMW - 1))                       # 26 -> 23 significant bits
    carry = np.abs(r) >= (I64(1) << I64(HMW - 1))
    r = np.where(carry, r >> 1, r)
    e2 = e + (MB - (HMW - 1)) + carry
    zero = r == 0
    m2 = np.where(zero, 0, r << I64(MB - (HMW - 1)))
    return m2, np.where(zero, EZ, e2 - (MB - (HMW - 1)))


def host_word(a):
    """(m, e) of an LF that from_float_host made -> the 32-bit word {mantissa[31:8], exponent[7:0]}."""
    m, e = a
    m = int(m) >> (MB - (HMW - 1))
    e = int(e) + (MB - (HMW - 1)) if int(m) != 0 else -128
    return ((m & 0xFFFFFF) << 8) | (e & 0xFF)


def from_host_word(w: int):
    """The engine's widening of a host float word to LF."""
    m = (w >> 8) & 0xFFFFFF
    if m & 0x800000:
        m -= 1 << 24
    e = w & 0xFF
    if e & 0x80:
        e -= 256
    if m == 0:
        return I64(0), I64(EZ)
    return I64(m << (MB - (HMW - 1))), I64(e - (MB - (HMW - 1)))


def to_float(a):
    m, e = a
    return np.asarray(m, dtype=np.float64) * np.exp2(np.asarray(e, dtype=np.float64))


def neg(a):
    m, e = a
    return -_a(m), _a(e)


def mul(a, b):
    (am, ae), (bm, be) = a, b
    return norm(_a(am) * _a(bm), _a(ae) + _a(be))


def scale2(a, k):
    """a * 2^k (exact; zero stays zero)."""
    m, e = a
    m = _a(m)
    return m, np.where(m == 0, EZ, _a(e) + k)


def add(a, b):
    (am, ae), (bm, be) = a, b
    am, ae, bm, be = _a(am), _a(ae), _a(bm), _a(be)
    E = np.maximum(ae, be)

    def align(m, e):
        s = E - e
        v = (m << I64(G_ADD)) >> np.minimum(s, 62)
        return np.where(s > MW + G_ADD, 0, v)

    return norm(align(am, ae) + align(bm, be), E - G_ADD)


def sub(a, b):
    return add(a, neg(b))


def div(a, b):
    (am, ae), (bm, be) = a, b
    am, ae, bm, be = _a(am), _a(ae), _a(bm), _a(be)
    zero_b = bm == 0
    if np.any(zero_b):
        FLAGS.div0 += int(np.count_nonzero(zero_b))
    q = (np.abs(am) << I64(MW)) // np.where(zero_b, 1, np.abs(bm))
    q = np.where((am < 0) ^ (bm < 0), -q, q)
    m, e = norm(q, ae - be - MW)
    top = (I64(1) << I64(MB)) - 1
    m = np.where(zero_b, np.where(am < 0, -top, top), m)
    e = np.where(zero_b, EMAX, e)
    return m, e


def isqrt(x):
    """Exact floor(sqrt(x)) for 0 <= x < 2^62."""
    x = _a(x)
    r = np.floor(np.sqrt(x.astype(np.float64))).astype(I64)
    for _ in range(2):
        r = np.where(r * r > x, r - 1, r)
        r = np.where((r + 1) * (r + 1) <= x, r + 1, r)
    return r


def sqrt(a):
    m, e = a
    m, e = _a(m), _a(e)
    if np.any(m < 0):
        FLAGS.neg_sqrt += int(np.count_nonzero(m < 0))
        m = np.maximum(m, 0)
    odd = (e & 1) != 0
    m2 = np.where(odd, m << 1, m)
    e2 = np.where(odd, e - 1, e)
    r = isqrt(m2 << I64(MB))
    return norm(r, (e2 - MB) // 2)


def to_fix(a, F, W):
    """round(value * 2^F) saturated to a signed W-bit word; returns (value, saturated mask)."""
    m, e = a
    m, e = _a(m), _a(e)
    s = e + F
    hi = (I64(1) << I64(W - 1)) - 1
    lo = -(I64(1) << I64(W - 1))
    left = np.clip(s, 0, 62 - MB)
    v = np.where(s >= 0, m << left, rnd(m, np.minimum(-s, 62)))
    over = (s > 62 - MB) & (m != 0)
    v = np.where(over, np.where(m < 0, lo, hi), v)
    sat = (v > hi) | (v < lo)
    return np.clip(v, lo, hi), sat


def lt(a, b):
    return to_float(a) < to_float(b)


def select(c, a, b):
    """Where c: a, else b."""
    c = np.asarray(c, dtype=bool)
    return np.where(c, _a(a[0]), _a(b[0])), np.where(c, _a(a[1]), _a(b[1]))


def maximum(a, b):
    return select(lt(a, b), b, a)


def minimum(a, b):
    return select(lt(b, a), b, a)


SPLIT = 22               # the exact products split a datum into hi * 2^SPLIT + lo (lo in [0, 2^SPLIT))


def mac(terms, s, ow: int = 63):
    """round(sum of c * d over the terms / 2^s), exactly: terms are (c, d) integer arrays with |c| < 2^27 and
    |d| < 2^47 (at most 8 terms); s >= 0 may be an array.  Saturated to ow bits; returns (value, saturated).
    This is a multiply-add of any width done once and rounded once, as the hardware's DSP chains do."""
    H = 0
    Lo = 0
    for c, d in terms:
        c = _a(c)
        d = _a(d)
        dh = d >> I64(SPLIT)
        dl = d - (dh << I64(SPLIT))
        H = H + c * dh
        Lo = Lo + c * dl
    H, Lo = _a(H), _a(Lo)
    s = _a(s)
    hi = (I64(1) << I64(ow - 1)) - 1
    lo = -(I64(1) << I64(ow - 1))
    ok = s >= SPLIT
    t = np.clip(s - SPLIT, 0, 63)
    # s = SPLIT + t:  floor((H 2^SPLIT + Lo + 2^(s-1)) / 2^s) = floor((H + 2^(t-1) + floor(Lo / 2^SPLIT)) / 2^t)
    v0 = H + ((Lo + (I64(1) << I64(SPLIT - 1))) >> I64(SPLIT))                       # t = 0
    v1 = (H + (I64(1) << np.maximum(t - 1, 0)) + (Lo >> I64(SPLIT))) >> np.minimum(t, 62)   # 1 <= t <= 62
    v = np.where(t == 0, v0, np.where(t >= 63, 0, v1))
    if np.any(~ok):                                   # a small shift: a large result, through Python integers
        HH, LL, S_, OK = np.broadcast_arrays(H, Lo, s, ok)
        vals = np.array(np.broadcast_to(v, HH.shape), dtype=object)
        for k in zip(*np.nonzero(~OK)) if HH.ndim else [()]:
            P = (int(HH[k]) << SPLIT) + int(LL[k])
            sk = int(S_[k])
            val = (P + (1 << (sk - 1))) >> sk if sk > 0 else P
            vals[k] = max(min(val, int(hi)), int(lo))
        v = vals.astype(I64)
    sat = (v >= hi) | (v <= lo)
    return np.clip(v, lo, hi), sat


def prod(c, d, dF, oF, ow: int = 63):
    """A coefficient c (LF) times a fixed-point datum d (dF fraction bits, |d| < 2^47): the exact product
    rounded half up to oF fraction bits, saturated to ow bits; returns (value, saturated mask)."""
    m, e = c
    s = -(_a(e) + oF - dF)                      # value * 2^oF = m d / 2^s
    pos = s < 0                                 # a left shift: the product grows; exact through Python integers
    if np.any(pos):
        m_, e_, d_ = np.broadcast_arrays(_a(m), _a(e), _a(d))
        out = np.zeros(m_.shape, dtype=I64)
        sat = np.zeros(m_.shape, dtype=bool)
        v0, s0 = mac([(m_, d_)], np.maximum(s, 0), ow)
        out[...] = v0
        sat[...] = s0
        hi = (1 << (ow - 1)) - 1
        for k in zip(*np.nonzero(np.broadcast_to(pos, m_.shape))) if m_.ndim else [()]:
            val = (int(m_[k]) * int(d_[k])) << int(-np.broadcast_to(s, m_.shape)[k])
            out[k] = max(min(val, hi), -hi - 1)
            sat[k] = val >= hi or val <= -hi - 1
        return out, sat
    return mac([(m, d)], s, ow)


def prod_wide(c, d, dF, oF, dW: int = 47, ow: int = 63):
    """prod() (kept for the callers that name the datum's width)."""
    return prod(c, d, dF, oF, ow)
