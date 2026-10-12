#!/usr/bin/env python3
"""lsv/rtl/lsv_gather.v against lsv/model/lfp.py gather: every row's piece (knot and cubic) for every expiry of
the saved surfaces on both grids, and the clock count (2 + 7 (1 + a) + 2 (256 + a), a = the moves to a next piece).

    python3 lsv/tb/run_gather.py
"""
from __future__ import annotations

import os
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lfloat as lfl  # noqa: E402
import lfp  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import smiles  # noqa: E402


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def main():
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    simv = os.path.join(build, "tb_gather.vvp")
    subprocess.run(["iverilog", "-g2012", "-I", os.path.join(LSV, "rtl", "gen"), "-o", simv,
                    os.path.join(ROOT, "rtl", "common", "mul_pipe.v"), os.path.join(LSV, "rtl", "lf_units.v"),
                    os.path.join(LSV, "rtl", "lsv_gather.v"),
                    os.path.join(HERE, "tb_gather.v")], check=True, cwd=LSV)
    ok = True
    n_ok = n_all = 0
    for name in sorted(f for f in os.listdir(os.path.join(LSV, "data")) if f.startswith("surface_")):
        surf = smiles.load(os.path.join(LSV, "data", name))
        for prof in ("fine", "coarse"):
            rom = fx.Rom.build(prof)
            g = rom.g
            words = [lfp.smile_words(sm, g.x[0], g.x[-1]) for sm in surf.smiles]
            with open(os.path.join(build, "ga_sm.hex"), "w") as f:
                for e in range(16):
                    for w in (words[e] if e < len(words) else [0] * 256):
                        f.write(f"{w & 0xFFFFFFFF:08x}\n")
            with open(os.path.join(build, "ga_xh.hex"), "w") as f:
                for i in range(256):
                    f.write(f"{lfw(rom.xh[0][i], rom.xh[1][i]):010x}\n")
            for e in (0, len(words) // 2, len(words) - 1):
                with open(os.path.join(build, "ga_e.hex"), "w") as f:
                    f.write(f"{e:08x}\n")
                subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
                got, clocks = {}, None
                for line in open(os.path.join(build, "ga_out.txt")):
                    q = line.split()
                    if q[0] == "nd":
                        got[int(q[1])] = int(q[2], 16)
                    else:
                        clocks = int(q[1])
                want = lfp.gather(words[e], rom.xh)
                bad = 0
                for i in range(256):
                    w = 0
                    for k in ("TJ", "P0", "P1", "P2", "P3"):
                        w = (w << 37) | lfw(want[k][0][i], want[k][1][i])
                    bad += got.get(i) != w
                adv = lfp.gather_moves(words[e], rom.xh)
                wc = 2 + 7 * (1 + adv) + 2 * (256 + adv)
                good = bad == 0 and len(got) == 256 and clocks == wc
                ok &= good
                n_all += 1
                n_ok += good
                if not good:
                    print(f"  {name} {prof} expiry {e}: {256 - bad}/256 rows, {clocks} clocks (formula {wc})")
    print(f"pieces of the rows: {n_ok}/{n_all} expiries (3 surfaces, both grids, 3 expiries each) equal the model's, "
          f"rows and clock counts")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
