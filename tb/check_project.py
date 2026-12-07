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
  - every `include of the RTL is a generated file that exists;
  - the revisions with the board's processor (branch all-on-board) are their base revisions plus its block:
    the WITH_SOC macro, every file under rtl/soc/ and rtl/third_party/, the SRAM's pins as Terasic's C5G
    user manual gives them (table 3-10), and a pull-up on the USB-UART's input (the board runs with the cable out);
    and the status screen's block: the WITH_HDMI macro,
    rtl/top/hdmi_monitor.v, and the HDMI transmitter's pins and I2C bus as the manual gives them (table 3-13).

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
SOC_REVISIONS = {"heston": "heston_soc_c5g", "bates": "bates_soc_c5g"}
SOC_DIRS = ("rtl/soc/", "rtl/third_party/")      # the board's processor: only in the revisions with it
# the SRAM's pins, Terasic's C5G user manual, table 3-10 (every one 3.3 V)
SRAM_PINS = {"SRAM_A[0]": "B25", "SRAM_A[1]": "B26", "SRAM_A[2]": "H19", "SRAM_A[3]": "H20", "SRAM_A[4]": "D25",
             "SRAM_A[5]": "C25", "SRAM_A[6]": "J20", "SRAM_A[7]": "J21", "SRAM_A[8]": "D22", "SRAM_A[9]": "E23",
             "SRAM_A[10]": "G20", "SRAM_A[11]": "F21", "SRAM_A[12]": "E21", "SRAM_A[13]": "F22", "SRAM_A[14]": "J25",
             "SRAM_A[15]": "J26", "SRAM_A[16]": "N24", "SRAM_A[17]": "M24", "SRAM_D[0]": "E24", "SRAM_D[1]": "E25",
             "SRAM_D[2]": "K24", "SRAM_D[3]": "K23", "SRAM_D[4]": "F24", "SRAM_D[5]": "G24", "SRAM_D[6]": "L23",
             "SRAM_D[7]": "L24", "SRAM_D[8]": "H23", "SRAM_D[9]": "H24", "SRAM_D[10]": "H22", "SRAM_D[11]": "J23",
             "SRAM_D[12]": "F23", "SRAM_D[13]": "G22", "SRAM_D[14]": "L22", "SRAM_D[15]": "K21", "SRAM_CE_n": "N23",
             "SRAM_OE_n": "M22", "SRAM_WE_n": "G25", "SRAM_LB_n": "H25", "SRAM_UB_n": "M25"}
HDMI_FILES = {"rtl/top/hdmi_monitor.v"}         # the status screen: only in the revisions with the processor
BOOT_FILES = {"rtl/top/flash_boot.v"}           # the program from the flash at power-up: bates_soc_c5g only
BOOT_REVISIONS = {"bates_soc_c5g"}
BOOT_OTHERS = {'set_global_assignment -name STRATIXV_CONFIGURATION_SCHEME "ACTIVE SERIAL X1"',
               "set_global_assignment -name USE_CONFIGURATION_DEVICE ON",
               "set_global_assignment -name STRATIXII_CONFIGURATION_DEVICE EPCQ256"}
# the HDMI transmitter's pins and its I2C bus, Terasic's C5G user manual, table 3-13 (the video 3.3 V, the interrupt
# 1.2 V, the I2C bus 2.5 V)
HDMI_PINS = {**{f"HDMI_TX_D[{i}]": p for i, p in enumerate(
                 "V23 AA26 W25 W26 V24 V25 U24 T23 T24 T26 R23 R25 P22 P23 N25 P26 P21 R24 R26 AB26 AA24 AB25 AC25 "
                 "AD25".split())},
             "HDMI_TX_CLK": "Y25", "HDMI_TX_DE": "Y26", "HDMI_TX_HS": "U26", "HDMI_TX_VS": "U25", "HDMI_TX_INT": "T12",
             "I2C_SCL": "B7", "I2C_SDA": "G11"}
HDMI_STD = {p: {"HDMI_TX_INT": "1.2 V", "I2C_SCL": "2.5 V", "I2C_SDA": "2.5 V"}.get(p, "3.3-V LVTTL")
            for p in HDMI_PINS}
ESP_PINS = ("SW[0]", "SW[1]", "KEY[0]", "KEY[1]", "ESP_RX", "ESP_TX", "ESP_RUN_n", "ESP_GPIO0", "ESP_RST_n")
PULLED_UP = ("ESP_RX", "ESP_RUN_n", "ESP_GPIO0", "ESP_RST_n")    # the link reads idle without the module


def read(path):
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


def split_qsf(text):
    """-> (parameters of the build block, the processor's block or None, the status screen's block or None,
    everything else without the header comment).  The build block may also set the fitter's seed, which can differ
    between revisions (quartus/README.txt)."""
    lines = text.splitlines()
    soc = None
    if "# >>> soc" in "\n".join(lines):
        c = next(k for k, l in enumerate(lines) if l.startswith("# >>> soc"))
        d = next(k for k, l in enumerate(lines) if l.startswith("# <<< soc"))
        soc = [re.sub(r"(?<=\S)[ \t]+", " ", l.rstrip()) for l in lines[c + 1:d]]
        lines = lines[:c] + lines[d + 1:]
    hdmi = None
    if "# >>> hdmi" in "\n".join(lines):
        c = next(k for k, l in enumerate(lines) if l.startswith("# >>> hdmi"))
        d = next(k for k, l in enumerate(lines) if l.startswith("# <<< hdmi"))
        hdmi = [re.sub(r"(?<=\S)[ \t]+", " ", l.rstrip()) for l in lines[c + 1:d]]
        lines = lines[:c] + lines[d + 1:]
    boot = None
    if "# >>> boot" in "\n".join(lines):
        c = next(k for k, l in enumerate(lines) if l.startswith("# >>> boot"))
        d = next(k for k, l in enumerate(lines) if l.startswith("# <<< boot"))
        boot = [re.sub(r"(?<=\S)[ \t]+", " ", l.rstrip()) for l in lines[c + 1:d]]
        lines = lines[:c] + lines[d + 1:]
    split_qsf.boot = boot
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
    return params, soc, hdmi, "\n".join(rest).rstrip("\n")


def main():
    from hestonfpga.simdev import BUILDS
    problems = []

    def check(ok, what):
        if not ok:
            problems.append(what)

    rtl = {os.path.relpath(p, ROOT).replace(os.sep, "/") for p in glob.glob(os.path.join(ROOT, "rtl", "**", "*.v"),
                                                                             recursive=True)}
    soc_rtl = {f for f in rtl if f.startswith(SOC_DIRS)}
    base_rtl = rtl - soc_rtl - HDMI_FILES - BOOT_FILES
    qpf = read("quartus/heston_c5g.qpf")
    bodies = {}
    for build, rev in REVISIONS.items():
        check(f'PROJECT_REVISION = "{rev}"' in qpf, f"revision {rev} is not in quartus/heston_c5g.qpf")
        params, soc, hdmi, body = split_qsf(read(f"quartus/{rev}.qsf"))
        check(split_qsf.boot is None, f"quartus/{rev}.qsf has the flash boot's block")
        check(soc is None, f"quartus/{rev}.qsf has the processor's block")
        check(hdmi is None, f"quartus/{rev}.qsf has the status screen's block")
        bodies[build] = body
        want = dict(JUMP_LNL=BUILDS[build]["jump_lnl"], PF_P=BUILDS[build]["pf_p"], PF_JUMPS=int(BUILDS[build]["pf_jumps"]))
        check(params == want, f"quartus/{rev}.qsf sets {params}, the simulator's {build} build is {want}")
        listed = {os.path.normpath(os.path.join("quartus", m)).replace(os.sep, "/")
                  for m in re.findall(r"^set_global_assignment -name VERILOG_FILE (\S+)", body, re.M)}
        commented = {os.path.normpath(os.path.join("quartus", m)).replace(os.sep, "/")
                     for m in re.findall(r"^#set_global_assignment -name VERILOG_FILE (\S+)", body, re.M)}
        check(listed == base_rtl - OPTIONAL, f"quartus/{rev}.qsf: sources differ from rtl/: "
              f"missing {sorted(base_rtl - OPTIONAL - listed)}, unknown {sorted(listed - base_rtl)}")
        check(commented == OPTIONAL, f"quartus/{rev}.qsf: optional sources {sorted(commented)}, expected {sorted(OPTIONAL)}")
        for m in re.findall(r"^set_global_assignment -name (?:SDC_FILE|SEARCH_PATH) (\S+)", body, re.M):
            check(os.path.exists(os.path.join(ROOT, "quartus", m)), f"quartus/{rev}.qsf refers to {m}, which does not exist")
        check(body.count("set_location_assignment") == 31, f"quartus/{rev}.qsf: expected 31 pin assignments")
        check(all(f"-to {pin}" in body for pin in ESP_PINS), f"quartus/{rev}.qsf: the ESP-01S pins are not all assigned")
        for pin in PULLED_UP:
            check(f"WEAK_PULL_UP_RESISTOR ON -to {pin}" in body, f"quartus/{rev}.qsf: {pin} has no pull-up")
    check(bodies["heston"] == bodies["bates"], "the two settings files differ outside header and build block")

    # the revisions with the board's processor: their base revision, and the processor's block
    for build, rev in SOC_REVISIONS.items():
        check(f'PROJECT_REVISION = "{rev}"' in qpf, f"revision {rev} is not in quartus/heston_c5g.qpf")
        params, soc, hdmi, body = split_qsf(read(f"quartus/{rev}.qsf"))
        boot = split_qsf.boot
        base_params, _, _, _ = split_qsf(read(f"quartus/{REVISIONS[build]}.qsf"))
        # the flash boot's block: its macro, its file and the configuration from the EPCQ256 (active serial)
        if rev in BOOT_REVISIONS:
            if boot is None:
                check(False, f"quartus/{rev}.qsf has no flash boot block")
            else:
                boot = [l for l in boot if l and not l.startswith("#")]
                files = {os.path.normpath(os.path.join("quartus", m.group(1))).replace(os.sep, "/")
                         for m in (re.fullmatch(r"set_global_assignment -name VERILOG_FILE (\S+)", l) for l in boot) if m}
                check(files == BOOT_FILES, f"quartus/{rev}.qsf: the flash boot's sources {sorted(files)}")
                check('set_global_assignment -name VERILOG_MACRO "WITH_FLASH_BOOT=1"' in boot,
                      f"quartus/{rev}.qsf: no WITH_FLASH_BOOT macro")
                others = {l for l in boot if not re.match(r"set_global_assignment -name (VERILOG_FILE|VERILOG_MACRO)", l)}
                check(others == BOOT_OTHERS, f"quartus/{rev}.qsf: the flash boot's block sets {sorted(others)}, "
                      f"expected {sorted(BOOT_OTHERS)}")
        else:
            check(boot is None, f"quartus/{rev}.qsf has a flash boot block")
        # the same build, or without the particle filter (PF_P 0: room for the processor; the strategy doesn't use it)
        check(params == base_params or params == dict(base_params, PF_P=0),
              f"quartus/{rev}.qsf sets {params}, {REVISIONS[build]} {base_params}")
        check(body == bodies[build], f"quartus/{rev}.qsf differs from {REVISIONS[build]}.qsf outside the processor's block")
        if soc is None:
            check(False, f"quartus/{rev}.qsf has no processor block")
            continue
        soc = [l for l in soc if l and not l.startswith("#")]
        files = {os.path.normpath(os.path.join("quartus", m)).replace(os.sep, "/")
                 for m in (re.fullmatch(r"set_global_assignment -name VERILOG_FILE (\S+)", l) for l in soc) if m
                 for m in [m.group(1)]}
        check(files == soc_rtl, f"quartus/{rev}.qsf: the processor's sources {sorted(files)}, rtl/ has {sorted(soc_rtl)}")
        check('set_global_assignment -name VERILOG_MACRO "WITH_SOC=1"' in soc, f"quartus/{rev}.qsf: no WITH_SOC macro")
        pins = dict(m.groups() for m in (re.fullmatch(r"set_location_assignment PIN_(\w+) -to (\S+)", l) for l in soc)
                    if m)
        pins = {v: k for k, v in pins.items()}
        check(pins == SRAM_PINS, f"quartus/{rev}.qsf: the SRAM's pins differ from the C5G manual's: "
              f"{sorted(set(pins.items()) ^ set(SRAM_PINS.items()))}")
        std = {m.group(1) for m in (re.fullmatch(r'set_instance_assignment -name IO_STANDARD "3\.3-V LVTTL" -to (\S+)', l)
                                    for l in soc) if m}
        check(std == set(SRAM_PINS), f"quartus/{rev}.qsf: not every SRAM pin is 3.3-V LVTTL")
        for m in re.findall(r"^set_global_assignment -name SEARCH_PATH (\S+)$", "\n".join(soc), re.M):
            check(os.path.isdir(os.path.join(ROOT, "quartus", m)), f"quartus/{rev}.qsf: no directory {m}")
        check("set_instance_assignment -name WEAK_PULL_UP_RESISTOR ON -to UART_RX" in soc,
              f"quartus/{rev}.qsf: no pull-up on the USB-UART's input (UART_RX) in the processor's block")
        others = [l for l in soc if not re.match(r"set_(global_assignment -name (VERILOG_FILE|VERILOG_MACRO|SEARCH_PATH)|"
                                                 r"location_assignment|instance_assignment -name (IO_STANDARD|"
                                                 r"ADV_NETLIST_OPT_ALLOWED)|"
                                                 r"instance_assignment -name WEAK_PULL_UP_RESISTOR ON -to UART_RX$)", l)]
        check(not others, f"quartus/{rev}.qsf: unexpected lines in the processor's block: {others}")
        # the status screen's block: its macro and file, the HDMI transmitter's pins and I/O standards
        if hdmi is None:
            check(False, f"quartus/{rev}.qsf has no status screen block")
            continue
        hdmi = [l for l in hdmi if l and not l.startswith("#")]
        files = {os.path.normpath(os.path.join("quartus", m.group(1))).replace(os.sep, "/")
                 for m in (re.fullmatch(r"set_global_assignment -name VERILOG_FILE (\S+)", l) for l in hdmi) if m}
        check(files == HDMI_FILES, f"quartus/{rev}.qsf: the status screen's sources {sorted(files)}")
        check('set_global_assignment -name VERILOG_MACRO "WITH_HDMI=1"' in hdmi, f"quartus/{rev}.qsf: no WITH_HDMI macro")
        pins = {m.group(2): m.group(1) for m in (re.fullmatch(r"set_location_assignment PIN_(\w+) -to (\S+)", l)
                                                 for l in hdmi) if m}
        check(pins == HDMI_PINS, f"quartus/{rev}.qsf: the HDMI pins differ from the C5G manual's: "
              f"{sorted(set(pins.items()) ^ set(HDMI_PINS.items()))}")
        std = {m.group(2): m.group(1) for m in (re.fullmatch(r'set_instance_assignment -name IO_STANDARD "([^"]+)" -to (\S+)', l)
                                                for l in hdmi) if m}
        check(std == HDMI_STD, f"quartus/{rev}.qsf: the HDMI pins' I/O standards differ from the C5G manual's: "
              f"{sorted(set(std.items()) ^ set(HDMI_STD.items()))}")
        others = [l for l in hdmi if not re.match(r"set_(global_assignment -name (VERILOG_FILE|VERILOG_MACRO)|"
                                                  r"location_assignment|instance_assignment -name IO_STANDARD)", l)]
        check(not others, f"quartus/{rev}.qsf: unexpected lines in the status screen's block: {others}")

    # defaults of the board wrapper = the Heston build
    top = read("rtl/top/c5g_top.v")
    dflt = {m.group(1): int(m.group(2)) for m in re.finditer(r"parameter (\w+)\s*=\s*(\d+)", top)}
    want = dict(JUMP_LNL=BUILDS["heston"]["jump_lnl"], PF_P=BUILDS["heston"]["pf_p"], PF_JUMPS=int(BUILDS["heston"]["pf_jumps"]))
    check(dflt == want, f"rtl/top/c5g_top.v defaults {dflt}, the Heston build is {want}")

    # the simulated top level and the Yosys estimate read every file
    import run_top
    import yosys_estimate
    import run_soc
    sim = {s for s in run_top.RTL if s.startswith("rtl/")}
    check(sim == base_rtl - BOARD_ONLY, f"tb/run_top.py: sources differ from rtl/: missing "
          f"{sorted(base_rtl - BOARD_ONLY - sim)}, unknown {sorted(sim - base_rtl)}")
    sim_soc = {s for s in run_soc.SOC if s.startswith("rtl/")}
    check(sim_soc == soc_rtl, f"tb/run_soc.py: the processor's sources {sorted(sim_soc)}, rtl/ has {sorted(soc_rtl)}")
    est = set(yosys_estimate.SOURCES)
    check(est == base_rtl - OPTIONAL, f"tb/yosys_estimate.py: sources differ from rtl/: missing "
          f"{sorted(base_rtl - OPTIONAL - est)}, unknown {sorted(est - base_rtl)}")

    # includes
    gen = {os.path.basename(p) for d in ("rtl/pde/gen", "rtl/pf/gen") for p in glob.glob(os.path.join(ROOT, d, "*"))}
    hf = {os.path.basename(p) for d in ("rtl/third_party/hardfloat", "rtl/third_party/hardfloat/RISCV")
          for p in glob.glob(os.path.join(ROOT, d, "*.vi"))}     # HardFloat's own (the processor's revisions only)
    n_inc = 0
    for f in sorted(rtl):
        for inc in re.findall(r'^\s*`include\s+"([^"]+)"', read(f), re.M):
            n_inc += 1
            if f in soc_rtl:
                check(inc in hf, f"{f} includes {inc}, which is not one of HardFloat's include files")
            else:
                check(inc in gen, f"{f} includes {inc}, which model/gen_rtl.py does not write")
    hexes = sorted(p for p in gen if p.endswith(".hex"))
    for h in hexes:
        check(h[:-4] + ".vh" in gen, f"{h} has no .vh twin")

    if problems:
        print("\n".join("PROBLEM: " + p for p in problems))
        print("FAIL")
        sys.exit(1)
    print(f"Quartus project: 2 revisions, identical apart from their build parameters "
          f"({', '.join(f'{b}: {BUILDS[b]}' for b in REVISIONS)}); 2 more with the board's processor "
          f"({', '.join(SOC_REVISIONS.values())}), each its base revision plus the processor's {len(soc_rtl)} files "
          f"and the SRAM's {len(SRAM_PINS)} pins, and the status screen's {len(HDMI_PINS)} pins")
    print(f"{len(rtl)} Verilog files under rtl/: {len(base_rtl - OPTIONAL)} in both revisions and in the Yosys estimate, "
          f"{len(base_rtl - BOARD_ONLY)} in the simulated top level, {len(soc_rtl)} the processor's; {n_inc} includes, "
          f"{len(hexes)} ROM images, all generated")
    print("PASS")


if __name__ == "__main__":
    main()
