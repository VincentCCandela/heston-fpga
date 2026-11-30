#!/usr/bin/env python3
"""The four models on the same live snapshots, judged by reference-free metrics alone: nothing is set against the
market, Black-Scholes or another model, and every metric is computed the same way for every model.

    python3 -s tools/scorecard.py record --currency BTC --every 15 --count 8 --dir runs/btc_2026-11-26
    python3 -s tools/scorecard.py run heston --dir runs/btc_2026-11-26 --port auto    # the Bates build
    python3 -s tools/scorecard.py run bates  --dir runs/btc_2026-11-26 --port auto    # the Bates build
    python3 -s tools/scorecard.py run rb     --dir runs/btc_2026-11-26 --port auto    # the rough Bergomi build
    python3 -s tools/scorecard.py run bates  --dir runs/btc_2026-11-26 --port sim     # this computer's bit-accurate
    python3 -s tools/scorecard.py run rb     --dir runs/btc_2026-11-26 --port sim --paths 262144   # simulators
    python3 -s tools/scorecard.py run lsv    --dir runs/btc_2026-11-26 --port auto    # the LSV build
    python3 -s tools/scorecard.py score --dir runs/btc_2026-11-26

record  a Deribit chain every --every minutes, each kept as it came (market.save_snapshot), so that every model
        is run on the very same snapshots afterwards: the board holds one bitstream at a time
run     each snapshot: the model fitted as its own tool fits it (host/price.py; rbergomi/host/price_rb.py;
        lsv/host/price_lsv.py --fit, the desk surface fitted on the computer first), then priced at the common
        strikes, calls and puts, and again with its time steps doubled (rough Bergomi: its paths too); one file
        <snapshot>.<model>.json each
score   the four metrics for every snapshot and model, then a table:
  1 no arbitrage   host/hestonfpga/reference_free.py's rules on the model's calls and puts at the common strikes:
                   bounds, strike order, butterflies, put-call parity, calendar; the worst violation and how many
                   exceed 1e-6, in units of the forward
  2 error bars     |the price at double resolution - the price|, in units of the forward: the largest, the median
  3 speed          seconds to fit the model and price the snapshot at its normal resolution, and the engine's part
  4 distribution   from the model's calls C(K) per expiry (K and C in units of the forward): the probability
                   it puts below the lowest common strike, 1 + dC/dK there, and above the highest, -dC/dK there;
                   and its mean, C(K0) + K0 at the lowest strike K0 (the expected F_T / F when nothing lies below
                   K0; with probability q below K0 it lies between C(K0) + K0 (1 - q) and C(K0) + K0), which must
                   be 1: the distance of 1 from that interval

LSV's engine gives its prices as fractions of the forward below 1 (32 bits): a put worth the forward or more comes
out at that cap, short of its value, so every put at the cap is left out of the four metrics and counted (left_out).
A snapshot whose march the engine reported saturated at every setting tried counts as failed (equity_marks.py
rejects such prices too), and one whose run at doubled settings saturated has no error bar.

The common strikes, the same for every model and snapshot: every expiry of the snapshot from 0.5 to 400 days
(at most 12: host/price.py's calibration expiries), ln(K/F) from -2 to 2 in steps of 0.05, and within 6 sqrt(T)
of the forward (T in years) in steps of 0.25 sqrt(T). 2 is as far from the forward as the PDE engine prices
(host/price.py --max-x).
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import glob
import json
import math
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import market  # noqa: E402
from hestonfpga import reference_free as rfree  # noqa: E402

MODELS = ("heston", "bates", "rb", "lsv")
X_MAX, X_STEP, FINE_SD, FINE_STEP = 2.0, 0.05, 6.0, 0.25
MIN_DAYS, MAX_DAYS = 0.5, 400.0
TOL = 1e-6
SEED = 0x5EED1234


def say(*a):
    print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def snapshots(d):
    """A directory's snapshots: Deribit's chains (snap_*.csv) and stocks' European equivalents (snap_*.rows)."""
    return sorted(glob.glob(os.path.join(d, "snap_*.csv")) + glob.glob(os.path.join(d, "snap_*.rows")))


def read_any(path):
    """(rows, now) of a snapshot either kind.  A .rows file is JSON: every market.OptionRow field, the expiry
    as its exact time (16:00 New York for a stock option, which Deribit's names cannot say)."""
    if not path.endswith(".rows"):
        return market.read_snapshot(path)
    with open(path) as f:
        js = json.load(f)
    rows = [market.OptionRow(r["name"], dt.datetime.fromisoformat(r["expiry"]), r["strike"], r["is_call"],
                             r["forward"], r["mark"], r["bid"], r["ask"], r["mark_iv"], r["open_interest"])
            for r in js["rows"]]
    return rows, dt.datetime.fromisoformat(js["now"])


