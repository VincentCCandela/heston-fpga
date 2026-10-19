#!/usr/bin/env python3
"""US stock and ETF options across many underlyings: the American marks (lsvfpga/equity_marks.py) on Cboe's
delayed chains now, the desk's on the computer and the LSV engine's on the board, the short-dated expiries on
their own.

    python3 tools/spread.py -- python3 -s lsv/host/validate_equities.py --port auto \\
        [--symbols SPY,QQQ,...] [--out lsv/docs/equities_validation.txt] [--save ~/lsv_runs/equities]
    python3 tools/spread.py -- python3 -s lsv/host/validate_equities.py --port auto --intraday 0.5,2,6 \\
        --chains ~/lsv_runs/equities --symbols SPY,AAPL,TSLA,KO

Per underlying: the chain (Cboe), the dividends (Alpaca's corporate actions), the Treasury's curve; the carry,
the European equivalents and the desk surface (EquityMarks.build); the desk's American marks of the quotes the
surface was fitted to, against their bid and ask.  On the board: the stochastic part (EquityMarks.fit), the
European chain (its rms against the desk surface, the quotes inside their spreads, the engine's flags), and the
American marks of test options against their bid and ask, each checked (EquityMarks.check: the engine's flags,
the price bounds, the march's European against the surface's).  The test options: on the short-dated expiries
(the first three within 15 days) puts and calls at up to 12 strikes each within 2.5 ATM standard deviations, in
the money and out of it; on the expiries nearest 1, 3 and 12 months 6 strikes each.  The chains go to --save.

--intraday H: an expiry H hours after each chain's time, made up (a chain is taken when no option expires that
day): its puts and calls at the first expiry's strikes within four of its standard deviations, priced
Black-Scholes American on the chain's carry at the first expiry's vols (at the same ATM standard deviations, the
smile's shape), bid and ask 2 % (at least a cent) around that; the rest of the chain as it is.  What an option
the day it expires goes through: the spot implied by it, the short march, the backward marches as many steps as
the engine's shortest allows.  The marks against the made-up prices.  --chains reads the chains --save wrote.
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sys
import time
import traceback

from typing import Dict, Optional, Tuple

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import session  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from lsvfpga.equity_marks import EquityMarks, dividend_history  # noqa: E402

from hestonfpga import equity as eq  # noqa: E402

SYMBOLS = ("SPY,QQQ,IWM,DIA,XLE,XLF,GLD,TLT,"               # ETFs: indices, sectors, gold, bonds (monthly payouts)
           "AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,AVGO,"      # the largest
           "XOM,KO,JNJ,PFE,T,VZ,MO,"                        # high dividends
           "JPM,BAC,GS,"                                    # banks
           "GME,AMC,COIN,MSTR,PLTR,MRNA,"                   # high vol
           "F,SOFI,"                                        # low price
           "LLY,COST,NFLX,"                                 # high price
           "WMT,DIS,BA,INTC")
SHORT_DAYS = 15.0
SHORT_N, LONG_N = 12, 6                                     # strikes per side
LONG_AT = (30.0, 91.0, 365.0)


def tests_of(em: EquityMarks, ch: eq.EqChain, focus=None):
    """[(expiry, T, quote, short)]: the test options (module docstring); focus: the short-dated ones on that expiry
    alone, and every one of its options."""
    exps = em.expiries
    short = [e for e in exps if em.expiry_T(e) * 365.0 <= SHORT_DAYS][:3] or exps[:1]
    if focus is not None:
        short = [focus]
    rest = [e for e in exps if e not in short] if focus is None else []
    long_ = []
    for d in LONG_AT:
        if rest:
            e = min(rest, key=lambda x: abs(math.log(em.expiry_T(x) * 365.0 / d)))
            if e not in long_:
                long_.append(e)
    out = []
    for e, n_side, is_short in ([(e, 10 ** 6 if focus is not None else SHORT_N, True) for e in short]
                                + [(e, LONG_N, False) for e in long_]):
        T = em.expiry_T(e)
        F = float(em.carry.F(T))
        sd = em.iv(T, F) * math.sqrt(T)
        for call in (False, True):
            qs = sorted((q for q in ch.of(e) if q.call == call and q.bid and q.ask and q.bid > 0
                         and abs(math.log(q.strike / F)) <= 2.5 * sd), key=lambda q: q.strike)
            if len(qs) > n_side:
                qs = [qs[i] for i in np.unique(np.round(np.linspace(0, len(qs) - 1, n_side)).astype(int))]
            out += [(e, T, q, is_short) for q in qs]
    return out


def inside(q, v) -> bool:
    return q.bid - 1e-9 <= v <= q.ask + 1e-9


def with_intraday(ch: eq.EqChain, hours: float, curve, divs, em0: Optional[EquityMarks] = None
                  ) -> Tuple[eq.EqChain, dt.datetime, Dict[str, float]]:
    """The chain with a made-up expiry `hours` after its time (module docstring); its expiry and the made-up
    prices by OCC-like symbol.  em0: the chain's own EquityMarks (built if not given)."""
    em0 = em0 or EquityMarks.build(ch.underlying, chain=ch, curve=curve, divs=divs)
    e0 = em0.expiries[0]
    T0 = em0.expiry_T(e0)
    exp = ch.now + dt.timedelta(hours=hours)
    Ts = eq.years(ch.now, exp)
    F = float(em0.carry.F(Ts))
    sd0 = math.sqrt(float(em0.surf.w(0, np.array([0.0]))[0]))
    sds = sd0 * math.sqrt(Ts / T0)
    strikes = sorted({q.strike for q in ch.of(e0) if abs(math.log(q.strike / F)) <= 4.0 * sds})
    quotes, truth = [], {}
    for K in strikes:
        k0 = math.log(K / F) / sds * sd0                    # the same ATM standard deviations on the first smile
        sig = math.sqrt(max(float(em0.surf.w(0, np.array([k0]))[0]), 1e-12) / T0)
        for call in (False, True):
            A = eq.american_price(K, Ts, call, sig, em0.carry, N=600)
            hs = max(0.01, 0.02 * A)
            bid = math.floor((A - hs) * 100.0 + 1e-9) / 100.0
            ask = math.ceil((A + hs) * 100.0 - 1e-9) / 100.0
            sym = f"{ch.underlying}{exp.astimezone(eq.NY):%y%m%d}{'C' if call else 'P'}{int(round(K * 1000)):08d}H"
            quotes.append(eq.EqQuote(sym, exp, K, call, bid if bid > 0 else None, ask, 10, 10, 100.0))
            truth[sym] = A
    out = eq.EqChain(ch.underlying, ch.spot, ch.now, list(ch.quotes) + quotes, ch.source + f" + {hours:g} h made up",
                     ch.stock_bid, ch.stock_ask)
    return out, exp, truth


