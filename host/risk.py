#!/usr/bin/env python3
"""A book of options marked and risked on the desk surface.

    python3 host/risk.py --book host/data/sample_book.csv --chain host/data/deribit_btc_options_2026-10-11.csv
    python3 host/risk.py --book my_book.csv                    # fetch the BTC chain now
    python3 host/risk.py --book my_book.csv --prices prices.csv
    python3 host/risk.py --book my_book.csv --chain now.csv --explain earlier.csv

The book is a CSV, instrument,quantity[,price]: Deribit instrument names, quantities in contracts of one unit
of the underlying (negative when short), and optionally the price traded at (quote units) for the P&L since.
The computer fits the desk surface to the chain (hestonfpga/surface.py), marks every position on it and
prints, in USD:

    each position   its mark, value, delta, gamma (change of delta for a 1 % move), vega per vol point,
                    theta per day; where the expiry is not listed, the mark between the listed ones
    by expiry       the same, summed, and the book's total
    scenarios       the book's P&L for moves of the forward and parallel shifts of the vols, every position
                    revalued on the surface (the smile moving with the forward; --sticky strike holds it)
    explain         with --explain, the change of the book's value since an earlier snapshot, set against what
                    that snapshot's greeks said (delta, gamma, vega, theta) and the residual

--prices takes the table host/price.py wrote: the chain it priced, and with it every option's delta with the
FPGA model's smile dynamics (the desk's vol, the model's way of moving), which the book then reports as well.
Units and conventions: hestonfpga/book.py.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import math
import os
import sys
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
warnings.filterwarnings("ignore")

from hestonfpga import book, feeds, market, surface   # noqa: E402


def rows_from_prices(path: str):
    """The chain a price.py table was made from, and its smile deltas."""
    rows, deltas, now = [], {}, None
    with open(path) as f:
        rd = csv.DictReader(l for l in f if not l.startswith("#"))
        for r in rd:
            now = dt.datetime.fromisoformat(r["snapshot_utc"].replace("Z", "+00:00"))
            exp = dt.datetime.fromisoformat(r["expiry_utc"].replace("Z", "+00:00"))
            num = lambda v: float(v) if v not in ("", None) else None
            rows.append(market.OptionRow(r["instrument"], exp, float(r["strike"]), r["type"] == "call",
                                         float(r["forward"]), float(r["mark"]), num(r["bid"]), num(r["ask"]),
                                         float(r["mark_iv_pct"]) / 100.0, 0.0))
            if r.get("desk_delta_smile"):
                deltas[r["instrument"]] = float(r["desk_delta_smile"])
    if now is None:
        raise ValueError(f"{path}: no options")
    return rows, now, deltas


def load(args, path=None):
    if path is not None:
        rows, now = market.read_snapshot(path)
        return rows, now, {}, os.path.relpath(path)
    if args.prices:
        rows, now, deltas = rows_from_prices(args.prices)
        return rows, now, deltas, os.path.relpath(args.prices)
    if args.chain:
        rows, now = market.read_snapshot(args.chain)
        return rows, now, {}, os.path.relpath(args.chain)
    rows, now = feeds.fetch_deribit_chain(args.currency, timeout=args.fetch_timeout)
    return rows, now, {}, f"Deribit {args.currency}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book", required=True, help="instrument,quantity[,price]")
    ap.add_argument("--chain", help="a saved chain (else the chain is fetched now)")
    ap.add_argument("--prices", help="a table host/price.py wrote: its chain, and the model's smile deltas")
    ap.add_argument("--currency", default="BTC")
    ap.add_argument("--fetch-timeout", type=float, default=20.0)
    ap.add_argument("--explain", metavar="CHAIN", help="an earlier saved chain: explain the P&L since")
    ap.add_argument("--sticky", choices=["moneyness", "strike"], default="moneyness",
                    help="scenarios: the smile moves with the forward (default) or stays at its strikes")
    ap.add_argument("--out", metavar="FILE", help="write the risked positions here (CSV)")
    args = ap.parse_args(argv)

    positions = book.read(args.book)
    rows, now, deltas, source = load(args)
    surf = surface.fit(rows, now)
    lines = book.risk(positions, rows, surf, deltas)
    have_smile = any(math.isfinite(ln.delta_smile) for ln in lines)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} UTC] {source}: desk surface {surf.summary()}")
    print(f"book {os.path.relpath(args.book)}: {len(positions)} positions, {len(lines)} marked "
          f"(USD; delta in units of the underlying; gamma: change of delta for a 1 % move)\n")
    head = (f"  {'instrument':24s} {'qty':>7s} {'vol %':>6s} {'mark':>9s} {'value':>12s} {'delta':>8s} {'gamma 1%':>9s} "
            f"{'vega/pt':>9s} {'theta/day':>10s}" + (f" {'delta, smile':>12s}" if have_smile else "") + "  mark: how, +- vol pts")
    print(head)
    for ln in lines:
        pnl = ""
        if ln.pos.price is not None:
            pnl = f"  (P&L since the trade {ln.pos.quantity * (ln.mark - ln.pos.price) * ln.forward:+,.0f})"
        print(f"  {ln.pos.name:24s} {ln.pos.quantity:7.2f} {ln.iv * 100:6.2f} {ln.mark:9.5f} {ln.value:12,.0f} {ln.delta:8.3f} "
              f"{ln.gamma1:9.4f} {ln.vega:9.1f} {ln.theta:10.1f}"
              + (f" {ln.delta_smile:12.3f}" if have_smile else "")
              + f"  {ln.source}" + (f" +-{ln.uncertainty:.2f}" if math.isfinite(ln.uncertainty) else "") + pnl)
    tot = book.totals(lines)
    print(f"\n  {'by expiry':24s} {'':7s} {'':6s} {'':9s} {'value':>12s} {'delta':>8s} {'gamma 1%':>9s} {'vega/pt':>9s} "
          f"{'theta/day':>10s}" + (f" {'delta, smile':>12s}" if have_smile else ""))
    for g in [k for k in tot if k != "total"] + ["total"]:
        d = tot[g]
        print(f"  {g:24s} {'':7s} {'':6s} {'':9s} {d['value']:12,.0f} {d['delta']:8.3f} {d['gamma1']:9.4f} {d['vega']:9.1f} "
              f"{d['theta']:10.1f}" + (f" {d['delta_smile']:12.3f}" if have_smile else ""))
    spot = (-0.20, -0.10, -0.05, 0.0, 0.05, 0.10, 0.20)
    vol = (-10.0, -5.0, 0.0, 5.0, 10.0)
    grid = book.scenarios(positions, rows, surf, spot, vol, args.sticky)
    print(f"\n  scenarios: the book's P&L in USD, every position revalued on the surface (smile sticky by {args.sticky})")
    print("  forward  " + "".join(f"{f'vol {v:+.0f}':>12s}" for v in vol))
    for i, s in enumerate(spot):
        print(f"  {s * 100:+6.0f} % " + "".join(f"{grid[i, j]:12,.0f}" for j in range(len(vol))))
    if args.explain:
        rows0, now0, _, src0 = load(args, args.explain)
        surf0 = surface.fit(rows0, now0)
        ex = book.explain(positions, rows0, surf0, rows, surf)
        hours = (now - now0).total_seconds() / 3600.0
        print(f"\n  explain: the book from {src0} ({now0.strftime('%Y-%m-%d %H:%M')} UTC) to now, {hours:.1f} hours")
        print(f"    actual P&L {ex.actual:12,.0f}")
        for k in ("delta", "gamma", "vega", "theta"):
            print(f"    {k:10s} {getattr(ex, k):12,.0f}")
        print(f"    residual   {ex.residual:12,.0f}")
    if args.out:
        with open(args.out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["instrument", "quantity", "expiry_utc", "strike", "forward", "vol_pct", "mark", "value_usd",
                        "delta", "gamma_1pct", "vega_usd_per_vol_pt", "theta_usd_per_day", "delta_smile", "mark_source",
                        "mark_uncertainty_vol_pts"])
            for ln in lines:
                w.writerow([ln.pos.name, ln.pos.quantity, ln.expiry.strftime("%Y-%m-%dT%H:%M:%SZ"), ln.strike,
                            f"{ln.forward:.10g}", f"{ln.iv * 100:.4f}", f"{ln.mark:.6g}", f"{ln.value:.2f}",
                            f"{ln.delta:.6g}", f"{ln.gamma1:.6g}", f"{ln.vega:.6g}", f"{ln.theta:.6g}",
                            "" if not math.isfinite(ln.delta_smile) else f"{ln.delta_smile:.6g}", ln.source,
                            "" if not math.isfinite(ln.uncertainty) else f"{ln.uncertainty:.3f}"])
        print(f"\n  positions written to {args.out}")


if __name__ == "__main__":
    main()