def write_rows(path, rows, now, note):
    with open(path + ".part", "w") as f:
        json.dump(dict(now=now.isoformat(), note=note,
                       rows=[dict(name=r.name, expiry=r.expiry.isoformat(), strike=r.strike, is_call=bool(r.is_call),
                                  forward=r.forward, mark=r.mark, bid=r.bid, ask=r.ask, mark_iv=r.mark_iv,
                                  open_interest=r.open_interest) for r in rows]), f)
    os.replace(path + ".part", path)


def strike_grid(T: float, x_step: float = X_STEP) -> np.ndarray:
    """ln(K/F) at one expiry: the whole range in steps of x_step, and finer near the forward."""
    a = np.arange(-X_MAX, X_MAX + 1e-9, x_step)
    s = math.sqrt(T)
    b = np.arange(-FINE_SD * s, FINE_SD * s + 1e-12, FINE_STEP * s)
    return np.unique(np.round(np.concatenate([a, b[np.abs(b) <= X_MAX]]), 9))


def common(rows, now, x_step: float = X_STEP):
    """The snapshot's common expiries (years), forwards and strikes (ln K/F per expiry)."""
    cs = market.build_calib_set(rows, now, min_days=MIN_DAYS, max_days=MAX_DAYS, max_abs_x=1.0)
    T = np.asarray(cs.expiries, dtype=float)
    F = []
    for t in T:
        fw = [r.forward for r in rows
              if r.forward > 0 and abs((r.expiry - now).total_seconds() / market.YEAR_SECONDS - t) < 1e-9]
        F.append(float(np.median(fw)) if fw else float("nan"))
    return T, np.array(F), [strike_grid(t, x_step) for t in T]


def nearest(values, t: float, tol: float = 2e-6):
    v = np.asarray(values, dtype=float)
    i = int(np.argmin(np.abs(v - t))) if len(v) else -1
    return i if i >= 0 and abs(v[i] - t) <= tol else -1


