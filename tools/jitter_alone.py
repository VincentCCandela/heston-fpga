#!/usr/bin/env python3
"""The README's timing jobs (tools/jitter.py) on the board alone: the board's own processor (docs/all_on_board.md) makes
each job's words, drives the engine on the register bus and reads the results, the computer out of it.

    python3 -s tools/jitter_alone.py --build lsv                  # the LSV processor build's jobs (it must be on the board)
    python3 -s tools/jitter_alone.py --build bates --program      # the build put on the board first (quartus_pgm)
    python3 -s tools/jitter_alone.py --build rbergomi --check     # no board: the same C on this computer and the
                                                                  #   bit-accurate simulator, its results' hashes

    heston     the filter observation (this build's filter: 4 x 1024 particles; the Bates processor build has none)
    bates      the Heston and the Bates solve
    rbergomi   the calibration solve, and of it the fit of the kernel's exponentials
    lsv        the fine and the coarse march, the desk's smiles as raw SVI (the board's surface has no correction)

sw/timing.c is the program; its inputs are tools/jitter.py's own jobs'.  The computer loads it, starts it and leaves it
alone until it is done (the samples stay in the board's memory until then); with --busy once more, every core of the
computer busy.  A run's time is the processor's clock-cycle counter around the job, at 50 MHz; the engine's part is the engine's
own count.  The samples go to --out as tools/jitter.py's do (one JSON file), and tools/jitter.py --report has them.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "sw"))
import jitter  # noqa: E402

CLK_HZ = 50_000_000
MAGIC_JOB, MAGIC_END = 0x544A4F42, 0x54454E44
WARM = 5                                                # sw/timing.c's
NAMES = {1: "pf", 2: "heston", 3: "bates", 4: "rb", 5: "rb_fit", 6: "fine", 7: "coarse"}
PGM = os.path.expanduser("~/intelFPGA_lite/24.1std/quartus/bin/quartus_pgm")
# per build: the project's directory and .sof, the link's baud rate, the program's flags (as sw/build_strategies.py
# builds that model's strategy), the simulator, and which of jitter.py's rows its jobs belong to
BUILDS = {
    "heston": dict(sof="quartus/output_files/heston_soc_c5g.sof", baud=1000000, sim="heston",
                   flags=["-D", "JOBS_PDE", "--lib", "pde,m", "--small", "plat_board"], row="bates"),
    "bates": dict(sof="quartus/output_files/bates_soc_c5g.sof", baud=1000000, sim="bates",
                  flags=["-D", "JOBS_PDE", "--lib", "pde,m", "--small", "plat_board"], row="bates"),
    "rbergomi": dict(sof="rbergomi/quartus/output_files/rbergomi_soc_c5g.sof", baud=1000000, sim="rb",
                     flags=["-D", "JOBS_RB", "--lib", "black,m", "--small", "plat_board,timing"], row="rbergomi"),
    "lsv": dict(sof="lsv/quartus/output_files/lsv_soc_c5g.sof", baud=2000000, sim="lsv",
                flags=["--lite", "-D", "JOBS_LSV", "--lib", "lsv,m", "--small", "plat_board,lsv"], row="lsv"),
}
JOBS = {"heston": ("pf",), "bates": ("heston", "bates"), "rbergomi": ("rb",), "lsv": ("fine", "coarse")}
RUNS = {"pf": 3000, "heston": 300, "bates": 150, "rb": 100, "fine": 200, "coarse": 150}
SECONDS = {"pf": 0.001, "heston": 0.036, "bates": 0.101, "rb": 1.2, "fine": 0.096, "coarse": 0.160}   # a run, about


# ----------------------------------------------------------------------------------------------------
# the jobs' inputs, as a C header
# ----------------------------------------------------------------------------------------------------
def d(v) -> str:
    return float(v).hex()


def arr(vals, f=d) -> str:
    return "{" + ", ".join(f(v) for v in vals) + "}"


def ints(vals) -> str:
    return arr(vals, lambda v: str(int(v)))


def header(build: str, runs: dict) -> tuple:
    """(timing_jobs.h's text, {job: label})."""
    jitter.use_build({"heston": "bates"}.get(build, build))
    L, labels = ["/* the timing jobs' inputs (tools/jitter_alone.py): made by it, not edited */"], {}

    def runs_of(*jobs):
        for j in jobs:
            L.append(f"#ifndef J_RUNS_{j.upper()}\n#define J_RUNS_{j.upper()} {runs.get(j, 0)}\n#endif")
        L.append("#define J_RUNS_ALL (" + " + ".join(f"J_RUNS_{j.upper()}" for j in jobs)
                 + (" + J_RUNS_RB" if "rb" in jobs else "") + ")")
    if build in ("heston", "bates"):
        import numpy as np
        from hestonfpga import market
        import pf_fixed as pf
        rows, now = market.read_snapshot(jitter.CHAIN_SHORT)
        cs = market.build_calib_set(rows, now, min_days=0.5)
        s, j = jitter.PdeJob.SET, jitter.PdeJob.JUMPS
        runs_of("pf", "heston", "bates")
        L += [f"#define J_NT {len(cs.expiries)}", f"#define J_NQ {len(cs.x)}", f"#define J_T {arr(cs.expiries)}",
              f"#define J_X {arr(cs.x)}", f"#define J_IDX {ints(cs.expiry_index)}",
              f"#define J_LAM_MAX {d(jitter.PdeJob.LAM_MAX)}",
              "#define J_HESTON " + arr([s["kappa"], s["theta"], s["sigma"], s["rho"], s["v0"], 0.0, 0.0, 0.1]),
              "#define J_BATES " + arr([s["kappa"], s["theta"], s["sigma"], s["rho"], s["v0"], j["lam"], j["mu_j"],
                                        j["delta"]])]
        # tools/jitter.py PfJob: its model, its prior (init(0.4, seed=1)) and its returns, a trade every 0.3 s
        p = jitter.PfJob.PAR
        dt, nxt = jitter.PfJob("heston")._returns()
        r = [nxt() for _ in range(WARM + runs["pf"])] if runs.get("pf") else [0.0]
        L += [f"#define J_PF_PAR {arr([p['kappa'], p['theta'], p['sigma'], p['rho']])}",
              f"#define J_PF_INIT {{{pf.to_l(0.4) >> 4}u, {int(0.25 * 2 ** 32)}u, 0u, 1u}}",
              f"#define J_PF_DT {d(dt)}", "#define J_PF_HAS_JUMPS 0",
              f"static const double J_PF_R[] = {arr(r)};"]
        assert np.all(np.diff(cs.expiries) > 0.0)
        labels = {"pf": "one particle-filter observation (4 x 1024 particles: the Heston processor build's filter)",
                  "heston": f"one Heston solve of the short-dated sample chain ({len(cs.expiries)} expiries, 50 steps, "
                            f"{len(cs.x)} quotes, short grid)",
                  "bates": f"one Bates solve of the short-dated sample chain ({len(cs.expiries)} expiries, 50 steps, "
                           f"{len(cs.x)} quotes, short grid)"}
    elif build == "rbergomi":
        job = jitter.RbJob(build)
        q, xi0 = job._chain()
        runs_of("rb")
        L += [f"#define J_NT {len(q.expiries)}", f"#define J_NQ {len(q.k)}", f"#define J_T {arr(q.expiries)}",
              f"#define J_XI0 {arr(xi0)}", f"#define J_K {arr(q.k)}", f"#define J_SEG {ints(q.ei)}",
              f"#define J_CALL {ints(q.is_call)}", f"#define J_NPATHS {job.NPATHS}"]
        L += [f"#define J_RB_{k.upper()} {d(v)}" for k, v in job.PAR.items()]
        labels = {"rb": f"one rough Bergomi calibration solve of the short-dated sample chain ({len(q.expiries)} "
                        f"expiries, 105 steps, 16512 paths, {len(q.k)} quotes)",
                  "rb_fit": "of it the fit of the kernel's exponentials"}
    else:
        import lsv_float as lf
        import smiles
        from lsvfpga.chain import programs, quotes_of
        surf = smiles.load(os.path.join(ROOT, "lsv", "data", jitter.LSV_SURFACE))
        sv = lf.SURFACES[jitter.LSV_SURFACE]
        ks, cs = quotes_of(surf)[:2]
        runs_of("fine", "coarse")
        L += [f"#define J_NE {len(surf.T)}", f"#define J_T {arr(surf.T)}",
              "#define J_SVI {" + ", ".join(arr(sm.svi) for sm in surf.smiles) + "}",
              f"#define J_SV {arr([sv.kappa, sv.theta, sv.xi, sv.rho, sv.v0])}"]
        at, flat_k, flat_c = [0], [], []
        for k, c in zip(ks, cs):
            flat_k += list(k)
            flat_c += list(c)
            at.append(len(flat_k))
        L += [f"#define J_K {arr(flat_k)}", f"#define J_CALL {ints(flat_c)}", f"#define J_FROM {ints(at)}"]
        for mr, _ in programs(surf, sv, True):
            seg = ", ".join(f"{{{d(g.dt)}, {g.nsteps}, {int(g.mode == 'hv')}, {d(g.theta)}}}" for g in mr.sched)
            L.append(f"#define J_{mr.name.upper()} {{{lf.PROFILE_NAMES.index(mr.profile)}, "
                     f"{('short', 'fine', 'coarse').index(mr.name)}, {mr.first}, {len(mr.expiries)}, "
                     f"{ints(mr.expiries)}, {len(mr.sched)}, {{{seg}}}, {mr.extrapolate}}}")
            labels[mr.name] = (f"the {mr.name} LSV march of BTC 11 Oct ({sum(g.nsteps for g in mr.sched)} steps, "
                               f"{len(mr.expiries)} expiries, {sum(len(ks[n]) for n in mr.expiries)} quotes, "
                               f"{mr.profile} grid; the smiles' raw SVI)")
    return "\n".join(L) + "\n", labels


# ----------------------------------------------------------------------------------------------------
# the program: for the board, and for this computer (the bit-accurate simulators)
# ----------------------------------------------------------------------------------------------------
def build_dir(build: str) -> str:
    p = os.path.join(ROOT, "build", "soc", f"timing_{build}")
    os.makedirs(p, exist_ok=True)
    return p


def compile_board(build: str, text: str) -> str:
    """The board's program; its .words file."""
    dr = build_dir(build)
    with open(os.path.join(dr, "timing_jobs.h"), "w") as f:
        f.write(text)
    out = os.path.join(dr, "timing")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "sw", "build.py"), os.path.join(ROOT, "sw", "timing.c"),
                        os.path.join(ROOT, "sw", "plat_board.c"), "-I", dr, *BUILDS[build]["flags"], "--out", out],
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"{build}: the board's program does not build:\n{r.stderr[-3000:]}")
    print(f"{build}: {r.stdout.strip().splitlines()[-1]}")
    return out + ".words"


