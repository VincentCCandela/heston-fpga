#!/usr/bin/env python3
"""Static consistency of the LSV build: what no simulator looks at.

    python3 lsv/tb/check_project.py

  - every Verilog file under lsv/rtl/ is in the Quartus project, every listed file exists, and the shared files
    it borrows from the Heston/Bates design are the ones the testbenches compile;
  - the serial-pin testbench compiles the same sources (the board wrapper aside), the engine testbench a subset;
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
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, HERE)

SHARED = {"rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/uart.v",
          "rtl/top/bus_bridge.v", "rtl/top/esp_link.v"}
BOARD_ONLY = {"lsv/rtl/lsv_c5g_top.v"}


def read(path):
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


def main():
    import run_engine
    import run_lsv_top
    problems = []

    def check(ok, what):
        if not ok:
            problems.append(what)

    qsf = read("lsv/quartus/lsv_c5g.qsf")
    check('PROJECT_REVISION = "lsv_c5g"' in read("lsv/quartus/lsv_c5g.qpf"), "revision not in the .qpf")
    check("TOP_LEVEL_ENTITY lsv_c5g_top" in qsf, "the top-level entity is not lsv_c5g_top")
    rtl = {os.path.relpath(p, ROOT).replace(os.sep, "/") for p in glob.glob(os.path.join(LSV, "rtl", "*.v"))}
    listed = {os.path.normpath(os.path.join("lsv/quartus", m)).replace(os.sep, "/")
              for m in re.findall(r"^set_global_assignment -name VERILOG_FILE (\S+)", qsf, re.M)}
    check(listed == rtl | SHARED, f"Quartus sources differ: missing {sorted((rtl | SHARED) - listed)}, "
          f"unknown {sorted(listed - (rtl | SHARED))}")
    for f in listed:
        check(os.path.exists(os.path.join(ROOT, f)), f"{f} is listed but does not exist")
    for m in re.findall(r"^set_global_assignment -name (?:SDC_FILE|SEARCH_PATH) (\S+)", qsf, re.M):
        check(os.path.exists(os.path.join(LSV, "quartus", m)), f"the project refers to {m}, which does not exist")

    sim_top = {s for s in run_lsv_top.RTL if not s.startswith("lsv/tb/")}
    check(sim_top == (rtl | SHARED) - BOARD_ONLY, f"run_lsv_top.py compiles {sorted(sim_top)}, the project "
          f"{sorted((rtl | SHARED) - BOARD_ONLY)}")
    sim_eng = {os.path.relpath(s, ROOT).replace(os.sep, "/") for s in run_engine.RTL}
    check(sim_eng <= sim_top, f"run_engine.py compiles files the top level does not: {sorted(sim_eng - sim_top)}")

    gen = {os.path.basename(p) for p in glob.glob(os.path.join(LSV, "rtl", "gen", "*"))}
    n_inc = 0
    for f in sorted(rtl):
        for inc in re.findall(r'^\s*`include\s+"([^"]+)"', read(f), re.M):
            n_inc += 1
            check(inc in gen, f"{f} includes {inc}, which lsv/model/gen_rtl.py does not write")
    for h in sorted(p for p in gen if p.endswith(".hex") and not p.startswith("lsv_grid_c") and
                    not p.startswith("lsv_grid_f")):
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
    print(f"{len(rtl)} Verilog files under lsv/rtl/ and {len(SHARED)} shared ones in the project; the serial-pin "
          f"testbench compiles all of them but the board wrapper, the engine testbench a subset; {n_inc} includes, all "
          f"generated; pins as the other builds")
    print("PASS")


if __name__ == "__main__":
    main()