# ---- record -------------------------------------------------------------------------------------------------------
def record_stocks(a):
    """Each name's chain at each New York time of --at today (or now, with --at now): Alpaca's quotes (its free
    indicative feed), or with --source cboe Cboe's delayed chain read through its quotes page (tools/cboe_pages.py:
    15 minutes old, so each round is taken 15 minutes after the moment it is to show).  The European equivalents
    of its quotes (the carry the options imply, Alpaca's dividends, the Treasury's curve: lsvfpga/equity_marks.py,
    as the desk builds them), saved as snap_<NAME>_<time>.rows; the raw chain beside it (chain_<NAME>_<time>.csv,
    and Cboe's whole response as cboe_<NAME>_<time>.json.gz).  The rounds on a quarter hour go to --dir15 if given.
    A name that takes more than --limit seconds is left out of that round (an AMC chain at 9:45 on 27 November 2026
    kept the desk's surface fit busy for good); a Cboe chain that shows the same moment as the name's last one (the
    site keeps each chain a few minutes) is not saved again."""
    sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
    import signal
    from hestonfpga import equity as eq
    from lsvfpga.alpaca import Alpaca
    from lsvfpga.equity_marks import EquityMarks, dividend_history

    class TooLong(BaseException):           # (not an Exception: no library's except clause takes it)
        pass

    def too_long(signum, frame):
        raise TooLong(f"more than {a.limit:.0f} s")

    signal.signal(signal.SIGALRM, too_long)
    os.makedirs(a.dir, exist_ok=True)
    if a.dir15:
        os.makedirs(a.dir15, exist_ok=True)
    last_now = {}
    cboe = a.source == "cboe"
    if cboe:
        import gzip
        from cboe_pages import CboePages
        pages = CboePages()
        lag, late = eq.CBOE_DELAY, 150.0        # its chain shows only the moment 15 minutes ago: later is another
    else:
        api = Alpaca()
        lag, late = dt.timedelta(0), 600.0
    names = [s.strip().upper() for s in a.stocks.split(",") if s.strip()]
    today = dt.date.fromisoformat(a.day) if a.day else dt.datetime.now(eq.NY).date()
    if a.at == "now":
        moments = [None]
    else:
        moments = [dt.datetime.combine(today, dt.time(*map(int, hm.split(":"))), eq.NY) for hm in a.at.split(",")]
    divs = {}
    for m in moments:
        if m is not None:
            wait = (m + lag - dt.datetime.now(eq.NY)).total_seconds()
            if wait < -late:
                say(f"{m:%H:%M} New York has passed: skipped")
                continue
            if wait > 0:
                say(f"waiting for {m + lag:%H:%M} New York" + (f" (Cboe's chain then shows {m:%H:%M})" if cboe else ""))
                time.sleep(wait)
        try:
            curve = eq.RateCurve.fetch(dt.datetime.now(eq.UTC))
        except (OSError, ValueError) as e:
            say(f"no Treasury curve ({e}): a flat 4 %")
            curve = eq.RateCurve.flat(0.04)
        got = pages.chains(names) if cboe else {}
        out = a.dir15 if (a.dir15 and m is not None and m.minute % 15 == 0) else a.dir
        for sym in names:
            signal.alarm(int(a.limit))
            try:
                if cboe:
                    raw = got.get(sym)
                    if not isinstance(raw, str):
                        raise RuntimeError(f"Cboe's page gave no chain: {raw}")
                    ch = eq.parse_cboe(json.loads(raw))
                    if last_now.get(sym) == ch.now:
                        say(f"{sym}: Cboe's chain still shows {ch.now.astimezone(eq.NY):%H:%M:%S} New York, as last "
                            f"round: not saved again")
                        continue
                else:
                    ch = eq.chain_from_alpaca(api, sym)
                if sym not in divs:
                    divs[sym] = eq.project_dividends(dividend_history(sym, ch.now), ch.now)
                em = EquityMarks.build(sym, chain=ch, curve=curve, divs=divs[sym])
                signal.alarm(0)
                last_now[sym] = ch.now
                tag = f"{sym}_{ch.now:%Y-%m-%d_%H%M%S}" + ("" if m is None else f"_r{m:%H%M}")   # (the round: New York)
                eq.save_chain(os.path.join(out, f"chain_{tag}.csv"), ch, max_abs_k=1.2)
                if cboe:
                    with gzip.open(os.path.join(out, f"cboe_{tag}.json.gz"), "wt") as f:
                        f.write(raw)
                path = os.path.join(out, f"snap_{tag}.rows")
                src = "Cboe (delayed 15 minutes, through its quotes page)" if cboe else "Alpaca"
                write_rows(path, em.rows, ch.now, f"{src} {sym} options, European equivalents, tools/scorecard.py record")
                age = (dt.datetime.now(eq.UTC) - ch.now).total_seconds()
                when = (f"shows {ch.now.astimezone(eq.NY):%H:%M:%S} New York" if cboe else
                        f"newest quote {age:.0f} s old")
                say(f"{sym}: {len(ch.quotes)} quotes, {len(em.rows)} European equivalents in {len(em.expiries)} "
                    f"expiries, stock {em.carry.spot:.4g}, {when} -> {os.path.basename(path)}")
            except (Exception, TooLong) as e:           # one name's failure leaves the others
                say(f"{sym}: no snapshot ({type(e).__name__}: {e})")
            finally:
                signal.alarm(0)
    if cboe:
        pages.close()


def cmd_record(a):
    if a.stocks:
        return record_stocks(a)
    from hestonfpga import feeds
    os.makedirs(a.dir, exist_ok=True)
    for n in range(a.count):
        t0 = time.time()
        try:
            rows, now = feeds.fetch_deribit_chain(a.currency.upper())
            path = os.path.join(a.dir, f"snap_{now:%Y-%m-%d_%H%M%S}.csv")
            market.save_snapshot(path, rows, now, note=f"Deribit {a.currency.upper()} options, tools/scorecard.py record")
            say(f"{n + 1}/{a.count}: {len(rows)} options at {now:%H:%M:%S} UTC -> {os.path.basename(path)}")
        except (OSError, ValueError) as e:
            say(f"{n + 1}/{a.count}: no chain ({e})")
        if n + 1 < a.count:
            time.sleep(max(0.0, a.every * 60.0 - (time.time() - t0)))


