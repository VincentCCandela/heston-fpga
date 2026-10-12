#!/usr/bin/env python3
"""Run a heavy command and keep its busy threads moving across the cores.

    python3 tools/spread.py -- python3 -s host/selftest.py      # run a command under it
    python3 tools/spread.py --pid 12345                         # a running process and its children
    python3 tools/spread.py --every 2 -- quartus_sh --flow compile heston_c5g -c bates_c5g

Linux leaves a thread that computes without pause on the core where it runs.
Moving it once is not enough either: given every CPU back, the scheduler
returns it to the core it prefers within a tenth of a second. So every
--every seconds (default 1) each busy thread of the command, and of the
processes it starts, has its CPU affinity set to every CPU except the
physical cores it ran on during its last --recent moves (default 8). The
kernel then moves it to one of the others, and over time it visits every
core. It is never limited to fewer than all CPUs less those cores (at least 16
of 32 on a 14900K), and gets every CPU back once it goes idle or the run ends.
A thread is busy when it used more than half a CPU since the last look. The
command's exit status is passed on.
"""
from __future__ import annotations

import argparse
import collections
import os
import subprocess
import sys
import time


def _stat(path: str):
    """The fields of a /proc stat file after the command name (state first), or None."""
    try:
        with open(path) as f:
            s = f.read()
    except OSError:
        return None
    return s[s.rindex(")") + 2:].split()


def tree(root: int) -> list:
    """root and every process descended from it."""
    kids = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            f = _stat(f"/proc/{d}/stat")
            if f:
                kids.setdefault(int(f[1]), []).append(int(d))
    out, todo = [], [root]
    while todo:
        p = todo.pop()
        out.append(p)
        todo += kids.get(p, [])
    return out


def threads(pids) -> dict:
    """{thread id: (CPU time used so far in clock ticks, the CPU it is on)}."""
    out = {}
    for p in pids:
        try:
            tids = os.listdir(f"/proc/{p}/task")
        except OSError:
            continue
        for t in tids:
            f = _stat(f"/proc/{p}/task/{t}/stat")
            if f:
                out[int(t)] = (int(f[11]) + int(f[12]), int(f[36]))     # utime + stime, processor
    return out


def siblings(cpus) -> dict:
    """{cpu: the CPUs of its physical core}."""
    out = {}
    for c in cpus:
        try:
            with open(f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list") as f:
                txt = f.read().strip()
        except OSError:
            out[c] = frozenset([c])
            continue
        s = set()
        for part in txt.split(","):
            a, _, b = part.partition("-")
            s.update(range(int(a), int(b or a) + 1))
        out[c] = frozenset(s)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--every", type=float, default=1.0, help="seconds between moves (default 1)")
    ap.add_argument("--recent", type=int, default=8, help="cores a thread may not return to (default 8)")
    ap.add_argument("--pid", type=int, help="look after this running process instead of starting one")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every move")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- command and its arguments")
    args = ap.parse_args()
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if bool(cmd) == bool(args.pid):
        ap.error("give a command after --, or --pid")
    child = subprocess.Popen(cmd) if cmd else None
    root = child.pid if child else args.pid
    cpus = frozenset(os.sched_getaffinity(0))
    core = siblings(cpus)
    hz = os.sysconf("SC_CLK_TCK")
    last = {}
    recent = {}                                         # thread -> the physical cores it ran on lately
    held = set()                                        # threads whose affinity is narrowed now

    def alive() -> bool:
        return child.poll() is None if child else os.path.exists(f"/proc/{root}")

    def release(t):
        try:
            os.sched_setaffinity(t, cpus)
        except OSError:                                 # the thread has ended
            pass
        held.discard(t)

    try:
        while alive():
            time.sleep(args.every)
            now = threads(tree(root))
            for t, (ticks, cpu) in now.items():
                if t not in last or ticks - last[t][0] <= 0.5 * args.every * hz:
                    if t in held:                       # idle: every CPU back
                        release(t)
                    continue
                r = recent.setdefault(t, collections.deque(maxlen=args.recent))
                if core.get(cpu) not in r:
                    r.append(core.get(cpu, frozenset([cpu])))
                allowed = cpus.difference(*r)
                try:
                    os.sched_setaffinity(t, allowed)    # the kernel moves it off the cores it just had
                except OSError:
                    continue
                held.add(t)
                if args.verbose:
                    print(f"spread: thread {t} on CPU {cpu}, now allowed on {len(allowed)} CPUs",
                          file=sys.stderr, flush=True)
            for t in list(held):
                if t not in now:
                    held.discard(t)
            last = now
    except KeyboardInterrupt:
        if child:
            child.terminate()
    finally:
        for t in list(held):
            release(t)
    if child:
        sys.exit(child.wait())


if __name__ == "__main__":
    main()
