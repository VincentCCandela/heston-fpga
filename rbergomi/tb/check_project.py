#!/usr/bin/env python3
"""Static consistency of the rough Bergomi build: what no simulator looks at.

    python3 rbergomi/tb/check_project.py

  - the Quartus revision's build parameters are the simulator's build (rbergomi/host/rbfpga/simdev.py)
    and the defaults of the board wrapper rb_c5g_top.v;
  - every Verilog file under rbergomi/rtl/ is in the project, every listed file exists, and the shared
    files it borrows from the Heston/Bates design are the ones the testbenches compile;
  - the testbenches read the same sources (the board wrapper aside);
  - every `include is a generated file that exists, every .hex has its .vh twin;
  - the pins are the Heston/Bates revisions' pins, character for character (the ESP-01S link's
    with them: rtl/top/esp_link.v, their pull-ups and drive settings too).
"""
from __future__ import annotations

import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RB = os.path.dirname(HERE)
ROOT = os.path.dirname(RB)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(RB, "host"))

SHARED = {"rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/uart.v",
          "rtl/top/bus_bridge.v", "rtl/top/esp_link.v"}
BOARD_ONLY = {"rbergomi/rtl/rb_c5g_top.v"}


def read(path):
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


def main():
    from rbfpga.simdev import BUILD
    import run_rb_engine
    import run_rb_top
    problems = []

    def check(ok, what):
        if not ok:
            problems.append(what)

    qsf = read("rbergomi/quartus/rbergomi_c5g.qsf")
    lines = qsf.splitlines()
    a = next(k for k, l in enumerate(lines) if l.startswith("# >>> build"))
    b = next(k for k, l in enumerate(lines) if l.startswith("# <<< build"))
    params = {}
    for l in lines[a + 1:b]:
        m = re.fullmatch(r"set_parameter -name (\w+) (\d+)", l.strip())
        check(m is not None, f"unexpected line in the build block: {l!r}")
        if m:
            params[m.group(1)] = int(m.group(2))
    check(params == BUILD, f"rbergomi_c5g.qsf builds {params}, the simulator's build is {BUILD}")
    top = read("rbergomi/rtl/rb_c5g_top.v")
    dflt = {m.group(1): int(m.group(2)) for m in re.finditer(r"parameter (\w+)\s*=\s*(\d+)", top)}
    check(dflt == BUILD, f"rb_c5g_top.v defaults {dflt}, the build is {BUILD}")
    check('PROJECT_REVISION = "rbergomi_c5g"' in read("rbergomi/quartus/rbergomi_c5g.qpf"), "revision not in the .qpf")

    rtl = {os.path.relpath(p, ROOT).replace(os.sep, "/") for p in glob.glob(os.path.join(RB, "rtl", "*.v"))}
    listed = {os.path.normpath(os.path.join("rbergomi/quartus", m)).replace(os.sep, "/")
              for m in re.findall(r"^set_global_assignment -name VERILOG_FILE (\S+)", qsf, re.M)}
    check(listed == rtl | SHARED, f"Quartus sources differ: missing {sorted((rtl | SHARED) - listed)}, "
          f"unknown {sorted(listed - (rtl | SHARED))}")
    for f in listed:
        check(os.path.exists(os.path.join(ROOT, f)), f"{f} is listed but does not exist")
    for m in re.findall(r"^set_global_assignment -name (?:SDC_FILE|SEARCH_PATH) (\S+)", qsf, re.M):
        check(os.path.exists(os.path.join(RB, "quartus", m)), f"the project refers to {m}, which does not exist")

    sim_top = {s for s in run_rb_top.RTL if not s.startswith("rbergomi/tb/")}
    check(sim_top == (rtl | SHARED) - BOARD_ONLY, f"run_rb_top.py compiles {sorted(sim_top)}")
    sim_eng = {s for s in run_rb_engine.RTL if not s.startswith("rbergomi/tb/")}
    check(sim_eng <= sim_top, f"run_rb_engine.py compiles files the top level does not: {sorted(sim_eng - sim_top)}")

    gen = {os.path.basename(p) for p in glob.glob(os.path.join(RB, "rtl", "gen", "*"))}
    n_inc = 0
    for f in sorted(rtl):
        for inc in re.findall(r'^\s*`include\s+"([^"]+)"', read(f), re.M):
            n_inc += 1
            check(inc in gen, f"{f} includes {inc}, which rbergomi/model/gen_rtl.py does not write")
    for h in sorted(p for p in gen if p.endswith(".hex")):
        check(h[:-4] + ".vh" in gen, f"{h} has no .vh twin")

    pin_keys = ("PIN_", "IO_STANDARD", "WEAK_PULL_UP_RESISTOR", "CURRENT_STRENGTH_NEW", "SLEW_RATE")
    pins = lambda text: "\n".join(re.sub(r"\s+", " ", l.strip()) for l in text.splitlines()
                                  if any(k in l for k in pin_keys) and not l.startswith("#"))
    check(pins(qsf) == pins(read("quartus/bates_c5g.qsf")), "the pins differ from the Heston/Bates revisions")
    check(qsf.count("set_location_assignment") == 31, "expected 31 pin assignments (22, and the ESP-01S link's 9)")

    if problems:
        print("\n".join("PROBLEM: " + p for p in problems))
        print("FAIL")
        sys.exit(1)
    print(f"Quartus revision rbergomi_c5g builds {BUILD} = the simulator's build = the wrapper's defaults")
    print(f"{len(rtl)} Verilog files under rbergomi/rtl/ and {len(SHARED)} shared ones in the project; the serial-pin "
          f"testbench compiles all of them but the board wrapper; {n_inc} includes, all generated; pins as the other builds")
    print("PASS")


if __name__ == "__main__":
    main()
