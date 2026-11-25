#!/usr/bin/env python3
"""The strategy on the board alone (docs/all_on_board.md): the board's processor fed by the ESP-01S's fetcher
(esp01s/main/fetch.c), this computer only taking what the processor sends - its orders, books and candidates - out of
the ring buffers it writes (sw/lib/outq.h).  Nothing is fed from here, and the board waits for nothing from here.

    python3 -s tools/board_live.py --model lsv --load          # the program loaded and started, then read
    python3 -s tools/board_live.py --model lsv                 # a program already running, read
    ... --module http://<the module's address> --fetch-now     # and a cycle asked of the module at once
    ... --cycles 2                                             # stop after two cycles (default: run until ^C)

This starts the program (with --load) and then becomes the reader, tools/board_listen.c (C, built here when it is not
yet): it looks at the board about a thousand times a second, prints the orders as they come, and writes every record to
build/live/<New York date>_<model>.jsonl.  Stopped and started again it goes on where it was (build/live/<model>.seen).

The bitstream must be the model's processor build (lsv/quartus lsv_soc_c5g, quartus heston_soc_c5g or
bates_soc_c5g, rbergomi/quartus rbergomi_soc_c5g), and SW1 down (up, the USB socket is the module's).
"""
import argparse
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
PORT = "/dev/ttyUSB0"


def listener() -> str:
    """The reader's program, compiled if it is not yet or its source is newer."""
    exe, src = os.path.join(ROOT, "build", "board_listen"), os.path.join(ROOT, "tools", "board_listen.c")
    lib = os.path.join(ROOT, "sw", "lib")
    if not os.path.exists(exe) or any(os.path.getmtime(f) > os.path.getmtime(exe) for f in (src, os.path.join(lib, "outq.h"))):
        os.makedirs(os.path.dirname(exe), exist_ok=True)
        subprocess.run(["gcc", "-O3", "-march=native", "-Wall", "-Wextra", "-pthread", "-I", lib, "-o", exe, src, "-lm"],
                       check=True)
    return exe


def start_program(c, program: str):
    """Load and start a strategy's program, and wait until its ring buffers are its own (those of the run before stay
    in the window until it has started)."""
    from hestonfpga import cpu as cp
    _, before = c.link.read(cp.RING, 2)
    c.stop()
    c.load(cp.read_words(program))
    c.start()
    end = time.monotonic() + 5.0
    while time.monotonic() < end:
        magic, run = c.link.read(cp.RING, 2)
        if magic == cp.RING_MAGIC and run != before:
            return
        time.sleep(0.01)
    raise SystemExit(f"{program} does not start its ring buffers: {c.status()}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=["heston", "bates", "lsv", "rb"], default="lsv")
    ap.add_argument("--load", action="store_true", help="load build/soc/strategy_<model>.words and start it")
    ap.add_argument("--program", help="another program to load")
    ap.add_argument("--module", help="the module's status page, http://<address> (the fetcher has no mDNS name)")
    ap.add_argument("--fetch-now", action="store_true", help="ask the module for a cycle at once")
    ap.add_argument("--cycles", type=int, default=0, help="stop after this many cycles (0: run until ^C)")
    ap.add_argument("--quiet", action="store_true", help="only the orders, the fills and what goes wrong")
    a = ap.parse_args()
    if a.fetch_now and not a.module:
        ap.error("--fetch-now needs --module")
    exe = listener()
    baud = 2000000 if a.model == "lsv" else 1000000
    if a.load:
        from hestonfpga import cpu as cp
        from hestonfpga import link as lk
        L = lk.Link(lk.SerialTransport(PORT, baud=baud, timeout=10.0))
        L.sync()
        program = a.program or os.path.join(ROOT, "build", "soc", f"strategy_{a.model}.words")
        start_program(cp.Cpu(L), program)
        print(f"loaded and started {os.path.relpath(program, ROOT)}", flush=True)
        L.t.close()
    if a.fetch_now:
        time.sleep(3)                                   # the module in step with the processor's counts first
        with urllib.request.urlopen(a.module.rstrip("/") + "/fetch", timeout=10) as f:
            print("the module: " + f.read().decode("utf-8", "replace").splitlines()[0], flush=True)
    live = os.path.join(ROOT, "build", "live")
    os.makedirs(live, exist_ok=True)
    print(f"records to {os.path.relpath(live, ROOT)}/<New York date>_{a.model}.jsonl", flush=True)
    args = [exe, "--port", PORT, "--baud", str(baud), "--dir", live, "--model", a.model, "--seen",
            os.path.join(live, f"{a.model}.seen")]
    args += ["--cycles", str(a.cycles)] if a.cycles else []
    args += ["--quiet"] if a.quiet else []
    os.execv(exe, args)


if __name__ == "__main__":
    main()
