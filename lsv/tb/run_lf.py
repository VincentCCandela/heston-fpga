#!/usr/bin/env python3
"""The LF units (lsv/rtl/lf_units.v) against lsv/model/lfloat.py, bit for bit, on random operands.

    python3 lsv/tb/run_lf.py [--n 4096] [--seed 1]

Operands cover both signs, zero, exponents far apart and close, mantissas at
the ends of their range, values near the exponent limits, and data words up
to the full 47 bits of the products.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lfloat as lfl  # noqa: E402

PDW = 47                                                  # --pdw: the data width of lf_prod under test


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def rand_lf(rng, n, lo=-60, hi=60):
    m = rng.integers(1 << 25, 1 << 26, n)
    m = np.where(rng.random(n) < 0.5, -m, m)
    # ends of the mantissa range
    pick = rng.random(n)
    m = np.where(pick < 0.05, np.sign(m) * (1 << 25), m)
    m = np.where((pick >= 0.05) & (pick < 0.1), np.sign(m) * ((1 << 26) - 1), m)
    e = rng.integers(lo, hi, n)
    z = rng.random(n) < 0.04
    return np.where(z, 0, m).astype(np.int64), np.where(z, lfl.EZ, e).astype(np.int64)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, default=4096)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--pdw", type=int, default=47, help="lf_prod's data width (the design has 42, 46, 47, 56)")
    a = ap.parse_args()
    global PDW
    PDW = a.pdw
    rng = np.random.default_rng(a.seed)
    N = a.n
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)

    A = rand_lf(rng, N)
    B = rand_lf(rng, N)
    # exponents close together for a third of the pairs (the adder's cancellation), and near the limits
    close = rng.random(N) < 0.33
    B = (B[0], np.where(close & (B[0] != 0), A[1] + rng.integers(-3, 4, N), B[1]))
    edge = rng.random(N) < 0.05
    A = (A[0], np.where(edge & (A[0] != 0), rng.choice([-255, -254, 250, 255], N), A[1]))
    B = (B[0], np.where(edge & (B[0] != 0), rng.choice([-255, 254, 255, -250], N), B[1]))
    B = (B[0], np.clip(B[1], -512, 255))
    with open(os.path.join(build, "lf_ab.hex"), "w") as f:
        for k in range(N):
            w = (tw(A[0][k], 27) << 47) | (tw(A[1][k], 10) << 37) | (tw(B[0][k], 27) << 10) | tw(B[1][k], 10)
            f.write(f"{w:019x}\n")
    # norm: wide x, exponents near the limits too
    X = rng.integers(-(1 << 62), 1 << 62, N)
    nb = rng.integers(0, 63, N)
    X = X >> nb                                           # every bit length
    X = np.where(rng.random(N) < 0.03, 0, X)
    X = np.where(rng.random(N) < 0.02, -(1 << 62), X)
    Ex = rng.integers(-300, 300, N)
    with open(os.path.join(build, "lf_nx.hex"), "w") as f:
        for k in range(N):
            f.write(f"{(tw(X[k], 64) << 12) | tw(Ex[k], 12):019x}\n")
    # to_fix: F in -40..60, W = 28
    Fq = rng.integers(-40, 60, N)
    with open(os.path.join(build, "lf_tf.hex"), "w") as f:
        for k in range(N):
            f.write(f"{(tw(A[0][k], 27) << 20) | (tw(A[1][k], 10) << 10) | tw(Fq[k], 10):012x}\n")
    # prod: data up to 47 bits, shifts sb - e from very negative to very positive
    DB = min(PDW, 48)                                     # lfloat.prod's data: |d| < 2^47
    D = rng.integers(-(1 << (DB - 1)), 1 << (DB - 1), N) >> rng.integers(0, DB - 1, N)
    C = rand_lf(rng, N, -90, 30)
    SB = rng.integers(-60, 60, N)
    with open(os.path.join(build, "lf_pr.hex"), "w") as f:
        for k in range(N):
            w = (tw(C[0][k], 27) << (10 + PDW + 10)) | (tw(C[1][k], 10) << (PDW + 10)) | (tw(D[k], PDW) << 10) | \
                tw(SB[k], 10)
            f.write(f"{w:024x}\n")

    # expected
    exp = {}
    lfl.FLAGS.__init__()
    exp["mul"] = lfl.mul(A, B)
    exp["add"] = lfl.add(A, B)
    exp["div"] = lfl.div(A, B)
    Ap = (np.abs(A[0]), A[1])
    exp["sqrt"] = lfl.sqrt(A)
    exp["norm"] = lfl.norm(X, Ex)
    tf = [lfl.to_fix((A[0][k], A[1][k]), int(Fq[k]), 28) for k in range(N)]
    pr = lfl.prod(C, D, 0, 0) if False else None
    # prod with s = sb - e: lfloat.prod's s = -(e + oF - dF) -> choose dF - oF = sb
    prv, prs = lfl.prod(C, D, SB, np.zeros(N, dtype=np.int64))
    lt = lfl.lt(A, B)

    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(LSV, "rtl", "lf_units.v"),
           os.path.join(HERE, "tb_lf.v")]
    simv = os.path.join(build, "tb_lf.vvp")
    subprocess.run(["iverilog", "-g2012", "-o", simv, "-P", f"tb_lf.N={N}", "-P", f"tb_lf.PDW={PDW}", *src],
                   check=True, cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)

    got = {k: {} for k in ("mul", "add", "div", "sqrt", "norm", "tofix", "prod", "lt")}
    with open(os.path.join(build, "lf_out.txt")) as f:
        for line in f:
            p = line.split()
            got[p[0]][int(p[1])] = p[2:]
    bad = {}
    for op in ("mul", "add", "div", "sqrt", "norm"):
        m, e = exp[op]
        n = 0
        for k in range(N):
            gm, ge = sx(int(got[op][k][0], 16), 27), sx(int(got[op][k][1], 16), 10)
            if gm != int(m[k]) or ge != int(e[k]):
                if n < 3:
                    print(f"  {op} #{k}: got ({gm}, {ge}) want ({int(m[k])}, {int(e[k])})")
                n += 1
        bad[op] = n
    n = 0
    for k in range(N):
        gv = sx(int(got["tofix"][k][0], 16), 28)
        if gv != int(tf[k][0]):
            if n < 3:
                print(f"  tofix #{k}: got {gv} want {int(tf[k][0])} (m {A[0][k]} e {A[1][k]} F {Fq[k]})")
            n += 1
    bad["tofix"] = n
    n = 0
    for k in range(N):
        gv = sx(int(got["prod"][k][0], 16), 63)
        if gv != int(prv[k]) or int(got["prod"][k][1]) != int(prs[k]):
            if n < 3:
                print(f"  prod #{k}: got {gv} sat {got['prod'][k][1]} want {int(prv[k])} sat {int(prs[k])}")
            n += 1
    bad["prod"] = n
    bad["lt"] = sum(int(got["lt"][k][0]) != int(lt[k]) for k in range(N))
    ok = all(v == 0 for v in bad.values())
    print(f"LF units, {N} random operations each: " + "  ".join(f"{k} {'ok' if v == 0 else f'{v} wrong'}"
                                                             for k, v in bad.items()))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
