#!/usr/bin/env python3
"""The LSV service's run so far, from what it keeps (<dir>/<CUR>_cycles.csv, _products.csv, _deep.csv,
_greeks.csv), written to <dir>/summary.txt.  The service rewrites it every --summary-every cycles; by hand:

    python3 -s lsv/host/run_summary.py --dir ~/lsv_runs [--print]

Per currency: the cycles and the gaps between them (a stop or a power cut), how often the engine's numbers were
published and why not, the marks against the desk's, the stochastic part, timings, alerts and warnings, the
reference products, the deep checks and the latest greeks.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import os
import shutil
import statistics as st
from collections import Counter
from typing import List, Optional


def _rows(path: str) -> List[dict]:
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _t(s: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _f(s) -> Optional[float]:
    try:
        v = float(s)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _q(xs: List[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]


def _span(d: dt.timedelta) -> str:
    s = int(d.total_seconds())
    return f"{s // 86400} d {s % 86400 // 3600} h" if s >= 86400 else f"{s // 3600} h {s % 3600 // 60} min" \
        if s >= 3600 else f"{s // 60} min"


def _reason(text: str) -> str:
    """A desk-only cycle's cause, from its problems."""
    t = text.lower()
    for key, label in (("busy", "the board busy (a tool)"), ("does not answer", "no board"),
                       ("board failed", "a link error"), ("marks are off", "the engine's marks off"),
                       ("engine reported", "an engine flag"), ("pricing failed", "a pricing error")):
        if key in t:
            return label
    return "other"


def summarize(d: str, every_min: float = 5.0) -> str:
    d = os.path.expanduser(d)
    now = dt.datetime.now(dt.timezone.utc)
    curs = sorted({os.path.basename(p).split("_")[0] for p in glob.glob(os.path.join(d, "*_cycles.csv"))})
    out = [f"The LSV service's run in {d}, as of {now:%Y-%m-%d %H:%M} UTC", ""]
    for cur in curs:
        cy = _rows(os.path.join(d, f"{cur}_cycles.csv"))
        ts = [t for t in (_t(r["started_utc"]) for r in cy) if t is not None]
        if not ts:
            continue
        span = ts[-1] - ts[0]
        gaps = [(a, b) for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > 2.5 * every_min * 60]
        want = span.total_seconds() / (every_min * 60) + 1
        out.append(f"{cur}: {len(cy)} cycles from {ts[0]:%m-%d %H:%M} to {ts[-1]:%m-%d %H:%M} UTC ({_span(span)}; "
                   f"{100 * len(cy) / max(want, 1):.0f} % of the cycles a {every_min:g}-minute period gives)")
        if gaps:
            big = sorted(gaps, key=lambda g: g[1] - g[0], reverse=True)[:3]
            out.append(f"  gaps: {len(gaps)}, the longest " + ", ".join(
                f"{a:%m-%d %H:%M}-{b:%H:%M} ({_span(b - a)})" for a, b in big))
        ok = [r for r in cy if r.get("lsv_ok") == "1"]
        desk = [r for r in cy if r.get("lsv_ok") == "0"]
        out.append(f"  the engine's numbers published in {len(ok)} cycles ({100 * len(ok) / len(cy):.1f} %), the desk "
                   f"surface's marks alone in {len(desk)}"
                   + (": " + ", ".join(f"{n} {k}" for k, n in Counter(_reason(r.get("problems", ""))
                                                                     for r in desk).most_common()) if desk else ""))
        rms = [v for v in (_f(r.get("rms")) for r in ok) if v is not None]
        if rms:
            gap = [int(r["desk_inside"]) - int(r["inside"]) for r in ok if r.get("inside") and r.get("desk_inside")]
            out.append(f"  marks against the desk's (two-sided quotes): rms median {st.median(rms):.3f}, 95 % "
                       f"{_q(rms, 0.95):.3f}, worst {max(rms):.3f} vol pts; quotes inside the spreads: the desk's "
                       f"minus the engine's median {st.median(gap) if gap else 0:+.0f}, worst {max(gap) if gap else 0:+d}")
        act = Counter(r.get("heston_action") or "held" for r in cy if r.get("kappa"))
        ks = [v for v in (_f(r.get("kappa")) for r in cy) if v is not None]
        xs = [v for v in (_f(r.get("xi")) for r in cy) if v is not None]
        if ks:
            out.append(f"  stochastic part: " + ", ".join(f"{n} {k}" for k, n in act.most_common())
                       + f"; kappa {min(ks):.2f}-{max(ks):.2f}, xi {min(xs):.2f}-{max(xs):.2f}")
        cs = [v for v in (_f(r.get("cycle_s")) for r in cy) if v is not None]
        if cs:
            out.append(f"  a cycle took {st.median(cs):.0f} s (median), {_q(cs, 0.95):.0f} s (95 %), {max(cs):.0f} s "
                       "(worst)")
        lv = Counter()
        for r in cy:
            for p in (r.get("problems") or "").split("; "):
                if ":" in p:
                    lv[p.split(":", 1)[0].strip()] += 1
        if lv:
            out.append("  problems: " + ", ".join(f"{n} {k}" for k, n in lv.most_common()))
        pr = _rows(os.path.join(d, f"{cur}_products.csv"))
        if pr:
            by = {}
            for r in pr:
                by.setdefault(r["product"], []).append(_f(r["no_touch"]))
            out.append(f"  reference products priced {len(pr)} times; no-touch ranges: " + "; ".join(
                f"{k} {min(v):.4f}-{max(v):.4f}" for k, v in by.items() if v and None not in v))
        dp = _rows(os.path.join(d, f"{cur}_deep.csv"))
        if dp:
            eng = [v for v in (_f(r["engine_minus_float64"]) for r in dp) if v is not None]
            z = [abs(_f(r["no_touch"]) - _f(r["mc_no_touch"])) / max(_f(r["mc_no_touch_se"]), 1e-12) for r in dp
                 if _f(r["no_touch"]) is not None and _f(r["mc_no_touch"]) is not None]
            out.append(f"  deep checks: {len(dp)}, {sum(1 for r in dp if r['result'] == 'ok')} ok; the engine against "
                       f"float64 at most {max(eng):.1e}; the no-touch against the Monte Carlo at most "
                       f"{max(z):.1f} standard errors")
        gk = _rows(os.path.join(d, f"{cur}_greeks.csv"))
        if gk:
            last = gk[-1]["snapshot_utc"]
            out.append(f"  greeks: {len(gk)} sets; the latest ({last[5:16].replace('T', ' ')} UTC), delta and gamma of "
                       "the no-touch:")
            for r in gk:
                if r["snapshot_utc"] == last:
                    out.append(f"    {r['product']:42s} {r['dynamics']:16s} {_f(r['no_touch_delta']):+8.4f} "
                               f"{_f(r['no_touch_gamma']):+9.3f}")
        out.append("")
    out += paper_lines(d)
    try:
        used = sum(os.path.getsize(os.path.join(a, f)) for a, _, fs in os.walk(d) for f in fs)
        free = shutil.disk_usage(d).free
        out.append(f"Disk: the run uses {used / 1e6:.0f} MB; {free / 1e9:.0f} GB free.")
    except OSError:
        pass
    note = os.path.join(d, "notifications.txt")
    if os.path.exists(note):
        n = sum(1 for line in open(note) if line.startswith("==== "))
        out.append(f"Notifications: {n} in {note}.")
    return "\n".join(out) + "\n"


