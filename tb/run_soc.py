#!/usr/bin/env python3
"""The board's processor (rtl/soc/soc.v) in the Heston build, in simulation: build a program (sw/build.py),
load it into the SRAM model, start the processor as the host does, and check what it reports.

    python3 tb/run_soc.py                    # the smoke test (sw/smoke.c)
    python3 tb/run_soc.py --sim verilator
"""
import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tb"))
from run_top import RTL  # noqa: E402

SOC = ["rtl/third_party/picorv32/picorv32.v", "rtl/soc/soc.v", "rtl/soc/sram_ctrl.v", "rtl/soc/bus_arb.v",
       "tb/soc/sram_model.v", "tb/soc/tb_soc.v"]


def build_sw(src, out, incs=()):
    subprocess.run([sys.executable, os.path.join(ROOT, "sw", "build.py"), src, "--out", out] +
                   [f"-I{i}" for i in incs], check=True, cwd=ROOT)


def simulate(sim, hexfile, cycles, build):
    srcs = [os.path.join(ROOT, s) for s in RTL + SOC]
    incs = [f"-I{ROOT}/rtl/pde/gen", f"-I{ROOT}/rtl/pf/gen"]
    defs = ["-DWITH_SOC"]
    os.makedirs(build, exist_ok=True)
    if sim == "iverilog":
        exe = os.path.join(build, "tb_soc.vvp")
        subprocess.run(["iverilog", "-g2005", "-s", "tb_soc", "-o", exe] + incs + defs + srcs, check=True, cwd=ROOT)
        cmd = ["vvp", "-n", exe, f"+sram={hexfile}", f"+cycles={cycles}"]
    else:
        mdir = os.path.join(build, "obj_soc")
        subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                        "-Wno-STMTDLY", "-Wno-INITIALDLY", "-Wno-MULTIDRIVEN", "-O3", "--top-module", "tb_soc",
                        "--Mdir", mdir, "-o", "tb_soc"] + incs + defs + srcs, check=True, cwd=ROOT,
                       stdout=subprocess.DEVNULL)
        cmd = [os.path.join(mdir, "tb_soc"), f"+sram={hexfile}", f"+cycles={cycles}"]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT).stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="iverilog")
    ap.add_argument("--cycles", type=int, default=2_000_000)
    ap.add_argument("--test", choices=["smoke", "replay", "all"], default="all")
    a = ap.parse_args()
    build = os.path.join(ROOT, "build", "soc")
    ok = True
    if a.test in ("smoke", "all"):
        ok &= smoke(a, build)
    if a.test in ("replay", "all"):
        ok &= replay(a, build)
    sys.exit(0 if ok else 1)


def replay(a, build):
    """A Heston solve recorded on the simulator, replayed by the processor on the PDE engine's RTL."""
    os.makedirs(build, exist_ok=True)
    subprocess.run([sys.executable, "-s", os.path.join(ROOT, "tb", "soc", "session_to_c.py"), "--out",
                    os.path.join(build, "session.h")], check=True, cwd=ROOT)
    out = os.path.join(build, "replay")
    build_sw(os.path.join(ROOT, "sw", "replay.c"), out, incs=[build])
    log = simulate(a.sim, out + ".sram.hex", max(a.cycles, 20_000_000), build)
    words = [int(w, 16) for w in re.findall(r"^W ([0-9a-f]{8})$", log, re.M)]
    esp = bytes(int(b, 16) for b in re.findall(r"^ESP ([0-9a-f]{2})$", log, re.M))
    trap = re.search(r"^TRAP (\d)", log, re.M)
    ok = bool(trap and trap.group(1) == "0" and len(words) == 5 and words[0] == 0x52504C59 and words[1] == 22
              and words[2] == 0 and esp == b"OK\n")
    print(f"[{'ok  ' if ok else 'FAIL'}] the processor drives the PDE engine as the host does: a Heston solve "
          f"recorded on the simulator, replayed on the register bus: "
          + (f"{words[1]} words read, {words[2]} differ from the simulator's, {words[4]:,} cycles"
             if len(words) == 5 else log.strip()[-800:]))
    return ok


def smoke(a, build):
    out = os.path.join(build, "smoke")
    build_sw(os.path.join(ROOT, "sw", "smoke.c"), out)
    log = simulate(a.sim, out + ".sram.hex", a.cycles, build)
    words = [int(w, 16) for w in re.findall(r"^W ([0-9a-f]{8})$", log, re.M)]
    esp = bytes(int(b, 16) for b in re.findall(r"^ESP ([0-9a-f]{2})$", log, re.M))
    trap = re.search(r"^TRAP (\d)", log, re.M)
    prog = re.search(r"^PROGRESS ([0-9a-f]{8})", log, re.M)
    ok = (trap and trap.group(1) == "0" and prog and int(prog.group(1), 16) == 0x80000000 and len(words) == 7
          and words[0] == 0x534F4321 and words[1] == words[2] == 0x48535431 and words[3] == 50_000_000
          and words[4] == 1414213562 and words[6] == 0 and esp == b"OK\n")
    print(f"[{'ok  ' if ok else 'FAIL'}] the processor in the Heston build: boots from the SRAM, reads the build's ID "
          f"through its own register and the engines' bus, the M extension, soft float, the cycle counter "
          f"({words[5] if len(words) > 5 else '?'} cycles for an empty loop of 100), the orders ring, the UART to "
          f"the ESP-01S ({esp!r})")
    return ok


if __name__ == "__main__":
    main()
