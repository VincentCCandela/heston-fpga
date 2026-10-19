#!/usr/bin/env python3
"""lsv/rtl/lsv_vsolve.v against the integer model's v solve (Datapath.vsolve_T; --bwd: vsolve_B with the builder's
backward tables), bit for bit.

    python3 lsv/tb/run_vsolve.py [--seed 1] [--dt 0.001] [--bwd]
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
import lsv_builder as bl  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402

I64 = np.int64


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def table_words(tab):
    """The v solve's tables as the builder writes them: (tsel, j, data)."""
    out = []
    for j in range(32):
        out.append((0, j, (lfw(tab.al[0][j], tab.al[1][j]) << 37) | lfw(tab.be[0][j], tab.be[1][j])))
    for j in range(32):
        out.append((1, j, tw(tab.N0[j], 27)))
    for lev in range(5):
        for j in range(32):
            out.append((2 + lev, j, (tw(tab.KC[lev][j], 27) << 54) | (tw(tab.K1[lev][j], 27) << 27) |
                        tw(tab.K2[lev][j], 27)))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--dt", type=float, default=0.001)
    ap.add_argument("--profile", default="fine")
    ap.add_argument("--bwd", action="store_true")
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    rom = fx.Rom.build(a.profile)
    g = rom.g
    p = lf.SURFACES["surface_eth_2026-10-11.json"]
    X, V = np.meshgrid(g.x, g.v, indexing="ij")
    dens = np.exp(-0.5 * (X / 0.1) ** 2 - 0.5 * ((V - 0.3) / 0.2) ** 2)
    incr = 0.05 * dens * ((V - 0.3) / 0.2) + 1e-3 * rng.standard_normal(dens.shape) * dens
    R = np.floor(incr * 2.0 ** fx.DF + 0.5).astype(I64)
    b = bl.Builder(g)
    b.phase_v(bl.HostParams.from_model(p))
    tab = b.segment(bl.HostSegment.from_float(a.dt, lf.THETA_HV, 1, True), backward=a.bwd)
    dp = fx.Datapath(rom)
    want = dp.vsolve_B(R, tab) if a.bwd else dp.vsolve_T(R, tab)
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    with open(os.path.join(build, "vs_r.hex"), "w") as f:
        for i in range(g.NX):
            for j in range(g.NV):
                f.write(f"{tw(R[i, j], 42):011x}\n")
    with open(os.path.join(build, "vs_tbl.hex"), "w") as f:
        for ts, j, d in table_words(tab):
            f.write(f"{(ts << 86) | (j << 81) | d:023x}\n")
    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(ROOT, "rtl", "common", "delay_line.v"),
           os.path.join(LSV, "rtl", "lf_units.v"), os.path.join(LSV, "rtl", "lsv_vsolve.v"),
           os.path.join(HERE, "tb_vsolve.v")]
    simv = os.path.join(build, "tb_vsolve.vvp")
    subprocess.run(["iverilog", "-g2012", "-o", simv, "-P", f"tb_vsolve.BWD={int(a.bwd)}", *src], check=True,
                   cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    got = np.full_like(R, np.iinfo(np.int64).min)
    with open(os.path.join(build, "vs_out.txt")) as f:
        for line in f:
            k, v = line.split()
            k = int(k)
            if k < 8192:
                got[k // 32, k % 32] = sx(int(v, 16), 42)
    bad = np.argwhere(got != want)
    print(f"v solve{' (backward)' if a.bwd else ''}, dt = {a.dt}: {8192 - len(bad)}/8192 nodes equal the model's (model saturations {dp.sc.data})")
    for i, j in bad[:5]:
        print(f"  ({i}, {j}): got {got[i, j]} want {want[i, j]}")
    ok = len(bad) == 0
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