def compile_host(build: str, text: str, defines) -> str:
    dr = build_dir(build)
    with open(os.path.join(dr, "timing_jobs.h"), "w") as f:
        f.write(text)
    fl = BUILDS[build]["flags"]
    job = fl[fl.index("-D") + 1]
    libs = fl[fl.index("--lib") + 1].split(",")
    sw = os.path.join(ROOT, "sw")
    m = [os.path.join(sw, "lib", "m", f) for f in sorted(os.listdir(os.path.join(sw, "lib", "m"))) if f.endswith(".c")]
    exe = os.path.join(dr, "timing_host")
    base = ["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-DHOST_BUILD", "-D" + job, *defines, "-I", dr, "-I", sw,
            "-I", os.path.join(sw, "lib")]
    objs = []
    for f in m:
        o = os.path.join(dr, os.path.basename(f)[:-2] + ".host.o")
        subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-w", "-I", os.path.join(sw, "lib", "m"),
                        "-c", f, "-o", o], check=True)
        objs.append(o)
    subprocess.run(base + [os.path.join(sw, "timing.c"), os.path.join(sw, "host", "main_host.c"),
                           os.path.join(sw, "host", "bus_host.c"), os.path.join(sw, "host", "io_host.c")]
                   + [os.path.join(sw, "lib", n + ".c") for n in libs if n != "m"] + objs + ["-lm", "-o", exe], check=True)
    return exe


