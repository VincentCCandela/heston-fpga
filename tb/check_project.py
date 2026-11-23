#!/usr/bin/env python3
"""Static consistency of the things no simulator looks at.

The Quartus project is never compiled by the test suite, so a source file
missing from it, or two revisions that have drifted apart, would only show
on the day of the first compilation.  This script checks, without running
any tool:

  - both revisions are in the project file and their settings files are
    identical apart from the header comment and the build parameters;
  - the build parameters are the ones the simulator's builds use
    (host/hestonfpga/simdev.py), and the defaults of the board wrapper are
    the Heston build;
  - every Verilog file under rtl/ is in the project (rtl/top/sys_pll.v, which
    is optional, as a comment), and every listed file exists;
  - the simulations and the Yosys estimate read the same files;
  - every `include of the RTL is a generated file that exists.

    python3 tb/check_project.py
"""
from __future__ import annotations

import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "tb"))

OPTIONAL = {"rtl/top/sys_pll.v"}                 # needs the USE_PLL macro
BOARD_ONLY = {"rtl/top/c5g_top.v"} | OPTIONAL    # not part of the simulated top level
REVISIONS = {"heston": "heston_c5g", "bates": "bates_c5g"}
ESP_PINS = ("SW[0]", "SW[1]", "KEY[0]", "KEY[1]", "ESP_RX", "ESP_TX", "ESP_RUN_n", "ESP_GPIO0", "ESP_RST_n")
PULLED_UP = ("ESP_RX", "ESP_RUN_n", "ESP_GPIO0", "ESP_RST_n")    # the link reads idle without the module


def read(path):
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


def split_qsf(text):
    """-> (parameters of the build block, everything else without the header comment).  The build block may
    also set the fitter's seed, which can differ between revisions (quartus/README.txt)."""
    lines = text.splitlines()
    a = next(k for k, l in enumerate(lines) if l.startswith("# >>> build"))
    b = next(k for k, l in enumerate(lines) if l.startswith("# <<< build"))
    assert all(l.startswith("#") for l in lines[:a]), "something other than comments before the build block"
    params = {}
    for l in lines[a + 1:b]:
        if re.fullmatch(r"set_global_assignment -name SEED \d+", l.strip()):
            continue
        m = re.fullmatch(r"set_parameter -name (\w+) (\d+)", l.strip())
        assert m, f"unexpected line in the build block: {l!r}"
        params[m.group(1)] = int(m.group(2))
    # When it compiles a revision Quartus may save its file again: it adds LAST_QUARTUS_VERSION (bookkeeping,
    # not a setting), squeezes the spaces that align the columns, and renames TIMEQUEST_* to TIMING_ANALYZER_*.
    # None of that changes a setting, so none of it counts as a difference.
    rest = []
    for l in lines[b + 1:]:
        if l.startswith("set_global_assignment -name LAST_QUARTUS_VERSION"):
            continue
        l = re.sub(r"(?<=\S)[ \t]+", " ", l.rstrip()) if not l.startswith("#") else l.rstrip()
        rest.append(l.replace("-name TIMEQUEST_", "-name TIMING_ANALYZER_"))
    return params, "\n".join(rest).rstrip("\n")


