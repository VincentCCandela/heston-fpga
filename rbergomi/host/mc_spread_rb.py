#!/usr/bin/env python3
"""How much of a fit is Monte Carlo error: one chain fitted with several
seeds at several path counts.  On the board each fit takes seconds; on the
simulator, minutes.

    python3 rbergomi/host/mc_spread_rb.py --chain rbergomi/data/deribit_btc_options_2026-10-09.csv --port auto
    python3 rbergomi/host/mc_spread_rb.py --chain FILE --paths 16384,65536 --seeds 4

Within one fit every solve uses the same seed, schedule and bin edges
(common random numbers), so the objective is smooth and the fit converges.
Across seeds the fitted parameters scatter by the Monte Carlo error of the
fit as a whole.  That scatter should halve with four times the paths.  The
first fit at each path count starts from calib's default point; the others
start from it.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rbfpga import calib, chain, client, session      # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chain", required=True)
    ap.add_argument("--port", default="auto", help="auto (default), a serial port, tcp:HOST[:PORT] (Wi-Fi), or sim")
    ap.add_argument("--paths", default="16384,65536,262144", help="path counts, comma-separated")
    ap.add_argument("--seeds", type=int, default=8)
    ap.add_argument("--max-solves", type=int, default=200)
    args = ap.parse_args()
    L, info = session.connect(args.port)
    where = "simulator" if info["simulated"] else f"board on {info['port']}"
    rows, now = chain.read_snapshot(args.chain)
    q = chain.build_quotes(rows, now)
    print(f"{os.path.basename(args.chain)}: {len(q)} quotes, {len(q.expiries)} expiries; {args.seeds} seeds per path "
          f"count, on the {where}")
    cl = client.RbClient(L, info)
    prev = None
    print(f"{'paths':>8s} {'H':>15s} {'eta':>15s} {'rho':>15s} {'rms, vol pts':>15s}   scatter ratio     time per fit")
    for npaths in (int(v) for v in args.paths.split(",")):
        fits = []
        t0 = time.time()
        for i in range(args.seeds):
            start = fits[0].params if fits else None
            fits.append(calib.calibrate(cl, q, start=start, npaths=npaths, seed=0x5EED1234 + 7919 * i,
                                        max_solves=args.max_solves))
        el = (time.time() - t0) / args.seeds
        P = np.array([[f.params.H, f.params.eta, f.params.rho, f.rms * 100] for f in fits])
        m, sd = P.mean(axis=0), P.std(axis=0, ddof=1)
        ratio = "" if prev is None else " ".join(f"{a / b:4.2f}" for a, b in zip(prev[:3], sd[:3]))
        print(f"{npaths:8d} " + " ".join(f"{a:7.4f}+-{b:6.4f}" for a, b in zip(m, sd)) + f"   {ratio:15s}  {el:5.1f} s "
              f"({np.mean([f.solves for f in fits]):.0f} solves)", flush=True)
        for f in fits:
            print(f"           H {f.params.H:.4f}  eta {f.params.eta:.4f}  rho {f.params.rho:+.4f}  rms {f.rms * 100:.3f}  "
                  f"({f.solves} solves{', at a bound: ' + ' '.join(f.at_bound) if f.at_bound else ''})")
        prev = sd
    print("scatter ratio: the standard deviation of H, eta, rho across seeds at the previous path count over this "
          "one; 2 is the 1/sqrt(paths) law for four times the paths")


if __name__ == "__main__":
    main()
