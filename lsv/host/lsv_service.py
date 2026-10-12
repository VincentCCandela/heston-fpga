#!/usr/bin/env python3
"""The LSV engine as a desk service: the option chains fetched, marked and priced every few minutes, everything
kept, the latest results where the desk's systems read them, problems raised.

    python3 tools/spread.py -- python3 -s lsv/host/lsv_service.py --cur BTC,ETH --every 5 --dir ~/lsv_runs \\
        --http 8765 --program
    (lsv/host/lsv_service.service runs it under systemd)

Each cycle, for each currency:
    fetch      the chain from Deribit (one public request)
    surface    the desk surface fitted to it (host/hestonfpga/surface.py, on the computer)
    heston     the stochastic part on the engine (lsvfpga/calib.py update_heston): held while it fits (policy
               --heston-policy hold: replaced by a refit only when that fits --heston-threshold vol points better,
               or at the first cycle after --heston-refit-at UTC), or refitted every cycle (refit); kept in
               <dir>/<CUR>_heston.json across restarts
    price      the LSV marches on the engine (the expiries under half a day on one of their own): every quote's
               model vol, the engine's status flags
    products   (--products-every N cycles) the reference barrier options (REFERENCE) priced on the engine and
               checked (lsvfpga/checks.py sanity: static bounds, the control variate's size, unexplained moves);
               every --deep-every cycles, in another process, the first of them recomputed with float64's marches
               (the engine to 2e-5) and with a Monte Carlo of the model (lsvfpga/checks.py deep_check)
    keep       <dir>/<date>/<CUR>/<HHMM>_chain.csv, _surface.json and _quotes.csv;
               <dir>/<CUR>_cycles.csv: one line a cycle
    publish    <dir>/latest_<CUR>.json, replaced in one step (never half-written); <dir>/health.json;
               with --http PORT the same at http://127.0.0.1:PORT/latest/<CUR> and /health
    check      the rules below; a problem goes to the log, health.json and, with --alert-cmd, to a command

Rules (level: alert or warn):
    alert  the chain could not be fetched twice in a row; the surface or a fit failed; the engine reported a
           saturated datum or product, a clamped table word or a saturated price; the marks are off
           (rms above --max-rms vol points over the two-sided quotes, or --max-gap more quotes outside their
           spread than the desk surface leaves); the board does not answer, or runs another bitstream (--program loads ours)
    warn   the leverage reached its bounds in a row with mass; the chain is older than --stale minutes; a cycle
           took longer than its period; a product check's warning; an expiry within hours left unpriced (its march
           would need steps shorter than the engine's: the desk surface's marks only)
    alert  (products) a price outside its static bounds; the engine's marches not float64's; a Monte Carlo far off
    note   the stochastic part was refitted (why, and by how much it fits better)

A failed currency does not stop the others or the next cycle.  The board is reconnected after a link error.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import http.server
import io
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import program as pg, session  # noqa: E402
from lsvfpga import checks, products as prd  # noqa: E402
from lsvfpga.calib import HOLD_THRESHOLD, POLICIES, REFIT_AT, HestonState, update_heston  # noqa: E402
from lsvfpga.chain import price_surface  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from hestonfpga import feeds, market  # noqa: E402

import export_surface  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402

LSV = os.path.normpath(os.path.join(HERE, ".."))
SOF = os.path.join(LSV, "quartus", "output_files", "lsv_c5g.sof")

# the reference products every cycle prices and checks (levels and strikes relative to the spot)
REFERENCE = [
    ("28 d down-and-out put 0.90", prd.BarrierOption(T=28 / 365.0, lo=0.90, strikes=[1.0], calls=[False])),
    ("28 d up-and-out call 1.10", prd.BarrierOption(T=28 / 365.0, hi=1.10, strikes=[1.0], calls=[True])),
    ("7 d double no-touch 0.95 / 1.05, daily", prd.BarrierOption(T=7 / 365.0, lo=0.95, hi=1.05, strikes=[1.0],
                                                                 calls=[True], monitor="daily")),
]


CYCLES_HEADER = ("started_utc,snapshot_utc,quotes,expiries,fetch_s,surface_s,heston_s,price_s,products_s,cycle_s,"
                 "kappa,theta,xi,rho,v0,heston_action,heston_held_rms,heston_refit_rms,median,rms,max,inside,"
                 "desk_inside,status,problems")
PRODUCTS_HEADER = ("snapshot_utc,product,spot,forward,vanilla,knock_out,knock_in,no_touch,no_touch_at_steps,"
                   "heston,marches,seconds")


def _deep(surf, sv, opt, steps, s):
    """In the deep check's process."""
    return checks.deep_check_job(surf, sv, opt, steps, s)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def write_atomic(path: str, text: str):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