# ---- run: the PDE engine (Heston, Bates) ---------------------------------------------------------------------------
class PdeRunner:
    def __init__(self, model, port, quick):
        from hestonfpga import calib, pde, pricing, session
        self.calib, self.pde, self.pricing = calib, pde, pricing
        self.model, self.quick = model, quick
        self.link, self.info = session.connect(port, build="bates")
        if self.info["simulated"] and port != "sim":
            sys.exit(f"no board at {port}: {self.info.get('note')} (the simulator would make the times meaningless)")
        if model == "bates" and not self.info["jump_lanes"]:
            sys.exit("Bates needs the Bates build (the jump unit): program bates_c5g.sof")
        self.where = session.describe(self.info)

    def price(self, steps, res, T, x, lam_max):
        """Calls and puts at the common strikes (units of the forward): puts from the put solve, calls by parity
        (as host/hestonfpga/pricing.py prices them).  -> (calls, puts, solves, cycles)"""
        cl = self.pde.PdeClient(self.link, grid="auto", total_steps=steps, otm=True)
        pts = [(n, float(k)) for n in range(len(T)) for k in x[n]]
        p = np.zeros(len(pts))
        solves = cycles = 0
        for s in range(0, len(pts), self.pricing.BATCH):
            part = pts[s:s + self.pricing.BATCH]
            cl.load_chain(T, [-k for _, k in part], [n for n, _ in part], lam_max=lam_max, clock=res.clock is not None)
            pp, _ = cl.solve(**res.params, clock=res.clock)
            p[s:s + len(part)] = pp
            solves += 1
            cycles += int(getattr(cl, "last_cycles", 0))
        calls, puts, i = [], [], 0
        for n in range(len(T)):
            k = np.asarray(x[n])
            put = p[i:i + len(k)] * np.exp(k)                  # per unit of strike -> per unit of the forward
            puts.append(put)
            calls.append(put + 1.0 - np.exp(k))
            i += len(k)
        return calls, puts, solves, cycles

    def run(self, rows, now, T, x):
        calib = self.calib
        cs = market.build_calib_set(rows, now, min_days=MIN_DAYS, max_days=MAX_DAYS, max_abs_x=1.0)
        cl = self.pde.PdeClient(self.link, grid="auto", total_steps=50, otm=True)
        kw = dict(max_solves=12) if self.quick else {}
        t0 = time.time()
        if self.model == "heston":
            res = calib.calibrate(cl, cs, None, model="heston", clock=True, jumps="one", **kw)
            lam_max = 0.0
        else:
            jumps = calib.jump_terms("auto", cl)
            _, res = calib.calibrate_both(cl, cs, None, clock=True, jumps=jumps, **kw)
            lam_max = calib.BOX["lam"][1]
        t_fit = time.time() - t0
        fit_cycles = int(res.solves) * int(getattr(cl, "last_cycles", 0))
        t1 = time.time()
        c1, p1, s1, cy1 = self.price(50, res, T, x, lam_max)
        t_price = time.time() - t1
        t2 = time.time()
        c2, p2, s2, cy2 = self.price(100, res, T, x, lam_max)
        t_double = time.time() - t2
        clk = float(self.info["clk_hz"])
        return dict(calls=c1, puts=p1, calls2=c2, puts2=p2, fit_s=t_fit, price_s=t_price, double_s=t_double,
                    engine_s=(fit_cycles + cy1) / clk, solves=int(res.solves) + s1,
                    params={k: (v.tolist() if hasattr(v, "tolist") else v) for k, v in res.params.items()},
                    resolution="50 time steps, doubled to 100")


# ---- run: rough Bergomi --------------------------------------------------------------------------------------------
class RbRunner:
    def __init__(self, port, quick, paths=None):
        sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
        from rbfpga import calib, chain, client, session
        self.calib, self.chain, self.client = calib, chain, client
        self.L, self.info = session.connect(port)
        if self.info["simulated"] and port != "sim":
            sys.exit(f"no rough Bergomi build at {port}: {self.info.get('note')}")
        self.quick = quick
        self.paths = paths or ((1 << 12 if quick else 1 << 14) if self.info["simulated"] else 1 << 18)
        self.where = "simulator" if self.info["simulated"] else f"board on {self.info['port']}"

    def run(self, rows, now, T, x):
        q = self.chain.build_quotes(rows, now, min_days=0.25, max_days=MAX_DAYS)
        cl = self.client.RbClient(self.L, self.info)
        t0 = time.time()
        fit = self.calib.calibrate(cl, q, npaths=self.paths, per_expiry=32, seed=SEED, lev=1.0,
                                   max_solves=12 if self.quick else 500, verbose=False, cutoff=True, jumps=True)
        t_fit = time.time() - t0
        fit_cycles = int(getattr(fit, "cycles", 0))
        segs = [nearest(q.expiries, t) for t in T]
        k_all, s_all, c_all, where = [], [], [], []
        for n, s in enumerate(segs):
            if s < 0:
                continue
            for call in (True, False):
                k_all += list(x[n]); s_all += [s] * len(x[n]); c_all += [call] * len(x[n]); where.append((n, call))

        def price(per_expiry, paths):
            sch = cl.schedule(q.expiries, per_expiry=per_expiry)
            r = cl.solve(sch, fit.params, paths, k=np.array(k_all), seg=np.array(s_all), call=np.array(c_all),
                         seed=SEED, lev=1.0)
            calls = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            puts = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            i = 0
            for n, call in where:                     # the engine's prices are per unit of the strike
                v = np.asarray(r.price[i:i + len(x[n])], dtype=float) * np.exp(np.asarray(x[n]))
                (calls if call else puts)[n][:] = v
                i += len(x[n])
            return calls, puts, int(getattr(r, "cycles", 0))

        t1 = time.time()
        c1, p1, cy1 = price(32, self.paths)
        t_price = time.time() - t1
        t2 = time.time()
        c2, p2, _ = price(64, 2 * self.paths)
        t_double = time.time() - t2
        clk = float(self.info["clk_hz"])
        par = fit.params
        return dict(calls=c1, puts=p1, calls2=c2, puts2=p2, fit_s=t_fit, price_s=t_price, double_s=t_double,
                    engine_s=(fit_cycles + cy1) / clk, solves=int(getattr(fit, "solves", 0)) + 1,
                    params={f.name: (getattr(par, f.name).tolist() if hasattr(getattr(par, f.name), "tolist")
                                     else getattr(par, f.name)) for f in dataclasses.fields(par)},
                    resolution=f"32 steps per expiry and {self.paths} paths, doubled to 64 and {2 * self.paths}")


