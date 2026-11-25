#!/usr/bin/env python3
"""The board's records on their way to the computer, checked without the board: sw/lib/outq.c (the ring buffers the
board's processor writes, never waiting) against tools/board_listen.c (the program that reads them), on the simulated
board of sw/host/test_outq.c, in every one of its modes; the reader with the address and undefined-behaviour
sanitizers, then with the thread sanitizer, then as it is used.

    python3 -s tools/check_outq.py [SEEDS]           # seeds per mode and build (default 10)
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "build", "check_outq")
MODES = ("normal", "stalls", "slow", "late", "again", "noise", "restart")
BUILDS = {"address": ["-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined"],
          "thread": ["-O1", "-g", "-fsanitize=thread"], "plain": ["-O3", "-march=native"]}


def main():
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    os.makedirs(OUT, exist_ok=True)
    lib = os.path.join(ROOT, "sw", "lib")
    test = os.path.join(OUT, "test_outq")
    subprocess.run(["gcc", "-O2", "-g", "-Wall", "-Wextra", "-I", os.path.join(ROOT, "sw", "host"), "-I", lib, "-o", test,
                    os.path.join(ROOT, "sw", "host", "test_outq.c")], check=True)
    bad = n = 0
    for name, flags in BUILDS.items():
        exe = os.path.join(OUT, "board_listen_" + name)
        subprocess.run(["gcc", *flags, "-Wall", "-Wextra", "-pthread", "-I", lib, "-o", exe,
                        os.path.join(ROOT, "tools", "board_listen.c"), "-lm"], check=True)
        for mode in MODES:
            for seed in range(1, seeds + 1):
                r = subprocess.run([test, exe, mode, str(seed), "3"], capture_output=True, text=True, timeout=600)
                n += 1
                if r.returncode:
                    bad += 1
                    print(f"{name}: {r.stdout}{r.stderr[-1500:]}", flush=True)
            print(f"[{'FAIL' if bad else 'ok  '}] {name:8s} {mode:8s} {seeds} seeds; the last: {r.stdout.strip()[:150]}", flush=True)
    print(f"{n} runs, {bad} failed")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
