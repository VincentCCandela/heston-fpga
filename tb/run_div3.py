#!/usr/bin/env python3
"""Unit test of rtl/common/div3_pipe.v: 4000 operand sets, including zero
numerators, quotients that just fit, and quotients that overflow."""
from __future__ import annotations

import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NW, DW, QW, SH, N = 48, 46, 32, 28, 4000


def main():
    out = os.path.join(ROOT, "build", "tv_div")
    os.makedirs(out, exist_ok=True)
    rng = np.random.default_rng(7)
    vecs = []
    for k in range(N):
        kind = k % 8
        d = int(rng.integers(1, 1 << int(rng.integers(1, DW + 1))))
        lim = d << (QW - SH)                    # numerators at or above this overflow
        ns = []
        for _ in range(3):
            if kind == 0:
                n = 0
            elif kind == 1:
                n = lim - 1                     # largest quotient that fits
            elif kind == 2:
                n = lim                         # smallest that does not
            elif kind == 3:
                n = int(rng.integers(0, 1 << NW))
            else:
                n = int(rng.integers(0, max(lim, 1)))
            ns.append(min(n, (1 << NW) - 1))
        if kind == 5:
            ns[int(rng.integers(0, 3))] = min(lim + int(rng.integers(0, 1 << 20)), (1 << NW) - 1)
        vecs.append((ns[0], ns[1], ns[2], d))
    with open(f"{out}/vec.hex", "w") as f:
        for n1, n2, n3, d in vecs:
            w = (((n1 << NW | n2) << NW | n3) << DW) | d
            f.write(format(w, f"0{(3 * NW + DW + 3) // 4}x") + "\n")
    exe = os.path.join(ROOT, "build", "tb_div3.vvp")
    subprocess.run(["iverilog", "-g2005", "-o", exe, os.path.join(ROOT, "rtl/common/div3_pipe.v"),
                    os.path.join(ROOT, "tb/tb_div3.v")], check=True, cwd=ROOT)
    res = subprocess.run(["vvp", "-n", exe], cwd=ROOT, capture_output=True, text=True)
    if "TB_DONE" not in res.stdout:
        print(res.stdout, res.stderr)
        sys.exit("simulation did not finish")
    lat = [l for l in res.stdout.splitlines() if "latency" in l]
    got = {}
    for line in open(f"{out}/out.txt"):
        t, q1, q2, q3, o = line.split()
        got[int(t)] = (int(q1, 16), int(q2, 16), int(q3, 16), int(o))
    bad = 0
    novf = 0
    qmax = (1 << QW) - 1
    for k, (n1, n2, n3, d) in enumerate(vecs):
        exp_q = tuple(min((n << SH) // d, qmax) for n in (n1, n2, n3))
        exp_o = int(any((n << SH) // d > qmax for n in (n1, n2, n3)))
        novf += exp_o
        if got.get(k) != exp_q + (exp_o,):
            bad += 1
            if bad <= 4:
                print(f"  mismatch vector {k}: rtl {got.get(k)} expected {exp_q + (exp_o,)}")
    ok = bad == 0 and len(got) == N
    print(f"div3_pipe: {N} operand sets ({novf} with an overflowing quotient), "
          f"{'all identical' if bad == 0 else str(bad) + ' MISMATCHES'}; {lat[0] if lat else ''}")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
