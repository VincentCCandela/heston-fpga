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
               model vol, the engine's status flags.  The board is the service's for a cycle only (the lock of
               lsvfpga/session.py), so a tool started meanwhile runs between two cycles; a cycle waits --board-wait
               seconds for one that holds it, and without the board publishes the desk surface's marks alone
    products   (--products-every N cycles) the reference barrier options (REFERENCE) priced on the engine and
               checked (lsvfpga/checks.py sanity: static bounds, the control variate's size, unexplained moves);
               every --deep-every cycles, in another process, the first of them recomputed with float64's marches
               (the engine to 2e-5) and with a Monte Carlo of the model (lsvfpga/checks.py deep_check)
    greeks     (--greeks-every N cycles) the reference products' delta and gamma under both sticky dynamics
               (products.barrier_greeks), kept in <dir>/<CUR>_greeks.csv
    keep       <dir>/<date>/<CUR>/<HHMM>_chain.csv, _surface.json and _quotes.csv;
               <dir>/<CUR>_cycles.csv: one line a cycle; _products.csv, _deep.csv, _greeks.csv; and every
               --summary-every cycles <dir>/summary.txt, the run so far (run_summary.py)
    publish    <dir>/latest_<CUR>.json, replaced in one step (never half-written); <dir>/health.json;
               with --http PORT the same at http://127.0.0.1:PORT/latest/<CUR> and /health.  Every cycle with a
               chain publishes fresh marks: the desk surface's always, the LSV engine's numbers only when it
               priced the chain within the rules (lsv_ok; marks_source says which)
    check      the rules below; a problem goes to the log, health.json and, with --alert-cmd, to a command

Rules (level: alert or warn):
    alert  the chain could not be fetched twice in a row; the surface or a fit failed; the engine reported a
           saturated datum or product, a clamped table word or a saturated price, or its marks are off (rms above
           --max-rms vol points over the two-sided quotes, or --max-gap more quotes outside their spread than the
           desk surface leaves): the LSV's numbers left out, the desk's marks published; the board does not
           answer, or runs another bitstream (--program loads ours; the desk's marks alone meanwhile)
    warn   the board is busy (a tool holds it past --board-wait: the desk's marks alone this cycle); the leverage
           reached its bounds in a row with mass; the chain is older than --stale minutes; a cycle
           took longer than its period; a product check's warning; an expiry within hours left unpriced (its march
           would need steps shorter than the engine's: the desk surface's marks only)
    alert  (products) a price outside its static bounds; the engine's marches not float64's; a Monte Carlo far off
    note   the stochastic part was refitted (why, and by how much it fits better)
    alert  (paper) the Deribit paper account below its maintenance margin (paper.py; its fills and settlements
           are notified, as are the Alpaca paper account's fills)

The Alpaca paper account's stock options (--equity-marks, every --equity-every cycles while it holds any): marked
from each underlying's chain now, Alpaca's quotes or Cboe's delayed chain (--equity-quotes; lsvfpga/equity_marks.py
book_marks): the desk's Black-Scholes American marks, and the LSV engine's American prices while the service holds
the board; into <dir>/paper/alpaca_marks.csv and <dir>/latest_ALPACA.json (http: /latest/ALPACA).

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
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import program as pg, session  # noqa: E402
from lsvfpga import alpaca as alp, checks, mail, paper, products as prd  # noqa: E402
from lsvfpga.calib import HOLD_THRESHOLD, POLICIES, REFIT_AT, HestonState, update_heston  # noqa: E402
from lsvfpga.chain import FWD_TOL, NEG_TOL, price_surface  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from hestonfpga import feeds, market  # noqa: E402

import export_surface  # noqa: E402
import run_summary  # noqa: E402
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
                 "desk_inside,status,lsv_ok,problems")
QUOTE_FIELDS = ["instrument", "expiry_utc", "T_years", "k", "type", "bid_iv", "ask_iv", "desk_iv", "lsv_iv",
                "lsv_price_fwd", "two_sided"]
QUOTE_KEYS = ["instrument", "expiry_utc", "T", "k", "type", "bid_iv", "ask_iv", "desk_iv", "lsv_iv", "lsv_price_fwd",
              "two_sided"]
DEEP_HEADER = ("snapshot_utc,checked_utc,product,engine_minus_float64,no_touch,mc_no_touch,mc_no_touch_se,"
               "ko_max_diff_mc,mc_paths,seconds,result")
GREEKS_HEADER = ("snapshot_utc,product,dynamics,spot,forward,h_up,h_down,rows,no_touch,no_touch_delta,no_touch_gamma,"
                 "ko,ko_delta,ko_gamma,vanilla,vanilla_delta,vanilla_gamma,seconds")
PRODUCTS_HEADER = ("snapshot_utc,product,spot,forward,vanilla,knock_out,knock_in,no_touch,no_touch_at_steps,"
                   "heston,marches,seconds")
ALPACA_MARKS_HEADER = "marked_utc,symbol,qty,broker,desk,vol,lsv,premium,delta,gamma,status,chain,error"


class Mailer:
    """The service's notifications, to a file (--notify-file) or by e-mail (--mail; lsvfpga/mail.py has where to):
    at most one a cycle, for alerts that are new, still on after --alert-repeat hours, or cleared; a notice when
    the service starts (and how long it was down: with no UPS a power cut is a gap); a summary of the day after
    --daily-utc, whose absence is itself the news that the computer is down.  Warnings and notes stay in the log
    and health.json."""

    def __init__(self, svc, file: str = ""):
        self.svc = svc
        self.file = os.path.expanduser(file) if file else ""
        self.active = {}                  # key -> dict(cur, msg, first, last_sent, cycles)
        self.cycle_alerts = []            # this cycle's (cur, message)
        self.records = []                 # (time, cur, summary) of the last day's cycles
        self.last_daily = None

    @staticmethod
    def key(cur: str, msg: str) -> str:
        return cur + ": " + re.sub(r"\d+(\.\d+)?(e[-+]?\d+)?", "#", msg)

    def alert(self, cur: str, msg: str):
        self.cycle_alerts.append((cur, msg))

    def note(self, cur: str, rec: dict):
        m = rec.get("marks") or {}
        dc = rec.get("deep_check")
        self.records.append((utcnow(), cur, dict(
            ok=rec.get("ok"), lsv_ok=bool(rec.get("lsv_ok")), rms=m.get("rms"), inside=m.get("inside"),
            desk_inside=m.get("desk_inside"), quotes=m.get("quotes"), refit=rec.get("heston_action") == "refit",
            products=len(rec.get("products", [])), greeks=len(rec.get("greeks", [])),
            deep=None if dc is None else not checks.deep_check(dc),
            warns=sum(1 for p in rec.get("problems", []) if p["level"] == "warn"),
            alerts=sum(1 for p in rec.get("problems", []) if p["level"] == "alert"),
            source=rec.get("marks_source", ""))))
        cut = utcnow() - dt.timedelta(days=1, hours=1)
        self.records = [r for r in self.records if r[0] >= cut]

    def send(self, subject: str, body: str) -> bool:
        if self.file:                                  # appended, for reading by hand
            try:
                with open(self.file, "a") as f:
                    f.write(f"==== {utcnow():%Y-%m-%d %H:%M} UTC  {subject}\n{body.rstrip()}\n\n")
                self.svc.log(f"notified ({os.path.basename(self.file)}): {subject}")
                return True
            except OSError as e:
                self.svc.log(f"could not write the notification ({subject}): {e}")
                return False
        try:
            where = mail.send(subject, body)
            self.svc.log(f"mailed {where}: {subject}")
            return True
        except mail.MailError as e:
            self.svc.log(f"could not mail ({subject}): {e}")
            return False

    def started(self, last: str):
        gap = ""
        if last:
            try:
                down = utcnow() - dt.datetime.fromisoformat(last)
                gap = f" Its last cycle on record was at {last[:16].replace('T', ' ')} UTC, {fmt_span(down)} ago."
            except ValueError:
                pass
        self.send(f"LSV: the service started on {socket.gethostname()}",
                  f"The LSV service started at {utcnow():%Y-%m-%d %H:%M} UTC on {socket.gethostname()} (PID "
                  f"{os.getpid()}), {', '.join(self.svc.curs)} every {self.svc.a.every:g} minutes into "
                  f"{self.svc.dir}.{gap}\n")

    def end_cycle(self):
        """The cycle's alerts against the ones already on: new, reminders due, cleared; one message for them."""
        now = utcnow()
        seen = {}
        for cur, msg in self.cycle_alerts:
            seen.setdefault(self.key(cur, msg), (cur, msg))
        self.cycle_alerts = []
        new, again, cleared = [], [], []
        for k, (cur, msg) in seen.items():
            a = self.active.get(k)
            if a is None:
                self.active[k] = dict(cur=cur, msg=msg, first=now, last_sent=None, cycles=1)
                new.append(k)
            else:
                a.update(msg=msg, cycles=a["cycles"] + 1)
                if a["last_sent"] is None or now - a["last_sent"] >= dt.timedelta(hours=self.svc.a.alert_repeat):
                    again.append(k)
        for k in [k for k in self.active if k not in seen]:
            cleared.append((k, self.active.pop(k)))
        cleared = [(k, a) for k, a in cleared if a["last_sent"] is not None]      # only what was mailed
        if new or again or cleared:
            lines = [f"LSV service on {socket.gethostname()}, {now:%Y-%m-%d %H:%M} UTC", ""]
            for title, ks in (("New alerts", new), ("Still on", again)):
                if ks:
                    lines.append(f"{title}:")
                    for k in ks:
                        a = self.active[k]
                        lines.append(f"  {a['cur']}  {a['msg']}  (since {a['first']:%m-%d %H:%M}, {a['cycles']} "
                                     f"cycle{'s' if a['cycles'] > 1 else ''})")
                    lines.append("")
            if cleared:
                lines.append("Cleared:")
                for k, a in cleared:
                    lines.append(f"  {a['cur']}  {a['msg']}  ({a['first']:%m-%d %H:%M} to {now:%H:%M})")
                lines.append("")
            lines.append(f"Logs: {os.path.join(self.svc.dir, 'service.log')}, health.json, <CUR>_cycles.csv")
            parts = []
            if new:
                parts.append(f"{len(new)} new alert{'s' if len(new) != 1 else ''}")
            if again:
                parts.append(f"{len(again)} still on")
            if cleared:
                parts.append(f"{len(cleared)} cleared")
            what = ", ".join(parts)
            curs = sorted({self.active[k]["cur"] for k in new + again} | {a["cur"] for _, a in cleared})
            if self.send(f"LSV: {what} ({', '.join(curs)})", "\n".join(lines) + "\n"):
                for k in new + again:
                    self.active[k]["last_sent"] = now
        self.daily(now)

    def daily(self, now: dt.datetime):
        hh, mm = (int(v) for v in self.svc.a.daily_utc.split(":"))
        mark = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if mark > now:
            mark -= dt.timedelta(days=1)
        if self.last_daily is None:               # not the first cycle's business: from the next mark on
            self.last_daily = mark
            return
        if self.last_daily >= mark:
            return
        self.last_daily = mark
        since = now - dt.timedelta(days=1)
        lines = [f"LSV service on {socket.gethostname()}: the day to {now:%Y-%m-%d %H:%M} UTC", ""]
        for cur in self.svc.curs:
            rr = [r for t, c, r in self.records if c == cur and t >= since]
            if not rr:
                lines.append(f"{cur}: no cycle")
                continue
            ok = [r for r in rr if r["lsv_ok"]]
            rms = sorted(r["rms"] for r in ok if r["rms"] is not None)
            deep = [r["deep"] for r in rr if r["deep"] is not None]
            lines.append(f"{cur}: {len(rr)} cycles, {len(ok)} with the engine's numbers, {len(rr) - len(ok)} with the "
                         "desk surface's marks alone")
            if rms:
                ins = sorted(r["inside"] for r in ok if r["inside"] is not None)
                lines.append(f"     marks against the desk's: rms median {rms[len(rms) // 2]:.3f}, worst {rms[-1]:.3f} "
                             f"vol pts; inside the spreads median {ins[len(ins) // 2]} of {ok[-1]['quotes']}")
            lines.append(f"     stochastic part refitted {sum(r['refit'] for r in rr)} times; reference products "
                         f"priced {sum(1 for r in rr if r['products'])} times, greeks {sum(1 for r in rr if r['greeks'])}"
                         f" times; deep checks {len(deep)}, {sum(deep)} ok")
            lines.append(f"     alerts in {sum(1 for r in rr if r['alerts'])} cycles, warnings in "
                         f"{sum(1 for r in rr if r['warns'])}")
        try:
            st = os.statvfs(self.svc.dir)
            lines.append("")
            lines.append(f"Disk: {st.f_bavail * st.f_frsize / 1e9:.0f} GB free where {self.svc.dir} is.")
        except OSError:
            pass
        lines.append(f"Alerts on now: {len(self.active)}.")
        self.send(f"LSV: the day to {now:%m-%d %H:%M} UTC", "\n".join(lines) + "\n")


def fmt_span(d: dt.timedelta) -> str:
    s = int(d.total_seconds())
    return f"{s // 86400} d {s % 86400 // 3600} h" if s >= 86400 else f"{s // 3600} h {s % 3600 // 60} min" \
        if s >= 3600 else f"{s // 60} min"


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
        self.mailer = Mailer(self, a.notify_file) if (a.mail or a.notify_file) else None
        self.board_note = ""                            # why the board is not ours this cycle
        self.board_busy = False                         # ... because a tool holds it
        self.last_port = None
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
        if level == "alert" and self.mailer is not None:
            self.mailer.alert(cur, msg)
        if level == "alert" and self.a.alert_cmd:
            try:
                subprocess.run(self.a.alert_cmd.replace("{msg}", f"LSV {cur}: {msg}"), shell=True, timeout=30)
            except Exception as e:                     # an alert that cannot be sent must not stop the service
                self.log(f"the alert command failed: {e}")

    # ---- the board -----------------------------------------------------------------------------------------
    def connect(self) -> bool:
        """Take the board for a cycle (session.connect's lock, waiting up to --board-wait for a tool that has it);
        with --program, load the LSV bitstream if the board answers as another build or not at all."""
        self.board_note = ""
        self.board_busy = False
        try:
            self.L, self.info = session.connect(self.a.port, wait=self.a.board_wait)
        except session.BoardBusy as e:              # a tool is using it: the desk surface's marks this cycle
            self.board_note = str(e)
            self.board_busy = True
            self.L = None
            self.health["board"] = dict(ok=False, port=self.a.port, busy=str(e))
            return False
        except IOError as e:
            if self.a.program and ("another bitstream" in str(e) or "no answer" in str(e)):
                self.log(f"the board: {e}; loading {os.path.relpath(SOF)}")
                if self.program_board():
                    try:
                        self.L, self.info = session.connect(self.a.port, wait=self.a.board_wait)
                    except IOError as e2:
                        self.log(f"the board does not answer after programming: {e2}")
                        self.L = None
            else:
                self.log(f"the board: {e}")
                self.L = None
            if self.L is None:
                self.board_note = f"the board does not answer: {e}"
        if self.L is None:
            self.health["board"] = dict(ok=False, port=self.a.port, note=self.board_note)
            return False
        if self.info.get("simulated") and self.a.port != "sim":
            self.log(f"no board ({self.info['note']}): the simulator would take minutes a chain; retrying later")
            self.board_note = f"no board ({self.info['note']})"
            self.release()
            self.health["board"] = dict(ok=False, port=self.a.port, note=self.info["note"])
            return False
        self.cl = LsvClient(self.L, self.info)
        self.health["board"] = dict(ok=True, port=self.info.get("port"), id=hex(self.info["id"]),
                                    clk_hz=self.info["clk_hz"], simulated=bool(self.info.get("simulated")))
        if self.info.get("port") != self.last_port:
            self.log(f"the board: {self.info.get('port') or 'simulator'}, ID {self.info['id']:#010x}")
            self.last_port = self.info.get("port")
        return True

    def release(self):
        """Let go of the board (and its lock) between cycles, so that tools can use it meanwhile."""
        if self.L is not None:
            session.close(self.L)
        self.L = None
        self.cl = None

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
        if self.cl is None:
            busy = self.board_busy
            self.raise_("warn" if busy else "alert", cur, f"{self.board_note or 'the board does not answer'}; the desk "
                        "surface's marks only", problems)
            return self.desk_only(cur, rec, surf, stem, problems, t0, self.board_note or "no board")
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
            self.raise_("alert", cur, f"the board: {e}; reconnecting next cycle; the desk surface's marks only", problems)
            self.release()
            self.board_note = f"the board failed: {e}"
            return self.desk_only(cur, rec, surf, stem, problems, t0, f"the board failed: {e}")
        except Exception as e:
            self.raise_("alert", cur, f"the Heston fit or the pricing failed: {e!r}; the desk surface's marks only",
                        problems)
            return self.desk_only(cur, rec, surf, stem, problems, t0, f"the engine's pricing failed: {e!r}")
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
        lsv_ok = True
        if status & (pg.ST_SAT | pg.ST_PSAT | pg.ST_BERR):
            self.raise_("alert", cur, f"the engine reported {', '.join(r.flags for r in res.runs)}", problems)
            lsv_ok = False
        if status & pg.ST_LEV:
            self.raise_("warn", cur, "the leverage reached its bounds in a row with mass", problems)
        # what needs no reference: each march's final marginal (its mass is conserved to the last bit, so any
        # difference is a lost word or a misbehaving device), its mean forward, its sign; the prices' static
        # arbitrage (lsvfpga/chain.py, hestonfpga/reference_free.py)
        free = res.reference_free()
        rec["reference_free"] = dict(arbitrage=free["arbitrage"].as_dict(), marginals=free["marginals"])
        lost = [d for d in free["marginals"] if d["mass_bits"] != 0]
        if lost:
            self.raise_("alert", cur, "a march's final marginal does not hold its mass (off by "
                        + ", ".join(f"{d['mass_bits']} units of 2^-40" for d in lost) + "): the scheme conserves it to "
                        "the last bit, so a word was lost or the device misbehaves", problems)
            lsv_ok = False
        off = [d for d in free["marginals"] if abs(d["forward"]) > FWD_TOL]
        if off:
            self.raise_("warn", cur, "a march's final marginal is off the forward (the martingale): E[e^x] - 1 = "
                        + ", ".join(f"{d['forward']:+.1e}" for d in off), problems)
        neg = [d for d in free["marginals"] if d["negative"] < -NEG_TOL]
        if neg:
            self.raise_("warn", cur, "negative mass in a march's final marginal: "
                        + ", ".join(f"{d['negative']:.1e}" for d in neg), problems)
        if not free["arbitrage"].clean():
            self.raise_("warn", cur, "the LSV prices are not free of static arbitrage: "
                        + "; ".join(free["arbitrage"].problems()[:2]), problems)
        if res.unpriced:
            self.raise_("warn", cur, "not priced by the engine (their march would need steps under "
                        f"{lf.DT_MIN * 1440 * 365:.0f} min: a local vol at the money several times the usual), the desk "
                        "surface's marks only: the expiries " + ", ".join(f"{res.T[n] * 8760:.2f} h" for n in res.unpriced)
                        + " away", problems)
        if not math.isfinite(rms) or rms > a.max_rms:
            self.raise_("alert", cur, f"the marks are off: rms {rms:.3f} vol points over the {n2} two-sided quotes",
                        problems)
            lsv_ok = False
        if dins - ins > a.max_gap:
            self.raise_("alert", cur, f"{dins - ins} more quotes outside their spread than the desk surface", problems)
        rec["lsv_ok"] = lsv_ok
        rec["marks_source"] = "the desk surface; the LSV engine" if lsv_ok else \
            "the desk surface; the LSV engine's numbers left out (see problems)"
        self.write_quotes(stem, surf, res if lsv_ok else None, rec)
        if lsv_ok:                      # products and greeks from an engine whose chain is off would be no better
            self.products(cur, surf, sv, action, rec, problems)
        return self.finish(cur, rec, problems, t0)

    def write_quotes(self, stem: str, surf, res, rec: dict):
        """Per quote, what the desk's systems read: the desk surface's mark always, the LSV engine's vol and price
        when res (else left empty)."""
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(QUOTE_FIELDS)
        quotes = []
        for e in range(len(surf.T)):
            qs = [q for q in surf.quotes if q.n == e]
            desk = surf.iv(e, np.array([q.k for q in qs])) if qs else []
            for j, q in enumerate(qs):
                lsv_iv = "" if res is None or not math.isfinite(res.iv[e][j]) else f"{res.iv[e][j]:.6f}"
                lsv_p = "" if res is None or not math.isfinite(res.price[e][j]) else f"{res.price[e][j]:.10g}"
                row = [q.name, surf.smiles[e].expiry, f"{surf.T[e]:.8f}", f"{q.k:.6f}", "call" if q.call else "put",
                       f"{q.bid_iv:.6f}" if math.isfinite(q.bid_iv) else "", f"{q.ask_iv:.6f}", f"{desk[j]:.6f}",
                       lsv_iv, lsv_p, int(math.isfinite(q.bid_iv))]
                w.writerow(row)
                quotes.append(dict(zip(QUOTE_KEYS, row)))
        with open(stem + "_quotes.csv", "w") as f:
            f.write(out.getvalue())
        rec["quotes_table"] = quotes

    def desk_only(self, cur: str, rec: dict, surf, stem: str, problems: list, t0: float, why: str):
        """The cycle without the engine: the desk surface's marks, published and flagged as such."""
        two, dins = 0, 0
        for q in surf.quotes:
            if math.isfinite(q.bid_iv):
                two += 1
                v = float(surf.iv(q.n, np.array([q.k]))[0])
                dins += int(q.bid_iv - 1e-12 <= v <= q.ask_iv + 1e-12)
        self.collect_deep(cur, rec, problems)      # (a finished deep check needs no board)
        rec["lsv_ok"] = False
        rec["marks_source"] = f"the desk surface only: {why}"
        rec["marks"] = dict(median=None, rms=None, max=None, inside=None, desk_inside=dins, quotes=len(surf.quotes),
                            two_sided=two, rms_all=None, max_all=None)
        self.write_quotes(stem, surf, None, rec)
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
                self.raise_("alert", cur, f"{name}: the board: {e}; reconnecting next cycle", problems)
                self.release()
                self.board_note = f"the board failed: {e}"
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
                if self.pool is None:
                    import multiprocessing
                    from concurrent.futures import ProcessPoolExecutor
                    # a fresh interpreter, not a fork: a forked worker would keep the board's port and lock open
                    # (they are this process's while a cycle runs) and shut every tool out until it ends
                    self.pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
                self.deep[cur] = (self.pool.submit(_deep, surf, sv, opt, prd.BARRIER_STEPS, s), time.time(),
                                  rec.get("snapshot_utc", ""))
                self.log(f"{cur}: the deep check of {name} started (float64's marches and a Monte Carlo)")
        rec["products"] = out
        rec["products_s"] = round(time.time() - t0, 2)
        if self.cl is not None and a.greeks_every and self.cycle % a.greeks_every == 0:
            self.greeks(cur, surf, sv, rec, problems)

    def greeks(self, cur: str, surf, sv, rec: dict, problems: list):
        """The reference products' delta and gamma under both sticky dynamics (lsvfpga/products.py barrier_greeks:
        the leverage refitted, the spot moved by whole grid rows), kept in <dir>/<CUR>_greeks.csv: with the
        snapshots, what tells which dynamics the market follows."""
        out = []
        for name, opt in REFERENCE:
            for dy in ("sticky_moneyness", "sticky_strike"):
                t0 = time.time()
                try:
                    bg = prd.barrier_greeks(self.cl, surf, sv, opt, dynamics=dy)
                except (IOError, OSError, TimeoutError) as e:
                    self.raise_("alert", cur, f"greeks of {name}: the board: {e}; reconnecting next cycle", problems)
                    self.release()
                    self.board_note = f"the board failed: {e}"
                    rec["greeks"] = out
                    return
                except Exception as e:
                    self.raise_("warn", cur, f"greeks of {name}, {dy}: {e!r}", problems)
                    continue
                b = bg.base
                g = dict(product=name, dynamics=dy, spot=b.S0, forward=b.F, h_up=bg.h_up, h_down=bg.h_down,
                         rows=bg.rows, no_touch=b.survival, no_touch_delta=bg.nt_delta, no_touch_gamma=bg.nt_gamma,
                         ko=float(b.ko[0]), ko_delta=float(bg.ko_delta[0]), ko_gamma=float(bg.ko_gamma[0]),
                         vanilla=float(b.vanilla[0]), vanilla_delta=float(bg.vanilla_delta[0]),
                         vanilla_gamma=float(bg.vanilla_gamma[0]), seconds=round(time.time() - t0, 2))
                out.append(g)
                self.append_csv(f"{cur}_greeks.csv", GREEKS_HEADER, (
                    rec.get("snapshot_utc", ""), f'"{name}"', dy, f"{g['spot']:.2f}", f"{g['forward']:.2f}",
                    f"{g['h_up']:.6f}", f"{g['h_down']:.6f}", g["rows"],
                    *(f"{g[k]:.6g}" for k in ("no_touch", "no_touch_delta", "no_touch_gamma", "ko", "ko_delta",
                                              "ko_gamma", "vanilla", "vanilla_delta", "vanilla_gamma")),
                    g["seconds"]))
        rec["greeks"] = out
        self.log(f"{cur}: greeks of {len(REFERENCE)} reference products under both dynamics ({len(out)} sets, "
                 f"{sum(g['seconds'] for g in out):.0f} s)")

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
        r["snapshot_utc"] = job[2]
        rec["deep_check"] = r
        found = checks.deep_check(r)
        self.append_csv(f"{cur}_deep.csv", DEEP_HEADER, (
            r["snapshot_utc"], utcnow().isoformat(timespec="seconds"), f'"{r["name"]}"', f"{r['engine_vs_float']:.3g}",
            f"{r['no_touch']:.6f}", f"{r['mc_no_touch']:.6f}", f"{r['mc_no_touch_se']:.6f}",
            f"{max(abs(a_ - b_) for a_, b_ in zip(r['ko'], r['mc_ko'])):.6f}", r["paths"], r["seconds"],
            "ok" if not found else '"' + "; ".join(m_ for _, m_ in found).replace('"', "'") + '"'))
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
        if self.mailer is not None:
            self.mailer.note(cur, rec)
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
            *("" if m.get(k) is None else m.get(k) for k in ("median", "rms", "max", "inside", "desk_inside")),
            rec.get("engine", {}).get("status", ""), int(bool(rec.get("lsv_ok"))),
            '"' + "; ".join(f"{p['level']}: {p['message']}" for p in problems).replace('"', "'") + '"'))
        for pr_ in rec.get("products", []):
            self.append_csv(f"{cur}_products.csv", PRODUCTS_HEADER, (
                rec.get("snapshot_utc", ""), f'"{pr_["name"]}"', f"{pr_['spot']:.2f}", f"{pr_['forward']:.2f}",
                f"{pr_['vanilla'][0]:.6g}", f"{pr_['ko'][0]:.6g}", f"{pr_['ki'][0]:.6g}", f"{pr_['no_touch']:.6f}",
                f"{pr_['raw_no_touch']:.6f}", rec.get("heston_action", "") or "held", pr_["marches"], pr_["seconds"]))
        if "marks" in rec:
            m = rec["marks"]
            if rec.get("lsv_ok"):
                what = (f"rms {m['rms']:.3f} max {m['max']:.2f} vol pts, inside {m['inside']}/{m['quotes']} (desk "
                        f"{m['desk_inside']})")
            elif m["rms"] is not None:
                what = f"the LSV's numbers left out (rms {m['rms']:.3f}); the desk's marks, {m['desk_inside']} inside"
            else:
                what = f"the desk surface's marks only ({m['desk_inside']}/{m['two_sided']} two-sided inside)"
            self.log(f"{cur} {rec.get('snapshot_utc', '')[11:16]} UTC: {m['quotes']} quotes, {what}; "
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
        if self.mailer is not None:
            why = None if self.mailer.file else mail.ready()
            if why:
                self.log(f"--mail: {why}; alerts go to the log until it is set")
            last = ""
            try:
                with open(os.path.join(self.dir, "health.json")) as f:
                    last = json.load(f).get("updated") or ""
            except (OSError, ValueError):
                pass
            self.mailer.started(last)
        while True:
            t0 = time.time()
            self.connect()                        # the board for this cycle (a tool may hold it: then the desk's
            try:                                  # marks alone, and the board again next cycle)
                for cur in self.curs:
                    try:
                        self.one(cur)
                    except Exception:             # whatever happens to one currency, the next one runs
                        self.log(f"{cur}: unexpected error\n{traceback.format_exc()}")
                self.equity_look()
            finally:
                self.release()
            self.paper_look()
            if self.mailer is not None:
                self.mailer.end_cycle()
            if a.summary_every and self.cycle % a.summary_every == 0:
                try:                              # the run so far, for reading by hand (run_summary.py)
                    run_summary.write(self.dir, a.every)
                except Exception as e:
                    self.log(f"could not write the summary: {e!r}")
            self.cycle += 1
            took = time.time() - t0
            if took > a.every * 60.0:
                self.log(f"WARN the cycle took {took:.0f} s, longer than its period")
            if a.cycles and self.cycle >= a.cycles:
                return
            # at least a second without the board, even after an overrun: a tool waiting for it (session.connect
            # polls its lock five times a second) gets it before the next cycle takes it again
            time.sleep(max(1.0, a.every * 60.0 - took))

    def paper_look(self):
        """The paper accounts (paper.py, lsv/docs/paper.md): the Deribit one, simulated here, settled, filled and
        valued at the market, its records in <dir>/paper/; Alpaca's own paper account recorded there, when its keys
        are set.  Fills and settlements are notified; an account below the maintenance margin is an alert."""
        if paper.exists(self.dir):
            try:
                lk = paper.look(self.dir)
                self.log(lk.line)
                for e in lk.events:
                    self.log(f"paper: {e}")
                if lk.events and self.mailer is not None:
                    self.mailer.send(f"LSV paper (Deribit): {len(lk.events)} event{'s' if len(lk.events) > 1 else ''}",
                                     "\n".join(lk.events) + "\n\n" + lk.line + "\n")
                if lk.alert:
                    self.raise_("alert", "PAPER", lk.alert, [])
            except Exception as e:                     # the paper account never stops the service
                self.log(f"paper (Deribit): {e!r}")
        if alp.ready() is None:
            try:
                line, events = alp.look(self.dir)
                self.log(line)
                if events and self.mailer is not None:
                    self.mailer.send(f"LSV paper (Alpaca): {len(events)} fill{'s' if len(events) > 1 else ''}",
                                     "\n".join(events) + "\n\n" + line + "\n")
            except Exception as e:
                self.log(f"paper (Alpaca): {e!r}")

    def equity_look(self):
        """The Alpaca paper account's stock options marked (module docstring), every --equity-every cycles."""
        a = self.a
        if a.equity_marks == "none" or a.equity_every <= 0 or self.cycle % a.equity_every or alp.ready() is not None:
            return
        try:
            from lsvfpga.equity_marks import book_marks
            pos = []
            for p in alp.Alpaca().positions():
                try:
                    alp.parse_occ(p["symbol"])
                    pos.append(p)
                except alp.AlpacaError:                 # the stock itself
                    pass
            if not pos:
                return
            t0 = time.time()
            cl = self.cl if a.equity_marks == "lsv" else None
            marks = book_marks([p["symbol"] for p in pos], cl, log=lambda m: self.log(f"alpaca marks: {m}"),
                               quotes=a.equity_quotes)
            now = utcnow()
            os.makedirs(os.path.join(self.dir, "paper"), exist_ok=True)
            rows = []
            for p in pos:
                m = marks.get(p["symbol"], {})
                r = dict(symbol=p["symbol"], qty=float(p["qty"]),
                         broker=float(p["current_price"]) if p.get("current_price") else None,
                         desk=m.get("desk"), vol=m.get("vol"), lsv=m.get("lsv"), premium=m.get("premium"),
                         delta=m.get("delta"), gamma=m.get("gamma"), status=m.get("status"),
                         chain=f"{m['chain']:%Y-%m-%dT%H:%M:%SZ}" if m.get("chain") else None,
                         error=(m.get("error") or "").replace(",", ";") or None)
                rows.append(r)
                self.append_csv(os.path.join("paper", "alpaca_marks.csv"), ALPACA_MARKS_HEADER,
                                [f"{now:%Y-%m-%dT%H:%M:%SZ}"] + ["" if r[k] is None else r[k] for k in
                                                                 ALPACA_MARKS_HEADER.split(",")[1:]])
            write_atomic(os.path.join(self.dir, "latest_ALPACA.json"),
                         json.dumps(dict(updated=f"{now:%Y-%m-%dT%H:%M:%SZ}", lsv=cl is not None, positions=rows),
                                    indent=1))
            self.log(f"alpaca marks: {len(rows)} option position{'s' if len(rows) > 1 else ''} marked "
                     f"({'desk and LSV' if cl is not None else 'desk'}) on {a.equity_quotes} quotes in "
                     f"{time.time() - t0:.0f} s")
        except Exception as e:                          # the marks never stop the service
            self.log(f"alpaca marks: {e!r}")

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
    ap.add_argument("--greeks-every", type=int, default=12,
                    help="cycles between the reference products' greeks, both dynamics (0: never)")
    ap.add_argument("--board-wait", type=float, default=60.0,
                    help="seconds a cycle waits for a tool to let go of the board (then the desk's marks alone)")
    ap.add_argument("--max-rms", type=float, default=0.10, help="alert above this rms against the marks (vol pts)")
    ap.add_argument("--max-gap", type=int, default=10, help="alert when this many more quotes are outside than desk")
    ap.add_argument("--stale", type=float, default=10.0, help="warn when the chain is older (minutes)")
    ap.add_argument("--alert-cmd", default="", help="shell command for alerts; {msg} is replaced by the message")
    ap.add_argument("--notify-file", default="",
                    help="append the notifications (alerts new, still on or cleared; a notice at start; a daily "
                         "summary) to this file")
    ap.add_argument("--mail", action="store_true",
                    help="e-mail them instead (lsvfpga/mail.py: ~/.config/lsv/mail.env)")
    ap.add_argument("--alert-repeat", type=float, default=6.0, help="hours between reminders of an alert")
    ap.add_argument("--summary-every", type=int, default=12,
                    help="cycles between rewrites of <dir>/summary.txt, the run so far (0: never)")
    ap.add_argument("--daily-utc", default="08:30", help="the daily summary after this UTC time")
    ap.add_argument("--equity-marks", default="lsv", choices=["lsv", "desk", "none"],
                    help="the Alpaca paper account's stock options: the desk's and the LSV engine's marks, the "
                         "desk's alone, or none")
    ap.add_argument("--equity-every", type=int, default=3, help="cycles between the stock options' marks")
    ap.add_argument("--equity-quotes", default="alpaca", choices=["alpaca", "cboe"],
                    help="their chains: Alpaca's quotes now (free: its indicative feed; with Algo Trader Plus: OPRA's) "
                         "or Cboe's delayed chain (the real quotes, 15 minutes old)")
    ap.add_argument("--cycles", type=int, default=0, help="stop after this many cycles (0: never)")
    a = ap.parse_args()
    try:
        Service(a).run()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
