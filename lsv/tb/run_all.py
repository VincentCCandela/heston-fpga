#!/usr/bin/env python3
"""Run every check of the LSV engine, one after the other, and print a table.

    python3 -s lsv/tb/run_all.py              # everything
    python3 -s lsv/tb/run_all.py --only rtl   # only the steps whose name contains "rtl"
    python3 -s lsv/tb/run_all.py --quick      # no full marches or chains (about two minutes)

Needs python3 with numpy (scipy for the host's fit: python3 -s on this machine), Icarus Verilog and Verilator.
Each step writes its full output to lsv/build/logs/.  CPU-heavy: run it under tools/spread.py.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

LSV = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(LSV)
PY = [sys.executable, "-s"]
ENG = PY + ["lsv/tb/run_engine.py", "--sim", "verilator"]

STEPS = [
    ("gen", "regenerate the RTL include files and ROMs from the models", PY + ["lsv/model/gen_rtl.py"], False),
    ("project", "Quartus project, sources, includes and pins agree with the simulators' builds",
     PY + ["lsv/tb/check_project.py"], False),
    ("model-float", "float64 design: operators against dense matrices, Heston against its closed form, the marks "
                    "of the saved chains (one with an expiry 1 hour away: its own march)", PY + ["lsv/model/lsv_float.py"], True),
    ("model-fixed", "the integer model against float64 on the saved chains (prices and implied vols); the second "
                    "density (bumped start, moving barriers, a maturity between expiries) against float64",
     PY + ["lsv/model/lsv_fixed.py"], True),
    ("model-products", "float64 second density: started at 0 it is the first; Black-Scholes knock-outs and touches "
                       "against the closed forms", PY + ["lsv/model/products.py"], False),
    ("model-american", "float64 backward march (American exercise): the premium against the binomial tree in "
                       "Black-Scholes's limit, with and without a dividend", PY + ["lsv/model/american.py"], True),
    ("model-lfp", "the LF processor's programs = lsv_fixed.dupire, Leverage.combine and unit; the smiles it "
                  "evaluates = the float64 surface to 2e-7", PY + ["lsv/model/lfp.py"], False),
    ("rtl-lf", "LF units = lfloat (mul, add, div, sqrt, norm, to_fix, prod with 47-bit data, lt)",
     PY + ["lsv/tb/run_lf.py"], False),
    ("rtl-lf-42", "LF units, prod with 42-bit data", PY + ["lsv/tb/run_lf.py", "--pdw", "42", "--seed", "2"], False),
    ("rtl-lf-56", "LF units, prod with 56-bit data (the pricer's)", PY + ["lsv/tb/run_lf.py", "--pdw", "56",
                                                                          "--seed", "3"], False),
    ("rtl-stencil", "the explicit operator = Datapath.explicit_T", PY + ["lsv/tb/run_stencil.py"], False),
    ("rtl-xsolve", "the x solve (elimination and substitution) = Datapath.factors, xsolve_T",
     PY + ["lsv/tb/run_xsolve.py"], False),
    ("rtl-vsolve", "the v solve = Datapath.vsolve_T", PY + ["lsv/tb/run_vsolve.py"], False),
    ("rtl-stencil-b", "the backward operator (difference form) = Datapath.explicit_B",
     PY + ["lsv/tb/run_stencil.py", "--bwd"], False),
    ("rtl-xsolve-b", "the backward x solve = Datapath.factors_B, xsolve_B", PY + ["lsv/tb/run_xsolve.py", "--bwd"],
     False),
    ("rtl-vsolve-b", "the backward v solve = Datapath.vsolve_B", PY + ["lsv/tb/run_vsolve.py", "--bwd"], False),
    ("rtl-builder", "the table builder = lsv_builder.Builder: every table word of every segment of the saved "
                    "chains, stiff parameters, a clamping case (the err flag)", PY + ["lsv/tb/run_builder.py"], False),
    ("rtl-rowprice", "row sums and pricer = Datapath.row_sums, node_prices, quote_price (fine grid)",
     PY + ["lsv/tb/run_rowprice.py"], False),
    ("rtl-rowprice-c", "row sums and pricer, coarse grid", PY + ["lsv/tb/run_rowprice.py", "--profile", "coarse",
                                                                 "--seed", "2"], False),
    ("rtl-lfp", "the LF processor = the model: the Dupire, combiner (with and without the trend, clamped), smile "
                "and unit programs on both grids, clock counts", PY + ["lsv/tb/run_lfp.py"], False),
    ("rtl-gather", "the smile pieces of the rows = lfp.gather: every expiry kind of the saved surfaces, both grids, "
                   "clock counts", PY + ["lsv/tb/run_gather.py"], False),
    ("rtl-alt", "the pipelined Dupire unit and combiner (lsv/rtl/alt, not in the build) = the model",
     ["sh", "-c", f"{sys.executable} -s lsv/tb/alt/run_dupire.py && {sys.executable} -s lsv/tb/alt/run_combiner.py"],
     False),
    ("rtl-engine-hv", "engine = run_program: fine grid, leverage, 3 expiries", ENG + ["--expiries", "3", "--steps",
                                                                                     "12", "--damping", "2"], False),
    ("rtl-engine-heston", "engine = run_program: coarse grid, leverage off (Heston)",
     ENG + ["--expiries", "3", "--steps", "10", "--damping", "2", "--lev", "0", "--profile", "coarse"], False),
    ("rtl-engine-douglas", "engine = run_program: Douglas steps only",
     ENG + ["--expiries", "2", "--steps", "8", "--damping", "2", "--mode", "douglas"], False),
    ("rtl-engine-eth", "engine = run_program: ETH, coarse grid, 4 expiries",
     ENG + ["--chain", "eth_2026-10-11", "--profile", "coarse", "--expiries", "4", "--steps", "14", "--damping",
            "2"], False),
    ("rtl-engine-second", "engine = run_program: the second density from F x 1.01, barrier rows moving per segment",
     ENG + ["--expiries", "3", "--steps", "12", "--second", "0.00995", "--down", "-0.06", "--up", "0.08", "--moving"],
     False),
    ("rtl-engine-second-c", "engine = run_program: the second density, ETH, coarse grid, moving barriers",
     ENG + ["--chain", "eth_2026-10-11", "--profile", "coarse", "--expiries", "4", "--steps", "14", "--damping", "2",
            "--second", "0.0198", "--down", "-0.3", "--up", "0.25", "--moving"], False),
    ("rtl-engine-second-d", "engine = run_program: the second density, Douglas steps, a lower barrier only",
     ENG + ["--expiries", "2", "--steps", "8", "--mode", "douglas", "--second", "0.0198", "--down", "-0.05"], False),
    ("rtl-engine-second-f", "engine = run_program: the second density absorbed only at every third step from the "
                            "second (fixings: segment word 12)",
     ENG + ["--expiries", "3", "--steps", "24", "--second", "0.00995", "--down", "-0.06", "--up", "0.08", "--moving",
            "--absorb", "2,3"], False),
    ("rtl-engine-am", "engine = run_backward: a march keeping its snapshots, then an American put at the money "
                      "(every node)", ENG + ["--expiries", "2", "--steps", "8", "--damping", "2", "--backward", "0.0",
                                             "--bsteps", "12"], False),
    ("rtl-engine-am-c", "engine = run_backward: SPY, coarse grid, an American call in the money",
     ENG + ["--chain", "spy_2026-10-16", "--profile", "coarse", "--expiries", "3", "--steps", "10", "--damping", "2",
            "--backward", "-0.5", "--call", "--bsteps", "14"], False),
    ("rtl-engine-eu-b", "engine = run_backward: a European put, leverage off",
     ENG + ["--expiries", "2", "--steps", "8", "--damping", "2", "--lev", "0", "--backward", "-1.0", "--european",
            "--bsteps", "10"], False),
    ("rtl-engine-full", "engine = run_program: the whole fine march of BTC 11 Oct (120 steps)",
     ENG + ["--full", "--profile", "fine"], True),
    ("rtl-engine-full-c", "engine = run_program: the whole coarse march of BTC 9 Oct (200 steps)",
     ENG + ["--full", "--profile", "coarse", "--chain", "btc_2026-10-09"], True),
    ("rtl-engine-full-2", "engine = run_program: the whole fine march of BTC 11 Oct with the second density from "
                          "F x 1.01 (124 steps)", ENG + ["--full", "--profile", "fine", "--second", "0.00995"], True),
    ("rtl-engine-full-am", "engine = run_backward: the whole fine march of BTC 11 Oct with its snapshots, then an "
                           "American put at the money (120 steps)",
     ENG + ["--full", "--profile", "fine", "--backward", "0.0", "--bsteps", "120"], True),
    ("top", "the build at the serial pins: a recorded host session, three marches, a reset while busy",
     PY + ["lsv/tb/run_lsv_top.py"], False),
    ("rtl-esp-rate", "the 1 to 2 Mbaud converter of the ESP-01S link alone (lsv/rtl/esp_rate.v): wires with SW0 down, "
                     "both directions, its hold, the module's pauses, a reset", PY + ["lsv/tb/run_esp_rate.py"], False),
    ("top-esp", "the same session through the ESP-01S side of the board (rtl/top/esp_link.v) and the 1 to 2 Mbaud "
                "converter (lsv/rtl/esp_rate.v): boot junk, random pauses, the reset a client going away",
     PY + ["lsv/tb/run_lsv_top.py", "--link", "esp"], False),
    ("host", "host software on the simulated device: program words (the second density's too), decoding, a chain, "
             "the engine-priced Heston fit, greeks and a barrier option against float64, American options (the words, "
             "the pricer against float64), US stock options from files",
     PY + ["lsv/host/selftest_lsv.py"], True),
    ("board-script", "the board check's session on the simulator against itself, products included (the board "
                     "itself: python3 -s lsv/host/board_check_lsv.py)",
     PY + ["lsv/host/board_check_lsv.py", "--port", "sim", "--allow-sim", "--surfaces", "surface_eth_2026-10-11.json"],
     True),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--quick", action="store_true", help="leave out the long steps (full marches, chains)")
    args = ap.parse_args()
    logs = os.path.join(LSV, "build", "logs")
    os.makedirs(logs, exist_ok=True)
    n = ok_n = 0
    rows = []
    for name, what, cmd, long_ in STEPS:
        if args.only and args.only not in name:
            continue
        if args.quick and long_:
            continue
        t0 = time.time()
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        el = time.time() - t0
        with open(os.path.join(logs, name + ".log"), "w") as f:
            f.write("$ " + " ".join(cmd) + "\n" + res.stdout + res.stderr)
        ok = res.returncode == 0
        n += 1
        ok_n += ok
        rows.append((name, what, ok, el))
        print(f"[{'ok  ' if ok else 'FAIL'}] {name:18s} {what}  ({el:.0f}s)", flush=True)
        if not ok:
            print("        " + "\n        ".join((res.stdout + res.stderr).strip().splitlines()[-10:]), flush=True)
    print(f"\n{ok_n} of {n} steps passed; logs in lsv/build/logs/")
    write_report(os.path.join(logs, "report.txt"), rows, args)
    sys.exit(0 if ok_n == n else 1)


def tool_version(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()
        return out[0] if out else "?"
    except OSError:
        return "not found"


def write_report(path, rows, args):
    """One file with the table and the last lines every step printed."""
    import datetime
    import platform
    import numpy
    logs = os.path.dirname(path)
    with open(path, "w") as f:
        f.write(f"lsv/tb/run_all.py{' --only ' + args.only if args.only else ''}{' --quick' if args.quick else ''}\n")
        f.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, "
                f"Python {platform.python_version()}, numpy {numpy.__version__}, {tool_version(['iverilog', '-V'])}, "
                f"{tool_version(['verilator', '--version'])}\n\n")
        for name, what, ok, el in rows:
            f.write(f"[{'ok  ' if ok else 'FAIL'}] {name:18s} {what}  ({el:.0f}s)\n")
        f.write(f"\n{sum(r[2] for r in rows)} of {len(rows)} steps passed\n")
        for name, what, ok, el in rows:
            text = open(os.path.join(logs, name + ".log")).read()
            text = text.replace(ROOT + os.sep, "").replace(sys.executable, "python3")
            lines = text.rstrip().splitlines()
            keep = [l for l in lines[1:] if l.strip() and "$finish" not in l and "VCD info" not in l
                    and "Warning" not in l and not l.lstrip().startswith(("|", ":")) and "note:" not in l]
            f.write(f"\n{'=' * 100}\n{name}: {lines[0]}\n{'-' * 100}\n")
            if len(keep) > 30:
                f.write(f"... ({len(keep) - 30} earlier lines in lsv/build/logs/{name}.log)\n")
            f.write("\n".join(l[:400] for l in keep[-30:]) + "\n")


if __name__ == "__main__":
    main()
