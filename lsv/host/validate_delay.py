#!/usr/bin/env python3
"""The desk's marks on a delayed chain, rolled to the present: how much of the 15 minutes' delay the stock's price
alone wins back.  From validate_quotes.py's recordings (Cboe's chain every 5 minutes):

    python3 tools/spread.py -- python3 -s lsv/host/validate_delay.py [--day 2026-10-19] [--lags 5,15,30]
        [--symbols SPY,QQQ,IWM] [--root ~/lsv_runs/quotes]

Per underlying and pair of moments t0 < t1 a lag apart (Cboe's times, the nearest within a third of it, 2 min at
least), the desk's marks (EquityMarks on the chain of t0) against the market's spread at t1, for Cboe's
two-sided quotes of t1 on its own surface (as validate_quotes.py's marks):
  live    the desk on t1's chain (what a real-time chain gives: the best the rolling can do)
  stale   the desk on t0's chain as it was (the delayed marks used as they are)
  sticky-k  t0's surface, the vol at the same ln(K/F) per expiry, the forwards moved with the stock (S1/S0) and
          the time to expiry shortened
  sticky-K  as sticky-k, the vol at the same strike
  mids    t0's market mids (the delayed quotes used as they are)
The stock's price at t1: Cboe's (in use: a live quote, Alpaca's free IEX feed).  Into the day's delay.txt.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import json
import math
import multiprocessing as mp
import os
import sys
import time
from typing import Dict, List

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lsvfpga  # noqa: E402,F401  (puts hestonfpga on the path)
from hestonfpga import equity as eq  # noqa: E402

NY = eq.NY
ROOT = "~/lsv_runs/quotes"
DAYS = 14
WAYS = ("live", "stale", "sticky-k", "sticky-K", "mids")
DELTAS = ((0.9, 1.01, "|d| 0.9-1"), (0.65, 0.9, "|d| 0.65-0.9"), (0.35, 0.65, "|d| 0.35-0.65"),
          (0.1, 0.35, "|d| 0.1-0.35"), (0.0, 0.1, "|d| 0-0.1"))


def read_json_gz(path: str):
    with gzip.open(path, "rt") as f:
        return json.load(f)


def rolled(em, now: dt.datetime, S1: float):
    """em's carry at `now` with the stock at S1: the forwards scaled by S1 over the stock of em's chain."""
    cr = em.carry
    x = S1 / em.chain.spot
    shift = eq.years(cr.now, now)
    return dataclasses.replace(cr, now=now, spot=cr.spot * x, knots=np.maximum(cr.knots - shift, 1e-9),
                               quoted_spot=None if cr.quoted_spot is None else cr.quoted_spot * x,
                               implied={e: v * x for e, v in cr.implied.items()})


def score(em0, em1, cb0, days: int) -> Dict[str, dict]:
    """Per group (all, the short ones, |delta| bands) the options and per way of WAYS those inside t1's spread,
    and |mark - mid| (cents)."""
    t1 = em1.chain.now
    S0, S1 = em0.chain.spot, em1.chain.spot
    cr1 = rolled(em0, t1, S1)
    old = {q.symbol: q for q in cb0.quotes}
    day = t1.astimezone(NY).date()
    by_e: Dict[dt.datetime, list] = {}
    for a in em1.info.values():
        q = a.q
        T0 = em0.expiry_T(q.expiry)
        if q.bid and q.ask and q.ask >= q.bid and T0 > 0 and a.T > 0:
            by_e.setdefault(q.expiry, []).append(a)
    rows = []
    for e, aa in by_e.items():
        T0, T1 = em0.expiry_T(e), aa[0].T
        K = np.array([a.q.strike for a in aa])
        call = np.array([a.q.call for a in aa])
        F1 = float(em1.carry.F(T1))
        sig_live = np.array([em1.iv(T1, k) for k in K])
        sig_stale = np.array([em0.iv(T0, k) for k in K])
        sig_k = np.array([em0.iv(T0, k * S0 / S1) for k in K])      # the same ln(K/F): K/F1 = (K S0/S1)/F0
        marks = {}
        for way, sig, cr, T in (("live", sig_live, em1.carry, T1), ("stale", sig_stale, em0.carry, T0),
                                ("sticky-k", sig_k, cr1, T1), ("sticky-K", sig_stale, cr1, T1)):
            A, _ = eq.tree(K / float(cr.F(T)), sig, call, T, cr, 600)
            marks[way] = A * float(cr.D(T) * cr.F(T))
        mids0 = np.array([(lambda o: 0.5 * (o.bid + o.ask) if o and o.bid and o.ask else np.nan)(old.get(a.q.symbol))
                          for a in aa])
        w = np.maximum(sig_live, 1e-4) * math.sqrt(T1)
        d1 = (np.log(F1 / K) + 0.5 * w * w) / w
        from scipy.special import ndtr
        dl = np.abs(np.where(call, ndtr(d1), ndtr(d1) - 1.0))
        short = (e.astimezone(NY).date() - day).days <= days
        for i, a in enumerate(aa):
            q = a.q
            rows.append((short, dl[i], q.bid, q.ask, [marks[w_][i] for w_ in WAYS[:4]] + [mids0[i]]))
    out = {}
    groups = [("all", lambda r: True), (f"<= {days} d", lambda r: r[0])]
    groups += [(lab, (lambda lo, hi: lambda r: lo <= r[1] < hi)(lo, hi)) for lo, hi, lab in DELTAS]
    for lab, f in groups:
        sel = [r for r in rows if f(r)]
        ins = np.zeros(len(WAYS), dtype=int)
        err: List[list] = [[] for _ in WAYS]
        for short, d, b, a_, ms in sel:
            mid = 0.5 * (b + a_)
            for j, m in enumerate(ms):
                if np.isfinite(m):
                    ins[j] += b - 1e-9 <= m <= a_ + 1e-9
                    err[j].append(abs(m - mid) * 100.0)
        out[lab] = dict(n=len(sel), inside=ins, err=err)
    return out


def one_symbol(job):
    d, sym, lags, days = job
    from lsvfpga.equity_marks import EquityMarks, dividend_history
    t_start = time.time()
    names = sorted(f[:-8] for f in os.listdir(os.path.join(d, "cboe")) if f.startswith(sym + "_"))
    chains = []
    for n in names:
        try:
            chains.append(eq.parse_cboe(read_json_gz(os.path.join(d, "cboe", n + ".json.gz"))))
        except Exception as e:
            print(f"{n}: {type(e).__name__}: {e}", flush=True)
    chains.sort(key=lambda c: c.now)
    try:
        curve = eq.RateCurve.fetch(chains[0].now)
    except (OSError, ValueError):
        curve = eq.RateCurve.flat(0.04)
    divs = eq.project_dividends(dividend_history(sym, chains[0].now), chains[0].now)
    ems = [EquityMarks.build(sym, chain=c, curve=curve, divs=divs) for c in chains]
    print(f"{sym}: {len(ems)} chains fitted in {time.time() - t_start:.0f} s", flush=True)
    res = {}
    for lag in lags:
        tot: Dict[str, dict] = {}
        pairs = []
        tol = max(2.0, lag / 3.0)                   # (Cboe rewrites some files only every 5-20 min: GRAB, F, NIO)
        for i, a in enumerate(ems):
            near = [(abs(g - lag), b, g) for b in ems[i + 1:]
                    for g in [(b.chain.now - a.chain.now).total_seconds() / 60.0] if abs(g - lag) <= tol]
            if near:
                _, b, gap = min(near, key=lambda x: x[0])
                pairs.append((a, b, gap))
        for a, b, gap in pairs:
            s = score(a, b, a.chain, days)
            for lab, g in s.items():
                t = tot.setdefault(lab, dict(n=0, inside=np.zeros(len(WAYS), dtype=int),
                                             err=[[] for _ in WAYS]))
                t["n"] += g["n"]
                t["inside"] += g["inside"]
                for j in range(len(WAYS)):
                    t["err"][j] += g["err"][j]
        moves = [abs(b.chain.spot / a.chain.spot - 1) * 1e4 for a, b, _ in pairs]
        res[lag] = dict(pairs=len(pairs), moves=moves, tot=tot, gaps=[g for _, _, g in pairs])
        print(f"{sym}: lag {lag} min, {len(pairs)} pairs ({time.time() - t_start:.0f} s)", flush=True)
    return sym, res


def main():
    ap_ = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap_.add_argument("--day", default=dt.datetime.now(NY).date().isoformat())
    ap_.add_argument("--symbols", default="SPY,QQQ,IWM")
    ap_.add_argument("--lags", default="5,15,30")
    ap_.add_argument("--days", type=int, default=DAYS)
    ap_.add_argument("--root", default=ROOT, help="validate_quotes.py's records: <root>/<day>/")
    args = ap_.parse_args()
    d = os.path.join(os.path.expanduser(args.root), args.day)
    lags = [int(x) for x in args.lags.split(",")]
    syms = args.symbols.split(",")
    with mp.Pool(len(syms)) as pool:
        results = dict(pool.map(one_symbol, [(d, s, lags, args.days) for s in syms]))
    L = [f"validate_delay.py: the desk's marks on a delayed chain, rolled to the present, {args.day} (New York)", "",
         "Per lag: the desk fitted to Cboe's chain at t0, scored against the market's spread at t1 = t0 + lag, for "
         "t1's two-sided quotes on its surface. live: the desk on t1's chain; stale: t0's marks as they are; "
         "sticky-k: t0's surface at the same ln(K/F), the forwards moved with the stock and the time shortened; "
         "sticky-K: the same at the same strike; mids: t0's market mids. Inside t1's spread (%), and |mark - t1's "
         "mid| (cents: median / 90 %).", ""]
    hdr = f"  {'':16s} {'n':>6s} " + " ".join(f"{w:>17s}" for w in WAYS)
    for lag in lags:
        L.append(f"lag {lag} min")
        for sym in syms:
            r = results[sym][lag]
            if not r["pairs"]:
                L.append(f"  {sym}: no pairs")
                continue
            mv = r["moves"]
            L.append(f"  {sym}: {r['pairs']} pairs {np.median(r['gaps']):.0f} min apart (median); the stock moved "
                     f"{np.median(mv):.1f} bp median, {max(mv):.1f} at most")
            L.append(hdr)
            for lab, t in r["tot"].items():
                if not t["n"]:                          # (the surface's quotes are out of the money)
                    continue
                n = t["n"]
                cells = []
                for j in range(len(WAYS)):
                    e = t["err"][j]
                    cells.append(f"{100.0 * t['inside'][j] / n:5.1f} " +
                                 (f"{np.median(e):5.1f}/{np.percentile(e, 90):5.1f}" if e else f"{'':11s}"))
                L.append(f"  {lab:16s} {t['n']:6d} " + " ".join(f"{c:>17s}" for c in cells))
            L.append("")
    text = "\n".join(L) + "\n"
    with open(os.path.join(d, "delay.txt"), "w") as f:
        f.write(text)
    print(text)


if __name__ == "__main__":
    main()