def paper_lines(d: str) -> List[str]:
    """The paper accounts (paper.py): the Deribit one simulated by the service, Alpaca's own."""
    out = []
    eq = _rows(os.path.join(d, "paper", "equity.csv"))
    if eq:
        last, tr = eq[-1], _rows(os.path.join(d, "paper", "trades.csv"))
        out.append(f"Paper trading on Deribit (simulated, USDC): equity {float(last['equity']):,.2f}, P&L "
                   f"{float(last['pnl']):+,.2f} (realized {float(last['realized']):+,.2f}, fees {float(last['fees']):.2f}), "
                   f"lowest equity {min(float(r['equity']) for r in eq):,.2f}; {last['positions']} positions, "
                   f"{last['open_orders']} open orders; {len(tr)} fills and settlements since {eq[0]['time_utc'][:10]}")
    al = _rows(os.path.join(d, "paper", "alpaca_equity.csv"))
    if al:
        e0, e1 = float(al[0]["equity"] or 0), float(al[-1]["equity"] or 0)
        out.append(f"Paper trading on Alpaca (its paper account, USD): equity {e1:,.2f} ({e1 - e0:+,.2f} since "
                   f"{al[0]['time_utc'][:16].replace('T', ' ')} UTC); {al[-1]['positions']} positions, "
                   f"{al[-1]['open_orders']} open orders")
    return out + [""] if out else out


def write(d: str, every_min: float = 5.0) -> str:
    d = os.path.expanduser(d)
    text = summarize(d, every_min)
    path = os.path.join(d, "summary.txt")
    tmp = f"{path}.{os.getpid()}.tmp"           # the service's and a run by hand never share one
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default="~/lsv_runs")
    ap.add_argument("--every", type=float, default=5.0, help="the service's period, minutes")
    ap.add_argument("--print", action="store_true", help="print it as well")
    a = ap.parse_args()
    path = write(a.dir, a.every)
    if a.print:
        print(open(path).read(), end="")
    else:
        print(f"-> {path}")


if __name__ == "__main__":
    main()
