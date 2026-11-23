#!/usr/bin/env python3
"""Resource estimate for a whole build with Yosys' Cyclone V flow.

    python3 tb/yosys_estimate.py                   # the Heston build
    python3 tb/yosys_estimate.py --build bates     # the Bates build
    python3 tb/yosys_estimate.py --build bates --pf-p 4      # a build that is not shipped: jump unit and 4 x 1024

About a quarter of an hour and 4 GB per build.  Writes the Yosys log to
build/yosys_<name>.log and prints one table.

This is an estimate, not a fit: Yosys keeps delay lines in flip-flops where
Quartus infers memory-based shift registers, its technology mapping is not
Quartus', and nothing is placed or routed.  Only Quartus can say whether a
build fits and at what clock.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))

SOURCES = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
           "rtl/common/rnd_sat.v", "rtl/common/div3_pipe.v", "rtl/common/div_seq.v", "rtl/common/uart.v",
           "rtl/pde/pde_roms.v", "rtl/pde/pde_stencil.v", "rtl/pde/pde_thomas.v", "rtl/pde/pde_pcr.v",
           "rtl/pde/pde_jump.v", "rtl/pde/pde_core.v", "rtl/pde/pde_builder.v", "rtl/pde/pde_sampler.v",
           "rtl/pde/pde_engine.v", "rtl/pf/pf_roms.v", "rtl/pf/pf_pe.v", "rtl/pf/pf_engine.v",
           "rtl/top/bus_bridge.v", "rtl/top/heston_top.v", "rtl/top/esp_link.v", "rtl/top/c5g_top.v"]

# 5CGXFC5C6F27C7 (Cyclone V device handbook, table "Maximum resource counts")
DEVICE = dict(alm=29080, ff=116320, m10k=446, dsp=150)


def parse_stat(text: str) -> dict:
    """Cell counts of the last statistics block in a Yosys log."""
    cells = {}
    block = text[text.rindex("Number of cells:"):]
    for m in re.finditer(r"^\s+(MISTRAL_\w+)\s+(\d+)\s*$", block, re.M):
        cells[m.group(1)] = int(m.group(2))
    return cells


def summarise(cells: dict) -> dict:
    lut = sum(n for c, n in cells.items() if c.startswith("MISTRAL_ALUT"))
    m27, m18, m9 = (cells.get(f"MISTRAL_MUL{k}", 0) for k in ("27X27", "18X18", "9X9"))
    # one DSP block is one 27 x 27, two 18 x 18 or three 9 x 9 multipliers
    return dict(lut=lut, ff=cells.get("MISTRAL_FF", 0), m10k=cells.get("MISTRAL_M10K", 0),
                mlab=cells.get("MISTRAL_MLAB", 0), dsp=m27 + (m18 + 1) // 2 + (m9 + 2) // 3, mul=(m27, m18, m9))


def main():
    from hestonfpga.simdev import BUILDS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", choices=sorted(BUILDS), default="heston")
    ap.add_argument("--jump-lnl", type=int, help="override: log2 of the jump unit's lanes (0: none)")
    ap.add_argument("--pf-p", type=int, help="override: processing elements of the particle filter")
    ap.add_argument("--pf-jumps", type=int, choices=[0, 1], help="override: jump-aware particle filter")
    ap.add_argument("--parse", metavar="LOG", help="only print the table of an existing log")
    args = ap.parse_args()
    b = BUILDS[args.build]
    lnl = b["jump_lnl"] if args.jump_lnl is None else args.jump_lnl
    pf_p = b["pf_p"] if args.pf_p is None else args.pf_p
    pf_j = int(b["pf_jumps"]) if args.pf_jumps is None else args.pf_jumps
    std = (lnl, pf_p, pf_j) == (b["jump_lnl"], b["pf_p"], int(b["pf_jumps"]))
    name = args.build if std else f"l{lnl}_p{pf_p}_j{pf_j}"
    log = args.parse or os.path.join(ROOT, "build", f"yosys_{name}.log")
    if not args.parse:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        script = (f"read_verilog -sv -DSYNTHESIS -Irtl/pde/gen -Irtl/pf/gen {' '.join(SOURCES)}; "
                  f"chparam -set JUMP_LNL {lnl} -set PF_P {pf_p} -set PF_JUMPS {pf_j} c5g_top; "
                  f"synth_intel_alm -family cyclonev -top c5g_top; stat")
        t0 = time.time()
        res = subprocess.run(["yosys", "-q", "-l", log, "-p", script], cwd=ROOT, capture_output=True, text=True)
        if res.returncode:
            print(res.stdout[-3000:], res.stderr[-3000:])
            sys.exit("yosys failed")
        print(f"yosys: {time.time() - t0:.0f} s, log in {os.path.relpath(log, ROOT)}")
    s = summarise(parse_stat(open(log).read()))
    what = (f"jump unit with {1 << lnl} lanes" if lnl else "no jump unit") + \
           f", particle filter {pf_p} x 1024" + (" with jumps" if pf_j else "")
    print(f"build {name}: {what}")
    print(f"  LUT cells    {s['lut']:6d}    of {2 * DEVICE['alm']} (two per ALM, {DEVICE['alm']} ALMs)   "
          f"{100.0 * s['lut'] / (2 * DEVICE['alm']):3.0f} %")
    print(f"  flip-flops   {s['ff']:6d}    of {DEVICE['ff']}   {100.0 * s['ff'] / DEVICE['ff']:3.0f} %")
    print(f"  M10K blocks  {s['m10k']:6d}    of {DEVICE['m10k']}   {100.0 * s['m10k'] / DEVICE['m10k']:3.0f} %"
          + (f"   (plus {s['mlab']} MLAB cells)" if s["mlab"] else ""))
    print(f"  DSP blocks   {s['dsp']:6d}    of {DEVICE['dsp']}   {100.0 * s['dsp'] / DEVICE['dsp']:3.0f} %   "
          f"({s['mul'][0]} x 27x27, {s['mul'][1]} x 18x18, {s['mul'][2]} x 9x9)")


if __name__ == "__main__":
    main()
