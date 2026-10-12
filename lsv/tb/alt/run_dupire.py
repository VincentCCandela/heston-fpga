#!/usr/bin/env python3
"""lsv/rtl/lsv_dupire.v against the integer model's Dupire unit (lsv_fixed.dupire), bit for bit.

    python3 lsv/tb/run_dupire.py [--profile fine|coarse]

The 11 October BTC surface's slices go in as the host sends them; several runs: the first interval (no lower
slice), inner ones at the start, middle and end of a segment, the last.
"""
from __future__ import annotations

import argparse
import os
import shutil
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


def lfw(a) -> int:
    return (tw(a[0], 27) << 10) | tw(a[1], 10)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--profile", default="fine")
    a = ap.parse_args()
    rom = fx.Rom.build(a.profile)
    g = rom.g
    surf = smiles.load(os.path.join(LSV, "data", "surface_btc_2026-10-11.json"))
    sl = surf.slices(g.x)
    sll = fx.SlicesLF.from_slices(sl)
    T = sl.T
    H = lfl.from_float_host
    runs = []
    for k, frac, n in ((0, 0.01, 0), (0, 0.6, 5), (1, 0.1, 0), (3, 0.5, 7), (6, 0.95, 40), (len(T) - 1, 0.3, 3)):
        Tlo = T[k - 1] if k else 0.0
        dt = (T[k] - Tlo) / 50.0
        a0 = H(frac * 0.5)
        da = H(dt / (T[k] - Tlo))
        invdT = H(1.0 / (T[k] - Tlo))
        aa = lfl.add(a0, lfl.mul(lfl.from_fix(I64(n), 0), da))
        want = fx.dupire(rom, sll, k, aa, invdT)
        runs.append((k, n, a0, da, invdT, want))
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    with open(os.path.join(build, "du_sl.hex"), "w") as f:
        for q, arr in enumerate((sl.W, sl.W1, sl.W2)):
            for k in range(16):
                for i in range(256):
                    w = lfl.host_word(H(arr[k][i])) if k < len(T) else 0
                    f.write(f"{((q << 12) | (k << 8) | i) << 32 | w:012x}\n")
    with open(os.path.join(build, "du_runs.hex"), "w") as f:
        for k, n, a0, da, invdT, _ in runs:
            w = (k << 122) | (n << 111) | (lfw(a0) << 74) | (lfw(da) << 37) | lfw(invdT)
            f.write(f"{w:033x}\n")
        for _ in range(16 - len(runs)):
            f.write("0" * 33 + "\n")
    shutil.copy(os.path.join(LSV, "rtl", "gen", f"lsv_grid_{a.profile}.hex"), os.path.join(build, "du_grid.hex"))
    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(ROOT, "rtl", "common", "delay_line.v"),
           os.path.join(LSV, "rtl", "lf_units.v"), os.path.join(LSV, "rtl", "alt", "lsv_dupire.v"),
           os.path.join(HERE, "alt", "tb_dupire.v")]
    simv = os.path.join(build, "tb_dupire.vvp")
    subprocess.run(["iverilog", "-g2012", "-I", os.path.join(LSV, "rtl", "gen"), "-o", simv, *src], check=True, cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    got = {}
    with open(os.path.join(build, "du_out.txt")) as f:
        for line in f:
            r, i, w = line.split()
            w = int(w, 16)
            got[(int(r), int(i))] = (sx(w >> 10, 27), sx(w & 0x3FF, 10))
    bad = 0
    for r, (k, n, *_ , want) in enumerate(runs):
        for i in range(256):
            if got.get((r, i)) != (int(want[0][i]), int(want[1][i])):
                if bad < 4:
                    print(f"  run {r} (interval {k}, step {n}) row {i}: got {got.get((r, i))} "
                          f"want {(int(want[0][i]), int(want[1][i]))}")
                bad += 1
    print(f"Dupire unit, {a.profile} grid, {len(runs)} runs: {len(runs) * 256 - bad}/{len(runs) * 256} rows equal "
          f"the model's")
    print("PASS" if bad == 0 else "FAIL")
    sys.exit(0 if bad == 0 else 1)


if __name__ == "__main__":
    main()