# ---- run: LSV ------------------------------------------------------------------------------------------------------
LSV_CAP = 1.0 - 1e-6


def lsv_capped(puts) -> int:
    """LSV's engine gives its prices as fractions of the forward below 1 (32 bits): a put worth the forward or more
    comes out at 1, short of its value, at strikes below 2F too (a volatile stock's far expiries).  Every put at the
    cap is left out (nan), whatever its strike, and counted."""
    n = 0
    for v in puts:
        bad = np.asarray(v) >= LSV_CAP
        n += int(bad.sum())
        v[bad] = np.nan
    return n


class LsvRunner:
    def __init__(self, port, quick):
        sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
        sys.path.insert(0, os.path.join(ROOT, "lsv", "model"))
        import export_surface
        import lsv_float as lf
        import smiles
        from lsvfpga import calib, session
        from lsvfpga import equity_marks as em
        from lsvfpga import program as pg
        from lsvfpga.calib import fit_heston
        from lsvfpga.chain import price_surface
        from lsvfpga.client import LsvClient
        self.export_surface, self.lf, self.smiles = export_surface, lf, smiles
        self.calib, self.em, self.pg = calib, em, pg
        self.fit_heston, self.price_surface = fit_heston, price_surface
        L, self.info = session.connect(port)
        if self.info["simulated"] and port != "sim":
            sys.exit(f"no LSV build at {port}: {self.info.get('note')}")
        self.cl = LsvClient(L, self.info)
        self.quick = quick
        self.where = "simulator" if self.info["simulated"] else f"board on {self.info['port']}"

    def run(self, rows, now, T, x, stock=False):
        """As the project runs LSV: a crypto chain with the crypto settings (lsvfpga/calib.py BOX and START, the fine
        and coarse marches of lsv_float); a stock's as the desk's equity marks do (equity_marks.py: the variance
        scaled into the v grid, EQUITY_BOX and EQUITY_START, every expiry on one fine march of 300 steps, and a
        march the engine reports saturated priced again with twice the steps up to 1200, then the stochastic part
        refitted within EQUITY_BOX_NARROW and the steps started over).  The engine's flags and the steps tried
        are kept: score counts a march saturated at every setting as failed, and gives no error bar where the run
        at doubled settings saturated."""
        lf, smiles, calib, em, pg = self.lf, self.smiles, self.calib, self.em, self.pg
        t0 = time.time()
        surf = self.export_surface.from_rows(rows, now, f"snapshot {now:%Y-%m-%d %H:%M:%S}", verbose=False)
        t_surf = time.time() - t0
        kw = dict(max_nfev=2) if self.quick else {}
        if stock:
            fit_kw = dict(scale=calib.variance_scale(surf), box=calib.EQUITY_BOX, start_box=calib.EQUITY_START)
            fine0, coarse, cut = em.FINE_STEPS, None, em.CUT_DAYS
        else:
            fit_kw = {}
            fine0, coarse, cut = lf.FINE_STEPS, lf.COARSE_STEPS, None
        t1 = time.time()
        sv, fi = self.fit_heston(self.cl, surf, start=None, **fit_kw, **kw)
        t_fit = t_surf + (time.time() - t1)
        ns = [nearest(surf.T, t) for t in T]
        quotes = [smiles.Quote(int(ns[n]), float(k), call, float("nan"), float("nan"))
                  for n in range(len(T)) if ns[n] >= 0 for call in (True, False) for k in x[n]]
        s2 = dataclasses.replace(surf, quotes=quotes)

        def price(fine, crs):
            res = self.price_surface(self.cl, s2, sv, fine_steps=fine, coarse_steps=crs, cut_days=cut)
            calls = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            puts = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            for n in range(len(T)):
                if ns[n] < 0:
                    continue
                k, c, pr = np.asarray(res.k[ns[n]]), np.asarray(res.call[ns[n]], bool), np.asarray(res.price[ns[n]])
                calls[n][:] = pr[c][:len(x[n])]
                puts[n][:] = pr[~c][:len(x[n])]
            status = 0
            for r in res.runs:
                status |= r.status
            flags = sorted({f for r in res.runs for f in r.flags.split(", ") if f != "none"})
            return calls, puts, sum(r.cycles for r in res.runs), len(res.runs), status, flags

        fine, narrowed, attempts, t_price, cycles, marches = fine0, False, [], 0.0, 0, 0
        while True:
            t1 = time.time()
            c1, p1, cy1, m1, st1, fl1 = price(fine, coarse)
            t_price += time.time() - t1
            cycles, marches = cycles + cy1, marches + m1
            sat = bool(st1 & pg.ST_SAT)
            attempts.append(f"{fine} steps" + (", saturated" if sat else ""))
            if not (stock and sat):
                break
            if 2 * fine <= em.MAX_FINE_STEPS:
                fine *= 2
            elif not narrowed:
                narrowed = True
                attempts.append("refitted within the narrow box")
                t1 = time.time()
                sv, fi = self.fit_heston(self.cl, surf, start=None, **dict(fit_kw, box=calib.EQUITY_BOX_NARROW), **kw)
                t_fit += time.time() - t1
                fine = fine0
            else:
                break
        t2 = time.time()
        try:
            c2, p2, _, _, st2, fl2 = price(2 * fine, None if coarse is None else 2 * coarse)
        except Exception as e:                          # (past what the engine's program holds)
            c2 = [np.full(len(v), np.nan) for v in c1]
            p2 = [np.full(len(v), np.nan) for v in p1]
            fl2 = [f"double resolution not run: {type(e).__name__}: {e}"]
        t_double = time.time() - t2
        lost = lsv_capped(p1)
        lsv_capped(p2)
        clk = float(self.info["clk_hz"])
        fit_cycles = int(fi.get("cycles", 0)) if isinstance(fi, dict) else 0
        steps = f"{fine} fine steps, every expiry on the fine march" if stock else f"{fine} and {coarse} steps (fine and coarse marches)"
        return dict(calls=c1, puts=p1, calls2=c2, puts2=p2, fit_s=t_fit, price_s=t_price, double_s=t_double,
                    surface_s=t_surf, engine_s=(fit_cycles + cycles) / clk, unrepresentable=lost,
                    solves=(int(fi.get("marches", 0)) if isinstance(fi, dict) else 0) + marches,
                    params=dict(kappa=sv.kappa, theta=sv.theta, xi=sv.xi, rho=sv.rho, v0=sv.v0),
                    settings="stock (equity_marks.py)" if stock else "crypto", attempts=attempts,
                    flags=fl1, flags_double=fl2, resolution=f"{steps}, doubled")


