#!/usr/bin/env python3
"""Bit-exact check of rtl/pf/pf_engine.v against model/pf_fixed.py.

Draws the prior, runs a burst of observations made from a synthetic Heston
path, and compares
  * both result words of every observation,
  * every particle of every element after the prior draw and after the run
    (which also pins down the random number streams, the resampling walk and
    the ring exchange).

    python3 tb/run_pf_engine.py                       # 4 x 1024, the Heston filter
    python3 tb/run_pf_engine.py --bates               # the jump-aware build, jumps on, a path with jumps
    python3 tb/run_pf_engine.py --jump-build          # the jump-aware build with jumps off: must be the
                                                      # Heston filter bit for bit and cycle for cycle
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

import pf_fixed as pf                     # noqa: E402
from pf_float import simulate_bates, simulate_heston      # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/div_seq.v",
       "rtl/pf/pf_roms.v", "rtl/pf/pf_pe.v", "rtl/pf/pf_engine.v", "tb/tb_pf_engine.v"]

PAR = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
JUMPS = (40000.0, -0.002, 0.010)      # lam, mu, delta: a jump in about every twelfth one-minute bar

# Found by a random search in the model: a wide prior and violent, contradictory observations.  At one
# step the only particle with a non-zero likelihood sits in an element whose group weight has been
# rounded to zero, so the total weight is exactly zero.  (LY, C3) per observation, B = C0 = 0.
DEGEN_CASE = dict(seed=1481719783, s0=2171889106,
                  obs=[(112352567, 1368588799), (41204925, 3069008690), (173209533, 2701241378),
                       (15330709, 3152826218), (-44340062, 1804030067), (142970913, 224000209)])


def u32(v: int) -> int:
    return v & 0xFFFFFFFF


def s32(v: int) -> int:
    return v - (1 << 32) if v >> 31 else v


def read_mem(path: str, width: int = 36):
    out = []
    with open(path) as f:
        for line in f:
            line = line.split("//")[0].strip()
            if not line or line.startswith("@"):
                continue
            v = int(line, 16)
            out.append(v - (1 << width) if v >> (width - 1) else v)
    return np.array(out, dtype=np.int64)


def build(sim: str, cfg: pf.PfConfig, lnb: int):
    srcs = [os.path.join(ROOT, s) for s in RTL]
    inc = os.path.join(ROOT, "rtl/pf/gen")
    defs = [f"PF_TB_P={cfg.P}", f"PF_TB_LNP={cfg.LNP}", f"PF_TB_LNM={cfg.LNM}", f"PF_TB_LNB={lnb}",
            f"PF_TB_JUMPS={int(cfg.JUMPS)}"]
    tag = f"p{cfg.P}_n{cfg.LNP}_m{cfg.LNM}" + ("_j" if cfg.JUMPS else "")
    if sim == "iverilog":
        exe = os.path.join(ROOT, "build", f"tb_pf_{tag}.vvp")
        subprocess.run(["iverilog", "-g2005", "-o", exe, f"-I{inc}"] + [f"-D{d}" for d in defs] + srcs,
                       check=True, cwd=ROOT)
        return ["vvp", "-n", exe]
    mdir = os.path.join(ROOT, "build", f"vl_pf_{tag}")
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--top-module", "tb_pf_engine", "--Mdir", mdir,
                    "-o", "sim", f"-I{inc}"] + [f"-D{d}" for d in defs] + srcs,
                   check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    return [os.path.join(mdir, "sim")]


def logical_particles(out: str, tag: str, cfg: pf.PfConfig, cur: int) -> np.ndarray:
    L = np.zeros((cfg.P, cfg.NPE), dtype=np.int64)
    for p in range(cfg.P):
        m = read_mem(f"{out}/{tag}_pe{p}_m{cur}.hex")
        i = read_mem(f"{out}/{tag}_pe{p}_i{cur}.hex")
        L[p] = m
        L[p, :cfg.M] = i
    return L


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="verilator")
    ap.add_argument("--P", type=int, default=4)
    ap.add_argument("--lnp", type=int, default=10)
    ap.add_argument("--lnm", type=int, default=7)
    ap.add_argument("--nobs", type=int, default=64)
    ap.add_argument("--seed", type=lambda x: int(x, 0), default=0x1234ABCD)
    ap.add_argument("--dt-seconds", type=float, default=60.0)
    ap.add_argument("--outliers", action="store_true", help="add outlier returns (weight underflow paths); needs --nobs >= 18")
    ap.add_argument("--bates", action="store_true", help="jump-aware build, jumps on, returns from a Bates path")
    ap.add_argument("--jump-build", action="store_true", help="jump-aware build with jumps off")
    ap.add_argument("--degenerate", action="store_true",
                    help="a crafted 4 x 64 run in which every weight underflows at one step (the engine must "
                         "report zero for that observation, count it, and carry on)")
    args = ap.parse_args()
    if args.degenerate:
        args.P, args.lnp, args.lnm, args.seed, args.nobs, args.outliers = 4, 6, 3, DEGEN_CASE["seed"], len(DEGEN_CASE["obs"]), False
    if args.outliers and args.nobs < 18:
        ap.error("--outliers needs --nobs >= 18")
    if args.bates and args.degenerate:
        ap.error("--degenerate is a Heston-filter case")

    cfg = pf.PfConfig(P=args.P, LNP=args.lnp, LNM=args.lnm, seed=args.seed, JUMPS=args.bates or args.jump_build)
    lnb = max(4, int(np.ceil(np.log2(max(args.nobs, 2)))))
    out = os.path.join(ROOT, "build", "tv_pf")
    os.makedirs(out, exist_ok=True)
    run = build(args.sim, cfg, lnb)

    dt = args.dt_seconds / (365.0 * 86400.0)
    if args.bates:
        lam = JUMPS[0] * 60.0 / args.dt_seconds          # the same jumps per bar whatever the bar length
        r, v, hit = simulate_bates(args.nobs, dt, 0.36, seed=3, lam=lam, mu=JUMPS[1], delta=JUMPS[2], **PAR)
        jp = (lam, JUMPS[1], JUMPS[2])
    else:
        r, v = simulate_heston(args.nobs, dt, 0.36, seed=3, **PAR)
        jp = None
    if args.outliers:
        r[5] = 0.0                      # exactly zero return: LY at its floor
        r[9] *= 40.0                    # 40-sigma outlier
        r[17] = -r[17] * 25.0
    obs = [pf.make_obs(float(x), dt, jumps=jp, **PAR) for x in r]
    l0 = (pf.to_l(0.45) >> 4) << 4      # the register holds Q5.27
    s0 = int(0.25 * 2 ** 32)
    if args.degenerate:
        obs = [pf.Obs(ly=ly, b=0, c0=0, c3=c3) for ly, c3 in DEGEN_CASE["obs"]]
        s0 = DEGEN_CASE["s0"]

    # model
    eng = pf.PfEngine(cfg)
    eng.jumps = args.bates
    eng.init(l0, s0)
    l_init = eng.l.copy()
    exp_cyc_init = eng.cycles
    eng.cycles = 0
    ref = [eng.step(o) for o in obs]
    exp_cyc_run = eng.cycles

    with open(f"{out}/script.txt", "w") as f:
        f.write(f"W 0001 {u32(l0 >> 4):08x}\nW 0002 {u32(s0):08x}\nW 0004 {u32(cfg.seed):08x}\n")
        f.write("I\nR 0005\nD init\n")
        f.write(f"W 0003 {len(obs):08x}\n")
        for k, o in enumerate(obs):
            for n, w in enumerate((o.ly, o.b, o.c0, o.c3)):
                f.write(f"W {0x2000 + 4 * k + n:04x} {u32(w):08x}\n")
            if cfg.JUMPS:
                # the jump-aware build with jumps off gets garbage here: it must not look at it
                words = (o.lj, o.bj, o.c3j) if args.bates else (0x7FFFFFFF, 0x12345678, 0xFFFFFFFF)
                for n, w in enumerate(words):
                    f.write(f"W {0x3000 + 4 * k + n:04x} {u32(w):08x}\n")
        f.write(f"W 0008 {int(args.bates):08x}\nR 0008\n")
        f.write("G\nR 0005\nR 0007\n")
        for k in range(len(obs)):
            f.write(f"R {0x1000 + 2 * k:04x}\nR {0x1000 + 2 * k + 1:04x}\n")
        f.write("D final\n")

    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    if "TB_DONE" not in res.stdout:
        print(res.stdout, res.stderr)
        sys.exit("simulation did not finish")
    lines = [l.split() for l in open(f"{out}/reads.txt")]
    cyc_init = int(lines[0][1], 16)
    cur_init = int(lines[1][1])
    mode = int(lines[2][1], 16)
    del lines[2]
    cyc_run = int(lines[2][1], 16)
    degen = int(lines[3][1], 16)
    bad = 0
    for k in range(len(obs)):
        mean = s32(int(lines[4 + 2 * k][1], 16))
        m2 = int(lines[5 + 2 * k][1], 16)
        if mean != ref[k].mean or m2 != ref[k].m2:
            bad += 1
            if bad <= 4:
                print(f"  result mismatch obs {k}: rtl ({mean}, {m2}) model ({ref[k].mean}, {ref[k].m2})")
    cur_final = int(lines[4 + 2 * len(obs)][1])
    pi = logical_particles(out, "init", cfg, cur_init)
    pf_ = logical_particles(out, "final", cfg, cur_final)
    bad_i = int(np.count_nonzero(pi != l_init))
    bad_f = int(np.count_nonzero(pf_ != eng.l))
    cyc_ok = (cyc_init == exp_cyc_init and cyc_run == exp_cyc_run)
    ok = (bad == 0 and bad_i == 0 and bad_f == 0 and degen == eng.degenerate and cyc_ok and mode == int(args.bates))
    if args.degenerate:
        ok = ok and degen > 0
    n = cfg.P * cfg.NPE
    kind = "Bates filter" if args.bates else "Heston filter" + (" in the jump-aware build" if cfg.JUMPS else "")
    print(f"{kind}, {cfg.P} x {cfg.NPE} particles, exchange {cfg.M}, {len(obs)} observations"
          f"{' with outliers' if args.outliers else ''}"
          + (f", {int(hit.sum())} bars with a jump, {eng.njump} offspring on the jump branch" if args.bates else "") + ":")
    print(f"  prior draw      : {'identical' if bad_i == 0 else str(bad_i) + ' particles differ'} ({n} particles), {cyc_init} clocks")
    print(f"  result words    : {'identical' if bad == 0 else str(bad) + ' MISMATCH'} ({2 * len(obs)} words)")
    print(f"  final particles : {'identical' if bad_f == 0 else str(bad_f) + ' particles differ'}")
    print(f"  degenerate steps: rtl {degen}, model {eng.degenerate}")
    print(f"  run time        : {cyc_run} clocks = {cyc_run / len(obs):.0f} per observation "
          f"-> {5e7 / (cyc_run / len(obs)):.0f} observations/s at 50 MHz")
    print(f"  cycle counters  : {'as the timing model predicts' if cyc_ok else 'MISMATCH'} "
          f"(init {cyc_init}/{exp_cyc_init}, run {cyc_run}/{exp_cyc_run})")
    print(f"  simulator wall time {el:.1f}s ({args.sim})")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
