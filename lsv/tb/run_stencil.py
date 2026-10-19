#!/usr/bin/env python3
"""lsv/rtl/lsv_stencil.v against the integer model's explicit operator (Datapath.explicit_T; --bwd: the backward
march's, explicit_B), bit for bit.

    python3 lsv/tb/run_stencil.py [--seed 1] [--profile fine|coarse] [--dt 0.001] [--bwd]

The field is a smooth density with noise on top (both signs: increments are
fed through the same operator), the leverage spans three decades with a
spike, the segment's tables come from the builder model.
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
import lsv_builder as bl  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--profile", default="fine")
    ap.add_argument("--dt", type=float, default=0.001)
    ap.add_argument("--bwd", action="store_true", help="the backward operator (difference form)")
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    rom = fx.Rom.build(a.profile)
    g = rom.g
    p = lf.SURFACES["surface_eth_2026-10-11.json"]
    # the field
    X, V = np.meshgrid(g.x, g.v, indexing="ij")
    dens = np.exp(-0.5 * (X / 0.15) ** 2 - 0.5 * ((V - 0.3) / 0.2) ** 2)
    dens /= dens.sum()
    field = dens + 1e-4 * rng.standard_normal(dens.shape) * dens.max()
    field[rng.random(field.shape) < 0.01] *= -3.0                  # some negative values too
    if a.bwd:                                                      # a value: a put's payoff, smoothed, and noise
        field = (np.maximum(1.02 - np.exp(X), 0.0) * (1.0 + 0.2 * V / (1.0 + V)) + 0.01 * dens / dens.max()
                 + 1e-6 * rng.standard_normal(dens.shape)) / 16.0
    A = np.floor(field * 2.0 ** fx.DF + 0.5).astype(np.int64)
    # the leverage: three decades, a spike
    lam = np.exp(rng.normal(0.0, 1.0, g.NX))
    lam[100] = 400.0
    lam[101] = 0.002
    co = fx.Leverage(rom, 0).coefficients(fx.LF(lam))
    # a segment's tables
    b = bl.Builder(g)
    b.phase_v(bl.HostParams.from_model(p))
    hs = bl.HostSegment.from_float(a.dt, lf.THETA_HV, 1, True)
    tab = b.segment(hs, backward=a.bwd)
    dp = fx.Datapath(rom)
    want = dp.explicit_B(A, co, tab) if a.bwd else dp.explicit_T(A, co, tab)

    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    with open(os.path.join(build, "st_a.hex"), "w") as f:
        for i in range(g.NX):
            for j in range(g.NV):
                f.write(f"{tw(A[i, j], 42):011x}\n")
    with open(os.path.join(build, "st_row.hex"), "w") as f:
        for i in range(g.NX):
            w = 0
            for c in (co.lr, co.ll, co.gpL, co.gmL):
                w = (w << 37) | lfw(c[0][i], c[1][i])
            f.write(f"{w:037x}\n")
    with open(os.path.join(build, "st_col.hex"), "w") as f:
        for j in range(g.NV):
            w = lfw(tab.vdt[0][j], tab.vdt[1][j])
            for c in (tab.Ec, tab.Ea, tab.Kp, tab.Km):
                w = (w << 27) | tw(c[j], 27)
            f.write(f"{w:037x}\n")
    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(ROOT, "rtl", "common", "delay_line.v"),
           os.path.join(LSV, "rtl", "lf_units.v"), os.path.join(LSV, "rtl", "lsv_stencil.v"),
           os.path.join(HERE, "tb_stencil.v")]
    simv = os.path.join(build, "tb_stencil.vvp")
    subprocess.run(["iverilog", "-g2012", "-o", simv, "-P", f"tb_stencil.E={tab.e}", "-P",
                    f"tb_stencil.BWD={int(a.bwd)}", *src], check=True, cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    got = np.full((g.NX, g.NV), np.iinfo(np.int64).min, dtype=np.int64)
    nsat = None
    with open(os.path.join(build, "st_out.txt")) as f:
        for line in f:
            p_ = line.split()
            if p_[0] == "sat":
                nsat = int(p_[1])
                continue
            got[int(p_[0]), int(p_[1])] = sx(int(p_[2], 16), 42)
    bad = np.argwhere(got != want)
    print(f"stencil{' (backward)' if a.bwd else ''}, {a.profile} grid, dt = {a.dt}, block exponent {tab.e}: "
          f"{g.NX * g.NV - len(bad)} of "
          f"{g.NX * g.NV} nodes equal the model's; saturations {nsat} (model {dp.sc.data})")
    for i, j in bad[:5]:
        print(f"  node ({i}, {j}): got {got[i, j]} want {want[i, j]}")
    ok = len(bad) == 0
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
