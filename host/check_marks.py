#!/usr/bin/env python3
"""The desk's marks against the trades that came after them.

    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv --hours 2
    python3 host/check_marks.py --chain rbergomi/data/deribit_btc_options_2026-10-09.csv --hours 1
    python3 host/check_marks.py --live BTC --hours 1          # fetch the chain now, wait, then fetch the trades
    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv \
            --trades host/data/deribit_btc_option_trades_2026-10-11.csv           # saved trades, no network

The computer fits the desk surface to a chain (hestonfpga/surface.py) and fetches every option trade of the
following hours from Deribit (its public archive; no account).  Each trade's implied volatility, as Deribit
reports it, is set against the vol two marks of the snapshot give the same option: the desk's, and Deribit's
own mark.  Both are read at the trade's moneyness: each expiry's forward moved with the index from the
snapshot to the trade (the index at the snapshot taken from the first trades), the smile with it.  A trade in
an expiry the chain does not list is marked between the listed ones; Deribit's mark has nothing there.

Only trades the desk marks count: in expiries from its first to its last (an option expiring within half a
day trades at vols that say nothing - 999 % was seen).  Printed: how far each mark was from the trades
(median and rms, vol points); how often the desk's was the closer one; how often a trade fell within the
snapshot's half-spread of each mark (trades happen at the bid or the ask, not at the mid); and how often
within the desk's mark plus or minus its uncertainty (the half-spread of a quoted option, else what such
marks were measured to miss by) - over all trades, and split by whether the option had a bid and an ask in
the snapshot.  The marks are as old as the snapshot: the market moves in
the meantime, and the comparison says how well a mark anticipates where the next trades happen.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import math
import os
import sys
import time
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
warnings.filterwarnings("ignore")

from hestonfpga import feeds, market, surface   # noqa: E402
from hestonfpga.market import YEAR_SECONDS, parse_instrument   # noqa: E402


def compare(rows, now, trades, surf=None):
    """Per trade: (instrument, minutes after the snapshot, trade vol, desk vol, Deribit's mark vol or nan,
    desk uncertainty, quoted in the snapshot, amount).  Vols as fractions."""
    surf = surf or surface.fit(rows, now)
    fw = {}
    for r in rows:
        fw.setdefault(r.expiry, []).append(r.forward)
    fw = {e: float(np.median(v)) for e, v in fw.items()}
    exps = sorted(fw)
    Ts = np.array([(e - now).total_seconds() / YEAR_SECONDS for e in exps])
    by_name = {r.name: r for r in rows}
    marks = {}                                   # expiry -> (k, Deribit mark vol), sorted by k
    for e in exps:
        g = sorted((math.log(r.strike / r.forward), r.mark_iv) for r in rows if r.expiry == e and r.mark_iv > 0)
        marks[e] = (np.array([a for a, _ in g]), np.array([b for _, b in g]))
    trades = sorted(trades, key=lambda t: t["timestamp"])
    if not trades:
        return []
    first_T, last_T = surf.smiles[0].T, surf.smiles[-1].T
    first = [t["index_price"] for t in trades[:5]]
    index0 = float(np.median(first))
    out = []
    for t in trades:
        try:
            expiry, K, is_call = parse_instrument(t["instrument_name"])
        except (ValueError, KeyError):
            continue
        when = dt.datetime.fromtimestamp(t["timestamp"] / 1000.0, dt.timezone.utc)
        T = (expiry - when).total_seconds() / YEAR_SECONDS
        T0 = (expiry - now).total_seconds() / YEAR_SECONDS
        if T <= 0 or not t.get("iv") or not first_T - 1e-9 <= T0 <= last_T + 1e-9:
            continue                         # outside what the desk marks (expiries under half a day, beyond a year)
        move = float(t["index_price"]) / index0
        if expiry in fw:
            F0 = fw[expiry]
        else:
            F0 = float(np.interp(T0, Ts, [fw[e] for e in exps]))
        k = math.log(K / (F0 * move))
        sm = surf.smile(expiry)
        w = float(sm.w(k)) if sm is not None else float(surf.w_at(T0, k))
        desk = math.sqrt(max(w, 0.0) / T0)
        mark = math.nan
        if expiry in marks and marks[expiry][0].size:
            mk, mv = marks[expiry]
            mark = float(np.interp(k, mk, mv))
        q = by_name.get(t["instrument_name"])
        quoted = q is not None and q.bid is not None and q.ask is not None and q.ask > q.bid > 0.0
        if sm is None:
            unc = surface.UNCERTAINTY["between expiries"] / 100.0
        elif quoted:
            s = desk * math.sqrt(T0)
            d1 = -math.log(K / F0) / s + 0.5 * s
            vega = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * math.sqrt(T0)       # per unit vol, quote units
            unc = 0.5 * (q.ask - q.bid) / vega if vega > 0 else math.nan
        else:
            unc = surface.UNCERTAINTY["between quotes" if sm.k_quoted[0] <= k <= sm.k_quoted[1] else "beyond the quotes"] / 100.0
        half = unc if quoted and sm is not None else math.nan     # the snapshot's half-spread, in vol
        out.append((t["instrument_name"], (when - now).total_seconds() / 60.0, float(t["iv"]) / 100.0, desk, mark,
                    unc, quoted, float(t.get("amount", 0.0)), half))
    return out


def report(res, title):
    print(title)
    if not res:
        print("  no trades")
        return
    tv = np.array([r[2] for r in res]); dv = np.array([r[3] for r in res]); mv = np.array([r[4] for r in res])
    unc = np.array([r[5] for r in res]); quoted = np.array([r[6] for r in res]); half = np.array([r[8] for r in res])
    groups = (("all trades", np.ones(len(res), bool)), ("quoted in the snapshot", quoted),
              ("not quoted (one-sided, unlisted, between expiries)", ~quoted))
    print(f"  {'':52s} {'trades':>6s} {'desk: median':>13s} {'rms':>6s} {'mark: median':>13s} {'rms':>6s} {'desk closer':>12s}"
          f" {'within the half-spread: desk':>29s} {'mark':>6s} {'desk within +-unc':>18s}")
    for lab, m in groups:
        if not m.any():
            continue
        e_d = (dv[m] - tv[m]) * 100
        e_m = (mv[m] - tv[m]) * 100
        has_m = np.isfinite(e_m)
        closer = np.abs(e_d[has_m]) < np.abs(e_m[has_m])
        hm = np.isfinite(half[m]) & has_m
        wd = int((np.abs(e_d[hm]) <= half[m][hm] * 100).sum())
        wm = int((np.abs(e_m[hm]) <= half[m][hm] * 100).sum())
        within = np.abs(e_d) <= unc[m] * 100
        print(f"  {lab:52s} {int(m.sum()):6d} {np.median(np.abs(e_d)):13.2f} {np.sqrt(np.mean(e_d**2)):6.2f} "
              + (f"{np.median(np.abs(e_m[has_m])):13.2f} {np.sqrt(np.mean(e_m[has_m]**2)):6.2f} "
                 f"{int(closer.sum()):5d} of {int(has_m.sum()):4d}" if has_m.any() else f"{'-':>13s} {'-':>6s} {'-':>12s}")
              + (f" {wd:22d} of {int(hm.sum()):3d} {wm:6d}" if hm.any() else f" {'-':>29s} {'-':>6s}")
              + f" {int(within.sum()):11d} ({100 * within.mean():3.0f}%)")


TRADE_FIELDS = ("timestamp", "instrument_name", "price", "iv", "index_price", "amount", "direction", "trade_id")


def save_trades(path: str, trades) -> None:
    with open(path, "w", newline="") as f:
        f.write("# Deribit option trades (public archive), one per line; timestamp in ms\n")
        w = csv.writer(f)
        w.writerow(TRADE_FIELDS)
        for t in trades:
            w.writerow([t.get(k, "") for k in TRADE_FIELDS])


def read_trades(path: str):
    with open(path) as f:
        rd = csv.DictReader(l for l in f if not l.startswith("#"))
        return [dict(timestamp=int(r["timestamp"]), instrument_name=r["instrument_name"], price=float(r["price"]),
                     iv=float(r["iv"]) if r["iv"] else 0.0, index_price=float(r["index_price"]),
                     amount=float(r["amount"] or 0.0), direction=r["direction"], trade_id=r["trade_id"]) for r in rd]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chain", help="a saved chain (its time stamp is the snapshot)")
    ap.add_argument("--live", metavar="CURRENCY", help="fetch the chain now, wait --hours, then fetch the trades")
    ap.add_argument("--hours", type=float, default=1.0, help="trades from the snapshot to this many hours after it")
    ap.add_argument("--trades", metavar="FILE", help="saved trades instead of fetching them (--save-trades wrote them)")
    ap.add_argument("--save-trades", metavar="FILE", help="also save the fetched trades")
    args = ap.parse_args(argv)
    if bool(args.chain) == bool(args.live):
        sys.exit("give --chain FILE or --live CURRENCY")
    if args.live:
        rows, now = feeds.fetch_deribit_chain(args.live)
        currency = args.live
        print(f"chain fetched at {now:%H:%M:%S} UTC; waiting {args.hours:g} hours for the trades")
        time.sleep(args.hours * 3600.0)
    else:
        rows, now = market.read_snapshot(args.chain)
        currency = rows[0].name.split("-")[0]
    surf = surface.fit(rows, now)
    if args.trades:
        end = int((now + dt.timedelta(hours=args.hours)).timestamp() * 1000)
        trades = [t for t in read_trades(args.trades) if t["timestamp"] <= end]
    else:
        trades = feeds.fetch_deribit_option_trades(currency, now, now + dt.timedelta(hours=args.hours))
        if args.save_trades:
            save_trades(args.save_trades, trades)
    res = compare(rows, now, trades, surf)
    report(res, f"[{now:%Y-%m-%d %H:%M} UTC] {currency}: desk surface {surf.summary()}; {len(trades)} option trades in "
                f"the {args.hours:g} hours after it; vol points between each trade's vol and the marks of the snapshot")


if __name__ == "__main__":
    main()
