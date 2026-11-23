#!/usr/bin/env python3
"""Test vectors for the floating-point unit (rtl/soc/fpu.v), the expected results from this computer's own IEEE 754
arithmetic (numpy and Python: binary64, round to nearest even), as RISC-V defines the conversions to integers
(toward zero, saturating, NaN to the largest).

    python3 tb/soc/fpu_vectors.py --out build/soc/fpu_vectors.txt [--n 4000]

One vector a line, in hex: operation, A (64 bits), B (64 bits), the expected result (64 bits), and how to compare
it (0: every bit, 1: NaN is all that is expected, 2: the low 32 bits, 3: the low 32 bits, a float NaN expected).
"""
import argparse
import math
import random
import struct

import numpy as np

ADD, SUB, MUL, DIV, SQRT, CMP, I2D, U2D, L2D, UL2D, D2I, D2U, D2L, D2UL, S2D, D2S = range(16)
NAMES = ["add", "sub", "mul", "div", "sqrt", "compare", "int32 to double", "uint32 to double",
         "int64 to double", "uint64 to double", "double to int32", "double to uint32", "double to int64",
         "double to uint64", "float to double", "double to float"]
M64 = (1 << 64) - 1


def bits(x: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def dbl(b: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", b & M64))[0]


def fbits(x) -> int:
    return struct.unpack("<I", struct.pack("<f", x))[0]


SPECIAL = [0x0, 0x8000000000000000, 0x7FF0000000000000, 0xFFF0000000000000, 0x7FF8000000000000,
           0x7FF4000000000000, 0x1, 0x8000000000000001, 0x000FFFFFFFFFFFFF, 0x0010000000000000,
           0x7FEFFFFFFFFFFFFF, 0xFFEFFFFFFFFFFFFF, bits(1.0), bits(-1.0), bits(2.0), bits(0.5), bits(3.0),
           bits(1.0 + 2 ** -52), bits(1.0 - 2 ** -53), bits(math.pi), bits(-math.e), bits(1e300), bits(1e-300),
           bits(2.0 ** 31), bits(-(2.0 ** 31)), bits(2.0 ** 32), bits(2.0 ** 63), bits(-(2.0 ** 63)),
           bits(2.0 ** 64), bits(-0.5), bits(-1.5), bits(4294967295.5), bits(2147483647.5), bits(-2147483648.5)]


def rand_double(rng: random.Random) -> int:
    r = rng.random()
    if r < 0.3:
        return rng.getrandbits(64)                               # any pattern: NaNs, infinities, subnormals
    if r < 0.4:
        return rng.choice(SPECIAL)
    if r < 0.5:                                                  # subnormals and the smallest normals
        return (rng.getrandbits(1) << 63) | (rng.randint(0, 2) << 52) | rng.getrandbits(52)
    sign = rng.getrandbits(1)
    exp = rng.randint(1023 - 60, 1023 + 60) if r < 0.9 else rng.randint(1, 2046)
    return (sign << 63) | (exp << 52) | rng.getrandbits(52)


def near(rng: random.Random, a: int) -> int:
    """A value close to a, of either sign: cancellation in add and sub, ties in compare."""
    k = rng.choice([0, 0, 1, 2, 3, 30, 52, 53, 54])
    d = rng.randint(-(1 << k), 1 << k) if k else 0
    b = (a & ~(1 << 63)) + d
    if not 0 <= b < (0x7FF << 52):
        b = a & ~(1 << 63)
    return b | ((rng.getrandbits(1) << 63) if rng.random() < 0.5 else (a & (1 << 63)))


def expect(op: int, a: int, b: int):
    """-> (result, how to compare)."""
    x, y = np.float64(dbl(a)), np.float64(dbl(b))
    with np.errstate(all="ignore"):
        if op in (ADD, SUB, MUL, DIV, SQRT):
            r = {ADD: x + y, SUB: x - y, MUL: x * y, DIV: x / y, SQRT: np.sqrt(x)}[op]
            return (0, 1) if np.isnan(r) else (bits(float(r)), 0)
    if op == CMP:
        xf, yf = float(x), float(y)
        un = math.isnan(xf) or math.isnan(yf)
        return (int(un) << 3 | int(not un and xf > yf) << 2 | int(not un and xf == yf) << 1
                | int(not un and xf < yf)), 2
    if op == I2D:
        v = b & 0xFFFFFFFF
        return bits(float(v - (1 << 32) if v >> 31 else v)), 0
    if op == U2D:
        return bits(float(b & 0xFFFFFFFF)), 0
    if op == L2D:
        return bits(float(b - (1 << 64) if b >> 63 else b)), 0
    if op == UL2D:
        return bits(float(b)), 0
    if op in (D2I, D2U, D2L, D2UL):
        width = 32 if op in (D2I, D2U) else 64
        signed = op in (D2I, D2L)
        lo, hi = (-(1 << (width - 1)), (1 << (width - 1)) - 1) if signed else (0, (1 << width) - 1)
        xf = float(x)
        if math.isnan(xf):
            v = hi
        elif math.isinf(xf):
            v = hi if xf > 0 else lo
        else:
            v = min(max(math.trunc(xf), lo), hi)
        return v & ((1 << width) - 1), (2 if width == 32 else 0)
    if op == S2D:
        f = struct.unpack("<f", struct.pack("<I", b & 0xFFFFFFFF))[0]
        return (0, 1) if math.isnan(f) else (bits(f), 0)
    if op == D2S:
        with np.errstate(all="ignore"):
            f = np.float32(x)
        return (0, 3) if np.isnan(f) else (fbits(f), 2)
    raise ValueError(op)


def vectors(n: int, seed: int = 1):
    rng = random.Random(seed)
    out = []
    for op in range(16):
        pairs = [(s, t) for s in SPECIAL for t in SPECIAL] if op in (ADD, SUB, MUL, DIV, CMP) else \
                [(s, s) for s in SPECIAL]
        for _ in range(n):
            a = rand_double(rng)
            if op in (ADD, SUB, CMP) and rng.random() < 0.4:
                b = near(rng, a)
            elif op in (I2D, U2D, L2D, UL2D):
                k = rng.choice([8, 16, 24, 31, 32, 53, 54, 60, 63, 64])
                b = rng.getrandbits(k) | (rng.getrandbits(64 - k) << k if rng.random() < 0.2 else 0)
                b = (-b & M64) if rng.random() < 0.3 else b
            elif op == S2D:
                b = rng.getrandbits(32)
            else:
                b = rand_double(rng)
            if op in (D2I, D2U, D2L, D2UL) and rng.random() < 0.5:       # mostly in range, around the edges
                w = 32 if op in (D2I, D2U) else 64
                a = bits(rng.choice([1, -1]) * rng.uniform(0, 2.0 ** rng.randint(0, w + 1)))
            pairs.append((a, b))
        for a, b in pairs:
            if op in (I2D, U2D, L2D, UL2D, S2D):                        # the integer (or float) is B; A unused
                a = 0
                if op == S2D:
                    b &= 0xFFFFFFFF
            r, how = expect(op, a, b)
            out.append((op, a, b, r, how))
    return out


NARROW_OUT = (8, 9, 12, 13, 14, 15)         # rtl/soc/fpu.v NARROW leaves these out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=4000)
    ap.add_argument("--narrow", action="store_true", help="the operations of the unit built NARROW (no 64-bit "
                    "integers, no single precision)")
    a = ap.parse_args()
    vs = vectors(a.n)
    if a.narrow:
        vs = [v for v in vs if v[0] not in NARROW_OUT]
    with open(a.out, "w") as f:
        for op, x, y, r, how in vs:
            f.write(f"{op:x} {x:016x} {y:016x} {r:016x} {how:x}\n")
    print(f"{len(vs)} vectors -> {a.out}")


if __name__ == "__main__":
    main()
