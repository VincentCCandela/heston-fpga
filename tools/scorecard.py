#!/usr/bin/env python3
"""The four models on the same live snapshots, judged by reference-free metrics alone: nothing is set against the
market, Black-Scholes or another model, and every metric is computed the same way for every model.

    python3 -s tools/scorecard.py record --currency BTC --every 15 --count 8 --dir runs/btc_2026-11-26
    python3 -s tools/scorecard.py run heston --dir runs/btc_2026-11-26 --port auto    # the Bates build
    python3 -s tools/scorecard.py run bates  --dir runs/btc_2026-11-26 --port auto    # the Bates build
    python3 -s tools/scorecard.py run rb     --dir runs/btc_2026-11-26 --port auto    # the rough Bergomi build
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
    return sorted(glob.glob(os.path.join(d, "snap_*.csv")))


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
def cmd_record(a):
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
    def __init__(self, port, quick):
        sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
        from rbfpga import calib, chain, client, session
        self.calib, self.chain, self.client = calib, chain, client
        self.L, self.info = session.connect(port)
        if self.info["simulated"] and port != "sim":
            sys.exit(f"no rough Bergomi build at {port}: {self.info.get('note')}")
        self.quick = quick
        self.paths = (1 << 12 if quick else 1 << 14) if self.info["simulated"] else 1 << 18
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
class LsvRunner:
    def __init__(self, port, quick):
        sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
        sys.path.insert(0, os.path.join(ROOT, "lsv", "model"))
        import export_surface
        import lsv_float as lf
        import smiles
        from lsvfpga import session
        from lsvfpga.calib import fit_heston
        from lsvfpga.chain import price_surface
        from lsvfpga.client import LsvClient
        self.export_surface, self.lf, self.smiles = export_surface, lf, smiles
        self.fit_heston, self.price_surface = fit_heston, price_surface
        L, self.info = session.connect(port)
        if self.info["simulated"] and port != "sim":
            sys.exit(f"no LSV build at {port}: {self.info.get('note')}")
        self.cl = LsvClient(L, self.info)
        self.quick = quick
        self.where = "simulator" if self.info["simulated"] else f"board on {self.info['port']}"

    def run(self, rows, now, T, x):
        lf, smiles = self.lf, self.smiles
        t0 = time.time()
        surf = self.export_surface.from_rows(rows, now, f"snapshot {now:%Y-%m-%d %H:%M:%S}", verbose=False)
        t_surf = time.time() - t0
        kw = dict(max_nfev=2) if self.quick else {}
        sv, fi = self.fit_heston(self.cl, surf, start=None, **kw)
        t_fit = time.time() - t0
        ns = [nearest(surf.T, t) for t in T]
        quotes = [smiles.Quote(int(ns[n]), float(k), call, float("nan"), float("nan"))
                  for n in range(len(T)) if ns[n] >= 0 for call in (True, False) for k in x[n]]
        s2 = dataclasses.replace(surf, quotes=quotes)

        def price(fine, coarse):
            res = self.price_surface(self.cl, s2, sv, fine_steps=fine, coarse_steps=coarse)
            calls = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            puts = [np.full(len(x[n]), np.nan) for n in range(len(T))]
            for n in range(len(T)):
                if ns[n] < 0:
                    continue
                k, c, pr = np.asarray(res.k[ns[n]]), np.asarray(res.call[ns[n]], bool), np.asarray(res.price[ns[n]])
                calls[n][:] = pr[c][:len(x[n])]
                puts[n][:] = pr[~c][:len(x[n])]
            return calls, puts, sum(r.cycles for r in res.runs), len(res.runs)

        def unrepresentable(puts):
            """The engine's prices are fractions of the forward below 1 (32 bits): a put worth more than the forward
            (K > 2F) comes out at 1, short of its exercise value.  Left out (nan), and counted."""
            n = 0
            for v, kk in zip(puts, x):
                bad = (np.asarray(kk) > math.log(2.0)) & (v >= 1.0 - 1e-6)
                n += int(bad.sum())
                v[bad] = np.nan
            return n

        t1 = time.time()
        c1, p1, cy1, m1 = price(lf.FINE_STEPS, lf.COARSE_STEPS)
        t_price = time.time() - t1
        t2 = time.time()
        c2, p2, _, _ = price(2 * lf.FINE_STEPS, 2 * lf.COARSE_STEPS)
        t_double = time.time() - t2
        lost = unrepresentable(p1)
        unrepresentable(p2)
        clk = float(self.info["clk_hz"])
        fit_cycles = int(fi.get("cycles", 0)) if isinstance(fi, dict) else 0
        return dict(calls=c1, puts=p1, calls2=c2, puts2=p2, fit_s=t_fit, price_s=t_price, double_s=t_double,
                    surface_s=t_surf, engine_s=(fit_cycles + cy1) / clk, unrepresentable=lost,
                    solves=(int(fi.get("marches", 0)) if isinstance(fi, dict) else 0) + m1,
                    params=dict(kappa=sv.kappa, theta=sv.theta, xi=sv.xi, rho=sv.rho, v0=sv.v0),
                    resolution=f"{lf.FINE_STEPS} and {lf.COARSE_STEPS} steps (fine and coarse marches), doubled")


def cmd_run(a):
    if a.model in ("heston", "bates"):
        runner = PdeRunner(a.model, a.port, a.quick)
    elif a.model == "rb":
        runner = RbRunner(a.port, a.quick)
    else:
        runner = LsvRunner(a.port, a.quick)
    say(f"{a.model}: {runner.where}")
    for path in snapshots(a.dir):
        out = path[:-4] + f".{a.model}.json"
        if os.path.exists(out) and not a.again:
            continue
        rows, now = market.read_snapshot(path)
        T, F, x = common(rows, now, X_STEP * (5 if a.quick else 1))
        rec = dict(snapshot=os.path.basename(path), model=a.model, now=now.isoformat(), where=runner.where,
                   T=T.tolist(), F=F.tolist(), k=[v.tolist() for v in x])
        try:
            r = runner.run(rows, now, T, x)
            for key in ("calls", "puts", "calls2", "puts2"):
                r[key] = [np.asarray(v, dtype=float).tolist() for v in r[key]]
            rec.update(r)
            say(f"{os.path.basename(path)}: {a.model} fitted in {r['fit_s']:.1f} s, priced in {r['price_s']:.1f} s "
                f"(double resolution {r['double_s']:.1f} s)")
        except Exception as e:                     # recorded, so that the score shows the failure
            rec["error"] = f"{type(e).__name__}: {e}"
            say(f"{os.path.basename(path)}: {a.model} FAILED: {rec['error']}")
        with open(out, "w") as f:
            json.dump(rec, f, allow_nan=True)


# ---- score ---------------------------------------------------------------------------------------------------------
def score_one(rec) -> dict:
    """The four metrics of one model on one snapshot."""
    T = rec["T"]
    k = [np.asarray(v, dtype=float) for v in rec["k"]]
    calls = [np.asarray(v, dtype=float) for v in rec["calls"]]
    puts = [np.asarray(v, dtype=float) for v in rec["puts"]]
    # 1 no arbitrage: calls and puts at every common strike
    arb = rfree.chain(T, [np.concatenate([kk, kk]) for kk in k], [np.concatenate([c, p]) for c, p in zip(calls, puts)],
                      [np.concatenate([np.ones(len(kk), bool), np.zeros(len(kk), bool)]) for kk in k], tol=TOL)
    # 2 error bars: the double resolution's prices against the normal ones
    gap = np.concatenate([np.abs(np.asarray(b, float) - a) for a, b in zip(calls + puts, rec["calls2"] + rec["puts2"])])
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
    return dict(arb=arb.as_dict(), arb_clean=arb.clean(), checked=arb.quotes,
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
            if "error" in rec:
                rows.append(dict(snapshot=rec["snapshot"], error=rec["error"]))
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
    r.add_argument("--every", type=float, default=15.0, help="minutes between snapshots")
    r.add_argument("--count", type=int, default=8)
    r.add_argument("--dir", required=True)
    u = sub.add_parser("run")
    u.add_argument("model", choices=MODELS)
    u.add_argument("--dir", required=True)
    u.add_argument("--port", default="auto")
    u.add_argument("--again", action="store_true", help="run snapshots that already have this model's file too")
    u.add_argument("--quick", action="store_true", help="a few solves and coarse strikes: to try the tool out")
    s = sub.add_parser("score")
    s.add_argument("--dir", required=True)
    a = ap.parse_args()
    dict(record=cmd_record, run=cmd_run, score=cmd_score)[a.cmd](a)


if __name__ == "__main__":
    main()
