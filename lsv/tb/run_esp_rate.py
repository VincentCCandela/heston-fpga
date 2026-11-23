#!/usr/bin/env python3
"""Unit test of lsv/rtl/esp_rate.v, the LSV build's converter between the ESP-01S's 1 Mbaud and the engines'
2 Mbaud: the wires with SW0 down, both directions at the board's 2:1 ratio with the real UARTs at both ends, the
hold that keeps the queue towards the module from filling, the module's pauses, a reset.  The testbench
(lsv/tb/tb_esp_rate.v) checks itself; this compiles it, runs it and reports.

    python3 lsv/tb/run_esp_rate.py

The converter in the whole build, behind the link switch and with a recorded host session, is
lsv/tb/run_lsv_top.py --link esp.
"""
from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)


def main():
    os.makedirs(os.path.join(LSV, "build"), exist_ok=True)
    exe = os.path.join(LSV, "build", "tb_esp_rate.vvp")
    subprocess.run(["iverilog", "-g2005", "-s", "tb_esp_rate", "-o", exe, "lsv/tb/tb_esp_rate.v",
                    "lsv/rtl/esp_rate.v", "rtl/common/uart.v"], check=True, cwd=ROOT)
    res = subprocess.run(["vvp", "-n", exe], cwd=ROOT, capture_output=True, text=True)
    lines = [l for l in res.stdout.splitlines() if not l.startswith("lsv/") and "$finish" not in l]
    print("\n".join(lines))
    ok = "TB_DONE 0 errors" in res.stdout and "ERROR" not in res.stdout
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
