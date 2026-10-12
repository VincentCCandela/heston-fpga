#!/usr/bin/env python3
"""lsv/rtl/lsv_rowsum.v and lsv/rtl/lsv_pricer.v against the integer model (Datapath.row_sums, node_prices,
quote_price), bit for bit.

    python3 lsv/tb/run_rowprice.py [--profile fine] [--seed 1]

The masses: a smooth density with a v-dependent shape, a few negative nodes and empty far rows; the quotes:
calls and puts at strikes across the grid, and mass quotes (the total).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402

I64 = np.int64


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--profile", default="fine")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    rom = fx.Rom.build(a.profile)
    g = rom.g
    X, V = np.meshgrid(g.x, g.v, indexing="ij")
    d = np.exp(-0.5 * (X / (0.3 * np.sqrt(0.2 + V))) ** 2 - 0.5 * ((V - 0.3) / 0.25) ** 2)
    d[np.abs(X) > 2.0] = 0.0
    m = np.floor(d / d.sum() * 2.0 ** fx.DF + 0.5).astype(I64)
    neg = rng.integers(0, m.size, 40)
    m.flat[neg] = -rng.integers(1, 1 << 20, 40)
    dp = fx.Datapath(rom)
    S0, S1 = dp.row_sums(m)
    sc = fx.Sat()
    C, P = fx.node_prices(rom, S0, sc)
    quotes = []
    for k in np.linspace(-2.5, 2.5, 61):
        for call in (True, False):
            quotes.append(fx.make_quote(g, float(k), call))
        if abs(k - 0.5) < 0.05 or abs(k + 1.5) < 0.05:
            quotes.append(fx.make_mass_quote())
    want = [fx.quote_price(C, P, q, int(S0.sum())) for q in quotes]
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    with open(os.path.join(build, "rp_m.hex"), "w") as f:
        for i in range(g.NX):
            for j in range(g.NV):
                f.write(f"{tw(m[i, j], 42):011x}\n")
    with open(os.path.join(build, "rp_q.hex"), "w") as f:
        for q in quotes:
            w = (int(q.mass) << 117) | (int(q.call) << 116) | (q.i0 << 108)
            for t in range(4):
                w |= tw(q.w[t], 27) << (27 * (3 - t))
            f.write(f"{w:030x}\n")
    with open(os.path.join(build, "rp_n.hex"), "w") as f:
        f.write(f"{len(quotes):08x}\n")
    prof = lf.PROFILE_NAMES.index(a.profile)
    src = [os.path.join(ROOT, "rtl", "common", n) for n in ("mul_pipe.v", "ram_sdp.v", "delay_line.v")]
    src += [os.path.join(LSV, "rtl", n) for n in ("lf_units.v", "lsv_roms.v", "lsv_rowsum.v", "lsv_pricer.v")]
    simv = os.path.join(build, "tb_rowprice.vvp")
    subprocess.run(["iverilog", "-g2012", "-Wall", "-Wno-timescale", "-I", os.path.join(LSV, "rtl", "gen"),
                    "-P", f"tb_rowprice.PROF={prof}", "-o", simv, *src, os.path.join(HERE, "tb_rowprice.v")],
                   check=True, cwd=LSV)
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    rs, got = {}, {}
    tot = psat = None
    with open(os.path.join(build, "rp_out.txt")) as f:
        for line in f:
            q = line.split()
            if q[0] == "rs":
                w = int(q[2], 16)
                rs[int(q[1])] = (sx(w >> 54, 47), sx(w, 54))
            elif q[0] == "q":
                got[int(q[1])] = int(q[2], 16)
            elif q[0] == "tot":
                tot = (sx(int(q[1], 16), 56), sx(int(q[2], 16), 64), int(q[3]))
            elif q[0] == "psat":
                psat = (int(q[1]), int(q[2]))
    bad_rs = sum(1 for i in range(g.NX) if rs.get(i) != (int(S0[i]), int(S1[i])))
    tot_ok = tot == (int(S0.sum()), int(S1.sum()), int(dp.sc.prod > 0))
    bad_q = sum(1 for i, w in enumerate(want) if got.get(i) != w)
    for i, w in enumerate(want):
        if got.get(i) != w and bad_q < 50:
            print(f"  quote {i}: got {got.get(i)} want {w}")
            break
    print(f"row sums ({a.profile}): {g.NX - bad_rs}/{g.NX} rows and the totals {'equal' if tot_ok else 'DIFFER'}; "
          f"prices: {len(want) - bad_q}/{len(want)} quotes equal the model's (sat {psat[0]}, model {int(sc.prod > 0)});"
          f" pricer clocks {psat[1]}")
    ok = bad_rs == 0 and tot_ok and bad_q == 0 and psat[0] == int(sc.prod > 0)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