def cmd_run(a):
    if a.model in ("heston", "bates"):
        runner = PdeRunner(a.model, a.port, a.quick)
    elif a.model == "rb":
        runner = RbRunner(a.port, a.quick, a.paths)
    else:
        runner = LsvRunner(a.port, a.quick)
    say(f"{a.model}: {runner.where}")
    for path in snapshots(a.dir):
        out = os.path.splitext(path)[0] + f".{a.model}.json"
        if os.path.exists(out) and not a.again:
            continue
        rows, now = read_any(path)
        T, F, x = common(rows, now, X_STEP * (5 if a.quick else 1))
        rec = dict(snapshot=os.path.basename(path), model=a.model, now=now.isoformat(), where=runner.where,
                   T=T.tolist(), F=F.tolist(), k=[v.tolist() for v in x])
        try:
            r = runner.run(rows, now, T, x, **(dict(stock=path.endswith(".rows")) if a.model == "lsv" else {}))
            for key in ("calls", "puts", "calls2", "puts2"):
                r[key] = [np.asarray(v, dtype=float).tolist() for v in r[key]]
            rec.update(r)
            say(f"{os.path.basename(path)}: {a.model} fitted in {r['fit_s']:.1f} s, priced in {r['price_s']:.1f} s "
                f"(double resolution {r['double_s']:.1f} s)" + (f"; {', '.join(r['attempts'])}" if len(r.get("attempts", [])) > 1 else "")
                + (f"; engine: {', '.join(r['flags'])}" if r.get("flags") else ""))
        except Exception as e:                     # recorded, so that the score shows the failure
            rec["error"] = f"{type(e).__name__}: {e}"
            say(f"{os.path.basename(path)}: {a.model} FAILED: {rec['error']}")
        with open(out, "w") as f:
            json.dump(rec, f, allow_nan=True)