def decode(words) -> tuple:
    """([{job, runs, hash, differ, status, clocks, engine}], main's result) from the ring's words; None while they are
    not all there."""
    out, i = [], 0
    while i < len(words):
        if words[i] == MAGIC_END:
            return (out, words[i + 1]) if i + 1 < len(words) else None
        if words[i] != MAGIC_JOB:
            sys.exit(f"the ring is out of step at word {i}: 0x{words[i]:08x}")
        if i + 6 > len(words):
            return None
        job, n, h, differ, status = words[i + 1:i + 6]
        i += 6
        if i + 2 * n > len(words):
            return None
        out.append(dict(job=NAMES[job], runs=n, hash=h, differ=differ, status=status, clocks=words[i:i + 2 * n:2],
                        engine=words[i + 1:i + 2 * n:2]))
        i += 2 * n
    return None


def run_board(program: str, baud: int, port: str, expect: float, busy: bool) -> tuple:
    """Load, start, leave alone for `expect` seconds, then read the samples out: (jobs, seconds from the start to the
    first word)."""
    from hestonfpga import cpu as cp
    from hestonfpga import link as lk
    L = lk.Link(lk.SerialTransport(port, baud=baud, timeout=10.0))
    try:
        L.sync()
        c = cp.Cpu(L)
        c.stop()
        c.load(cp.read_words(program))
        load = jitter.Busy(expect + 900.0) if busy else None
        if load:
            load.__enter__()
        try:
            t0 = time.monotonic()
            c.start()
            time.sleep(expect)
            words, first = [], None
            while True:
                got = c.orders()
                if got and first is None:
                    first = time.monotonic() - t0
                words += got
                res = decode(words)
                if res is not None:
                    break
                if not got:
                    st = c.status()
                    if st["trapped"]:
                        sys.exit(f"the processor trapped: {st}")
                    if time.monotonic() - t0 > expect + 1800.0:
                        sys.exit(f"no end of the jobs: {st}")
                    time.sleep(0.2 if first else 1.0)
        finally:
            if load:
                load.__exit__()
        c.stop()
        return res, first
    finally:
        L.t.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", choices=list(BUILDS), required=True)
    ap.add_argument("--program", action="store_true", help="put the build on the board first (quartus_pgm)")
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--out", default=os.path.join(ROOT, "jitter_runs"))
    ap.add_argument("--note", help="kept with the run")
    ap.add_argument("--busy", action="store_true", help="and again with every core of the computer busy")
    ap.add_argument("--check", action="store_true", help="no board: the results' hashes from the bit-accurate simulator")
    a = ap.parse_args()
    b = BUILDS[a.build]
    runs = {j: n if j in JOBS[a.build] else 0 for j, n in RUNS.items()}
    text, labels = header(a.build, runs)
    if a.check:                                          # one run of each job (the filter: its 3000)
        defs = [f"-DJ_RUNS_{j.upper()}=1" for j in JOBS[a.build] if j != "pf"]
        if a.build != "heston":
            defs += ["-DWARM=0"]
        exe = compile_host(a.build, text, defs)
        out = os.path.join(build_dir(a.build), "host_out.bin")
        subprocess.run([exe], check=True, env=dict(os.environ, BUS=f"sim:{b['sim']}", IO_OUT=out, IO_IN="/dev/null",
                                                   HESTON_FPGA_ROOT=ROOT, BUS_TIMEOUT="900"))
        raw = open(out, "rb").read()
        jobs, rc = decode([int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)])
        for s in jobs:
            print(f"  {s['job']}: results' hash {s['hash']:08x}, status {s['status']:#x}, engine {s['engine'][0]:,} cycles (the "
                  "simulator's count)")
        sys.exit(rc)
    words = compile_board(a.build, text)
    sof = os.path.join(ROOT, b["sof"])
    if a.program:
        r = subprocess.run([PGM, "-c", "1", "-m", "jtag", "-o", f"p;{sof}"], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"programming {b['sof']} failed: {r.stdout[-500:]}")
        print(f"programmed the board with {b['sof']}")
        time.sleep(2.0)
    have = JOBS[a.build]
    expect = sum((runs[j] + WARM) * SECONDS[j] for j in have) * (2.0 if "rb" in have else 1.0) + 1.0
    run = dict(build=b["row"], date=time.strftime("%Y-%m-%dT%H:%M:%S%z"), host=jitter.host_state(), note=a.note,
               core_types={str(k): v for k, v in jitter.core_types().items()}, series=[],
               alone=dict(clk_hz=CLK_HZ, bitstream=os.path.basename(b["sof"]), program="sw/timing.c"))
    for cond in ("idle",) + (("busy",) if a.busy else ()):
        print(f"{a.build}: the jobs on the board alone{', the computer busy' if cond == 'busy' else ''} ({', '.join(have)}; "
              f"about {expect:.0f} s)", flush=True)
        (jobs, rc), first = run_board(words, b["baud"], a.port, expect, cond == "busy")
        if rc:
            sys.exit(f"the program returned {rc}")
        own_s = sum(sum(s["clocks"]) * (1.0 + WARM / s["runs"]) for s in jobs) / CLK_HZ
        print(f"  the first word came {first:.1f} s after the start; the runs' clock cycles add up to {own_s:.1f} s")
        for s in jobs:
            cl = s["clocks"]
            own = [c - e for c, e in zip(cl, s["engine"])]
            print(f"  {s['job']:7s} {s['runs']} runs: {min(cl):,} to {max(cl):,} cycles ({1e3 * sum(cl) / len(cl) / CLK_HZ:.4f} "
                  f"ms), the engine {sorted(set(s['engine']))[:3]}, the processor's work {min(own):,} to {max(own):,}; "
                  f"results' hash {s['hash']:08x}, {s['differ']} runs with another; the engine's status {s['status']:#x}")
            run["series"].append(dict(job=s["job"], label=labels[s["job"]], where="alone", condition=cond,
                                      wall_ns=[c * 20 for c in cl], cycles=s["engine"],
                                      results_hash=f"{s['hash']:08x}",      # (the filter's: over all its runs' results)
                                      digests={} if s["job"] == "pf" else
                                      {f"{s['hash']:08x}": s["runs"] - s["differ"],
                                       **({"others": s["differ"]} if s["differ"] else {})}))
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"{a.build}_alone_{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w") as f:
        json.dump(run, f)
    print(f"samples: {os.path.relpath(path, ROOT)}")


if __name__ == "__main__":
    main()
