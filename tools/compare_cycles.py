#!/usr/bin/env python3
"""The records of one cycle from the board's processor against the same program's on this computer
(tools/run_cycle.py writes build/cycle/<model>_board.json and <model>_host.json): every record and every number
the same, the timings apart.

    python3 -s tools/compare_cycles.py [heston|bates]
"""
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "build", "cycle")


def same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        return (math.isnan(a) and math.isnan(b)) if (isinstance(a, float) and math.isnan(a)) else a == b
    return a == b


def main():
    model = sys.argv[1] if len(sys.argv) > 1 else "heston"
    host = json.load(open(os.path.join(OUT, f"{model}_host.json")))
    board = json.load(open(os.path.join(OUT, f"{model}_board.json")))
    diffs = []
    if len(host) != len(board):
        diffs.append(f"{len(host)} records on this computer, {len(board)} on the board")
    for i, (h, b) in enumerate(zip(host, board)):
        for k in sorted(set(h) | set(b)):
            if k in ("ms", "placed"):                    # the stages' times; the moment an order was sent
                continue
            if not same(h.get(k), b.get(k)):
                diffs.append(f"record {i} ({h.get('type')} {h.get('symbol', '')}): {k} {h.get(k)!r} here, {b.get(k)!r} there")
    kinds = {}
    for r in board:
        kinds[r["type"]] = kinds.get(r["type"], 0) + 1
    ok = not diffs
    print(f"[{'ok  ' if ok else 'FAIL'}] {model}: the board's cycle against this computer's: {len(board)} records "
          f"({', '.join(f'{v} {k}' for k, v in kinds.items())}), {'every number the same' if ok else f'{len(diffs)} differences'}")
    for d in diffs[:10]:
        print("  ", d)
    bt = {r["symbol"]: r["ms"] for r in board if r["type"] == "book"}
    ht = {r["symbol"]: r["ms"] for r in host if r["type"] == "book"}
    for s in bt:
        b, h = bt[s], ht.get(s, {})
        print(f"  {s:5s} the board {b['symbol'] / 1000:7.1f} s (carry {b['carry'] / 1000:.1f}, equivalents "
              f"{b['equivalents'] / 1000:.1f}, surface {b['surface'] / 1000:.1f}, model {b['model'] / 1000:.1f}); this "
              f"computer {h.get('symbol', 0) / 1000:.1f} s")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
