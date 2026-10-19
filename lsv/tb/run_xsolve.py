#!/usr/bin/env python3
"""lsv/rtl/lsv_xsolve.v (elimination and substitution) against the integer model's x solve, bit for bit (--bwd:
the backward march's node system, Datapath.factors_B / xsolve_B).

    python3 lsv/tb/run_xsolve.py [--seed 1] [--profile fine|coarse] [--dt 0.001] [--bwd]

Checks the elimination's f' and cq for every node and the solution z.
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

I64 = np.int64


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
    ap.add_argument("--bwd", action="store_true")
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    rom = fx.Rom.build(a.profile)
    g = rom.g
    p = lf.SURFACES["surface_eth_2026-10-11.json"]
    X, V = np.meshgrid(g.x, g.v, indexing="ij")
    dens = np.exp(-0.5 * (X / 0.1) ** 2 - 0.5 * ((V - 0.3) / 0.2) ** 2)
    incr = 0.05 * dens * (X / 0.1) + 1e-3 * rng.standard_normal(dens.shape) * dens
    R = np.floor(incr * 2.0 ** fx.DF + 0.5).astype(I64)
    lam = np.exp(rng.normal(0.0, 1.0, g.NX))
    lam[100] = 400.0
    lam[101] = 0.002
    co = fx.Leverage(rom, 0).coefficients(fx.LF(lam))
    b = bl.Builder(g)
    b.phase_v(bl.HostParams.from_model(p))
    tab = b.segment(bl.HostSegment.from_float(a.dt, lf.THETA_HV, 1, True))
    dp = fx.Datapath(rom)
    fac = dp.factors_B(co, tab) if a.bwd else dp.factors(co, tab)
    # the model's f' and cq (repeat the elimination of xsolve_T / xsolve_B to keep F)
    av, bv, P, BP, CQ = fac
    if a.bwd:
        rhs = fx.sat_w(R, fx.XW, fx.Sat())
    else:
        t1, _ = lfl.prod(av, R, fx.DF, fx.DF + fx.GUARD)
        rn = np.zeros_like(R)
        rn[:-1] = R[1:]
        t2, _ = lfl.prod(bv, rn, fx.DF, fx.DF + fx.GUARD)
        rhs = fx.sat_w(fx.rnd(t1 - t2, fx.GUARD), fx.XW, fx.Sat())
    Fm = np.zeros_like(R)
    fi = np.zeros(g.NV, dtype=I64)
    for m in range(g.NX - 1, -1, -1):
        u1, _ = lfl.prod(fx.lf_take(P, m), rhs[m], fx.DF, fx.DF + fx.GUARD)
        u2, _ = lfl.prod(fx.lf_take(BP, m), fi, fx.DF, fx.DF + fx.GUARD)
        fi = fx.sat_w(fx.rnd(u1 + u2, fx.GUARD), fx.XW, fx.Sat())
        Fm[m] = fi
    want_z = dp.xsolve_B(R, fac) if a.bwd else dp.xsolve_T(R, fac)

    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    with open(os.path.join(build, "xs_r.hex"), "w") as f:
        for i in range(g.NX):
            for j in range(g.NV):
                f.write(f"{tw(R[i, j], 42):011x}\n")
    with open(os.path.join(build, "xs_row.hex"), "w") as f:
        for i in range(g.NX):
            f.write(f"{(lfw(co.lr[0][i], co.lr[1][i]) << 37) | lfw(co.ll[0][i], co.ll[1][i]):019x}\n")
    with open(os.path.join(build, "xs_col.hex"), "w") as f:
        for j in range(g.NV):
            f.write(f"{lfw(tab.s[0][j], tab.s[1][j]):010x}\n")
    src = [os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(ROOT, "rtl", "common", "delay_line.v"),
           os.path.join(LSV, "rtl", "lf_units.v"), os.path.join(LSV, "rtl", "lsv_xsolve.v"),
           os.path.join(HERE, "tb_xsolve.v")]
    simv = os.path.join(build, "tb_xsolve.vvp")
    subprocess.run(["iverilog", "-g2012", "-o", simv, "-P", f"tb_xsolve.BWD={int(a.bwd)}", *src], check=True,
                   cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    gz = np.zeros_like(R)
    gf = np.zeros_like(R)
    gq = np.zeros_like(R)
    nsat = None
    with open(os.path.join(build, "xs_out.txt")) as f:
        for line in f:
            q = line.split()
            if q[0] == "z":
                gz[int(q[1]), int(q[2])] = sx(int(q[3], 16), 42)
            elif q[0] == "f":
                k = int(q[1])
                gf[k // 32, k % 32] = sx(int(q[2], 16), 46)
                gq[k // 32, k % 32] = sx(int(q[3], 16), 28)
            elif q[0] == "sat":
                nsat = int(q[1])
    nf = int(np.count_nonzero(gf != Fm))
    nq = int(np.count_nonzero(gq != CQ))
    nz = int(np.count_nonzero(gz != want_z))
    print(f"x solve{' (backward)' if a.bwd else ''}, {a.profile} grid, dt = {a.dt}: f' {8192 - nf}/8192, cq {8192 - nq}/8192, z {8192 - nz}/8192 "
          f"equal the model's; flags raised {nsat} (model: piv {dp.sc.piv}, data {dp.sc.data}, prod {dp.sc.prod})")
    for name, got, want in (("f'", gf, Fm), ("cq", gq, CQ), ("z", gz, want_z)):
        for i, j in np.argwhere(got != want)[:3]:
            print(f"  {name} ({i}, {j}): got {got[i, j]} want {want[i, j]}")
    ok = nf == 0 and nq == 0 and nz == 0
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
