#!/usr/bin/env python3
"""Which part of the PDE engine computes differently on the board?

    python3 host/pde_probe.py              # finds the board on USB
    python3 host/pde_probe.py --port sim   # the simulator against itself (everything must be "same")

board_check.py found that the board's PDE engine runs the simulator's
schedule cycle for cycle but returns slightly different numbers.  This runs
solves with the model's terms switched on one at a time - nothing in the v
direction, only the drift kappa*(theta - v), only the diffusion
sigma^2*v/2, only the mixed term rho*sigma*v - on the board and on the
bit-accurate simulator, and prints how far apart they are.  The four
scalars are written to the engine as they are, so a term can be on while
the others are exactly zero (a combination no real parameter set gives).

Every result word of every solve, from both, is written to
pde_probe_results.json in the current directory.  The board's state is not
changed beyond what any solve does.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
import warnings

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
warnings.filterwarnings("ignore")

from hestonfpga import market, pde, session   # noqa: E402

import builder_fixed as bf                     # noqa: E402
import fixed as fx                             # noqa: E402
import pf_fixed                                # noqa: E402

CHAIN = os.path.join(HERE, "data", "deribit_btc_options_2026-10-04.csv")
CHAIN_SHORT = os.path.join(HERE, "data", "deribit_btc_options_2026-10-06_short.csv")

# (name, grid, (sigma^2, kappa*theta, kappa, rho*sigma), v0)
CASES = [
    ("x only: every v term zero", "wide", (0.0, 0.0, 0.0, 0.0), 0.36),
    ("v drift only (kappa 3, theta 0.45)", "wide", (0.0, 1.35, 3.0, 0.0), 0.36),
    ("v diffusion only (sigma 1.6)", "wide", (2.56, 0.0, 0.0, 0.0), 0.36),
    ("v diffusion only (sigma 0.4)", "wide", (0.16, 0.0, 0.0, 0.0), 0.36),
    ("v diffusion only (sigma 1.6), v0 0.04", "wide", (2.56, 0.0, 0.0, 0.0), 0.04),
    ("v diffusion only (sigma 1.6), v0 1.5", "wide", (2.56, 0.0, 0.0, 0.0), 1.5),
    ("mixed term only (rho*sigma -0.32)", "wide", (0.0, 0.0, 0.0, -0.32), 0.36),
    ("diffusion and mixed (sigma 1.6, rho -0.2)", "wide", (2.56, 0.0, 0.0, -0.32), 0.36),
    ("everything (board_check's first set)", "wide", (2.56, 1.35, 3.0, -0.32), 0.36),
    ("x only, short grid", "short", (0.0, 0.0, 0.0, 0.0), 0.36),
    ("everything, short grid", "short", (2.56, 1.35, 3.0, -0.32), 0.36),
]


@contextlib.contextmanager
def raw_scalars(s2, kth, kap, rs):
    """Make PdeClient.solve write these four scalars instead of deriving them."""
    def q(x, name):
        return int(fx.to_fix(x, bf.PFR, w=bf.PW, name=name))
    orig = bf.HostParams.from_model
    bf.HostParams.from_model = staticmethod(
        lambda *a: bf.HostParams(s2=q(s2, "s2"), kth=q(kth, "kth"), kap=q(kap, "kap"), rs=q(rs, "rs")))
    try:
        yield
    finally:
        bf.HostParams.from_model = orig


def clients(link, grid):
    path, kw = (CHAIN, {}) if grid == "wide" else (CHAIN_SHORT, dict(min_days=0.5))
    rows, now = market.read_snapshot(path)
    cs = market.build_calib_set(rows, now, **kw)
    cl = pde.PdeClient(link, grid=grid)
    cl.load_chain(cs.expiries, cs.x, cs.expiry_index)
    return cl


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    session.add_port_argument(ap)
    ap.add_argument("--out", default="pde_probe_results.json")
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
    cl = {}
    out = dict(device=session.describe(info), cases=[])
    t0 = time.time()
    for name, grid, sc, v0 in CASES:
        if grid not in cl:
            cl[grid] = (clients(link, grid), clients(link_sim, grid))
        words, status = [], []
        for c in cl[grid]:
            with raw_scalars(*sc):
                c.solve(kappa=0.0, theta=0.0, sigma=0.0, rho=0.0, v0=v0)
            status.append(int(c.last_status))
            words.append([int(w) for w in c.link.read(pde.RESULT, 2 * c.nq)])
        a = np.array([pde.lk.s32(w) for w in words[0]], dtype=np.int64)
        b = np.array([pde.lk.s32(w) for w in words[1]], dtype=np.int64)
        nd = int(np.count_nonzero(a != b))
        big = float(np.max(np.abs(a - b))) / (1 << pde.em.RF) if nd else 0.0
        verdict = "same" if nd == 0 and status[0] == status[1] else f"{nd:3d} of {a.size} words differ, by up to {big:.2e}"
        print(f"  {name:44s} status board {status[0]} / sim {status[1]}   {verdict}")
        out["cases"].append(dict(name=name, grid=grid, scalars=list(sc), v0=v0, status=status,
                                 words_board=words[0], words_sim=words[1]))
    with open(args.out, "w") as f:
        json.dump(out, f)
    print(f"{len(CASES)} solves on each in {time.time() - t0:.1f} s; every word in {args.out}")


if __name__ == "__main__":
    main()
