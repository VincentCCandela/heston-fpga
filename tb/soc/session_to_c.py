#!/usr/bin/env python3
"""Record a host session on the simulator (hestonfpga, SimTransport's record) and write it as C for the board's
processor to replay on the engines (sw/replay.c): every write, every wait, every read with the words the
simulator answered.

    python3 tb/soc/session_to_c.py --out build/soc/session.h
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import link as lk, pde  # noqa: E402
from hestonfpga.simdev import SimDevice  # noqa: E402


def record_heston(days=(1.0, 7.0), steps=10, moneys=(-1.0, -0.5, 0.0, 0.5, 1.0)):
    rec = []
    L = lk.Link(lk.SimTransport(SimDevice(build="heston"), record=rec))
    cl = pde.PdeClient(L, grid="short", total_steps=steps)
    T = [d / 365.0 for d in days]
    xs, idx = [], []
    for k, t in enumerate(T):
        for m in moneys:
            xs.append(m * 0.6 * t ** 0.5)
            idx.append(k)
    rec.clear()                                   # the session from here: the chain and one solve
    cl.load_chain(T, xs, idx)
    p, dp = cl.solve(3.0, 0.36, 1.6, -0.3, 0.36)
    return rec, p


def parse(rec):
    tx = b"".join(d for kind, d in rec if kind == "tx")
    rx = b"".join(d for kind, d in rec if kind == "rx")
    ops, i, j = [], 0, 0
    while i < len(tx):
        c = tx[i]
        if c == ord("W"):
            addr = int.from_bytes(tx[i + 1:i + 3], "little")
            n = int.from_bytes(tx[i + 3:i + 5], "little")
            words = [int.from_bytes(tx[i + 5 + 4 * k:i + 9 + 4 * k], "little") for k in range(n)]
            ops.append(("W", addr, words))
            i += 5 + 4 * n
        elif c == ord("R"):
            addr = int.from_bytes(tx[i + 1:i + 3], "little")
            n = int.from_bytes(tx[i + 3:i + 5], "little")
            words = [int.from_bytes(rx[j + 4 * k:j + 4 * k + 4], "little") for k in range(n)]
            ops.append(("R", addr, words))
            i += 5
            j += 4 * n
        elif c == ord("X"):
            ops.append(("X", tx[i + 1], []))
            i += 2
            j += 1                                # 'K'
        elif c == ord("?"):
            i += 1
            j += 4
        else:
            i += 1                                # filler
    return ops


def write_c(ops, path):
    data, table = [], []
    for kind, addr, words in ops:
        table.append(f"    {{'{kind}', 0x{addr:04x}, {len(words)}, {len(data)}}},")
        data += words
    with open(path, "w") as f:
        f.write("/* A host session recorded on the simulator (tb/soc/session_to_c.py): replayed by sw/replay.c. */\n")
        f.write("#include <stdint.h>\n")
        f.write("typedef struct { char kind; uint16_t addr; uint16_t n; uint32_t at; } op_t;\n")
        f.write(f"static const op_t OPS[{len(table)}] = {{\n" + "\n".join(table) + "\n};\n")
        f.write(f"static const uint32_t WORDS[{max(len(data), 1)}] = {{\n")
        for k in range(0, len(data), 8):
            f.write("    " + ", ".join(f"0x{w:08x}u" for w in data[k:k + 8]) + ",\n")
        f.write("};\n")
        f.write(f"#define N_OPS {len(table)}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rec, p = record_heston()
    ops = parse(rec)
    write_c(ops, a.out)
    nw = sum(len(w) for k, _, w in ops if k == "W")
    nr = sum(len(w) for k, _, w in ops if k == "R")
    print(f"{len(ops)} operations: {nw} words written, {nr} read, {sum(1 for k, _, _ in ops if k == 'X')} waits "
          f"-> {a.out}")


if __name__ == "__main__":
    main()
