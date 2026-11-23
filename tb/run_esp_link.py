#!/usr/bin/env python3
"""Unit test of rtl/top/esp_link.v, the link switch and the ESP-01S glue:
the data paths in each of the three modes (USB, ESP-01S, passthrough),
switch debouncing, RUN_n filtering and the engines' reset, the pause line,
and the module's restart sequences timed to the clock.  The testbench
(tb/tb_esp_link.v) checks itself; this compiles it, runs it and reports.

    python3 tb/run_esp_link.py

The same logic with the engines behind it, playing real host sessions
through the ESP-01S side with random pauses, is tb/run_top.py --link esp.
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    exe = os.path.join(ROOT, "build", "tb_esp_link.vvp")
    subprocess.run(["iverilog", "-g2005", "-o", exe, "tb/tb_esp_link.v", "rtl/top/esp_link.v"], check=True, cwd=ROOT)
    res = subprocess.run(["vvp", "-n", exe], cwd=ROOT, capture_output=True, text=True)
    lines = [l for l in res.stdout.splitlines() if not l.startswith("tb/") and "$finish" not in l and l != "PASS"]
    print("\n".join(lines))
    ok = "TB_DONE 0 errors" in res.stdout and "ERROR" not in res.stdout
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
