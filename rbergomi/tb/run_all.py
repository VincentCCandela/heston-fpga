#!/usr/bin/env python3
"""Run every check of the rough Bergomi engine, one after the other, and print a table.

    python3 rbergomi/tb/run_all.py              # everything
    python3 rbergomi/tb/run_all.py --only rtl   # only the steps whose name contains "rtl"

Needs python3 with numpy (no scipy) and Icarus Verilog.  Each step writes its
full output to build/logs_rb/.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = sys.executable
ENG = [PY, "rbergomi/tb/run_rb_engine.py"]

STEPS = [
    ("gen", "regenerate the RTL include files from the model", [PY, "rbergomi/model/gen_rtl.py"]),
    ("project", "Quartus revision, sources, pins and generated files agree with the simulator's build",
     [PY, "rbergomi/tb/check_project.py"]),
    ("model-float", "float64 references: near field, scheme variance, SOE = hybrid, martingale, eta = 0 is "
                    "Black-Scholes, hybrid and SOE against the exact variance process", [PY, "rbergomi/model/rb_float.py"]),
    ("model-fixed", "tables (Gaussian moments, 2^x), vectorised taus88 = scalar taus88",
     [PY, "rbergomi/model/rb_fixed.py"]),
    ("model-paths", "path statistics: integer = float64 path by path, Black-Scholes (eta = 0) against the Black "
                    "formula and an independent simulation of the same dates, the scheme against the exact variance "
                    "process", [PY, "rbergomi/model/exp_paths.py"]),
    ("rtl-btc", "RTL = model: BTC-like set, 2 lanes, 3 expiries", ENG + ["--set", "btc"]),
    ("rtl-spx", "RTL = model: SPX-like set out to a year, 3 lanes, no antithetic pairs",
     ENG + ["--set", "spx", "--P", "3", "--anti", "0"]),
    ("rtl-h05", "RTL = model: H = 1/2, one factor", ENG + ["--set", "h05", "--nf", "1"]),
    ("rtl-eta0", "RTL = model: eta = 0", ENG + ["--set", "eta0"]),
    ("rtl-left", "RTL = model: the left-point step (no leverage term)", ENG + ["--set", "left"]),
    ("rtl-one", "RTL = model: one segment, very rough, rho = -0.95, 1 lane", ENG + ["--set", "one", "--P", "1"]),
    ("rtl-many", "RTL = model: 16 segments (the most), 2 batches", ENG + ["--set", "many", "--nbatch", "2"]),
    ("rtl-wide", "RTL = model: 4 lanes, 4 factors, M = 32", ENG + ["--set", "btc", "--P", "4", "--nf", "4", "--lnm", "5"]),
    ("rtl-nf12", "RTL = model: 12 factors, M = 32", ENG + ["--set", "spx", "--nf", "12", "--lnm", "5", "--nbatch", "2"]),
    ("rtl-build", "RTL = model: the shipped build, 6 lanes, 8 factors, M = 32", ENG + ["--set", "btc", "--P", "6",
                                                                                     "--lnm", "5", "--nbatch", "2"]),
    ("rtl-m64", "RTL = model: M = 64 paths per lane, 16 segments", ENG + ["--set", "many", "--lnm", "6", "--nbatch", "2"]),
    ("rtl-clamp", "RTL = model: every path in the two end bins", ENG + ["--set", "clamp"]),
    ("rtl-sat", "RTL = model: extreme parameters, the datapath saturates (flag and values)", ENG + ["--set", "sat"]),
    ("rtl-raw", "RTL = model: crafted words drive every clamp, paths above 2^8 F_0", ENG + ["--set", "raw"]),
    ("rtl-overrun", "RTL = model: a segment shorter than P steps raises the overrun flag", ENG + ["--set", "overrun"]),
    ("rtl-twice", "RTL = model: a solve after another one (16 segments, other mode) left its state behind",
     ENG + ["--set", "btc", "--twice"]),
    ("rtl-paths", "RTL = model: path statistics - maximum, minimum, Asian average, forward-start return, windows, "
                  "up and down barriers, knocked paths in their own histograms", ENG + ["--set", "paths"]),
    ("rtl-paths-build", "RTL = model: path statistics on the shipped build, 6 lanes, M = 32",
     ENG + ["--set", "paths", "--P", "6", "--lnm", "5", "--nbatch", "2"]),
    ("rtl-paths-m64", "RTL = model: path statistics, M = 64", ENG + ["--set", "paths", "--lnm", "6", "--nbatch", "2"]),
    ("rtl-drop", "RTL = model: knocked paths left out, one lane, 4 steps per expiry (emissions closest together)",
     ENG + ["--set", "drop", "--P", "1", "--per-expiry", "4"]),
    ("rtl-psat", "RTL = model: crafted words saturate the path statistics' keys (status bit 5)",
     ENG + ["--set", "psat"]),
    ("rtl-tight", "RTL = model: one step per segment, a different statistic in each (the path words' timing)",
     ENG + ["--set", "tight", "--P", "1"]),
    ("rtl-paths-twice", "RTL = model: a European solve after a path solve with knocked-path histograms",
     ENG + ["--set", "btc", "--twice", "--before", "paths"]),
    ("skew", "the engine's at-the-money skew follows T^(H-1/2) (four parameter sets)",
     [PY, "rbergomi/model/exp_skew.py", "--quick"]),
    ("top", "the build at the serial pins: a recorded host session, five solves (one with 144 quotes in "
            "several transfers, as the receive FIFO needs, one with path statistics and knocked-path histograms), "
            "a reset while busy", [PY, "rbergomi/tb/run_rb_top.py"]),
    ("top-esp", "the same session through the ESP-01S side of the board (rtl/top/esp_link.v): boot junk, random "
                "pauses, the reset a client going away", [PY, "rbergomi/tb/run_rb_top.py", "--link", "esp"]),
    ("host", "host software on the simulated device: protocol, receive FIFO, live chains (offline), edge prices, "
             "interpolation, calibration, chains; path solves, their edge prices and interpolation",
     [PY, "rbergomi/host/selftest_rb.py"]),
    ("board-script", "the board check's session, run on the simulator against itself (the board itself: "
                     "python3 rbergomi/host/board_check_rb.py)", [PY, "rbergomi/host/board_check_rb.py", "--port", "sim"]),
    ("spread-script", "the Monte Carlo spread study's script on the simulator, two small fits (the study itself "
                      "runs on the board)", [PY, "rbergomi/host/mc_spread_rb.py", "--chain",
                                             "host/data/deribit_btc_options_2026-10-06_short.csv", "--port", "sim",
                                             "--paths", "1024", "--seeds", "2", "--max-solves", "40"]),
    ("exotics-script", "the exotics program on the simulator: a small fit, then barriers, touches, lookbacks, Asians "
                       "and forward-start options at two expiries under rough Bergomi and Black-Scholes",
     [PY, "rbergomi/host/exotics_rb.py", "--chain", "host/data/deribit_btc_options_2026-10-06_short.csv",
      "--port", "sim", "--paths", "1024", "--seeds", "2", "--max-solves", "20", "--days", "2,10",
      "--out", "build/logs_rb/exotics.csv"]),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    logs = os.path.join(ROOT, "build", "logs_rb")
    os.makedirs(logs, exist_ok=True)
    n = ok_n = 0
    rows = []
    for name, what, cmd in STEPS:
        if args.only and args.only not in name:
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
        print(f"[{'ok  ' if ok else 'FAIL'}] {name:12s} {what}  ({el:.0f}s)", flush=True)
        if not ok:
            print("        " + "\n        ".join((res.stdout + res.stderr).strip().splitlines()[-10:]), flush=True)
    print(f"\n{ok_n} of {n} steps passed; logs in build/logs_rb/")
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
        f.write(f"rbergomi/tb/run_all.py{' --only ' + args.only if args.only else ''}\n")
        f.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, "
                f"Python {platform.python_version()}, numpy {numpy.__version__}, {tool_version(['iverilog', '-V'])}\n\n")
        for name, what, ok, el in rows:
            f.write(f"[{'ok  ' if ok else 'FAIL'}] {name:12s} {what}  ({el:.0f}s)\n")
        f.write(f"\n{sum(r[2] for r in rows)} of {len(rows)} steps passed\n")
        for name, what, ok, el in rows:
            text = open(os.path.join(logs, name + ".log")).read()
            text = text.replace(ROOT + os.sep, "").replace(PY, "python3")
            lines = text.rstrip().splitlines()
            keep = [l for l in lines[1:] if l.strip() and "$finish" not in l and "VCD info" not in l]
            f.write(f"\n{'=' * 100}\n{name}: {lines[0]}\n{'-' * 100}\n")
            if len(keep) > 30:
                f.write(f"... ({len(keep) - 30} earlier lines in build/logs_rb/{name}.log)\n")
            f.write("\n".join(l[:400] for l in keep[-30:]) + "\n")


if __name__ == "__main__":
    main()
