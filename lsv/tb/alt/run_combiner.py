#!/usr/bin/env python3
"""lsv/rtl/lsv_combiner.v against the integer model's combiner (Leverage.combine), bit for bit.

    python3 lsv/tb/run_combiner.py [--seed 1] [--lev 1] [--f 0.25]

The row sums come from a density with a v-dependent shape and empty far rows (the eps shrinkage matters there),
sigma^2 from the Dupire unit's model on the 11 October BTC surface, E two steps back from a perturbed density.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lfloat as lfl  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import smiles  # noqa: E402

I64 = np.int64


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def lf_of(w: int):
    return sx(w >> 10, 27), sx(w & 0x3FF, 10)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--lev", type=int, default=1)
    ap.add_argument("--f", type=float, default=0.25)
    ap.add_argument("--profile", default="fine")
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    rom = fx.Rom.build(a.profile)
    g = rom.g
    X, V = np.meshgrid(g.x, g.v, indexing="ij")

    def density(w):
        d = np.exp(-0.5 * (X / (w * np.sqrt(0.2 + V))) ** 2 - 0.5 * ((V - 0.25) / 0.2) ** 2)
        d[np.abs(X) > 1.2] = 0.0                                   # empty rows: E is the overall mean there
        return np.floor(d / d.sum() * 2.0 ** fx.DF + 0.5).astype(I64)

    m = density(0.1)
    dp = fx.Datapath(rom)
    S0, S1 = dp.row_sums(m)
    m_back = density(0.09)
    S0b, S1b = dp.row_sums(m_back)
    lev = fx.Leverage(rom, 0)
    _, Eb, _ = lev.combine(S0b, S1b, (np.full(g.NX, fx.ONE[0]), np.full(g.NX, fx.ONE[1])), [], fx.LF_ZERO,
                           fx.Sat())
    surf = smiles.load(os.path.join(LSV, "data", "surface_btc_2026-10-11.json"))
    sll = fx.SlicesLF.from_slices(surf.slices(g.x))
    sig2 = fx.dupire(rom, sll, 2, lfl.from_float_host(0.4), lfl.from_float_host(365.0))
    f = lfl.from_float_host(a.f) if a.f else fx.LF_ZERO
    sc = fx.Sat()
    if a.lev:
        co, E, _ = lev.combine(S0, S1, sig2, [Eb, Eb], f, sc)
    else:
        co = lev.unit()
        _, E, _ = lev.combine(S0, S1, sig2, [Eb, Eb], f, fx.Sat())

    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)

    def wr(name, vals, w):
        with open(os.path.join(build, name), "w") as fh:
            for v in vals:
                fh.write(f"{tw(v, w):0{(w + 3) // 4}x}\n")

    wr("cb_s0.hex", S0, 47)
    wr("cb_s1.hex", S1, 54)
    wr("cb_sg.hex", [lfw(sig2[0][i], sig2[1][i]) for i in range(g.NX)], 37)
    wr("cb_eb.hex", [lfw(Eb[0][i], Eb[1][i]) for i in range(g.NX)], 37)
    wr("cb_f.hex", [lfw(f[0], f[1])], 37)
    wr("cb_t0.hex", [int(S0.sum())], 56)
    wr("cb_t1.hex", [int(S1.sum())], 64)
    import shutil
    shutil.copy(os.path.join(LSV, "rtl", "gen", f"lsv_grid_{a.profile}.hex"), os.path.join(build, "cb_grid.hex"))
    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(ROOT, "rtl", "common", "delay_line.v"),
           os.path.join(LSV, "rtl", "lf_units.v"), os.path.join(LSV, "rtl", "alt", "lsv_combiner.v"),
           os.path.join(HERE, "alt", "tb_combiner.v")]
    simv = os.path.join(build, "tb_combiner.vvp")
    subprocess.run(["iverilog", "-g2012", "-I", os.path.join(LSV, "rtl", "gen"), "-o", simv, "-P",
                    f"tb_combiner.LEV={a.lev}", *src], check=True, cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    gotE, gotC, flag = {}, {}, None
    with open(os.path.join(build, "cb_out.txt")) as fh:
        for line in fh:
            q = line.split()
            if q[0] == "e":
                gotE[int(q[1])] = lf_of(int(q[2], 16))
            elif q[0] == "c":
                w = int(q[2], 16)
                gotC[int(q[1])] = [lf_of((w >> (37 * k)) & ((1 << 37) - 1)) for k in (3, 2, 1, 0)]
            elif q[0] == "flag":
                flag = int(q[1])
    bad_e = sum(1 for i in range(g.NX) if gotE.get(i) != (int(E[0][i]), int(E[1][i])))
    bad_c = 0
    for i in range(g.NX):
        want = [(int(c[0][i]), int(c[1][i])) for c in (co.lr, co.ll, co.gpL, co.gmL)]
        if gotC.get(i) != want:
            if bad_c < 3:
                print(f"  row {i}: got {gotC.get(i)} want {want}")
            bad_c += 1
    print(f"combiner (leverage {'on' if a.lev else 'off'}, f = {a.f}): E {g.NX - bad_e}/{g.NX}, coefficients "
          f"{g.NX - bad_c}/{g.NX} rows equal the model's; leverage flag {flag} (model {int(sc.lev > 0)})")
    ok = bad_e == 0 and bad_c == 0 and flag == int(sc.lev > 0)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
