#!/usr/bin/env python3
"""Bit-exact check of rtl/pde/pde_jump.v against model/jump_fixed.py.

Builds the jump kernel for one (mu, delta) and compares every coefficient
the RTL writes; then runs sweeps over several fields - the payoff, a smooth
field, and random words that drive every saturation - and compares every
word of array B, the overflow flag and the cycle counts.

    python3 tb/run_pde_jump.py                         # 32 lanes, wide grid, Icarus Verilog
    python3 tb/run_pde_jump.py --grid short --set tiny --lnl 4 --sim verilator
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "model"))

import adi_float as af          # noqa: E402
import builder_fixed as bf      # noqa: E402
import fixed as fx              # noqa: E402
import jump_fixed as jf         # noqa: E402
from adi_fixed import Datapath  # noqa: E402
from grid import Grid           # noqa: E402
from run_pde_core import read_dump, write_hex   # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
       "rtl/common/rnd_sat.v", "rtl/pde/pde_roms.v", "rtl/pde/pde_jump.v"]
INC = ["rtl/pde/gen"]

SETS = {                                   # (mu, delta)
    "btc": (-0.03, 0.06),
    "equity": (-0.10, 0.15),
    "tiny": (0.002, 0.004),                # smallest jump the kernel builder supports
    "huge": (-0.75, 0.5),                  # largest
    "up": (0.25, 0.30),
}


def build_sim(sim: str, out: str, lnl: int) -> list:
    srcs = [os.path.join(ROOT, s) for s in RTL] + [os.path.join(ROOT, "tb/tb_pde_jump.v")]
    incs = [os.path.join(ROOT, i) for i in INC]
    if sim == "iverilog":
        exe = os.path.join(out, f"tb_pde_jump_l{lnl}.vvp")
        cmd = ["iverilog", "-g2005", "-Wall", "-Wno-timescale", f"-Ptb_pde_jump.LNL={lnl}", "-o", exe] \
            + [f"-I{i}" for i in incs] + srcs
        subprocess.run(cmd, check=True, cwd=ROOT)
        return ["vvp", "-n", exe]
    mdir = os.path.join(out, f"vl_pde_jump_l{lnl}")
    cmd = ["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD", "-Wno-STMTDLY",
           "-Wno-INITIALDLY", "-O3", f"-GLNL={lnl}", "--top-module", "tb_pde_jump", "--Mdir", mdir, "-o", "sim"] \
        + [f"-I{i}" for i in incs] + srcs
    subprocess.run(cmd, check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    return [os.path.join(mdir, "sim")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="iverilog")
    ap.add_argument("--lnl", type=int, default=5, help="log2 of the number of lanes")
    ap.add_argument("--grid", choices=["wide", "short"], default="wide")
    ap.add_argument("--set", choices=list(SETS), default="btc")
    ap.add_argument("--jsh", type=int, default=None, help="override the block shift (to force coefficient clamps)")
    args = ap.parse_args()

    g = Grid.profile(args.grid)
    mu, delta = SETS[args.set]
    w = jf.JumpWords.from_model(mu, delta)
    if args.jsh is not None:
        w.jsh = args.jsh
    ju = jf.JumpUnit(g)
    C = ju.build(w)

    # fields: the payoff, the field two Bates steps later, and random words
    par = af.Params(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    lam = 12.0
    sched = [af.Segment(dt=0.5 / 365, nsteps=2, mode="douglas", theta=1.0)]
    b = bf.Builder(g)
    b.phase_v(bf.HostParams.from_model(par.kappa, par.theta, par.sigma, par.rho))
    dp = Datapath(g, jump=ju)
    U0 = dp.payoff()
    U1 = dp.solve([b.segment(h) for h in bf.host_schedule(sched, lam=lam)])[0]
    rng = np.random.default_rng(7)
    U2 = rng.integers(fx.DMIN, fx.DMAX + 1, size=U0.shape, dtype=np.int64)
    U3 = U1 + rng.integers(-(1 << 12), 1 << 12, size=U0.shape, dtype=np.int64)       # smooth plus noise
    e0 = 9
    lm0 = jf.lmd_word(lam, 0.5 / 365, e0)
    sweeps = [(0, lm0, e0, U0), (1, lm0, e0, U1), (0, jf.lmd_word(300.0, 0.6, 0), 0, U2), (1, lm0, 3, U2),
              (0, (1 << 26) - 1, 15, U3), (1, jf.lmd_word(1.0, 0.03, 5), 5, U0)]

    out = os.path.join(ROOT, "build", "tv_jump")
    os.makedirs(out, exist_ok=True)
    with open(f"{out}/plan.txt", "w") as f:
        f.write(f"{g.index} {w.mu} {w.idl} {w.dl} {w.jsh}\n{len(sweeps)}\n")
        for k, (add, lmd, e, U) in enumerate(sweeps):
            f.write(f"{add} {lmd} {e}\n")
            write_hex(f"{out}/u{k}.hex", U.ravel(), fx.DW)

    # model
    exp_b, exp_ovf = [], []
    B = np.zeros_like(U0)
    for add, lmd, e, U in sweeps:
        s0 = ju.sat
        J = ju.apply(U, lmd, e)
        if add:
            t = B + J
            over = int(np.count_nonzero((t > fx.DMAX) | (t < fx.DMIN)))
            B = np.clip(t, fx.DMIN, fx.DMAX)
        else:
            over = 0
            B = J
        exp_b.append(B.copy())
        exp_ovf.append(int(ju.sat - s0 + over > 0))

    run = build_sim(args.sim, os.path.join(ROOT, "build"), args.lnl)
    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    print(res.stdout.strip())
    if "TB_DONE" not in res.stdout:
        print(res.stderr)
        sys.exit("simulation did not finish")

    ok = True
    # coefficients, in the order the builder writes them
    log = np.loadtxt(f"{out}/coef.txt", dtype=np.int64).reshape(-1, 3)
    N = g.NX
    exp = np.array([(i, m, C[i, m]) for i in range(N) for m in range(N)], dtype=np.int64)
    if log.shape == exp.shape and np.array_equal(log, exp):
        print(f"  ok       kernel: {N * N} coefficients identical (jsh {w.jsh}, largest |C| {np.abs(C).max()})")
    else:
        ok = False
        bad = np.argwhere((log != exp).any(axis=1))[:1] if log.shape == exp.shape else []
        print(f"  MISMATCH kernel: shape {log.shape} vs {exp.shape}; first difference "
              + (f"rtl {log[bad[0, 0]]} model {exp[bad[0, 0]]}" if len(bad) else "n/a"))
    flags = [l for l in res.stdout.splitlines() if l.startswith("kernel build")][0]
    rtl_err = int(flags.split("err")[1])
    if rtl_err != ju.err:
        ok = False
        print(f"  MISMATCH kernel error flag: rtl {rtl_err} model {ju.err}")
    cyc = int(flags.split()[2])
    if cyc != jf.build_cycles(g):
        ok = False
        print(f"  MISMATCH kernel build took {cyc} cycles, the model says {jf.build_cycles(g)}")

    lines = [l for l in res.stdout.splitlines() if l.startswith("sweep ")]
    for k, (add, lmd, e, U) in enumerate(sweeps):
        a = read_dump(f"{out}/b{k}.hex", g)
        bad = int(np.count_nonzero(a != exp_b[k]))
        rtl_ovf = int(lines[k].split("ovf")[1])
        cyc = int(lines[k].split(",")[1].split()[0])
        good = bad == 0 and rtl_ovf == exp_ovf[k] and cyc == jf.sweep_cycles(g, args.lnl)
        ok &= good
        if good:
            print(f"  ok       sweep {k} ({'add' if add else 'store'}): {a.size} words identical, overflow flag {rtl_ovf}")
        else:
            where = np.argwhere(a != exp_b[k])
            first = f"first at i={where[0][0]} j={where[0][1]}: rtl={a[tuple(where[0])]} model={exp_b[k][tuple(where[0])]}" if bad else ""
            print(f"  MISMATCH sweep {k}: {bad} words differ {first}; ovf rtl {rtl_ovf} model {exp_ovf[k]}; "
                  f"cycles rtl {cyc} model {jf.sweep_cycles(g, args.lnl)}")
    print(f"simulator wall time {el:.1f}s ({args.sim}, {1 << args.lnl} lanes, grid {args.grid}, set {args.set})")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