def one(sym, cl, curve, save, log, chain=None, divs=None, focus=None):
    """chain, divs: given instead of fetched; focus: the one expiry the short-dated tests are on (a made-up one)."""
    rec = dict(symbol=sym, ok=False)
    t0 = time.time()
    ch = chain or eq.fetch_cboe(sym)
    if save and chain is None:
        os.makedirs(save, exist_ok=True)
        eq.save_chain(os.path.join(save, f"cboe_{sym.lower()}_options_{ch.now.astimezone(eq.NY):%Y-%m-%d}.csv"), ch,
                      max_abs_k=1.2)                    # all the surface takes (ln K/F to 1): the same surface again
    if divs is None:
        divs = eq.project_dividends(dividend_history(sym, ch.now), ch.now)
    em = EquityMarks.build(sym, chain=ch, curve=curve, divs=divs)
    rec.update(build_s=time.time() - t0, now=ch.now, spot=em.carry.spot, quoted=em.carry.quoted_spot,
               expiries=len(em.expiries), first_days=em.expiry_T(em.expiries[0]) * 365.0, rows=len(em.rows),
               scale=em.scale)
    n30 = int(np.argmin(np.abs(np.asarray(em.surf.T) * 365.0 - 30.0)))
    rec["vol30"] = math.sqrt(float(em.surf.w(n30, np.array([0.0]))[0]) / float(em.surf.T[n30]))
    yr = [d.amount for d in divs if 0 < eq.years(ch.now, d.ex) <= 1.0]
    rec["div_yield"] = sum(yr) / em.carry.spot
    rec["next_ex_days"] = min((eq.years(ch.now, d.ex) * 365.0 for d in divs if d.ex > ch.now), default=None)
    n = ins = 0
    for a in em.info.values():
        if a.q.bid:
            n += 1
            ins += int(inside(a.q, em.desk(a.T, a.q.strike, a.q.call)[0]))
    rec["desk_surface"] = (ins, n)
    if cl is None:
        rec["ok"] = True
        return rec
    # ---- the board ---------------------------------------------------------------------------------------------
    t1 = time.time()
    sv = em.fit(cl)
    rec["sv"] = sv
    rec["fit_s"] = time.time() - t1
    t1 = time.time()
    eu = em.european(cl)
    med, rms, mx, ins_e, dins_e, n_e = eu.stats()
    rec["european"] = dict(rms=rms, max=mx, inside=ins_e, desk_inside=dins_e, n=n_e,
                           flags=sorted({f for r in eu.runs for f in r.flags.split(", ") if f != "none"}),
                           marches=len(eu.runs),
                           seconds=time.time() - t1, steps=em.fine_steps, attempts=list(em.attempts))
    rec["sv"] = em.sv                                   # (refitted within the narrow box if it had to be)
    tests = tests_of(em, ch, focus)
    if focus is not None:
        rec["short_march"] = em.pricer(cl).march_for(em.expiry_T(focus)).name
        rec["on_surface"] = focus in em.expiries
    t1 = time.time()
    res = em.lsv(cl, [(T, q.strike, q.call) for _, T, q, _ in tests])
    rec["lsv_s"] = time.time() - t1
    rows = []
    for (e, T, q, is_short), r in zip(tests, res):
        F = float(em.carry.F(T))
        dk = em.desk(T, q.strike, q.call)[0]
        note = em.check(r)
        rows.append(dict(expiry=e, days=T * 365.0, strike=q.strike, call=q.call, short=is_short, bid=q.bid,
                         ask=q.ask, itm=(q.strike < F) if q.call else (q.strike > F), desk=dk, lsv=r.mark_usd,
                         premium=r.premium_usd, status=r.status, note=note))
    rec["tests"] = rows
    rec["ok"] = True
    return rec


