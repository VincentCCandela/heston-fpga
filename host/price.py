#!/usr/bin/env python3
"""Price an option chain on the FPGA.

    python3 host/price.py                       # fetch the BTC chain from Deribit now, price it
    python3 host/price.py --watch 60            # ... and again every minute
    python3 host/price.py --currency ETH --model bates --out eth.csv
    python3 host/price.py --chain host/data/deribit_btc_options_2026-10-06_short.csv    # a saved chain, no network

What happens, in this order:

    computer   fetches the option chain: every option's bid, ask, mark, implied volatility and
               the forward of its expiry (the "stock" side of the data)       [internet]
    FPGA       calibrates the model to the out-of-the-money quotes: every trial parameter set
               is one PDE solve on the board                                  [USB, both ways]
    FPGA       prices every listed strike and expiry with the calibrated model: two or three
               more solves for a whole chain                                  [USB, both ways]
    computer   prints the comparison with the market and writes the table to a CSV

The board is found by itself on USB (its UART-to-USB socket; --port names a
port).  Without a board the bit-accurate simulator of the FPGA does the same
arithmetic, much more slowly, and the first line of the output says so.

Model: Heston, or Bates (Heston plus jumps) if the bitstream has the jump
unit - `--model auto` takes the richer one the device offers.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
warnings.filterwarnings("ignore")

from hestonfpga import calib, feeds, market, pde, pricing, session   # noqa: E402


def one_round(args, cl, info, model, start, round_no, out=print):
    """Fetch, calibrate, price, report.  Returns the CalibResult (None if the
    chain could not be used)."""
    t0 = time.time()
    if args.chain:
        rows, now = market.read_snapshot(args.chain)
        source = os.path.relpath(args.chain)
    else:
        rows, now = feeds.fetch_deribit_chain(args.currency, timeout=args.fetch_timeout)
        source = f"Deribit {args.currency}"
        if args.save:
            market.save_snapshot(args.save, rows, now, f"Deribit {args.currency} options")
    t_fetch = time.time() - t0
    cs = market.build_calib_set(rows, now, min_days=args.min_days, max_days=args.max_days, max_abs_x=args.max_x)
    out(f"\n[{now.strftime('%Y-%m-%d %H:%M:%S')} UTC] {source}: {len(rows)} options"
        + ("" if args.chain else f" fetched in {t_fetch:.1f} s"))
    if len(cs) < 8:
        out(f"  only {len(cs)} usable out-of-the-money quotes - nothing to calibrate")
        return None
    out(f"  calibration set: {len(cs)} out-of-the-money quotes, {len(cs.expiries)} expiries "
        f"({', '.join(f'{t * 365:.1f}' for t in cs.expiries)} days), median bid-ask half-spread "
        f"{np.nanmedian(cs.spread_vol) * 100:.2f} vol points")

    # ---- the FPGA calibrates ------------------------------------------------
    t1 = time.time()
    res = calib.calibrate(cl, cs, start, model=model, max_solves=args.calib_solves, verbose=args.verbose)
    t_cal = time.time() - t1
    cyc = cl.last_cycles
    ms = cyc / info["clk_hz"] * 1e3
    out(f"  {model.capitalize()} on the {cl.g.name} grid: " + res.summary().replace(f", {res.seconds:.2f} s", ""))
    out(f"  calibration: {res.solves} solves x {ms:.1f} ms = {res.solves * ms / 1e3:.2f} s of engine time, "
        f"{t_cal:.1f} s in all" + ("  (the simulator is far slower than the board)" if info["simulated"] else ""))

    # ---- the FPGA prices the chain ---------------------------------------------
    t2 = time.time()
    lam_max = calib.BOX["lam"][1] if model == "bates" else 0.0
    table = pricing.price_rows(cl, rows, now, res.params, cs.expiries, max_abs_x=args.max_x, fit_names=cs.names,
                               lam_max=lam_max)
    t_price = time.time() - t2
    out(f"  priced {len(table.options)} options in {table.solves} solve{'s' if table.solves != 1 else ''} "
        f"({table.cycles / info['clk_hz'] * 1e3:.0f} ms of engine time, {t_price:.1f} s in all); "
        f"model IV against market IV: rms {table.rms_vol():.2f} vol points over the {table.telling()} with "
        f"{pricing.MIN_TIME_VALUE:g} or more of time value, {table.rms_vol(only_fit=True):.2f} over the calibration quotes")
    if table.clamped or res.clamped:
        out("  WARNING: the engine reported a fixed-point limit; these prices are not to be trusted")
    if not args.quiet:
        out(pricing.report(table, top=args.top))
    if args.out:
        head = [f"{source}, snapshot {now.isoformat(timespec='seconds')}",
                f"device: {session.describe(info).splitlines()[0]}",
                f"model {model}: " + ", ".join(f"{k} {v:.6g}" for k, v in res.params.items()),
                f"fit: rms {res.rmse_vol * 100:.3f} vol points over {len(cs)} quotes; prices in the chain's quote unit"]
        pricing.write_csv(args.out, table, head)
        out(f"  table written to {args.out}")
    if args.history:
        new = not os.path.exists(args.history) or os.path.getsize(args.history) == 0
        with open(args.history, "a") as f:
            if new:
                f.write(pricing.HISTORY_HEADER)
            f.write(pricing.history_line(now, res, len(cs), table))
    return res


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    session.add_port_argument(ap)
    ap.add_argument("--build", choices=["heston", "bates"],
                    help="simulator only: which bitstream to simulate (default: the one the model needs)")
    g = ap.add_argument_group("data")
    g.add_argument("--currency", default="BTC", help="Deribit option chain to fetch: BTC or ETH (default BTC)")
    g.add_argument("--chain", metavar="FILE", help="price a saved chain instead of fetching one")
    g.add_argument("--save", metavar="FILE", help="also save the fetched chain (the format --chain reads)")
    g.add_argument("--fetch-timeout", type=float, default=20.0)
    g.add_argument("--min-days", type=float, default=0.5, help="shortest expiry used (default 0.5)")
    g.add_argument("--max-days", type=float, default=400.0)
    g.add_argument("--max-x", type=float, default=1.0, help="largest |ln(forward/strike)| priced (default 1, at most 2)")
    m = ap.add_argument_group("model")
    m.add_argument("--model", choices=["auto", "heston", "bates"], default="auto",
                   help="auto: Bates if the device has the jump unit, else Heston")
    m.add_argument("--grid", choices=["auto", "wide", "short"], default="auto",
                   help="x grid of the engine (auto: short if the first expiry is closer than 10 days)")
    m.add_argument("--steps", type=int, default=50, help="time steps per solve")
    m.add_argument("--calib-solves", type=int, default=None,
                   help="most solves per calibration run (default 150 for Heston, 300 for Bates)")
    m.add_argument("--start", help="kappa,theta,sigma,rho,v0[,lam,mu_j,delta] starting point")
    o = ap.add_argument_group("output")
    o.add_argument("--out", metavar="FILE", default="prices.csv", help="table of every priced option (default prices.csv; '' for none)")
    o.add_argument("--history", metavar="FILE", help="append one line per round: time, parameters, fit")
    o.add_argument("--top", type=int, default=12, help="options listed on the terminal (default 12)")
    o.add_argument("--quiet", action="store_true", help="summary lines only")
    o.add_argument("-v", "--verbose", action="store_true", help="show the calibration's progress")
    w = ap.add_argument_group("repeat")
    w.add_argument("--watch", type=float, metavar="SECONDS", default=0.0,
                   help="keep going: a new chain every so many seconds (start to start)")
    w.add_argument("--rounds", type=int, default=0, help="with --watch: stop after this many rounds")
    return ap


def main(argv=None):
    args = make_parser().parse_args(argv)
    if not 0.0 < args.max_x <= 2.0:
        sys.exit("--max-x must be in (0, 2]")
    if args.watch and args.chain:
        sys.exit("--watch fetches a new chain every round: it does not go with --chain")
    start = None
    if args.start:
        vals = [float(v) for v in args.start.split(",")]
        if len(vals) not in (5, 8):
            sys.exit("--start takes 5 values (Heston) or 8 (Bates)")
        start = dict(zip(calib.BATES, vals))
    try:
        link, info = session.connect(args.port, timeout=args.serial_timeout,
                                     build=args.build or ("bates" if args.model == "bates" else "heston"))
    except IOError as e:
        sys.exit(str(e))
    print(session.describe(info))
    model = args.model
    if model == "auto":
        model = "bates" if info["jump_lanes"] else "heston"
    if model == "bates" and not info["jump_lanes"]:
        sys.exit("this bitstream has no jump unit: load the Bates build, or use --model heston")
    cl = pde.PdeClient(link, grid=args.grid, total_steps=args.steps)

    rounds = 0
    try:
        while True:
            t0 = time.time()
            try:
                res = one_round(args, cl, info, model, start, rounds)
                if res is not None:
                    start = dict(res.params)            # the next round starts from this fit
            except (OSError, ValueError) as e:          # network trouble, an unusable chain
                if not args.watch:
                    hint = "" if args.chain else ("\nno network?  A saved chain works without one: --chain "
                                                  "host/data/deribit_btc_options_2026-10-06_short.csv")
                    sys.exit(f"{type(e).__name__}: {e}{hint}")
                print(f"\n[{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S')} UTC] round skipped: "
                      f"{type(e).__name__}: {e}")
            rounds += 1
            if not args.watch or (args.rounds and rounds >= args.rounds):
                break
            time.sleep(max(0.0, args.watch - (time.time() - t0)))
    except KeyboardInterrupt:
        print("\ninterrupted")


if __name__ == "__main__":
    main()