# ---- score ---------------------------------------------------------------------------------------------------------
def merged(calls, puts, both) -> "rfree.ChainChecks":
    """One set of checks from the calls' chain, the puts' chain and parity from the chain of both."""
    out = rfree.ChainChecks(tol=calls.tol, expiries=calls.expiries, quotes=calls.quotes + puts.quotes)
    for n, _ in rfree.NAMES:
        if n == "parity":
            out.parity = both.parity
            continue
        a, b = getattr(calls, n), getattr(puts, n)
        w = rfree.Worst(worst=max(a.worst, b.worst), count=a.count + b.count, checked=a.checked + b.checked)
        w.where = (f"calls, {a.where}" if a.worst >= b.worst else f"puts, {b.where}") if w.worst > 0 else ""
        setattr(out, n, w)
    return out


def failure(rec) -> str:
    """Why a result is not scored, or "": the run failed, or LSV's march saturated at every setting tried (its
    prices are then the engine's limits, not the model's; equity_marks.py rejects them too)."""
    if "error" in rec:
        return rec["error"]
    att = rec.get("attempts") or []
    if rec.get("model") == "lsv" and att and att[-1].endswith("saturated"):
        return "the engine saturated at every setting tried: " + ", ".join(a.replace(", saturated", "") for a in att)
    return ""


def score_one(rec) -> dict:
    """The four metrics of one model on one snapshot."""
    T = rec["T"]
    k = [np.asarray(v, dtype=float) for v in rec["k"]]
    calls = [np.asarray(v, dtype=float) for v in rec["calls"]]
    puts = [np.asarray(v, dtype=float) for v in rec["puts"]]
    calls2 = [np.asarray(v, dtype=float) for v in rec["calls2"]]
    puts2 = [np.asarray(v, dtype=float) for v in rec["puts2"]]
    left_out = rec.get("unrepresentable", 0)
    if rec.get("model") == "lsv":                         # every put at the engine's cap (the runs before this rule
        left_out += lsv_capped(puts)                      # left out only those past 2F)
        lsv_capped(puts2)
    # 1 no arbitrage: the calls and the puts each checked as a chain of their own (bounds, call spreads, butterflies,
    # calendar), then put-call parity at every strike priced both ways (a chain of both together has each strike
    # twice, which leaves no butterfly of three different strikes to check)
    arb = merged(rfree.chain(T, k, calls, [np.ones(len(kk), bool) for kk in k], tol=TOL),
                 rfree.chain(T, k, puts, [np.zeros(len(kk), bool) for kk in k], tol=TOL),
                 rfree.chain(T, [np.concatenate([kk, kk]) for kk in k], [np.concatenate([c, p]) for c, p in zip(calls, puts)],
                             [np.concatenate([np.ones(len(kk), bool), np.zeros(len(kk), bool)]) for kk in k], tol=TOL))
    # 2 error bars: the double resolution's prices against the normal ones; none where LSV's run at doubled settings
    # saturated (its prices there are the engine's limits, not the model's)
    notes = []
    if "datapath saturated" in (rec.get("flags_double") or []):
        gap = np.array([])
        notes.append("the run at doubled settings saturated: no error bar")
    else:
        gap = np.concatenate([np.abs(b - a) for a, b in zip(calls + puts, calls2 + puts2)])
        gap = gap[np.isfinite(gap)]
    # 4 distribution, per expiry, from the calls
    below, above, mean = [], [], []
    for kk, c in zip(k, calls):
        m = np.isfinite(c)
        if m.sum() < 3:
            continue
        K, cc = np.exp(kk[m]), c[m]
        s_lo = (cc[1] - cc[0]) / (K[1] - K[0])            # dC/dK at the lowest strikes: -P(above)
        s_hi = (cc[-1] - cc[-2]) / (K[-1] - K[-2])
        q = min(max(1.0 + s_lo, 0.0), 1.0)                # the probability below the lowest strike
        below.append(1.0 + s_lo)
        above.append(-s_hi)
        lo, hi = cc[0] + K[0] * (1.0 - q), cc[0] + K[0]   # the mean lies in [lo, hi]
        mean.append(0.0 if lo <= 1.0 <= hi else min(abs(1.0 - lo), abs(1.0 - hi)))
    return dict(arb=arb.as_dict(), arb_clean=arb.clean(), checked=arb.quotes, left_out=left_out, notes=notes,
                gap_max=float(gap.max()) if gap.size else float("nan"),
                gap_median=float(np.median(gap)) if gap.size else float("nan"),
                fit_s=rec["fit_s"], price_s=rec["price_s"], engine_s=rec.get("engine_s", float("nan")),
                below_max=float(np.max(np.abs(below))) if below else float("nan"),
                above_max=float(np.max(np.abs(above))) if above else float("nan"),
                mean_max=float(np.max(mean)) if mean else float("nan"))