def _attempts(e) -> str:
    """The marches european() tried before the one that held (none: '')."""
    a = e.get("attempts") or []
    if len(a) <= 1:
        return ""
    return " (" + ", ".join("refitted within the narrow box" if x == "narrow" else
                            f"{x[0]} steps {'saturated' if x[1] else 'clean'}" for x in a[:-1]) + ")"


def unresolved(note: str) -> bool:
    """An LSV mark left to the desk's by design: the expiry under the grid's resolution, or its march left out."""
    return "cells of the grid" in (note or "") or "march was left out" in (note or "")


def stats(rows):
    n = len(rows)
    if not n:
        return None
    d = sum(1 for r in rows if inside(_Q(r), r["desk"]))
    good = [r for r in rows if not r["note"]]
    lv = sum(1 for r in good if inside(_Q(r), r["lsv"]))
    nu = sum(1 for r in rows if unresolved(r["note"]))
    dev = [abs(r["lsv"] - 0.5 * (r["bid"] + r["ask"])) / max(0.5 * (r["ask"] - r["bid"]), 0.005) for r in good]
    return dict(n=n, desk=d, lsv=lv, checked=len(good), notes=n - len(good) - nu, unresolved=nu,
                med=float(np.median(dev)) if dev else float("nan"))


class _Q:
    def __init__(self, r):
        self.bid, self.ask = r["bid"], r["ask"]


