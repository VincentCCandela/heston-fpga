#!/usr/bin/env python3
"""Run every check in the project, one after the other, and print a table.

    python3 tb/run_all.py            # everything: 44 steps, about 27 minutes on two cores
    python3 tb/run_all.py --quick    # short schedules and small filters: 38 steps, about 15 minutes
    python3 tb/run_all.py --only pf  # only the steps whose name contains "pf"

Needs python3 with numpy and scipy, Icarus Verilog and Verilator (5.x, for
`--binary --timing`).  Each step writes its full output to build/logs/.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def steps(quick: bool):
    full = [] if quick else ["--full"]
    core = [PY, "tb/run_pde_core.py", "--sim", "verilator"]
    jump = [PY, "tb/run_pde_jump.py", "--sim", "verilator"]
    eng = [PY, "tb/run_pde_engine.py"]
    small = [PY, "tb/run_pf_engine.py", "--sim", "iverilog", "--P", "2", "--lnp", "6", "--lnm", "3", "--nobs", "24"]
    s = [
        ("gen", "regenerate RTL include files from the models", [PY, "model/gen_rtl.py"]),
        ("project", "Quartus revisions, source lists and generated files agree", [PY, "tb/check_project.py"]),
        ("model-pde", "PDE engine model against the closed form", [PY, "model/engine_model.py"]),
        ("model-bates", "Bates in float64: operator identities, prices against the closed form", [PY, "model/bates_float.py"]),
        ("model-jump", "Bates in fixed point: the jump unit's model against float64", [PY, "model/jump_fixed.py"]),
        ("model-pf", "particle filter tables and random numbers", [PY, "model/pf_fixed.py"]),
        ("div3", "tri-divider unit test", [PY, "tb/run_div3.py"]),
        # ---- PDE datapath ---------------------------------------------------------------------
        ("core-trace", "PDE datapath, every array after every pass (Douglas step)", [PY, "tb/run_pde_core.py", "--trace"]),
        ("core-trace-hv", "PDE datapath, every array after every pass (HV step)",
         [PY, "tb/run_pde_core.py", "--trace", "--hv-first"]),
        ("core", "PDE datapath, whole schedule", core + full),
        ("core-mkt", "PDE datapath, market-fit parameters", core + ["--set", "mkt-fit"] + full),
        ("core-short", "PDE datapath on the short x grid (rows with their own binary point)", core + ["--grid", "short"] + full),
        # ---- jump unit and Bates steps -----------------------------------------------------------
        ("jump", "jump unit alone, 32 lanes: kernel coefficients and one sweep", jump),
        ("jump-short", "jump unit, short grid, equity-size jumps", jump + ["--grid", "short", "--set", "equity"]),
        ("jump-16", "jump unit, 16 lanes, short grid, very small jumps", jump + ["--lnl", "4", "--grid", "short", "--set", "tiny"]),
        ("jump-clamp", "jump unit, coefficients forced into saturation (flag and values)", jump + ["--set", "btc", "--jsh", "7"]),
        ("core-bates", "PDE datapath with the jump unit, every array after every pass of a Bates step",
         core + ["--trace", "--lanes", "32", "--bates", "btc"]),
        ("core-bates-s", "PDE datapath, Bates steps on the short grid, whole schedule",
         core + ["--lanes", "32", "--bates", "equity", "--grid", "short"] + full),
        ("core-jump-off", "PDE datapath with the jump unit, Heston steps", core + ["--lanes", "32"]),
        # ---- table builder, engine ------------------------------------------------------------------
        ("builder", "table builder, all parameter sets", [PY, "tb/run_pde_builder.py", "--set", "all"] + full),
        ("builder-short", "table builder on the short x grid", [PY, "tb/run_pde_builder.py", "--set", "all", "--grid", "short"]),
        ("engine", "PDE engine behind its register bus (as in the Heston build)", eng + ["--set", "all"] + full),
        ("engine-short", "PDE engine, short x grid", eng + ["--grid", "short", "--set", "all"]),
        ("engine-mix", "PDE engine with the jump unit: Heston and Bates solves interleaved on both grids",
         eng + ["--lanes", "32", "--mix"] + full),
        ("engine-mix0", "the same sequence on the engine without the jump unit (jump registers absent)", eng + ["--mix"]),
        ("engine-16", "the same sequence with a jump unit of 16 lanes", eng + ["--lanes", "16", "--mix"]),
        # ---- particle filter ----------------------------------------------------------------------------
        ("pf-2x64", "particle filter, 2 x 64, Icarus", small),
        ("pf-3x128", "particle filter, 3 x 128 (odd element count), outliers",
         [PY, "tb/run_pf_engine.py", "--sim", "iverilog", "--P", "3", "--lnp", "7", "--lnm", "4", "--nobs", "20",
          "--outliers"]),
        ("pf-degen", "particle filter, a step with zero total weight",
         [PY, "tb/run_pf_engine.py", "--sim", "iverilog", "--degenerate"]),
        ("pf-8x256", "particle filter, 8 x 256, outliers",
         [PY, "tb/run_pf_engine.py", "--P", "8", "--lnp", "8", "--lnm", "5", "--nobs", "48", "--outliers",
          "--seed", "0xC0FFEE11"]),
        ("pf-jump-2x64", "jump-aware filter, 2 x 64, jumps on, a path with jumps", small + ["--bates"]),
        ("pf-joff-2x64", "jump-aware filter, 2 x 64, jumps off: must be the Heston filter's bits", small + ["--jump-build", "--outliers"]),
    ]
    if not quick:
        s += [
            ("pf-4x1024", "particle filter, 4 x 1024 (the Heston build)", [PY, "tb/run_pf_engine.py", "--nobs", "64"]),
            ("pf-1s", "particle filter, 4 x 1024, one-second bars",
             [PY, "tb/run_pf_engine.py", "--nobs", "32", "--dt-seconds", "1", "--seed", "0x00000001"]),
            ("pf-2x1024", "particle filter, 2 x 1024, outliers",
             [PY, "tb/run_pf_engine.py", "--P", "2", "--nobs", "40", "--outliers", "--seed", "0x5EED0001"]),
            ("pf-jump", "jump-aware filter, 2 x 1024, jumps on (the Bates build)",
             [PY, "tb/run_pf_engine.py", "--P", "2", "--nobs", "48", "--bates"]),
            ("pf-joff", "jump-aware filter, 2 x 1024, jumps off (the Bates build running the Heston filter)",
             [PY, "tb/run_pf_engine.py", "--P", "2", "--nobs", "40", "--jump-build", "--outliers", "--seed", "0x5EED0001"]),
            ("pf-jump-4", "jump-aware filter, 4 x 1024 (not a shipped build)",
             [PY, "tb/run_pf_engine.py", "--nobs", "32", "--bates", "--seed", "0x0BADF00D"]),
        ]
    s += [
        ("top", "Heston build at the serial pins: session, flooded link, reset, both engines at once",
         [PY, "tb/run_top.py"]),
        ("top-bates", "Bates build at the serial pins: the same with Bates solves and the jump-aware filter",
         [PY, "tb/run_top.py", "--build", "bates"]),
        ("esp-link", "link switch and ESP-01S glue alone: the three modes, filters, restart pulses",
         [PY, "tb/run_esp_link.py"]),
        ("top-esp", "Heston build through the ESP-01S side: boot junk, random pauses, clients that leave",
         [PY, "tb/run_top.py", "--link", "esp"]),
        ("esp01s", "ESP-01S settings: the firmware's parser (gcc) against esp01s/scripts/flash.py",
         [PY, "esp01s/test/run_tests.py"]),
        ("host", "host software on the simulated device", [PY, "host/selftest.py"] + ([] if not quick else ["--quick"])),
    ]
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--only", default="", help="run only steps whose name contains this text")
    args = ap.parse_args()
    logs = os.path.join(ROOT, "build", "logs")
    os.makedirs(logs, exist_ok=True)
    rows = []
    failed = False
    for name, what, cmd in steps(args.quick):
        if args.only and args.only not in name:
            continue
        t0 = time.time()
        res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        el = time.time() - t0
        with open(os.path.join(logs, name + ".log"), "w") as f:
            f.write("$ " + " ".join(cmd) + "\n" + res.stdout + res.stderr)
        ok = res.returncode == 0
        failed |= not ok
        rows.append((name, what, ok, el))
        print(f"[{'ok  ' if ok else 'FAIL'}] {name:13s} {what}  ({el:.0f}s)", flush=True)
        if not ok:
            print("        " + "\n        ".join((res.stdout + res.stderr).strip().splitlines()[-12:]), flush=True)
    print(f"\n{sum(r[2] for r in rows)} of {len(rows)} steps passed; logs in build/logs/")
    write_report(os.path.join(logs, "report.txt"), rows, args)
    sys.exit(1 if failed else 0)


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
    logs = os.path.dirname(path)
    with open(path, "w") as f:
        f.write(f"tb/run_all.py{' --quick' if args.quick else ''}{' --only ' + args.only if args.only else ''}\n")
        import numpy
        import scipy
        f.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, "
                f"Python {platform.python_version()}, numpy {numpy.__version__}, scipy {scipy.__version__}, "
                f"{tool_version(['iverilog', '-V'])}, {tool_version(['verilator', '--version'])}\n\n")
        for name, what, ok, el in rows:
            f.write(f"[{'ok  ' if ok else 'FAIL'}] {name:13s} {what}  ({el:.0f}s)\n")
        f.write(f"\n{sum(r[2] for r in rows)} of {len(rows)} steps passed\n")
        for name, what, ok, el in rows:
            text = open(os.path.join(logs, name + ".log")).read()
            text = text.replace(ROOT + os.sep, "").replace(PY, "python3")       # no machine-specific paths
            lines = text.rstrip().splitlines()
            keep = [l for l in lines[1:] if l.strip() and "$finish" not in l]
            f.write(f"\n{'=' * 100}\n{name}: {lines[0]}\n{'-' * 100}\n")
            if len(keep) > 28:
                f.write(f"... ({len(keep) - 28} earlier lines in build/logs/{name}.log)\n")
            f.write("\n".join(l[:400] for l in keep[-28:]) + "\n")


if __name__ == "__main__":
    main()