class Service:
    def __init__(self, a):
        self.a = a
        self.dir = os.path.expanduser(a.dir)
        os.makedirs(self.dir, exist_ok=True)
        self.curs = [c.strip().upper() for c in a.cur.split(",") if c.strip()]
        self.L = None
        self.info = None
        self.cl = None
        self.hstate = {c: HestonState.load(self.state_path(c)) for c in self.curs}   # the held stochastic part
        self.prod_prev = {c: {} for c in self.curs}     # the last check of every reference product
        self.deep = {c: None for c in self.curs}        # a running deep check (a future)
        self.pool = None
        self.fails = {c: 0 for c in self.curs}          # fetches failed in a row
        self.cycle = 0
        self.health = dict(updated=None, currencies={}, board={})

    def state_path(self, cur: str) -> str:
        return os.path.join(self.dir, f"{cur}_heston.json")

    # ---- logging and alerts ---------------------------------------------------------------------------------
    def log(self, msg: str):
        line = f"{utcnow():%Y-%m-%d %H:%M:%S} UTC  {msg}"
        print(line, flush=True)
        with open(os.path.join(self.dir, "service.log"), "a") as f:
            f.write(line + "\n")

    def raise_(self, level: str, cur: str, msg: str, problems: list):
        problems.append(dict(level=level, message=msg))
        self.log(f"{level.upper()} {cur}: {msg}")
        if level == "alert" and self.a.alert_cmd:
            try:
                subprocess.run(self.a.alert_cmd.replace("{msg}", f"LSV {cur}: {msg}"), shell=True, timeout=30)
            except Exception as e:                     # an alert that cannot be sent must not stop the service
                self.log(f"the alert command failed: {e}")

    # ---- the board -----------------------------------------------------------------------------------------
    def connect(self) -> bool:
        try:
            self.L, self.info = session.connect(self.a.port)
        except IOError as e:
            if self.a.program and ("another bitstream" in str(e) or "no answer" in str(e)):
                self.log(f"the board: {e}; loading {os.path.relpath(SOF)}")
                if self.program_board():
                    try:
                        self.L, self.info = session.connect(self.a.port)
                    except IOError as e2:
                        self.log(f"the board does not answer after programming: {e2}")
                        self.L = None
            else:
                self.log(f"the board: {e}")
                self.L = None
        if self.L is None:
            self.health["board"] = dict(ok=False, port=self.a.port)
            return False
        if self.info.get("simulated") and self.a.port != "sim":
            self.log(f"no board ({self.info['note']}): the simulator would take minutes a chain; retrying later")
            self.L = None
            self.health["board"] = dict(ok=False, port=self.a.port, note=self.info["note"])
            return False
        self.cl = LsvClient(self.L, self.info)
        self.health["board"] = dict(ok=True, port=self.info.get("port"), id=hex(self.info["id"]),
                                    clk_hz=self.info["clk_hz"], simulated=bool(self.info.get("simulated")))
        self.log(f"the board: {self.info.get('port') or 'simulator'}, ID {self.info['id']:#010x}")
        return True

    def program_board(self) -> bool:
        pgm = shutil.which("quartus_pgm") or os.path.expanduser("~/intelFPGA_lite/24.1std/quartus/bin/quartus_pgm")
        if not os.path.exists(SOF) or not os.path.exists(pgm):
            self.log(f"cannot program: {SOF if not os.path.exists(SOF) else pgm} is missing")
            return False
        r = subprocess.run([pgm, "-c", "1", "-m", "jtag", "-o", f"p;{SOF}"], capture_output=True, text=True)
        ok = r.returncode == 0
        self.log("programmed the LSV bitstream" if ok else f"programming failed: {r.stdout[-300:]}")
        time.sleep(1.0)
        return ok

    # ---- one currency ------------------------------------------------------------------------------------
    def one(self, cur: str):
        a = self.a
        problems: list = []
        t0 = time.time()
        rec = dict(currency=cur, cycle=self.cycle, started_utc=utcnow().isoformat(timespec="seconds"))
        try:
            rows, now = feeds.fetch_deribit_chain(cur)
        except (OSError, ValueError) as e:
            self.fails[cur] += 1
            self.raise_("alert" if self.fails[cur] >= 2 else "warn", cur, f"could not fetch the chain: {e}", problems)
            return self.finish(cur, rec, problems)
        self.fails[cur] = 0
        rec["snapshot_utc"] = now.isoformat(timespec="seconds")
        age = (utcnow() - now).total_seconds() / 60.0
        if age > a.stale:
            self.raise_("warn", cur, f"the chain is {age:.0f} minutes old", problems)
        day = os.path.join(self.dir, f"{now:%Y-%m-%d}", cur)
        os.makedirs(day, exist_ok=True)
        stem = os.path.join(day, f"{now:%H%M}")
        market.save_snapshot(stem + "_chain.csv", rows, now, note=f"Deribit {cur} options, lsv_service")
        t1 = time.time()
        try:
            surf = export_surface.from_rows(rows, now, f"Deribit {cur} {now:%Y-%m-%d %H:%M}", verbose=False)
        except Exception as e:
            self.raise_("alert", cur, f"the surface fit failed: {e!r}", problems)
            return self.finish(cur, rec, problems)
        smiles.dump(surf, stem + "_surface.json")
        t2 = time.time()
        rec.update(expiries=len(surf.T), quotes=len(surf.quotes), fetch_s=round(t1 - t0, 2), surface_s=round(t2 - t1, 2))
        if self.cl is None and not self.connect():
            self.raise_("alert", cur, "the board does not answer", problems)
            return self.finish(cur, rec, problems)
        st = self.hstate[cur]
        action = "held"
        try:
            if st is None or self.cycle % max(a.refit_every, 1) == 0:
                st, fi = update_heston(self.cl, surf, st, policy=a.heston_policy, threshold=a.heston_threshold,
                                       refit_at=a.heston_refit_at)
                action = fi["action"]
                rec.update(heston_marches=fi["marches"], heston_s=round(fi["wall"], 2), heston_rms=round(st.rms, 3),
                           heston_action=action, heston_held_rms=None if fi["held_rms"] is None else
                           round(fi["held_rms"], 3), heston_refit_rms=round(fi["refit_rms"], 3))
                if action != "held":
                    st.save(self.state_path(cur))
                    if action == "refit":
                        self.raise_("note", cur, f"the stochastic part was refitted: {st.reason}", problems)
                self.hstate[cur] = st
            sv = st.params
            rec.update(heston=dict(kappa=sv.kappa, theta=sv.theta, xi=sv.xi, rho=sv.rho, v0=sv.v0),
                       heston_fitted_utc=st.fitted_utc, heston_reason=st.reason)
            t3 = time.time()
            res = price_surface(self.cl, surf, sv)
            rec["price_s"] = round(time.time() - t3, 2)
        except (IOError, OSError, TimeoutError) as e:
            self.raise_("alert", cur, f"the board: {e}; reconnecting", problems)
            self.cl = None
            return self.finish(cur, rec, problems)
        except Exception as e:
            self.raise_("alert", cur, f"the Heston fit or the pricing failed: {e!r}", problems)
            return self.finish(cur, rec, problems)
        med, rms_all, mx_all, ins, dins, n = res.stats()
        _, rms, mx, _, _, n2 = res.stats(two_sided=True)       # the alert: where there is a market
        status = 0
        for r in res.runs:
            status |= r.status
        rec.update(marks=dict(median=round(med, 4), rms=round(rms, 4), max=round(mx, 3), inside=ins,
                              desk_inside=dins, quotes=n, two_sided=n2, rms_all=round(rms_all, 4),
                              max_all=round(mx_all, 3)),
                   engine=dict(status=status, flags=[r.flags for r in res.runs], clocks=sum(r.cycles for r in res.runs),
                               link_s=round(sum(r.seconds for r in res.runs), 3), resent=self.cl.resent))
        if status & (pg.ST_SAT | pg.ST_PSAT | pg.ST_BERR):
            self.raise_("alert", cur, f"the engine reported {', '.join(r.flags for r in res.runs)}", problems)
        if status & pg.ST_LEV:
            self.raise_("warn", cur, "the leverage reached its bounds in a row with mass", problems)
        if res.unpriced:
            self.raise_("warn", cur, "not priced by the engine (their march would need steps under "
                        f"{lf.DT_MIN * 1440 * 365:.0f} min: a local vol at the money several times the usual), the desk "
                        "surface's marks only: the expiries " + ", ".join(f"{res.T[n] * 8760:.2f} h" for n in res.unpriced)
                        + " away", problems)
        if not math.isfinite(rms) or rms > a.max_rms:
            self.raise_("alert", cur, f"the marks are off: rms {rms:.3f} vol points over the {n2} two-sided quotes",
                        problems)
        if dins - ins > a.max_gap:
            self.raise_("alert", cur, f"{dins - ins} more quotes outside their spread than the desk surface", problems)
        # per quote: the desk's systems read these
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["instrument", "expiry_utc", "T_years", "k", "type", "bid_iv", "ask_iv", "desk_iv", "lsv_iv",
                    "lsv_price_fwd", "two_sided"])
        quotes = []
        for e in range(len(res.T)):
            qs = [q for q in surf.quotes if q.n == e]
            for j, q in enumerate(qs):
                row = [q.name, surf.smiles[e].expiry, f"{res.T[e]:.8f}", f"{q.k:.6f}", "call" if q.call else "put",
                       f"{q.bid_iv:.6f}" if math.isfinite(q.bid_iv) else "", f"{q.ask_iv:.6f}",
                       f"{res.desk[e][j]:.6f}", f"{res.iv[e][j]:.6f}" if math.isfinite(res.iv[e][j]) else "",
                       f"{res.price[e][j]:.10g}", int(math.isfinite(q.bid_iv))]
                w.writerow(row)
                quotes.append(dict(zip(["instrument", "expiry_utc", "T", "k", "type", "bid_iv", "ask_iv", "desk_iv",
                                        "lsv_iv", "lsv_price_fwd", "two_sided"], row)))
        with open(stem + "_quotes.csv", "w") as f:
            f.write(out.getvalue())
        rec["quotes_table"] = quotes
        self.products(cur, surf, sv, action, rec, problems)
        return self.finish(cur, rec, problems, t0)

    # ---- the reference products and their checks -----------------------------------------------------------
    def products(self, cur: str, surf, sv, action: str, rec: dict, problems: list):
        a = self.a
        self.collect_deep(cur, rec, problems)
        if not a.products_every or self.cycle % a.products_every != 0:
            return
        t0 = time.time()
        out = []
        for name, opt in REFERENCE:
            try:
                res = prd.price_barrier(self.cl, surf, sv, opt)
            except (IOError, OSError, TimeoutError) as e:
                self.raise_("alert", cur, f"{name}: the board: {e}; reconnecting", problems)
                self.cl = None
                break
            except Exception as e:                    # one product's failure leaves the cycle's record whole
                self.raise_("alert", cur, f"{name}: {e!r}", problems)
                continue
            s = checks.summary(name, res)
            for level, msg in checks.sanity(s, self.prod_prev[cur].get(name), held=(action == "held")):
                self.raise_(level, cur, msg, problems)
            self.prod_prev[cur][name] = s
            out.append(s)
            if name == REFERENCE[0][0] and a.deep_every and self.cycle % a.deep_every == 0 and self.deep[cur] is None:
                from concurrent.futures import ProcessPoolExecutor
                if self.pool is None:
                    self.pool = ProcessPoolExecutor(max_workers=1)
                self.deep[cur] = (self.pool.submit(_deep, surf, sv, opt, prd.BARRIER_STEPS, s), time.time())
                self.log(f"{cur}: the deep check of {name} started (float64's marches and a Monte Carlo)")
        rec["products"] = out
        rec["products_s"] = round(time.time() - t0, 2)

    def collect_deep(self, cur: str, rec: dict, problems: list):
        """A finished deep check: its result into this cycle's record and problems."""
        job = self.deep[cur]
        if job is None or not job[0].done():
            return
        self.deep[cur] = None
        try:
            r = job[0].result()
        except Exception as e:
            self.raise_("warn", cur, f"the deep check failed: {e!r}", problems)
            return
        r["seconds"] = round(time.time() - job[1], 1)
        rec["deep_check"] = r
        found = checks.deep_check(r)
        for level, msg in found:
            self.raise_(level, cur, msg, problems)
        self.log(f"{cur}: deep check of {r['name']}: engine - float64 {r['engine_vs_float']:.1e}; no-touch "
                 f"{r['no_touch']:.4f} against the Monte Carlo's {r['mc_no_touch']:.4f} +- {r['mc_no_touch_se']:.4f}; "
                 f"{'ok' if not found else 'PROBLEMS'} ({r['seconds']:.0f} s)")

    def finish(self, cur: str, rec: dict, problems: list, t0: float = None):
        rec["problems"] = problems
        rec["ok"] = not any(p["level"] == "alert" for p in problems)
        if t0 is not None:
            rec["cycle_s"] = round(time.time() - t0, 2)
        if "marks" in rec:
            write_atomic(os.path.join(self.dir, f"latest_{cur}.json"), json.dumps(rec, indent=1))
        summary = {k: v for k, v in rec.items() if k != "quotes_table"}
        self.health["currencies"][cur] = summary
        self.health["updated"] = utcnow().isoformat(timespec="seconds")
        write_atomic(os.path.join(self.dir, "health.json"), json.dumps(self.health, indent=1))
        h = rec.get("heston", {})
        m = rec.get("marks", {})
        self.append_csv(f"{cur}_cycles.csv", CYCLES_HEADER, (
            rec.get("started_utc", ""), rec.get("snapshot_utc", ""), rec.get("quotes", ""), rec.get("expiries", ""),
            rec.get("fetch_s", ""), rec.get("surface_s", ""), rec.get("heston_s", ""), rec.get("price_s", ""),
            rec.get("products_s", ""), rec.get("cycle_s", ""),
            *(f"{h[k]:.6g}" if k in h else "" for k in ("kappa", "theta", "xi", "rho", "v0")),
            rec.get("heston_action", ""), rec.get("heston_held_rms", ""), rec.get("heston_refit_rms", ""),
            m.get("median", ""), m.get("rms", ""), m.get("max", ""), m.get("inside", ""), m.get("desk_inside", ""),
            rec.get("engine", {}).get("status", ""),
            '"' + "; ".join(f"{p['level']}: {p['message']}" for p in problems).replace('"', "'") + '"'))
        for pr_ in rec.get("products", []):
            self.append_csv(f"{cur}_products.csv", PRODUCTS_HEADER, (
                rec.get("snapshot_utc", ""), f'"{pr_["name"]}"', f"{pr_['spot']:.2f}", f"{pr_['forward']:.2f}",
                f"{pr_['vanilla'][0]:.6g}", f"{pr_['ko'][0]:.6g}", f"{pr_['ki'][0]:.6g}", f"{pr_['no_touch']:.6f}",
                f"{pr_['raw_no_touch']:.6f}", rec.get("heston_action", "") or "held", pr_["marches"], pr_["seconds"]))
        if "marks" in rec:
            m = rec["marks"]
            self.log(f"{cur} {rec.get('snapshot_utc', '')[11:16]} UTC: {m['quotes']} quotes, rms {m['rms']:.3f} max "
                     f"{m['max']:.2f} vol pts, inside {m['inside']}/{m['quotes']} (desk {m['desk_inside']}); "
                     f"{rec.get('cycle_s', 0):.1f} s{'' if rec['ok'] else '  (problems)'}")
        return rec

    def append_csv(self, name: str, header: str, values):
        """One line onto <dir>/name; a file with another header is moved aside first."""
        path = os.path.join(self.dir, name)
        if os.path.exists(path):
            with open(path) as f:
                first = f.readline().rstrip("\n")
            if first != header:
                os.replace(path, path[:-4] + f"_{utcnow():%Y%m%d_%H%M%S}.csv")
        new = not os.path.exists(path)
        with open(path, "a") as f:
            if new:
                f.write(header + "\n")
            f.write(",".join(str(x) for x in values) + "\n")

    # ---- the loop ----------------------------------------------------------------------------------------
    def run(self):
        a = self.a
        if a.http:
            self.serve(a.http)
        self.log(f"LSV service: {', '.join(self.curs)} every {a.every:g} min into {self.dir}")
        self.connect()
        while True:
            t0 = time.time()
            for cur in self.curs:
                try:
                    self.one(cur)
                except Exception:                 # whatever happens to one currency, the next one runs
                    self.log(f"{cur}: unexpected error\n{traceback.format_exc()}")
            self.cycle += 1
            took = time.time() - t0
            if took > a.every * 60.0:
                self.log(f"WARN the cycle took {took:.0f} s, longer than its period")
            if a.cycles and self.cycle >= a.cycles:
                return
            time.sleep(max(0.0, a.every * 60.0 - took))

    def serve(self, port: int):
        root = self.dir

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                p = self.path.strip("/").split("/")
                f = None
                if p == ["health"]:
                    f = "health.json"
                elif len(p) == 2 and p[0] == "latest" and p[1].isalpha():
                    f = f"latest_{p[1].upper()}.json"
                path = os.path.join(root, f) if f else None
                if path is None or not os.path.exists(path):
                    self.send_response(404)
                    self.end_headers()
                    return
                with open(path, "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
        self.log(f"serving http://127.0.0.1:{port}/latest/<CUR> and /health")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cur", default="BTC,ETH", help="currencies, comma separated")
    ap.add_argument("--every", type=float, default=5.0, help="minutes between cycles")
    ap.add_argument("--dir", default="lsv_runs", help="where everything is kept")
    ap.add_argument("--port", default="auto")
    ap.add_argument("--program", action="store_true", help="load the LSV bitstream if the board runs another one")
    ap.add_argument("--http", type=int, default=0, help="serve the latest results on 127.0.0.1:PORT")
    ap.add_argument("--refit-every", type=int, default=1, help="cycles between looks at the stochastic part")
    ap.add_argument("--heston-policy", default="hold", choices=POLICIES,
                    help="hold: keep the stochastic part while it fits (default); refit: refit it every look")
    ap.add_argument("--heston-threshold", type=float, default=HOLD_THRESHOLD,
                    help="hold: refit when that fits this many vol points (rms) better")
    ap.add_argument("--heston-refit-at", default=REFIT_AT, help="hold: and once a day after this UTC time ('' never)")
    ap.add_argument("--products-every", type=int, default=1, help="cycles between the reference products (0: never)")
    ap.add_argument("--deep-every", type=int, default=12, help="cycles between deep checks (0: never)")
    ap.add_argument("--max-rms", type=float, default=0.10, help="alert above this rms against the marks (vol pts)")
    ap.add_argument("--max-gap", type=int, default=10, help="alert when this many more quotes are outside than desk")
    ap.add_argument("--stale", type=float, default=10.0, help="warn when the chain is older (minutes)")
    ap.add_argument("--alert-cmd", default="", help="shell command for alerts; {msg} is replaced by the message")
    ap.add_argument("--cycles", type=int, default=0, help="stop after this many cycles (0: never)")
    a = ap.parse_args()
    try:
        Service(a).run()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
