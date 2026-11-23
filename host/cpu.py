#!/usr/bin/env python3
"""The board's own processor (rtl/soc/soc.v, a build with WITH_SOC; docs/all_on_board.md) over USB.

    python3 host/cpu.py run build/soc/smoke.words      # load, check, start, wait for main to return, the ring
    python3 host/cpu.py status
    python3 host/cpu.py orders [--follow]              # the words it has put into the ring since last time
    python3 host/cpu.py stop

Programs come from sw/build.py.  The board's serial port: --port (default /dev/ttyUSB0).
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hestonfpga import cpu as cp  # noqa: E402
from hestonfpga import link as lk  # noqa: E402


def open_board(port: str, timeout: float) -> lk.Link:
    L = lk.Link(lk.SerialTransport(port, timeout=timeout))
    L.sync()
    return L


def show(s: dict) -> str:
    state = "trapped" if s["trapped"] else "running" if s["running"] else "stopped"
    out = f"{state}, progress 0x{s['progress']:08x}"
    if s["done"]:
        out += f" (main returned {s['result']})"
    return out + f", ring: write {s['ring_w']}, read {s['ring_r']}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["run", "status", "orders", "stop"])
    ap.add_argument("program", nargs="?", help="OUT.words from sw/build.py (for run)")
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for main to return (run)")
    ap.add_argument("--follow", action="store_true", help="orders: keep reading until interrupted")
    ap.add_argument("--no-verify", action="store_true", help="run: do not read the program back")
    a = ap.parse_args()
    L = open_board(a.port, 5.0)
    c = cp.Cpu(L)
    if a.what == "run":
        if not a.program:
            ap.error("run needs a program")
        words = cp.read_words(a.program)
        t0 = time.perf_counter()
        c.load(words, verify=not a.no_verify)
        t1 = time.perf_counter()
        print(f"loaded {len(words)} words ({4 * len(words)} bytes) in {t1 - t0:.2f} s"
              + ("" if a.no_verify else ", read back identical"))
        c.start()
        s = c.wait(a.timeout)
        print(f"after {time.perf_counter() - t1:.3f} s: {show(s)}")
        for w in c.orders():
            print(f"  0x{w:08x}  {w}")
        sys.exit(0 if s["done"] and not s["trapped"] else 1)
    elif a.what == "status":
        print(show(c.status()))
    elif a.what == "stop":
        c.stop()
        print(show(c.status()))
    else:
        while True:
            for w in c.orders():
                print(f"0x{w:08x}  {w}", flush=True)
            if not a.follow:
                break
            time.sleep(0.05)


if __name__ == "__main__":
    main()
