#!/usr/bin/env python3
"""Calibrate rough Bergomi to an option chain on the FPGA (or its simulator)
and price every quote.

    python3 rbergomi/host/price_rb.py --chain host/data/deribit_btc_options_2026-10-06_short.csv
    python3 rbergomi/host/price_rb.py --chain FILE --port auto          # the board if it runs this build
    python3 rbergomi/host/price_rb.py --chain FILE --seeds 4            # the fit again with other seeds:
                                                                         # how much is Monte Carlo error
    python3 rbergomi/host/price_rb.py --chain FILE --params 0.05,1.8,-0.2   # no fit: price with H, eta, rho
                                                                         # (and the bootstrapped xi0 curve)
    python3 rbergomi/host/price_rb.py --chain FILE --plain               # rough Bergomi alone: no kernel
                                                                         # cutoff, no jumps

    python3 rbergomi/host/price_rb.py --live BTC --port auto --save btc_now.csv
                                                                         # the chain as Deribit quotes it now

The chain is a saved Deribit snapshot (host/data/), or --live: one public
HTTPS request to Deribit (no account), saved with --save in the format both
hosts read.  Output: the fit, the error by expiry, how many quotes land
inside their bid-ask spread, and a CSV with every quote (--out).

The model is rough Bergomi with two extensions that the engine runs as it
is (docs/design.md 7.7): a cutoff of the kernel, so that old shocks fade
(one more parameter), and Merton jumps in the forward, priced on the
computer from the engine's histograms (three more).  --no-cutoff,
--no-jumps and --plain switch them off.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rbfpga import calib, chain, client, session      # noqa: E402
from rb_float import RbParams                         # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--chain", help="a saved snapshot (host/data/*.csv)")
    src.add_argument("--live", metavar="CUR", help="fetch the chain of BTC or ETH options from Deribit now")
    ap.add_argument("--save", default="", help="with --live: keep the fetched chain in this file")
    ap.add_argument("--port", default="sim", help="sim (default), auto, a serial port, or tcp:HOST[:PORT] (Wi-Fi)")
    ap.add_argument("--paths", type=int, default=0,
                    help="paths per solve (default: 262144 on the board, 16384 on the simulator; docs/design.md 7.5)")
    ap.add_argument("--steps", type=int, default=32, help="steps per expiry (make_schedule's per_expiry)")
    ap.add_argument("--lev", type=float, default=1.0, help="leverage term: 1 (default) or 0 (the left-point step)")
    ap.add_argument("--min-days", type=float, default=0.25)
    ap.add_argument("--max-days", type=float, default=400.0)
    ap.add_argument("--max-solves", type=int, default=500)
    ap.add_argument("--seed", type=lambda v: int(v, 0), default=0x5EED1234)
    ap.add_argument("--seeds", type=int, default=0, help="also refit with this many other seeds")
    ap.add_argument("--params", default="",
                    help="H,eta,rho[,cutoff[,lam,mu_j,delta]]: price without fitting")
    ap.add_argument("--no-cutoff", action="store_true", help="fit the kernel without its cutoff (lg = 0)")
    ap.add_argument("--no-jumps", action="store_true", help="fit without jumps in the forward")
    ap.add_argument("--plain", action="store_true", help="rough Bergomi alone: --no-cutoff --no-jumps")
    ap.add_argument("--replicates", type=int, default=client.REPLICATES,
                    help="the reference-free checks at the end: the solve repeated with this many independent seeds "
                         "(default %(default)s; 1: no standard errors, 0: no checks)")
    ap.add_argument("--out", default="prices_rb.csv")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    cutoff = not (args.no_cutoff or args.plain)
    jumps = not (args.no_jumps or args.plain)

    L, info = session.connect(args.port)
    if not args.paths:
        args.paths = 1 << 14 if info["simulated"] else 1 << 18
    where = "simulator (bit-accurate model of the build)" if info["simulated"] else f"board on {info['port']}"
    print(f"rough Bergomi engine: {where}; {info['P']} lanes, {info['NF']} factors, {1 << info['LNM']} paths per lane "
          f"in flight, {info['clk_hz'] / 1e6:.0f} MHz" + (f"  [{info['note']}]" if info.get("note") not in ("", None, "simulator") else ""))
    if args.live:
        try:
            rows, now = chain.fetch_deribit(args.live.upper())
        except (OSError, ValueError) as e:
            sys.exit(f"could not fetch the {args.live.upper()} chain from Deribit: {e}")
        name = f"Deribit {args.live.upper()} options at {now:%Y-%m-%d %H:%M} UTC"
        if args.save:
            chain.save_snapshot(args.save, rows, now, note=f"Deribit {args.live.upper()} options, rbergomi/host/price_rb.py")
            name += f" (saved as {args.save})"
    else:
        rows, now = chain.read_snapshot(args.chain)
        name = os.path.basename(args.chain)
    q = chain.build_quotes(rows, now, min_days=args.min_days, max_days=args.max_days)
    if len(q) == 0:
        sys.exit("no usable quotes in the chain")
    print(f"chain {name}: {len(rows)} rows, {len(q)} out-of-the-money quotes, "
          f"{len(q.expiries)} expiries from {q.expiries[0] * 365:.2f} to {q.expiries[-1] * 365:.1f} days; "
          f"median half-spread {np.nanmedian(q.half_spread) * 100:.2f} vol pts")
    cl = client.RbClient(L, info)
    sch = cl.schedule(q.expiries, per_expiry=args.steps)
    print(f"schedule: {sch.nstep} steps {list(sch.nsteps)}; {args.paths} paths per solve")
    t0 = time.time()
    if args.params:
        v = [float(x) for x in args.params.split(",")]
        if len(v) not in (3, 4, 7):
            sys.exit("--params takes H,eta,rho or H,eta,rho,cutoff or H,eta,rho,cutoff,lam,mu_j,delta")
        p = RbParams(H=v[0], eta=v[1], rho=v[2], xi0=calib.bootstrap_xi0(q), lg=v[3] if len(v) > 3 else 0.0,
                     **(dict(zip(("lam", "mu_j", "delta"), v[4:])) if len(v) == 7 else {}))
        res = cl.solve(sch, p, args.paths, k=q.k, seg=q.ei, call=q.is_call, seed=args.seed, lev=args.lev)
        iv, r = res.iv, res.iv - q.iv
        print(f"priced with {args.params} (H,eta,rho[,cutoff[,lam,mu_j,delta]]): rms {np.sqrt(np.nanmean(r ** 2)) * 100:.2f} "
              f"vol pts ({res.cycles} clocks = {res.cycles / info['clk_hz'] * 1e3:.1f} ms in the engine)")
    else:
        print("model: rough Bergomi" + (", kernel with a cutoff" if cutoff else "") +
              (", jumps in the forward (priced from the histograms)" if jumps else ""))
        fit = calib.calibrate(cl, q, npaths=args.paths, per_expiry=args.steps, seed=args.seed, lev=args.lev,
                              max_solves=args.max_solves, verbose=not args.quiet, cutoff=cutoff, jumps=jumps)
        print(fit.summary())
        p, iv, r = fit.params, fit.iv, fit.residuals
        for extra in range(args.seeds):
            f2 = calib.calibrate(cl, q, start=fit.params, npaths=args.paths, per_expiry=args.steps,
                                 seed=args.seed + 7919 * (extra + 1), lev=args.lev, max_solves=args.max_solves,
                                 cutoff=cutoff, jumps=jumps)
            print(f"  seed {extra + 1}: " + f2.summary())
    print(f"{'expiry':>9s} {'quotes':>6s} {'rms':>6s} {'worst':>6s}  vol pts")
    for s in range(len(q.expiries)):
        m = q.ei == s
        print(f"{q.expiries[s] * 365:7.2f} d {int(m.sum()):6d} {np.sqrt(np.nanmean(r[m] ** 2)) * 100:6.2f} "
              f"{np.nanmax(np.abs(r[m])) * 100:6.2f}")
    inside = np.abs(r) <= q.half_spread
    print(f"inside the bid-ask spread: {int(np.nansum(inside))} of {int(np.isfinite(q.half_spread).sum())} quotes with "
          f"both sides; {time.time() - t0:.1f} s")
    if args.replicates > 0:
        t1 = time.time()
        free = client.reference_free(cl, sch, p, args.paths, q.k, q.ei, q.is_call, seed=args.seed,
                                     replicates=args.replicates, lev=args.lev)
        print(f"reference-free (no closed form, no Black-Scholes, no market), at these parameters "
              f"({time.time() - t1:.1f} s):")
        print("  " + client.reference_free_summary(free, q.expiries).replace("\n", "\n  "))
    with open(args.out, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["instrument", "days", "strike", "forward", "k", "market_iv", "model_iv", "diff_vol_pts",
                     "half_spread_vol_pts"])
        for i in range(len(q)):
            wr.writerow([q.names[i], f"{q.expiries[q.ei[i]] * 365:.3f}", f"{q.strike[i]:g}", f"{q.forward[i]:.2f}",
                         f"{q.k[i]:.5f}", f"{q.iv[i] * 100:.3f}", f"{iv[i] * 100:.3f}", f"{r[i] * 100:+.3f}",
                         "" if not np.isfinite(q.half_spread[i]) else f"{q.half_spread[i] * 100:.3f}"])
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
