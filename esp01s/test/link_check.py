#!/usr/bin/env python3
"""Checks of the ESP-01S link that need the real module, with the board
behind it (SW0 up, SW1 down), running any bitstream of this repository:
what the board checks do not exercise.

    python3 esp01s/test/link_check.py                  # the module as hft-c5g.local
    python3 esp01s/test/link_check.py --host 192.168.12.194

1. Its status page answers.
2. Flow control: a client that stops reading for 3 s while the board sends
   64 KB.  The module's 8 KB buffer must fill, so it has to pause the FPGA,
   and every byte must still arrive as sent.
3. One client at a time: a second program is turned away, and the first
   goes on working.
4. Afterwards the status page reports no byte from the board lost or
   garbled.

The full set, with SW0 up and the Heston or Bates build:

    python3 host/board_check.py --port tcp:hft-c5g.local
    python3 host/pde_field_probe.py --port tcp:hft-c5g.local
    python3 esp01s/test/link_check.py

(with the rough Bergomi or LSV build, their own board checks in place of the
first two: esp01s/README.md, *Checking it*).  The checks here read only the
top registers at 0xC000, which every build has.
"""
from __future__ import annotations

import argparse
import os
import re
import socket
import struct
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "host"))

from hestonfpga import link as lk, session   # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


def status(host):
    with urllib.request.urlopen(f"http://{host}/", timeout=10) as r:
        text = r.read().decode("utf-8", "replace")
    def num(pattern):
        m = re.search(pattern, text, re.M)
        return int(m.group(1)) if m else None
    return dict(text=text, pauses=num(r"^pauses\s+(\d+)"), ring_max=num(r"at most (\d+) of"),
                lost=num(r"bytes from the board lost: (\d+)"), framing=num(r"framing errors: (\d+)"),
                busy="no client" not in text)


def stall(host, port, n_reads=4):
    """Asks for 16 KB per read, n_reads times, and reads nothing for 3 s."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)     # a small window: the data has to wait in the module
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.settimeout(20)
    s.connect((host, port))

    def recv_exact(n):
        out = bytearray()
        while len(out) < n:
            d = s.recv(min(65536, n - len(out)))
            if not d:
                break
            out += d
        return bytes(out)

    try:
        s.sendall(bytes(8) + b"?")
        if recv_exact(4) != b"HST1":
            return False, "the board did not identify itself"
        s.sendall(lk.cmd_read(0xC000, 4))          # ID, clock, configuration, flags: they repeat every 4 words
        pattern = recv_exact(16)
        s.sendall(b"".join(lk.cmd_read(0xC000, 4096) for _ in range(n_reads)))
        time.sleep(3.0)
        t0 = time.time()
        data = recv_exact(n_reads * 16384)
        took = time.time() - t0
    except socket.timeout:
        return False, "timed out"
    finally:
        s.close()
    bad = sum(1 for i in range(0, len(data), 16) if data[i:i + 16] != pattern)
    ok = len(data) == n_reads * 16384 and bad == 0
    return ok, (f"{len(data)} of {n_reads * 16384} bytes, {bad} groups of 4 words differ from the board's "
                f"registers, read in {took:.2f} s after the stall")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="hft-c5g.local")
    ap.add_argument("--port", type=int, default=lk.ESP_PORT)
    args = ap.parse_args()
    spec = f"tcp:{args.host}:{args.port}"

    # 1. the page
    try:
        before = status(args.host)
    except OSError as e:
        sys.exit(f"no status page at http://{args.host}/ ({e}): is the module on the network?")
    check("status page", before["pauses"] is not None and not before["busy"],
          f"{before['pauses']} pauses so far; " + ("a client is connected: close it first" if before["busy"]
                                                    else "no client connected"))

    # 2. flow control
    ok, detail = stall(args.host, args.port)
    time.sleep(0.5)
    after = status(args.host)
    paused = after["pauses"] - before["pauses"]
    check("flow control: the module pauses the FPGA, nothing is lost", ok and paused > 0,
          f"{detail}; {paused} pause(s), buffer at most {after['ring_max']} of 8192 bytes")

    # 3. one client at a time
    def client():
        L = lk.Link(session.open_tcp(spec, timeout=10))
        L.sync()
        return L, L.read(0xC000, 1)[0]
    try:
        first, ident = client()
    except (IOError, TimeoutError) as e:
        check("one client at a time", False, f"the first client could not connect: {e}")
    else:
        try:
            second, _ = client()
            second.t.close()
            refused = "(no error: let in)"
        except (IOError, TimeoutError) as e:
            refused = str(e)
        still = first.read(0xC000, 1)[0] == ident
        first.t.close()
        check("one client at a time: a second program is turned away, the first goes on",
              "serving another program" in refused and still,
              f"{refused[:100]}; the build's ID {ident:#010x}")

    # 4. nothing lost or garbled in all of it
    time.sleep(0.5)
    final = status(args.host)
    check("no byte from the board lost or garbled", final["lost"] == before["lost"] and
          final["framing"] == before["framing"],
          f"lost {final['lost']}, framing errors {final['framing']} (before: {before['lost']}, {before['framing']})")

    print(f"\n{sum(results)} of {len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