def cmd_score(a):
    recs = {}
    for path in sorted(glob.glob(os.path.join(a.dir, "snap_*.*.json"))):
        with open(path) as f:
            rec = json.load(f)
        recs.setdefault(rec["model"], []).append(rec)
    out = {}
    for model in MODELS:
        rows = []
        for rec in recs.get(model, []):
            why = failure(rec)
            if why:
                rows.append(dict(snapshot=rec["snapshot"], error=why))
                continue
            s = score_one(rec)
            s["snapshot"] = rec["snapshot"]
            rows.append(s)
        out[model] = rows
    with open(os.path.join(a.dir, "scorecard.json"), "w") as f:
        json.dump(out, f, indent=1, allow_nan=True)

    def worst(rows, key):
        v = [r[key] for r in rows if key in r and np.isfinite(r[key])]
        return max(v) if v else float("nan")

    def med(rows, key):
        v = [r[key] for r in rows if key in r and np.isfinite(r[key])]
        return float(np.median(v)) if v else float("nan")

    names = dict(heston="Heston", bates="Bates", rb="rough Bergomi", lsv="LSV")
    print(f"{'model':14s} {'snapshots':>9s} {'failed':>6s} | {'arbitrage: worst':>16s} {'count':>6s} | "
          f"{'error bar: max':>14s} {'median':>9s} | {'fit s':>7s} {'price s':>7s} | {'P below':>8s} {'P above':>8s} "
          f"{'mean':>8s}")
    for model in MODELS:
        rows = out[model]
        ok = [r for r in rows if "error" not in r]
        aw = max([max(v["worst"] for v in r["arb"].values()) for r in ok], default=float("nan"))
        ac = sum(sum(v["count"] for v in r["arb"].values()) for r in ok)
        print(f"{names[model]:14s} {len(rows):9d} {len(rows) - len(ok):6d} | {aw:16.2e} {ac:6d} | "
              f"{worst(ok, 'gap_max'):14.2e} {med(ok, 'gap_median'):9.1e} | {med(ok, 'fit_s'):7.1f} "
              f"{med(ok, 'price_s'):7.1f} | {worst(ok, 'below_max'):8.1e} {worst(ok, 'above_max'):8.1e} "
              f"{worst(ok, 'mean_max'):8.1e}")
    print(f"\nall in units of the forward but the seconds (medians over the snapshots; worst: over every snapshot); "
          f"{os.path.join(a.dir, 'scorecard.json')} has each snapshot's")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--currency", default="BTC")
    r.add_argument("--stocks", default="", help="US stocks' chains instead, comma separated")
    r.add_argument("--source", choices=("alpaca", "cboe"), default="alpaca",
                   help="with --stocks: Alpaca's quotes, or Cboe's delayed chain through its quotes page")
    r.add_argument("--dir15", default="", help="with --stocks --at: the rounds on a quarter hour saved here instead")
    r.add_argument("--limit", type=float, default=120.0, help="with --stocks: seconds a name may take in a round")
    r.add_argument("--at", default="now", help="with --stocks: New York times, comma separated (HH:MM), or now")
    r.add_argument("--day", default="", help="with --stocks --at: the New York date of those times (default today)")
    r.add_argument("--every", type=float, default=15.0, help="minutes between snapshots")
    r.add_argument("--count", type=int, default=8)
    r.add_argument("--dir", required=True)
    u = sub.add_parser("run")
    u.add_argument("model", choices=MODELS)
    u.add_argument("--dir", required=True)
    u.add_argument("--port", default="auto")
    u.add_argument("--again", action="store_true", help="run snapshots that already have this model's file too")
    u.add_argument("--quick", action="store_true", help="a few solves and coarse strikes: to try the tool out")
    u.add_argument("--paths", type=int, default=None,
                   help="rough Bergomi's paths per solve: the board's 262144 by default, 16384 on the simulator "
                        "(fast to try); --port sim --paths 262144 gives the board's results bit for bit")
    s = sub.add_parser("score")
    s.add_argument("--dir", required=True)
    a = ap.parse_args()
    dict(record=cmd_record, run=cmd_run, score=cmd_score)[a.cmd](a)


if __name__ == "__main__":
    main()