def report(recs, out, started, info):
    L = [f"validate_equities.py: {started:%Y-%m-%d %H:%M} UTC, the board {info}", ""]
    L.append("Per underlying: the chain's time (New York), the spot the first expiry implies (the last trade), the "
             "ATM vol near 30 days, the dividends of a year over the spot, the variance scale c; the desk's American "
             "marks inside the spread of the two-sided quotes the surface was fitted to; the LSV's European chain "
             "(rms against the desk surface, vol points; quotes inside, the desk's); the test options' marks inside "
             "their spreads: desk / LSV of those that passed the checks (failed: the checks' count, those left to "
             "the desk's mark apart: an expiry the grid does not resolve, or its own march left out), the "
             "short-dated expiries (within 15 days) and the others; seconds.")
    L.append("")
    hdr = (f"{'':6s} {'chain (NY)':16s} {'spot':>9s} {'vol':>5s} {'div':>5s} {'c':>4s} {'1st d':>6s} "
           f"{'desk on surface':>16s} {'LSV chain rms':>13s} {'inside':>11s} {'short: n desk LSV fail':>23s} "
           f"{'longer: n desk LSV fail':>24s} {'s':>4s}")
    L.append(hdr)
    tot = dict(sn=0, sd=0, sl=0, sf=0, sc=0, su=0, ln=0, ld=0, ll=0, lf=0, lc=0, lu=0)
    for r in recs:
        if not r.get("ok"):
            L.append(f"{r['symbol']:6s} FAILED: {r.get('error', '?')}")
            continue
        ds = r["desk_surface"]
        line = (f"{r['symbol']:6s} {r['now'].astimezone(eq.NY):%Y-%m-%d %H:%M} {r['spot']:9.2f} "
                f"{r['vol30'] * 100:5.1f} {r['div_yield'] * 100:5.2f} {r['scale']:4g} {r['first_days']:6.2f} "
                f"{ds[0]:7d}/{ds[1]:<4d} {ds[0] / max(ds[1], 1) * 100:3.0f}%")
        if "european" in r:
            e = r["european"]
            line += f" {e['rms']:13.3f} {e['inside']:5d}/{e['desk_inside']:<5d}"
            ss = stats([t for t in r["tests"] if t["short"]])
            ls = stats([t for t in r["tests"] if not t["short"]])
            for st, key in ((ss, "s"), (ls, "l")):
                if st:
                    line += f" {st['n']:5d} {st['desk']:5d} {st['lsv']:4d}/{st['checked']:<4d} {st['notes']:3d}"
                    tot[key + "n"] += st["n"]
                    tot[key + "d"] += st["desk"]
                    tot[key + "l"] += st["lsv"]
                    tot[key + "c"] += st["checked"]
                    tot[key + "f"] += st["notes"]
                    tot[key + "u"] += st["unresolved"]
                else:
                    line += f" {'-':>23s}"
            line += f" {r['build_s'] + r.get('fit_s', 0) + r['european']['seconds'] + r.get('lsv_s', 0):4.0f}"
        L.append(line)
    L.append("")
    if tot["sn"]:
        L.append(f"all: short-dated test options {tot['sn']}: the desk's marks inside {tot['sd']} "
                 f"({tot['sd'] / tot['sn'] * 100:.1f} %), the LSV's {tot['sl']} of the {tot['sc']} that passed the "
                 f"checks ({tot['sl'] / max(tot['sc'], 1) * 100:.1f} %), {tot['sf']} failed them"
                 + (f", {tot['su']} left to the desk's" if tot["su"] else "") + f"; the longer ones "
                 f"{tot['ln']}: desk {tot['ld']} ({tot['ld'] / max(tot['ln'], 1) * 100:.1f} %), LSV {tot['ll']} of "
                 f"{tot['lc']} ({tot['ll'] / max(tot['lc'], 1) * 100:.1f} %), {tot['lf']} failed the checks"
                 + (f", {tot['lu']} left to the desk's" if tot["lu"] else ""))
        L.append("")
    for r in recs:
        if not r.get("ok") or "tests" not in r:
            continue
        sv = r["sv"]
        e = r["european"]
        L.append(f"{r['symbol']}: spot {r['spot']:.2f} (last trade {r['quoted']}), {r['expiries']} expiries from "
                 f"{r['first_days']:.2f} days, {r['rows']} quotes on the surface; next ex-date "
                 + (f"in {r['next_ex_days']:.1f} days" if r["next_ex_days"] is not None else "none known")
                 + f"; stochastic part (variance x{r['scale']:g}) kappa {sv.kappa:.3g} theta {sv.theta:.3g} xi "
                 f"{sv.xi:.3g} rho {sv.rho:+.2f} v0 {sv.v0:.3g}; European chain: {e['marches']} runs of "
                 f"{e['steps']} steps" + _attempts(e) + f", rms {e['rms']:.3f} max {e['max']:.2f} vol pts, flags "
                 f"{', '.join(e['flags']) or 'none'}")
        by_exp = {}
        for t in r["tests"]:
            by_exp.setdefault((t["expiry"], t["short"]), []).append(t)
        for (ex, short), ts in sorted(by_exp.items(), key=lambda kv: kv[0][0]):
            st = stats(ts)
            L.append(f"   {ex.astimezone(eq.NY):%Y-%m-%d} ({ts[0]['days']:6.2f} d{', short' if short else ''}): "
                     f"{st['n']} options, desk inside {st['desk']}, LSV inside {st['lsv']} of {st['checked']} "
                     f"checked (|mark - mid| / half-spread median {st['med']:.2f}), {st['notes']} failed the checks"
                     + (f", {st['unresolved']} left to the desk's" if st["unresolved"] else ""))
            for t in ts:
                bad_l = not t["note"] and not inside(_Q(t), t["lsv"])
                bad_d = not inside(_Q(t), t["desk"])
                if unresolved(t["note"]) and not bad_d:
                    continue
                if t["note"] or bad_l or bad_d:
                    L.append(f"      {'C' if t['call'] else 'P'} {t['strike']:9.2f} {'ITM' if t['itm'] else 'OTM'}: "
                             f"bid {t['bid']:8.3f} ask {t['ask']:8.3f}  desk {t['desk']:8.3f}"
                             f"{'*' if bad_d else ' '}  LSV {t['lsv']:8.3f}{'*' if bad_l else ' '} (premium "
                             f"{t['premium']:.3f}, status {t['status']:#04x})"
                             + (f"  not a mark: {t['note']}" if t["note"] else ""))
        L.append("")
    text = "\n".join(L) + "\n"
    if out:
        with open(out, "w") as f:
            f.write(text)
    return text


