#!/usr/bin/env python3
"""Where in the grid does the board's PDE engine go wrong?

    python3 host/pde_field_probe.py              # finds the board on USB
    python3 host/pde_field_probe.py --port sim   # the simulator against itself (everything must be "same")

pde_probe.py showed that the board and the simulator part ways only when the
variance diffusion is on.  This reads the whole 128 x 64 field back - after
one time step and after two - for a few short solves, on the board and on the
simulator, and prints in which variance rows they differ.

The engine has no field read-out, so the field comes through the quote
sampler: a quote whose x weights are (1, 0, 0, 0) and a v weight set that is
(1, 0, 0, 0) returns one grid value (rounded to 31 fraction bits).  One solve
gives 2 rows x 128 columns x 2 time points; 32 solves give everything.

Each configuration runs two single Douglas steps of the size the real
schedules start with (theta = 1), or eight times longer, or a quarter of it
with theta = 0 (purely explicit steps; those overflow near the strike on
both, which is expected).
After the first step the explicit v terms are still zero (the payoff does not
depend on v), so a difference there comes from the implicit v solve or its
tables; after the second step the explicit v terms are working too.

Every word, from both, goes to pde_field_probe_results.json in the current
directory.  Takes about half a minute.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
warnings.filterwarnings("ignore")

from hestonfpga import link as lk, pde, session   # noqa: E402

import builder_fixed as bf                         # noqa: E402
import engine_model as em                          # noqa: E402
import fixed as fx                                 # noqa: E402
import pf_fixed                                    # noqa: E402

NX, NV = 128, 64
ONE_W = 1 << em.WF                 # interpolation weight 1.0
E0, MDT0 = 10, 26720650            # the first (damping) step of the wide-grid schedules: dt = 0.00078 years

# (name, (sigma^2, kappa*theta, kappa, rho*sigma), theta of the two steps, block exponent e: dt = MDT0 / 2^(25 + e))
CONFIGS = [
    ("diffusion sigma 1.6", (2.56, 0.0, 0.0, 0.0), 1.0, E0),
    ("diffusion sigma 1.6, explicit only (theta 0, dt / 4)", (2.56, 0.0, 0.0, 0.0), 0.0, E0 + 2),
    ("diffusion sigma 1.6, 8 x longer steps", (2.56, 0.0, 0.0, 0.0), 1.0, E0 - 3),
    ("diffusion sigma 0.4", (0.16, 0.0, 0.0, 0.0), 1.0, E0),
    ("drift only (control)", (0.0, 1.35, 3.0, 0.0), 1.0, E0),
]

# rows (j0, b0, b1): the sampler window starts at j0 and the two weight sets pick rows j0+b0 and j0+b1
ROW_PAIRS = [(j, 0, 1) for j in range(0, NV - 4 + 1, 2)] + [(NV - 4, 2, 3)]


def raw(x: float) -> int:
    return int(fx.to_fix(x, bf.PFR, w=bf.PW))


def unit(k: int):
    return [ONE_W if n == k else 0 for n in range(4)]


def load_config(link, scalars, theta, e):
    """Grid, scalars, a two-segment schedule and 256 quotes: column i after segment 0 and after segment 1."""
    thm = int(round(theta * MDT0))
    b = lk.Batch()
    b.write(pde.REG_CTRL, [2])                                   # clear sticky flags left by earlier solves
    b.write(pde.REG_MODE, [0])                                   # wide grid, jumps off
    b.write(pde.REG_S2, [raw(x) for x in scalars])
    b.write(pde.REG_NSEG, [2, 2 * NX])
    sched = []
    for _ in range(2):
        sched += [(0 << 12) | (1 << 4) | e, MDT0, thm, 0]        # Douglas, one step
    b.write(pde.SCHED, sched)
    words = []
    for seg in range(2):
        for i in range(NX):
            i0 = min(i, NX - 4)
            words += [(seg << 8) | i0] + unit(i - i0) + [0, 0, 0]
    b.write(pde.QUOTE, words)
    link.run(b)


def read_field(link):
    """field[seg][j][i] as signed ints (Q1.31), and the status words of the 32 solves."""
    field = [[[None] * NX for _ in range(NV)] for _ in range(2)]
    status = []
    for j0, b0, b1 in ROW_PAIRS:
        b = lk.Batch()
        b.write(pde.REG_J0, [j0] + unit(b0) + unit(b1))
        b.write(pde.REG_CTRL, [1])
        b.wait(lk.BUSY_PDE)
        b.read(pde.REG_CTRL, 1)
        b.read(pde.RESULT, 4 * NX)
        r = link.run(b)
        st = r[0][0]
        status.append(st)
        if st & pde.FLAGS:
            link.write(pde.REG_CTRL, [2])
        w = [lk.s32(x) for x in r[1]]
        for q in range(2 * NX):
            seg, i = divmod(q, NX)
            field[seg][j0 + b0][i] = w[2 * q]
            field[seg][j0 + b1][i] = w[2 * q + 1]
    return field, status


def ranges(js):
    """[0, 1, 2, 5, 7, 8] -> '0-2, 5, 7-8'"""
    out, start = [], None
    for k, j in enumerate(js):
        if start is None:
            start = j
        if k == len(js) - 1 or js[k + 1] != j + 1:
            out.append(f"{start}" if start == j else f"{start}-{j}")
            start = None
    return ", ".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    session.add_port_argument(ap)
    ap.add_argument("--out", default="pde_field_probe_results.json")
    args = ap.parse_args()
    try:
        link, info = session.connect(args.port, timeout=args.serial_timeout)
    except IOError as e:
        sys.exit(str(e))
    print(session.describe(info))
    if info["simulated"] and args.port != "sim":
        sys.exit("no board found (lsusb should list 0403:6001, and a bitstream must be loaded)")
    cfg = pf_fixed.PfConfig(P=info["pf_p"], LNP=info["pf_lnp"], LNM=info["pf_lnm"], JUMPS=bool(info["pf_jumps"]))
    link_sim, _ = session.connect(None, jump_lnl=info["jump_lnl"], pf_cfg=cfg, pf_lnb=info["pf_lnb"],
                                  clk_hz=info["clk_hz"])
    out = dict(device=session.describe(info), configs=[])
    t0 = time.time()
    for name, sc, theta, e in CONFIGS:
        res = []
        for L in (link, link_sim):
            load_config(L, sc, theta, e)
            res.append(read_field(L))
        (fb, stb), (fs, sts) = res
        print(f"{name}")
        print(f"   status board {sorted(set(stb))} / sim {sorted(set(sts))}   (2 = done, 6 = done + datapath overflow)")
        for seg in range(2):
            rows = []
            for j in range(NV):
                d = [abs(a - b) for a, b in zip(fb[seg][j], fs[seg][j])]
                n = sum(1 for x in d if x)
                if n:
                    rows.append((j, n, max(d)))
            tag = f"   after step {seg + 1}: "
            if not rows:
                print(tag + "same")
                continue
            ndiff = sum(n for _, n, _ in rows)
            big = max(rows, key=lambda r: r[2])
            print(tag + f"{ndiff} of {NX * NV} values differ, by up to {big[2]} (row {big[0]}); "
                  f"rows with differences: {ranges([j for j, _, _ in rows])}")
        out["configs"].append(dict(name=name, scalars=list(sc), theta=theta, e=e, mdt=MDT0,
                                   status_board=stb, status_sim=sts, field_board=fb, field_sim=fs))
    with open(args.out, "w") as f:
        json.dump(out, f)
    print(f"{len(CONFIGS)} configurations in {time.time() - t0:.1f} s; every value in {args.out}")
    print("differences are in units of 2^-31; rows are variance rows 0 (v = 0) to 63 (v = v_max)")


if __name__ == "__main__":
    main()
