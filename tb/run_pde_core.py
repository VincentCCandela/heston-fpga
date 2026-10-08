#!/usr/bin/env python3
"""Bit-exact check of rtl/pde/pde_core.v against model/adi_fixed.py.

Generates coefficient images for a schedule, runs the Verilog testbench and
compares every word of the field array after every segment (and, with
--trace, every array after every pass of the first step).

    python3 tb/run_pde_core.py              # short schedule, Icarus Verilog
    python3 tb/run_pde_core.py --full       # the default schedule: 50 steps, 11 expiries
    python3 tb/run_pde_core.py --sim verilator --full
    python3 tb/run_pde_core.py --grid short             # the fine x grid
    python3 tb/run_pde_core.py --lanes 32               # core with the jump unit, Heston steps
    python3 tb/run_pde_core.py --lanes 32 --bates btc   # Bates steps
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
import fixed as fx              # noqa: E402
import jump_fixed as jf         # noqa: E402
from adi_fixed import Datapath, tables_from_float   # noqa: E402
from grid import Grid           # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
       "rtl/common/rnd_sat.v", "rtl/pde/pde_roms.v", "rtl/pde/pde_stencil.v", "rtl/pde/pde_thomas.v",
       "rtl/pde/pde_pcr.v", "rtl/pde/pde_jump.v", "rtl/pde/pde_core.v"]
INC = ["rtl/pde/gen"]

JUMPS = {                                   # (lam, mu, delta)
    "btc": (10.0, -0.03, 0.06),
    "equity": (1.0, -0.10, 0.15),
    "busy": (60.0, 0.01, 0.03),
}


def pack(fields, widths):
    w = 0
    for v, n in zip(fields, widths):
        w = (w << n) | (int(v) & ((1 << n) - 1))
    return w


def write_hex(path, words, width):
    with open(path, "w") as f:
        for w in words:
            f.write(fx.hexword(w, width) + "\n")


def write_tables(d: str, k: int, t, g: Grid):
    TW, CW, KW = fx.TW, fx.CW, fx.KW
    xt = [pack((t.P[i, j], t.Q[i, j], t.CP[i, j]), (TW, TW, TW)) for i in range(g.NX) for j in range(g.NV)]
    write_hex(f"{d}/seg{k}_xt.hex", xt, 3 * TW)
    et = [pack((t.vdt[j], t.Ea[j], t.Ec[j], t.Mm[j], t.Mp[j]), (CW,) * 5) for j in range(g.NV)]
    write_hex(f"{d}/seg{k}_et.hex", et, 5 * CW)
    write_hex(f"{d}/seg{k}_n0.hex", [int(v) for v in t.N0], KW)
    for lev in range(t.KC.shape[0]):
        kt = [pack((t.KC[lev, j], t.K1[lev, j], t.K2[lev, j]), (KW,) * 3) for j in range(g.NV)]
        write_hex(f"{d}/seg{k}_k{lev}.hex", kt, 3 * KW)


def read_dump(path: str, g: Grid, width: int = fx.DW) -> np.ndarray:
    vals = []
    with open(path) as f:
        for line in f:
            line = line.split("//")[0].strip()
            if not line or line.startswith("@"):
                continue
            v = int(line, 16)
            if v >> (width - 1):
                v -= 1 << width
            vals.append(v)
    a = np.array(vals, dtype=np.int64)
    assert a.size == g.NX * g.NV, f"{path}: {a.size} words"
    return a.reshape(g.NX, g.NV)


def build_sim(sim: str, out: str, lnl: int = 0) -> list:
    srcs = [os.path.join(ROOT, s) for s in RTL] + [os.path.join(ROOT, "tb/tb_pde_core.v")]
    incs = [os.path.join(ROOT, i) for i in INC]
    if sim == "iverilog":
        exe = os.path.join(out, f"tb_pde_core_l{lnl}.vvp")
        cmd = ["iverilog", "-g2005", "-Wall", "-Wno-timescale", f"-Ptb_pde_core.JUMP_LNL={lnl}", "-o", exe] \
            + [f"-I{i}" for i in incs] + srcs
        subprocess.run(cmd, check=True, cwd=ROOT)
        return ["vvp", "-n", exe]
    mdir = os.path.join(out, f"vl_pde_core_l{lnl}")
    cmd = ["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD", "-Wno-STMTDLY",
           "-Wno-INITIALDLY", "-O3", f"-GJUMP_LNL={lnl}", "--top-module", "tb_pde_core", "--Mdir", mdir, "-o", "sim"] \
        + [f"-I{i}" for i in incs] + srcs
    subprocess.run(cmd, check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    return [os.path.join(mdir, "sim")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="run the default schedule (50 steps, 11 expiries)")
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="iverilog")
    ap.add_argument("--trace", action="store_true", help="also compare every array after every pass of step 0")
    ap.add_argument("--set", default="btc-mid")
    ap.add_argument("--hv-first", action="store_true", help="short schedule without the Douglas segment (debug)")
    ap.add_argument("--grid", choices=["wide", "short"], default="wide")
    ap.add_argument("--lanes", type=int, default=0, help="lanes of the jump unit (0: core without it)")
    ap.add_argument("--bates", choices=list(JUMPS), default=None, help="run Bates steps with this jump set")
    args = ap.parse_args()
    lnl = args.lanes.bit_length() - 1 if args.lanes else 0
    if args.lanes and (1 << lnl) != args.lanes:
        sys.exit("--lanes must be a power of two")
    if args.bates and not args.lanes:
        sys.exit("--bates needs --lanes")

    sets = {
        "btc-mid": dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20),
        "btc-wild": dict(kappa=6.0, theta=0.80, sigma=3.0, rho=0.15),
        "equity": dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70),
        "mkt-fit": dict(kappa=18.3, theta=0.183, sigma=4.85, rho=-0.12),
    }
    p = af.Params(**sets[args.set])
    g = Grid.profile(args.grid)
    if args.full:
        T = np.array([1, 2, 3, 7, 14, 28, 56, 91, 182, 273, 364]) / 365.0
        sched = af.schedule_for(T)
    else:
        sched = [af.Segment(dt=0.5 / 365, nsteps=2, mode="douglas", theta=1.0),
                 af.Segment(dt=1.0 / 365, nsteps=2),
                 af.Segment(dt=9.0 / 365, nsteps=1)]
        if args.hv_first:
            sched = sched[1:]

    out = os.path.join(ROOT, "build", "tv_core_full" if args.full else "tv_core")
    os.makedirs(out, exist_ok=True)
    segs = [tables_from_float(g, p, s) for s in sched]
    ju, w = None, jf.JumpWords(0, 0, 0, 0)
    if args.bates:
        lam, mu, delta = JUMPS[args.bates]
        w = jf.JumpWords.from_model(mu, delta)
        ju = jf.JumpUnit(g)
        ju.build(w)
        for k, (t, s) in enumerate(zip(segs, sched)):
            # in the full schedule one segment in four stays a Heston segment (lmd = 0)
            t.lmd = 0 if (args.full and k % 4 == 3) else jf.lmd_word(lam, s.dt, t.e)
    with open(f"{out}/plan.txt", "w") as f:
        f.write(f"{len(segs)} {g.index} {int(ju is not None)} {w.mu} {w.idl} {w.dl} {w.jsh}\n")
        for t in segs:
            f.write(f"{t.nsteps} {int(t.hv)} {t.e} {t.lmd}\n")
    for k, t in enumerate(segs):
        write_tables(out, k, t, g)

    # model
    dp = Datapath(g, jump=ju)
    U0 = dp.payoff()
    tr = dp.step_trace(U0, segs[0])
    snaps = dp.solve(segs)

    # RTL
    run = build_sim(args.sim, os.path.join(ROOT, "build"), lnl)
    t0 = time.time()
    plus = [f"+dir={os.path.relpath(out, ROOT)}"] + (["+trace"] if args.trace else [])
    res = subprocess.run(run + plus, cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    print(res.stdout.strip())
    if "TB_DONE" not in res.stdout:
        print(res.stderr)
        sys.exit("simulation did not finish")

    ok = True

    def cmp(tag, a, b):
        nonlocal ok
        bad = int(np.count_nonzero(a != b))
        if bad:
            ok = False
            i, j = np.argwhere(a != b)[0]
            print(f"  MISMATCH {tag}: {bad} of {a.size} words differ; first at i={i} j={j}: rtl={a[i, j]} model={b[i, j]}")
        else:
            print(f"  ok       {tag}: {a.size} words identical")

    cmp("payoff load", read_dump(f"{out}/init_a.hex", g), U0)
    if args.trace:
        keys = (("J0_b",) if "J0_b" in tr else ()) + ("A_b", "A_c", "B_a", "B_c")
        if segs[0].hv:
            keys += (("J1_b",) if "J1_b" in tr else ()) + ("C_c", "D_a")
        for key in keys:
            what = f"jump sweep {key[1]}" if key[0] == "J" else f"pass {key[0]}"
            cmp(f"step 0 {what} array {key[-1].upper()}", read_dump(f"{out}/trace_{key}.hex", g), tr[key])
    for k in range(len(segs)):
        cmp(f"field after segment {k}", read_dump(f"{out}/seg{k}_a.hex", g), snaps[k])
    steps = [l for l in res.stdout.splitlines() if l.startswith("segment ")]
    cyc_ok = True
    for k, t in enumerate(segs):
        cyc = int(steps[k].split(",")[-1].split()[0])
        exp = jf.step_cycles(g, t.hv, ju is not None and t.lmd != 0, lnl)
        if cyc != exp:
            cyc_ok = False
            print(f"  MISMATCH segment {k}: {cyc} cycles per step, the model says {exp}")
    ok &= cyc_ok
    if cyc_ok:
        print(f"  ok       cycles per step as the model says, all {len(segs)} segments")
    if ju is not None:
        kline = [l for l in res.stdout.splitlines() if l.startswith("jump kernel")][0]
        if int(kline.split("err")[1]) != ju.err:
            ok = False
            print(f"  MISMATCH jump kernel error flag: rtl {kline.split('err')[1].strip()}, model {ju.err}")
    rtl_ovf = int(res.stdout.split("overflow flag")[1].split()[0])
    msat = dp.sc.count + (ju.sat if ju else 0)
    if rtl_ovf != int(msat > 0):
        ok = False
        print(f"  MISMATCH overflow flag: rtl {rtl_ovf}, model saturations {msat}")
    print(f"model saturations: {msat};  simulator wall time {el:.1f}s ({args.sim}, grid {args.grid}, "
          f"{args.lanes or 'no'} jump lanes{', Bates ' + args.bates if args.bates else ''})")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