def latest_chain(d: str, sym: str) -> eq.EqChain:
    import glob
    paths = sorted(glob.glob(os.path.join(os.path.expanduser(d), f"cboe_{sym.lower()}_options_*.csv")))
    if not paths:
        raise FileNotFoundError(f"no saved chain of {sym} in {d}")
    return eq.read_chain(paths[-1])


def intraday_report(recs, out, started, info):
    L = [f"validate_equities.py --intraday: {started:%Y-%m-%d %H:%M} UTC, the board {info}", "",
         "A made-up expiry hours after each chain's time, its options Black-Scholes American at the first expiry's "
         "vols (the made-up price), bid and ask 2 % (at least a cent) around it; the rest of the chain as it is. Per "
         "underlying and hours to expiry: the march that prices it (short: its own; fine: the other expiries'); "
         "whether it is on the surface (no: fewer than 6 two-sided quotes, select_expiries; the desk and the LSV then "
         "take it from the surface between now and the first expiry, at a fixed ln K/F); the options with a bid; "
         "the desk's and the LSV's marks inside the made-up "
         "spread; the largest |mark - made-up price| (USD); the LSV marks left to the desk's because the expiry's "
         "ATM standard deviation is under four cells of the grid (EquityMarks.check: the march does not resolve it, "
         "the LSV's dynamics and premium are next to nothing then) or its own march was left out (its first steps "
         "would be under the engine's 2 minutes), and those that failed the other checks.", "",
         f"{'':6s} {'hours':>5s} {'spot':>9s} {'march':>6s} {'surf':>4s} {'n':>4s} {'desk in':>8s} {'LSV in':>9s} "
         f"{'desk |d|':>9s} {'LSV |d|':>9s} {'to desk':>7s} {'failed':>6s}"]
    for r in recs:
        if not r.get("ok") or "tests" not in r:
            L.append(f"{r['symbol']:6s} {r.get('hours', 0):5g} FAILED: {r.get('error', '?')}")
            continue
        ts = [t for t in r["tests"] if t["short"]]
        good = [t for t in ts if not t["note"]]
        dd = max((abs(t["desk"] - r["truth"][t["sym"]]) for t in ts), default=float("nan"))
        dl = max((abs(t["lsv"] - r["truth"][t["sym"]]) for t in good), default=float("nan"))
        nu = sum(1 for t in ts if unresolved(t["note"]))
        surf = "?" if "on_surface" not in r else ("yes" if r["on_surface"] else "no")
        L.append(f"{r['symbol']:6s} {r['hours']:5g} {r['spot']:9.2f} {r.get('march', '?'):>6s} {surf:>4s} {len(ts):4d} "
                 f"{sum(inside(_Q(t), t['desk']) for t in ts):4d}/{len(ts):<3d} "
                 f"{sum(inside(_Q(t), t['lsv']) for t in good):4d}/{len(good):<4d} {dd:9.4f} {dl:9.4f} "
                 f"{nu:7d} {len(ts) - len(good) - nu:6d}" + _attempts(r.get("european", {})))
        for t in ts:
            if unresolved(t["note"]) and inside(_Q(t), t["desk"]):
                continue
            if t["note"] or not inside(_Q(t), t["lsv"]) or not inside(_Q(t), t["desk"]):
                L.append(f"      {'C' if t['call'] else 'P'} {t['strike']:9.2f}: made-up {r['truth'][t['sym']]:8.4f} "
                         f"(bid {t['bid']:.2f} ask {t['ask']:.2f})  desk {t['desk']:8.4f}  LSV {t['lsv']:8.4f}"
                         + (f"  not a mark: {t['note']}" if t["note"] else ""))
    by_h = {}
    for r in recs:
        if r.get("ok") and "tests" in r:
            by_h.setdefault(r["hours"], []).append(r)
    if by_h:
        L.append("")
    for h, rs in sorted(by_h.items()):
        ts = [(r, t) for r in rs for t in r["tests"] if t["short"]]
        good = [(r, t) for r, t in ts if not t["note"]]
        nu = sum(1 for _, t in ts if unresolved(t["note"]))
        nd = sum(inside(_Q(t), t["desk"]) for _, t in ts)
        on = [t for r, t in ts if r.get("on_surface", True)]
        nd_on = sum(inside(_Q(t), t["desk"]) for t in on)
        nl = sum(inside(_Q(t), t["lsv"]) for _, t in good)
        dd = max((abs(t["desk"] - r["truth"][t["sym"]]) for r, t in ts), default=float("nan"))
        dl = max((abs(t["lsv"] - r["truth"][t["sym"]]) for r, t in good), default=float("nan"))
        L.append(f"all, {h:g} h: {len(rs)} underlyings, {len(ts)} options; the desk's marks inside {nd} "
                 f"({nd / max(len(ts), 1) * 100:.1f} %; {nd_on} of the {len(on)} on the surface), |mark - made-up| "
                 f"at most {dd:.4f}; the LSV's {nl} of the "
                 f"{len(good)} it marks ({nl / max(len(good), 1) * 100:.1f} %), at most {dl:.4f}; {nu} left to the "
                 f"desk's, {len(ts) - len(good) - nu} failed the checks")
    text = "\n".join(L) + "\n"
    if out:
        with open(out, "w") as f:
            f.write(text)
    return text


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--symbols", default=SYMBOLS)
    ap.add_argument("--port", default="auto", help="the board ('none': the desk's marks alone)")
    ap.add_argument("--out", default=None, help="the report (default lsv/docs/equities_validation.txt, with "
                    "--intraday lsv/docs/equities_intraday.txt)")
    ap.add_argument("--save", default="~/lsv_runs/equities", help="where the chains go ('' none)")
    ap.add_argument("--intraday", default="", help="hours to a made-up expiry, comma separated (module docstring)")
    ap.add_argument("--chains", default="", help="with --intraday: the saved chains (default: fetched now)")
    a = ap.parse_args()
    if a.out is None:
        a.out = os.path.normpath(os.path.join(HERE, "..", "docs", "equities_intraday.txt" if a.intraday
                                              else "equities_validation.txt"))
    started = dt.datetime.now(dt.timezone.utc)
    cl, L, info_s = None, None, "not used"
    if a.port != "none":
        L, info = session.connect(a.port)
        if info["simulated"]:
            sys.exit(f"no board runs the LSV build ({info['note']})")
        cl = LsvClient(L, info)
        info_s = f"{info['port']}, ID {info['id']:#010x}"
    try:
        curve = eq.RateCurve.fetch(started)
    except (OSError, ValueError) as e:
        print(f"the Treasury's curve: {e}; a flat 4 %", flush=True)
        curve = eq.RateCurve.flat(0.04)
    save = os.path.expanduser(a.save) if a.save else ""
    recs = []
    if a.intraday:
        try:
            for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
                ch = divs = em0 = None
                for hours in [float(h) for h in a.intraday.split(",")]:
                    t0 = time.time()
                    try:
                        if em0 is None:                     # the chain as it is, once an underlying
                            ch = latest_chain(a.chains, sym) if a.chains else eq.fetch_cboe(sym)
                            divs = eq.project_dividends(dividend_history(sym, ch.now), ch.now)
                            em0 = EquityMarks.build(sym, chain=ch, curve=curve, divs=divs)
                        chx, exp, truth = with_intraday(ch, hours, curve, divs, em0)
                        rec = one(sym, cl, curve, "", print, chain=chx, divs=divs, focus=exp)
                        rec.update(hours=hours, truth=truth)
                        for t in rec.get("tests", []):
                            if t["short"]:
                                t["sym"] = (f"{sym}{exp.astimezone(eq.NY):%y%m%d}{'C' if t['call'] else 'P'}"
                                            f"{int(round(t['strike'] * 1000)):08d}H")
                        rec["march"] = rec.get("short_march", "?")
                    except Exception as e:
                        rec = dict(symbol=sym, ok=False, hours=hours, error=f"{type(e).__name__}: {e}")
                        traceback.print_exc()
                    recs.append(rec)
                    print(f"{sym} {hours:g} h: {time.time() - t0:.0f} s", flush=True)
                    intraday_report(recs, a.out, started, info_s)
        finally:
            if L is not None:
                session.close(L)
        print(intraday_report(recs, a.out, started, info_s))
        return
    try:
        for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
            t0 = time.time()
            try:
                rec = one(sym, cl, curve, save, print)
            except Exception as e:                     # one underlying's failure is a line of the report
                rec = dict(symbol=sym, ok=False, error=f"{type(e).__name__}: {e}")
                traceback.print_exc()
            recs.append(rec)
            if rec.get("ok") and "tests" in rec:
                ss = stats([t for t in rec["tests"] if t["short"]])
                ls = stats([t for t in rec["tests"] if not t["short"]])
                print(f"{sym}: {time.time() - t0:.0f} s; desk on the surface {rec['desk_surface'][0]}/"
                      f"{rec['desk_surface'][1]}; LSV chain rms {rec['european']['rms']:.3f}; short-dated "
                      f"{ss['n']} options: desk {ss['desk']}, LSV {ss['lsv']}/{ss['checked']}, {ss['notes']} failed "
                      f"checks; longer {ls['n'] if ls else 0}: desk {ls['desk'] if ls else 0}, LSV "
                      f"{ls['lsv'] if ls else 0}/{ls['checked'] if ls else 0}", flush=True)
            else:
                print(f"{sym}: {rec.get('error', 'desk only')}", flush=True)
            report(recs, a.out, started, info_s)
    finally:
        if L is not None:
            session.close(L)
    print(report(recs, a.out, started, info_s))


if __name__ == "__main__":
    main()
