#!/usr/bin/env python3
"""Calibrate Heston, Bates or both to an option chain with the PDE engine.

    python3 host/calibrate.py                         # saved Deribit snapshot, Heston
    python3 host/calibrate.py --model both            # Heston, then Bates from its optimum, side by side
    python3 host/calibrate.py --reference             # ... and the closed-form calibration next to it
    python3 host/calibrate.py --live BTC --save chain.csv        # fetch the chain now

The board is used if one is attached to a USB port, otherwise the
bit-accurate simulator (--port sim forces the simulator, --port /dev/ttyUSB0
names a port).  host/price.py is the tool that reports a price for every
option; this one is about the fit.

The chain is reduced to out-of-the-money quotes (see hestonfpga/market.py),
every quote becomes one sampling point of the PDE solution, and a bounded
least-squares solver drives the parameters: five for Heston, eight for
Bates (jump intensity lam per year, mean mu_j and deviation delta of the log
jump size), and with them a business-time clock - one speed per interval
between expiries, the last fixed at 1 (--clock none: calendar time).  A
solve is one serial round trip; calls above the forward are priced from a
second, mirrored solve (--no-otm: by parity from the first).

Bates needs the Bates bitstream (the simulator picks the matching build by
itself; --build overrides).  The x grid follows the chain: the short grid
when the first expiry is closer than ten days, else the wide one (--grid).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
warnings.filterwarnings("ignore")

from hestonfpga import calib, feeds, market, pde, session   # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "data", "deribit_btc_options_2026-10-04.csv")


def per_expiry(cs: market.CalibSet, results) -> str:
    """results: list of (label, CalibResult)."""
    head = "   expiry  quotes   x range          market IV    "
    for label, _ in results:
        head += f"   {label + ': rms, worst':24s}"
    lines = [head + "  (vol points)"]
    for k, tau in enumerate(cs.expiries):
        m = cs.expiry_index == k
        line = (f"  {tau * 365:6.1f}d   {m.sum():3d}    {cs.x[m].min():+.2f} .. {cs.x[m].max():+.2f}   "
                f"{cs.iv_mkt[m].min() * 100:5.1f} .. {cs.iv_mkt[m].max() * 100:5.1f}")
        for _, res in results:
            e = res.residuals[m] * 100.0
            line += f"   {np.sqrt((e ** 2).mean()):6.2f}  {e[np.abs(e).argmax()]:+7.2f}        "
        lines.append(line.rstrip())
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--csv", default=SAMPLE, help="saved chain (default: the sample in host/data)")
    src.add_argument("--live", metavar="CUR", help="fetch the chain from Deribit now, e.g. BTC or ETH")
    ap.add_argument("--save", metavar="FILE", help="with --live: also save the chain for later replay")
    ap.add_argument("--model", choices=["heston", "bates", "both"], default="heston")
    session.add_port_argument(ap)
    ap.add_argument("--build", choices=["heston", "bates"],
                    help="simulator only: which bitstream to simulate (default: the one the model needs)")
    ap.add_argument("--reference", action="store_true", help="also calibrate with the closed form (float64)")
    ap.add_argument("--grid", choices=["auto", "wide", "short"], default="auto",
                    help="x grid of the engine (auto: short if the first expiry is closer than 10 days)")
    ap.add_argument("--min-days", type=float, default=0.5, help="shortest expiry used (default 0.5)")
    ap.add_argument("--max-days", type=float, default=400.0)
    ap.add_argument("--max-x", type=float, default=1.0, help="largest |ln(F/K)| used")
    ap.add_argument("--steps", type=int, default=50, help="time steps per solve (Bates may add some, see README)")
    ap.add_argument("--start", help="kappa,theta,sigma,rho,v0[,lam,mu_j,delta] starting point")
    calib.add_model_arguments(ap)
    ap.add_argument("--params-out", metavar="FILE", help="write the fitted parameters (full precision) as JSON")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    clock = args.clock == "fit"

    if args.live:
        rows, now = feeds.fetch_deribit_chain(args.live)
        print(f"fetched {len(rows)} {args.live} options from Deribit, snapshot {now.isoformat(timespec='seconds')}")
        if args.save:
            market.save_snapshot(args.save, rows, now, f"Deribit {args.live} options")
    else:
        rows, now = market.read_snapshot(args.csv)
        print(f"{os.path.relpath(args.csv)}: {len(rows)} options, snapshot {now.isoformat(timespec='seconds')}")
    cs = market.build_calib_set(rows, now, min_days=args.min_days, max_days=args.max_days, max_abs_x=args.max_x)
    if len(cs) < 8:
        sys.exit(f"only {len(cs)} usable quotes - nothing to calibrate")
    print(f"calibration set: {len(cs)} out-of-the-money quotes, {len(cs.expiries)} expiries "
          f"({', '.join(f'{t * 365:.1f}' for t in cs.expiries)} days), "
          f"median bid-ask half-spread {np.nanmedian(cs.spread_vol) * 100:.2f} vol points")

    start = None
    if args.start:
        vals = [float(v) for v in args.start.split(",")]
        if len(vals) not in (5, 8):
            sys.exit("--start takes 5 values (Heston) or 8 (Bates)")
        start = dict(zip(calib.BATES, vals))

    want_bates = args.model in ("bates", "both")
    try:
        link, info = session.connect(args.port, timeout=args.serial_timeout,
                                     build=args.build or ("bates" if want_bates else "heston"))
    except IOError as e:
        sys.exit(str(e))
    print(session.describe(info))
    if want_bates and not info["jump_lanes"]:
        sys.exit("this bitstream has no jump unit: load the Bates build, or use --model heston")
    cl = pde.PdeClient(link, grid=args.grid, total_steps=args.steps, otm=not args.no_otm)

    def engine_time(res, label):
        ms = cl.last_cycles / info["clk_hz"] * 1e3
        print(f"             {label} solve = {cl.last_cycles} clock cycles = {ms:.1f} ms at "
              f"{info['clk_hz'] / 1e6:.0f} MHz ({cl.steps} time steps, {cl.g.name} grid"
              + ("" if args.no_otm else "; the model and its mirror image") + "); "
              f"{res.solves} solves = {res.solves * ms / 1e3:.2f} s of engine time"
              + ("" if not info["simulated"] else "  (the simulator itself is much slower)"))

    results = []
    if args.model == "both":
        h = calib.calibrate(cl, cs, start, verbose=args.verbose, model="heston", clock=clock)
        print("\nHeston       " + h.summary())
        engine_time(h, "one Heston")
        if args.verbose:
            print("  Bates, from the Heston optimum:")
        b = calib.calibrate(cl, cs, dict(h.params), verbose=args.verbose, model="bates", seeds=calib.JUMP_SEEDS,
                            clock=clock, clock_start=h.clock)
        jumps = calib.jump_terms(args.jumps, cl)
        if jumps != "one":
            print("\nBates, one law " + b.summary())
            b1 = b
            b = calib.calibrate(cl, cs, dict(b1.params), verbose=args.verbose, model="bates", clock=clock,
                                clock_start=b1.clock, jumps=jumps)
            b.solves += b1.solves
        print("\nBates        " + b.summary())
        engine_time(b, "one Bates")
        results = [("Heston", h), ("Bates", b)]
    else:
        res = calib.calibrate(cl, cs, start, verbose=args.verbose, model=args.model, clock=clock)
        print(f"\n{args.model.capitalize():12s} " + res.summary())
        engine_time(res, "one")
        results = [(args.model.capitalize(), res)]
    print()
    print(per_expiry(cs, results))
    inside = {label: int((np.abs(res.residuals) <= cs.spread_vol).sum()) for label, res in results}
    print("inside their bid-ask spread: " + ", ".join(f"{label} {n} of {len(cs)} quotes" for label, n in inside.items()))
    if args.params_out:
        fits = {label: dict(params={k: np.asarray(v).tolist() for k, v in res.params.items()},
                            clock=None if res.clock is None else np.asarray(res.clock).tolist(),
                            rms=res.rmse_vol, worst=res.max_vol, inside=inside[label], solves=res.solves,
                            seconds=res.seconds)
                for label, res in results}
        with open(args.params_out, "w") as f:
            json.dump(dict(chain=args.csv if not args.live else args.live, quotes=len(cs), fits=fits), f, indent=1)
    if len(results) == 2:
        h, b = results[0][1], results[1][1]
        print(f"\nBates against Heston on this chain: rms {b.rmse_vol * 100:.2f} against {h.rmse_vol * 100:.2f} vol points, "
              f"worst quote {b.max_vol * 100:.2f} against {h.max_vol * 100:.2f}")

    if args.reference:
        cf = calib.ClosedFormPricer()
        ref_h = None
        for label, res in results:
            model = label.lower()
            if model == "bates" and ref_h is not None:      # as above: from the Heston optimum, every seed
                ref = calib.calibrate(cf, cs, dict(ref_h.params), verbose=args.verbose, model="bates",
                                      seeds=calib.JUMP_SEEDS, clock=clock, clock_start=ref_h.clock)
            else:
                ref = calib.calibrate(cf, cs, start, verbose=args.verbose, model=model, clock=clock)
            if model == "heston":
                ref_h = ref
            print(f"\nclosed form, {label}: " + ref.summary())
            # the two pricers at the same point: how far is the engine from the exact prices?
            cf.load_chain(cs.expiries, cs.x, cs.expiry_index)
            cl.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=calib.BOX["lam"][1] if model == "bates" else 0.0,
                          clock=clock)
            pe, _ = cl.solve(**res.params, clock=res.clock)
            pc, _ = cf.solve(**res.params, clock=res.clock)
            d = (pe - pc) / cs.vega * 100.0
            print(f"  engine against the closed form at the engine's optimum: rms {np.sqrt((d ** 2).mean()):.3f}, "
                  f"worst {np.abs(d).max():.3f} vol points (price: {np.abs(pe - pc).max():.1e})")
            print("  parameter differences (engine - closed form): " +
                  "  ".join(f"{n} {np.max(np.abs(np.asarray(res.params[n]) - np.asarray(ref.params[n]))):.4f}"
                            for n in calib.MODELS[model]) +
                  ("" if res.speeds is None else "  clock speeds " +
                   " ".join(f"{a - b:+.3f}" for a, b in zip(res.speeds, ref.speeds))))

if __name__ == "__main__":
    main()
