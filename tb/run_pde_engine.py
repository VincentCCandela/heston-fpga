#!/usr/bin/env python3
"""End-to-end check of rtl/pde/pde_engine.v (builder + core + jump unit +
sampler behind the register bus) against model/engine_model.py.

The host words written to the bus are produced by the same helpers the real
host software uses.  Compared: every sampled result word, the complete final
field, the status flags and the cycle count the engine reports.

    python3 tb/run_pde_engine.py --set all              # four Heston solves back to back
    python3 tb/run_pde_engine.py --grid short --set all
    python3 tb/run_pde_engine.py --lanes 32 --mix       # Heston and Bates solves interleaved, both grids
    python3 tb/run_pde_engine.py --mix                  # the same script on a build without the jump unit

The mix includes solves with a jump law per segment (MODE bit 2): the kernel
is built again at the start of every segment with jumps, from that
segment's words, and one segment in the middle has none.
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
sys.path.insert(0, os.path.join(ROOT, "tb"))

import adi_float as af            # noqa: E402
import bates_float as bj          # noqa: E402
import builder_fixed as bf        # noqa: E402
import engine_model as em         # noqa: E402
import jump_fixed as jf           # noqa: E402
from grid import PROFILE_NAMES, Grid   # noqa: E402
from run_pde_core import read_dump  # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
       "rtl/common/rnd_sat.v", "rtl/common/div3_pipe.v", "rtl/pde/pde_roms.v", "rtl/pde/pde_stencil.v",
       "rtl/pde/pde_thomas.v", "rtl/pde/pde_pcr.v", "rtl/pde/pde_jump.v", "rtl/pde/pde_core.v",
       "rtl/pde/pde_builder.v", "rtl/pde/pde_sampler.v", "rtl/pde/pde_engine.v"]

SETS = {
    "btc-mid": dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20),
    "btc-wild": dict(kappa=6.0, theta=0.80, sigma=3.0, rho=0.15),
    "equity": dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70),
    "mkt-fit": dict(kappa=18.3, theta=0.183, sigma=4.85, rho=-0.12),  # what the real BTC chain calibrates to
}
V0 = {"btc-mid": 0.36, "btc-wild": 0.64, "equity": 0.04, "mkt-fit": 0.09}
JUMPS = {"btc": bj.Jumps(10.0, -0.03, 0.06), "equity": bj.Jumps(1.0, -0.10, 0.15), "busy": bj.Jumps(60.0, 0.01, 0.03)}
# a jump law per expiry interval (MODE bit 2), cycled over the chain's intervals; None: no jumps there
SEGLAWS = {"seglaw": [bj.Jumps(60.0, 0.01, 0.03), bj.Jumps(4.0, -0.12, 0.15), None, bj.Jumps(20.0, -0.02, 0.05),
                      bj.Jumps(1.5, -0.08, 0.25)]}

# (label, Heston set, grid, jump set or None, variant)
#   variant "stale":  jumps off (MODE bit1 = 0) but the schedule still carries lam*dt words
#   variant "nolam":  jumps on, lam = 0 in every segment: the kernel is built and never used
#   variant "coarse": the long chain on the short grid - the first step is too large for the
#                     fine grid and saturates; the engine must raise its overflow flag, and
#                     the flag must not leak into the next solve once the host has cleared it
MIX = [
    ("Heston", "btc-mid", "wide", None, ""),
    ("Bates", "btc-mid", "wide", "btc", ""),
    ("Heston, stale jump words", "btc-mid", "wide", "btc", "stale"),
    ("Heston", "mkt-fit", "short", None, ""),
    ("Bates", "mkt-fit", "short", "busy", ""),
    ("Bates, step too large", "btc-wild", "short", "btc", "coarse"),
    ("Bates with lam = 0", "equity", "short", "equity", "nolam"),
    ("Bates", "equity", "wide", "equity", ""),
    ("Bates, a jump law per segment", "btc-mid", "short", "seglaw", ""),
    ("Bates, one law again", "btc-mid", "short", "busy", ""),
    ("Bates, a jump law per segment", "mkt-fit", "wide", "seglaw", ""),
    ("Heston", "btc-wild", "short", None, ""),
]
DAYS = {            # (quick, full) chains, in days
    "wide": ([7, 28, 91], [1, 2, 3, 7, 14, 28, 56, 91, 182, 273, 364]),
    "short": ([1, 3, 7], [0.25, 0.5, 1, 2, 3, 5, 7, 14, 21, 30, 45]),
}


def u32(v: int) -> int:
    return v & 0xFFFFFFFF


def bus_script(inp: em.EngineInput, grid: int = 0):
    """Bus writes that load one solve (same order the host uses)."""
    w = []
    p = inp.params
    w += [(0x001, p.s2), (0x002, p.kth), (0x003, p.kap), (0x004, p.rs)]
    w += [(0x005, len(inp.schedule)), (0x006, len(inp.quotes)), (0x007, inp.j0)]
    for s in range(em.NVS):
        for k in range(4):
            w.append((0x008 + 4 * s + k, inp.wv[s][k]))
    w.append((0x012, grid | (2 if inp.jump is not None else 0) | (6 if inp.seg_jump is not None else 0)))
    if inp.jump is not None:
        w += [(0x013, inp.jump.mu), (0x014, inp.jump.idl), (0x015, inp.jump.dl), (0x016, inp.jump.jsh)]
    if inp.seg_jump is not None:
        for k, jw in enumerate(inp.seg_jump):
            if jw is not None:
                w += [(0x200 + 4 * k, jw.mu), (0x200 + 4 * k + 1, jw.idl), (0x200 + 4 * k + 2, jw.dl),
                      (0x200 + 4 * k + 3, jw.jsh)]
    for k, h in enumerate(inp.schedule):
        w.append((0x100 + 4 * k, (int(h.hv) << 12) | (h.nsteps << 4) | h.e))
        w.append((0x100 + 4 * k + 1, h.mdt))
        w.append((0x100 + 4 * k + 2, h.thm))
        w.append((0x100 + 4 * k + 3, h.lmd))
    for q, qt in enumerate(inp.quotes):
        w.append((0x400 + 8 * q, (qt.seg << 8) | qt.i0))
        for a in range(4):
            w.append((0x400 + 8 * q + 1 + a, qt.wx[a]))
    return w


def build(sim: str, lnl: int, tag: str = ""):
    srcs = [os.path.join(ROOT, s) for s in RTL] + [os.path.join(ROOT, "tb/tb_pde_engine.v")]
    inc = os.path.join(ROOT, "rtl/pde/gen")
    if sim == "iverilog":
        exe = os.path.join(ROOT, "build", f"tb_pde_engine_l{lnl}{tag}.vvp")
        subprocess.run(["iverilog", "-g2005", f"-Ptb_pde_engine.JUMP_LNL={lnl}", "-o", exe, f"-I{inc}"] + srcs,
                       check=True, cwd=ROOT)
        return ["vvp", "-n", exe]
    mdir = os.path.join(ROOT, "build", f"vl_pde_engine_l{lnl}{tag}")
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", f"-GJUMP_LNL={lnl}", "--top-module", "tb_pde_engine",
                    "--Mdir", mdir, "-o", "sim", f"-I{inc}"] + srcs, check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    return [os.path.join(mdir, "sim")]


def make_seglaw_input(g: Grid, pd: dict, v0: float, days, short: bool, laws) -> em.EngineInput:
    """A jump law per expiry interval (laws cycled over the intervals; the damping segment takes the
    first interval's).  Each segment carries its own lam*dt, and a quote sits where the frame of its
    expiry has moved: the sum of every earlier segment's lam kbar dt."""
    T = np.array(days) / 365.0
    steps = 12 if short else 50
    per = [laws[k % len(laws)] for k in range(len(T))]
    lam_max = max(j.lam for j in per if j is not None)
    sched = bj.schedule_for(T, total_steps=steps, max_dt=1.0 / lam_max)
    seg_law = [per[0]] + per                     # segment 0 is the damping segment of the first interval
    hs = [bf.HostSegment.from_float(s.dt, s.theta, s.nsteps, s.mode == "hv", lam=j.lam if j is not None else 0.0)
          for s, j in zip(sched, seg_law)]
    shift = np.cumsum([(float(j.shift(s.dt * s.nsteps)) if j is not None else 0.0) for s, j in zip(sched, seg_law)])
    xs, segs = [], []
    rng = np.random.default_rng(2)
    for k, tau in enumerate(T):
        sd = np.sqrt(max(v0, pd["theta"]) * tau)
        for m in np.linspace(-1.5, 1.5, 9):
            x = float(np.clip(m * sd + 0.003 * rng.standard_normal(), -1.2, 1.2))
            xs.append(x - shift[k + 1])
            segs.append(k + 1)
    quotes, _ = em.make_quotes(g, xs, segs)
    j0, wv = em.v_weights(g, v0, 1e-3 * max(v0, 0.05))
    words = [jf.JumpWords.from_model(j.mu, j.delta) if j is not None else None for j in seg_law]
    return em.EngineInput(bf.HostParams.from_model(**pd), hs, quotes, j0, wv, seg_jump=words)


def make_input(g: Grid, pd: dict, v0: float, days, short: bool, jumps: bj.Jumps | None = None,
               variant: str = "") -> em.EngineInput:
    T = np.array(days) / 365.0
    steps = 12 if short else 50
    if jumps is None:
        sched = af.schedule_for(T, total_steps=steps)
    else:
        sched = bj.schedule_for(T, total_steps=steps, max_dt=1.0 / jumps.lam)
    lam = 0.0 if jumps is None or variant == "nolam" else jumps.lam
    hs = bf.host_schedule(sched, lam=lam)
    bates = jumps is not None and variant != "stale"
    xs, segs = [], []
    rng = np.random.default_rng(1)
    for k, tau in enumerate(T):
        sd = np.sqrt(max(v0, pd["theta"]) * tau)
        for m in np.linspace(-1.5, 1.5, 9):
            x = float(np.clip(m * sd + 0.003 * rng.standard_normal(), -1.2, 1.2))
            xs.append(x - (float(jumps.shift(tau)) if bates and lam else 0.0))     # the moving frame
            segs.append(k + 1)
    quotes, _ = em.make_quotes(g, xs, segs)
    j0, wv = em.v_weights(g, v0, 1e-3 * max(v0, 0.05))
    words = jf.JumpWords.from_model(jumps.mu, jumps.delta) if bates else None
    return em.EngineInput(bf.HostParams.from_model(**pd), hs, quotes, j0, wv, jump=words)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="verilator")
    ap.add_argument("--full", action="store_true", help="50-step schedule over 11 expiries (default: 12 steps, 3 expiries)")
    ap.add_argument("--set", default="btc-mid", choices=list(SETS) + ["all"])
    ap.add_argument("--grid", choices=PROFILE_NAMES, default="wide")
    ap.add_argument("--lanes", type=int, default=0, help="lanes of the jump unit (0: build without it)")
    ap.add_argument("--mix", action="store_true", help="Heston and Bates solves interleaved on both grids")
    ap.add_argument("--pick", default="", help="with --mix: only these cases, e.g. 1,9,10 (0-based)")
    ap.add_argument("--tag", default="", help="suffix of the build files, so that runs can go in parallel")
    args = ap.parse_args()
    lnl = args.lanes.bit_length() - 1 if args.lanes else 0
    if args.lanes and (1 << lnl) != args.lanes:
        sys.exit("--lanes must be a power of two")
    if args.mix:
        cases = [MIX[int(i)] for i in args.pick.split(",")] if args.pick else MIX
    else:
        cases = [("Heston", n, args.grid, None, "") for n in (list(SETS) if args.set == "all" else [args.set])]
    grids = {n: Grid.profile(n) for n in PROFILE_NAMES}
    run = build(args.sim, lnl, args.tag)
    out = os.path.join(ROOT, "build", f"tv_engine{args.tag}")
    os.makedirs(out, exist_ok=True)

    # several solves back to back in ONE simulation: state left over from a
    # previous solve must not leak into the next
    inputs, refs = [], []
    for _, n, gn, j, var in cases:
        days = DAYS["wide" if var == "coarse" else gn][1 if args.full else 0]
        if j in SEGLAWS:
            inputs.append(make_seglaw_input(grids[gn], SETS[n], V0[n], days, not args.full, SEGLAWS[j]))
        else:
            inputs.append(make_input(grids[gn], SETS[n], V0[n], days, not args.full, JUMPS[j] if j else None, var))
        refs.append(em.run_engine(grids[gn], inputs[-1], jump_unit=lnl > 0))
    with open(f"{out}/script.txt", "w") as f:
        f.write("R 0017\n")
        for n, (inp, ref, case) in enumerate(zip(inputs, refs, cases)):
            for addr, data in bus_script(inp, grids[case[2]].index):
                f.write(f"W {addr:04x} {u32(data):08x}\n")
            f.write("G\n")
            f.write("R 0000\nR 0010\n")
            for q in range(len(inp.quotes)):
                for s in range(em.NVS):
                    f.write(f"R {0x1000 + 2 * q + s:04x}\n")
            f.write(f"D field{n}\n")
            if ref.datapath_sat or ref.builder_err or ref.jump_err:
                f.write("W 0000 00000002\n")            # what the host does: clear the sticky flags
    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    if "TB_DONE" not in res.stdout:
        print(res.stdout, res.stderr)
        sys.exit("simulation did not finish")
    reads = [tuple(int(x, 16) for x in l.split()) for l in open(f"{out}/reads.txt")]

    ok = True
    caps = reads[0][1]
    want_caps = (len(PROFILE_NAMES) << 4) | lnl | (0x100 if lnl else 0)        # bit 8: a jump law per segment
    if caps != want_caps:
        ok = False
        print(f"CAPS register 0x{caps:x}, expected 0x{want_caps:x}")
    pos = 1
    for n, (inp, ref, (label, name, gn, jname, var)) in enumerate(zip(inputs, refs, cases)):
        g = grids[gn]
        status = reads[pos][1]
        cyc = reads[pos + 1][1]
        pos += 2
        bad = 0
        for q in range(len(inp.quotes)):
            for s in range(em.NVS):
                addr, data = reads[pos]
                pos += 1
                got = data - (1 << 32) if data >> 31 else data
                if addr != 0x1000 + 2 * q + s or got != ref.results[q][s]:
                    bad += 1
                    if bad <= 3:
                        print(f"  result mismatch quote {q} set {s}: rtl {got} model {ref.results[q][s]}")
        field = read_dump(f"{out}/field{n}.hex", g)
        fbad = int(np.count_nonzero(field != ref.field))
        exp_status = 0b0010 | (4 if ref.datapath_sat else 0) | (8 if ref.builder_err else 0) | (16 if ref.jump_err else 0)
        exp_cyc = em.engine_cycles(g, inp, lnl)
        good = (bad == 0 and fbad == 0 and status == exp_status and cyc == exp_cyc)
        ok &= good
        nst = sum(h.nsteps for h in inp.schedule)
        what = f"{label}, {name}" + (f" + {jname}" if jname else "") + f", {gn} grid"
        print(f"{what}: {len(inp.schedule)} segments / {nst} steps / {len(inp.quotes)} quotes: "
              f"results {'identical' if bad == 0 else str(bad) + ' MISMATCH'}, "
              f"field {'identical' if fbad == 0 else str(fbad) + ' words differ'}, "
              f"status 0x{status:x} (expected 0x{exp_status:x}), engine reports {cyc} cycles "
              f"(timing model {exp_cyc}) = {cyc / 5e4:.2f} ms at 50 MHz")
    print(f"simulator wall time {el:.1f}s ({args.sim}, {args.lanes or 'no'} jump lanes)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