def main():
    from hestonfpga.simdev import BUILDS
    problems = []

    def check(ok, what):
        if not ok:
            problems.append(what)

    rtl = {os.path.relpath(p, ROOT).replace(os.sep, "/") for p in glob.glob(os.path.join(ROOT, "rtl", "**", "*.v"),
                                                                             recursive=True)}
    qpf = read("quartus/heston_c5g.qpf")
    bodies = {}
    for build, rev in REVISIONS.items():
        check(f'PROJECT_REVISION = "{rev}"' in qpf, f"revision {rev} is not in quartus/heston_c5g.qpf")
        params, body = split_qsf(read(f"quartus/{rev}.qsf"))
        bodies[build] = body
        want = dict(JUMP_LNL=BUILDS[build]["jump_lnl"], PF_P=BUILDS[build]["pf_p"], PF_JUMPS=int(BUILDS[build]["pf_jumps"]))
        check(params == want, f"quartus/{rev}.qsf sets {params}, the simulator's {build} build is {want}")
        listed = {os.path.normpath(os.path.join("quartus", m)).replace(os.sep, "/")
                  for m in re.findall(r"^set_global_assignment -name VERILOG_FILE (\S+)", body, re.M)}
        commented = {os.path.normpath(os.path.join("quartus", m)).replace(os.sep, "/")
                     for m in re.findall(r"^#set_global_assignment -name VERILOG_FILE (\S+)", body, re.M)}
        check(listed == rtl - OPTIONAL, f"quartus/{rev}.qsf: sources differ from rtl/: "
              f"missing {sorted(rtl - OPTIONAL - listed)}, unknown {sorted(listed - rtl)}")
        check(commented == OPTIONAL, f"quartus/{rev}.qsf: optional sources {sorted(commented)}, expected {sorted(OPTIONAL)}")
        for m in re.findall(r"^set_global_assignment -name (?:SDC_FILE|SEARCH_PATH) (\S+)", body, re.M):
            check(os.path.exists(os.path.join(ROOT, "quartus", m)), f"quartus/{rev}.qsf refers to {m}, which does not exist")
        check(body.count("set_location_assignment") == 31, f"quartus/{rev}.qsf: expected 31 pin assignments")
        check(all(f"-to {pin}" in body for pin in ESP_PINS), f"quartus/{rev}.qsf: the ESP-01S pins are not all assigned")
        for pin in PULLED_UP:
            check(f"WEAK_PULL_UP_RESISTOR ON -to {pin}" in body, f"quartus/{rev}.qsf: {pin} has no pull-up")
    check(bodies["heston"] == bodies["bates"], "the two settings files differ outside header and build block")

    # defaults of the board wrapper = the Heston build
    top = read("rtl/top/c5g_top.v")
    dflt = {m.group(1): int(m.group(2)) for m in re.finditer(r"parameter (\w+)\s*=\s*(\d+)", top)}
    want = dict(JUMP_LNL=BUILDS["heston"]["jump_lnl"], PF_P=BUILDS["heston"]["pf_p"], PF_JUMPS=int(BUILDS["heston"]["pf_jumps"]))
    check(dflt == want, f"rtl/top/c5g_top.v defaults {dflt}, the Heston build is {want}")

    # the simulated top level and the Yosys estimate read every file
    import run_top
    import yosys_estimate
    sim = {s for s in run_top.RTL if s.startswith("rtl/")}
    check(sim == rtl - BOARD_ONLY, f"tb/run_top.py: sources differ from rtl/: missing {sorted(rtl - BOARD_ONLY - sim)}, "
          f"unknown {sorted(sim - rtl)}")
    est = set(yosys_estimate.SOURCES)
    check(est == rtl - OPTIONAL, f"tb/yosys_estimate.py: sources differ from rtl/: missing {sorted(rtl - OPTIONAL - est)}, "
          f"unknown {sorted(est - rtl)}")

    # includes
    gen = {os.path.basename(p) for d in ("rtl/pde/gen", "rtl/pf/gen") for p in glob.glob(os.path.join(ROOT, d, "*"))}
    n_inc = 0
    for f in sorted(rtl):
        for inc in re.findall(r'^\s*`include\s+"([^"]+)"', read(f), re.M):
            n_inc += 1
            check(inc in gen, f"{f} includes {inc}, which model/gen_rtl.py does not write")
    hexes = sorted(p for p in gen if p.endswith(".hex"))
    for h in hexes:
        check(h[:-4] + ".vh" in gen, f"{h} has no .vh twin")

    if problems:
        print("\n".join("PROBLEM: " + p for p in problems))
        print("FAIL")
        sys.exit(1)
    print(f"Quartus project: 2 revisions, identical apart from their build parameters "
          f"({', '.join(f'{b}: {BUILDS[b]}' for b in REVISIONS)})")
    print(f"{len(rtl)} Verilog files under rtl/: {len(rtl - OPTIONAL)} in both revisions and in the Yosys estimate, "
          f"{len(rtl - BOARD_ONLY)} in the simulated top level; {n_inc} includes, {len(hexes)} ROM images, all generated")
    print("PASS")


if __name__ == "__main__":
    main()
