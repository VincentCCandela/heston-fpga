#!/usr/bin/env python3
"""Defined-risk option selling on cheap stocks with high open interest, priced on the LSV engine: put spreads, call
spreads and iron condors, every loss capped (lsv/docs/strategy.md, lsvfpga/strategy.py).

    python3 -s lsv/host/strategy.py init [--capital 2000] [--symbols SOFI,F,MARA,AMC,NIO,GRAB]   # config.json
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py screen [--symbols ...] [--max-price 30]
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py scan [--port auto|none]   # the candidates now
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py run [--mode dry|paper] [--sessions 1]
    python3 -s lsv/host/strategy.py status | report | stop | resume

screen: which underlyings pass (the stock under --max-price, open interest, two-sided quotes near the money,
their spreads), from Cboe's chains.  scan: one cycle's books and candidates, nothing sent or recorded.  run: a
cycle every `every` minutes (config.json) through the session from 16 minutes after the open (Cboe's delayed chain
shows the open then) to 20 minutes after the close (the expiries settled at the close), for --sessions sessions.
--mode dry (the default) simulates the orders on the market's later quotes; --mode paper sends them to Alpaca's
paper account.  The board (--port) prices every cycle; without it (busy, missing, or --port none) the desk's
prices.  stop / resume: no new positions while the file STOP is in --dir (the open ones are still managed).
--dir (default ~/lsv_runs/strategy) holds config.json, state.json, events.csv (symbol,date,note lines: earnings
dates to keep out), log.txt, candidates.csv, trades.csv, equity.csv.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import time
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import alpaca as ap  # noqa: E402
from lsvfpga import strategy as sg  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402

DIR = "~/lsv_runs/strategy"
SCREEN = ("GRAB,SOFI,F,MARA,AMC,NIO,LCID,RIVN,PLUG,RIOT,CLSK,SNAP,AAL,CCL,T,PFE,INTC,NOK,BBD,ITUB,VALE,SIRI,SOUN,"
          "ACHR,JOBY,IREN,WULF,CIFR,OPEN,BB,WBD,KGC")
SCREEN_OI = 50000.0                 # contracts open within 45 days
SCREEN_STRIKES = 6                  # two-sided strikes with min_oi near the money (within 15 %, the window's expiries)


def paths(a):
    d = os.path.expanduser(a.dir)
    return d, os.path.join(d, "config.json")


def make(a, mode: Optional[str] = None):
    """The strategy of --dir: its mode the one asked for (run), else the directory's (dry for a new one)."""
    d, cfg_path = paths(a)
    cfg = sg.Config.load(cfg_path)
    if getattr(a, "symbols", None):
        cfg.symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    try:
        with open(os.path.join(d, "state.json")) as f:
            held = json.load(f).get("mode")
    except (OSError, ValueError):
        held = None
    if mode and held and held != mode:
        sys.exit(f"error: {d} holds {held} positions: give --dir another directory for --mode {mode}")
    mode = mode or held or "dry"
    api = None
    if ap.ready() is None:
        api = ap.Alpaca()
    elif mode == "paper":
        sys.exit(f"error: --mode paper needs Alpaca's paper keys: {ap.ready()}")
    from validate_quotes import Gate
    market = sg.Market(api, Gate(), os.path.join(d, "events.csv"))
    broker = sg.PaperBroker(api) if mode == "paper" else sg.DryBroker(cfg.dry_fill)
    return sg.Strategy(cfg, d, market, broker)


def board(port: str, say, model: str = "lsv"):
    """(link, client) of the board for the model: the LSV build's (lsvfpga.client.LsvClient) or the Bates build's
    PDE engine (hestonfpga.pde.PdeClient, Heston and Bates); or (None, None): busy, missing, running the other
    bitstream, or only the simulator (minutes an option): the desk's prices then."""
    if port == "none" or model == "desk":
        return None, None
    from lsvfpga import session
    try:
        if model == "lsv":
            from lsvfpga.client import LsvClient
            L, info = session.connect(port)
        else:
            from hestonfpga import pde
            from hestonfpga import session as hs
            L, info = hs.connect(port, timeout=30.0)
    except OSError as e:
        say(f"no board for {model} ({e}): the desk's prices")
        return None, None
    if info["simulated"] and port != "sim":
        session.close(L)
        say(f"no board for {model} ({info['note'] or 'the simulator'}): the desk's prices")
        return None, None
    if model == "lsv":
        return L, LsvClient(L, info)
    if model == "bates" and not info.get("jump_lanes"):
        session.close(L)
        say("no board for bates (the Heston build: no jump unit): the desk's prices")
        return None, None
    return L, pde.PdeClient(L, grid="auto", total_steps=50, otm=True)


def release(L):
    if L is not None:
        from lsvfpga import session
        session.close(L)


SOF = dict(lsv=os.path.join(HERE, "..", "quartus", "output_files", "lsv_c5g.sof"),
           pde=os.path.join(HERE, "..", "..", "quartus", "output_files", "bates_c5g.sof"))


def build_on(port: str) -> Optional[str]:
    """Which bitstream the board runs: "lsv", "pde" (the Bates build), or None (no board, or it does not answer)."""
    from lsvfpga import session
    try:
        L, info = session.connect(port, wait=60.0)
    except OSError as e:
        return "pde" if "another bitstream" in str(e) else None
    sim, note = info["simulated"], info.get("note", "")
    session.close(L)
    if not sim:
        return "lsv"
    return "pde" if "another bitstream" in note else None


def program(kind: str, say) -> bool:
    """The board programmed with the LSV build or the Bates build (quartus_pgm over JTAG; the flash keeps the LSV
    build for the next power-up)."""
    import shutil
    import subprocess
    pgm = shutil.which("quartus_pgm") or os.path.expanduser("~/intelFPGA_lite/24.1std/quartus/bin/quartus_pgm")
    sof = os.path.normpath(SOF[kind])
    r = subprocess.run([pgm, "-c", "1", "-m", "jtag", "-o", f"p;{sof}"], capture_output=True, text=True)
    say(f"programmed the board with {os.path.basename(sof)}" if r.returncode == 0 else
        f"programming {os.path.basename(sof)} failed: {r.stdout[-300:]}")
    time.sleep(1.0)
    return r.returncode == 0


def f2(v, fmt=".2f"):
    return "-" if v is None or (isinstance(v, float) and not math.isfinite(v)) else format(v, fmt)


def show(books, top: int):
    for sym, b in books.items():
        ev = "; ".join(e["source"] for e in b.events) or "none"
        print(f"\n{sym}: Cboe's chain at {b.chain.now.astimezone(eq.NY):%H:%M} New York, the stock {b.chain.spot:g} then"
              f", {b.S1:g} now; realized vol {f2(b.rv * 100 if b.rv else None, '.0f')} %; the expiries "
              f"{', '.join(f'{e.astimezone(eq.NY):%d %b}' for e in b.window) or 'none'}; events: {ev}; "
              f"{'the board' if b.board else 'the desk'} priced {len(b.legs)} legs")
        for n in b.notes[:6]:
            print(f"  note: {n}")
        good = sorted((c for c in b.cands if not c.why), key=lambda c: -c.score)
        bad = [c for c in b.cands if c.why]
        print(f"  {len(good)} of {len(b.cands)} candidates pass" + (":" if good else ""))
        if good:
            print(f"  {'kind':6s} {'expiry':6s} {'legs':26s} {'credit':>6s} {'fair':>6s} {'edge':>6s} {'nat':>6s} "
                  f"{'most loss':>9s} {'P most':>6s} {'P loss':>6s} {'P all':>6s} {'vrp':>5s} {'score':>6s}")
        for c in good[:top]:
            print(f"  {c.kind:6s} {c.expiry.astimezone(eq.NY):%d %b} {c.strikes:26s} {c.credit:6.3f} {c.fair1:6.3f} "
                  f"{c.edge:+6.3f} {c.natural:6.3f} {c.max_loss * 100:7.0f} $ {c.p_max:6.0%} {c.p_loss:6.0%} "
                  f"{c.p_full:6.0%} {f2(c.vrp):>5s} {c.score:+6.3f}")
        reasons = {}
        for c in bad:
            for k in {w.split(":")[0] for w in c.why}:
                reasons[k] = reasons.get(k, 0) + 1
        if reasons:
            print("  kept out: " + "; ".join(f"{k} ({v})" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))


def c_init(a):
    d, cfg_path = paths(a)
    os.makedirs(d, exist_ok=True)
    if os.path.exists(cfg_path):
        sys.exit(f"error: {cfg_path} exists; edit it instead")
    cfg = sg.Config()
    cfg.capital = a.capital
    if a.symbols:
        cfg.symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    cfg.save(cfg_path)
    ev = os.path.join(d, "events.csv")
    if not os.path.exists(ev):
        with open(ev, "w") as f:
            f.write("# symbol,date,note: an event (an earnings report) on that date keeps its expiries and the later "
                    "ones out\n")
    print(f"wrote {cfg_path} (capital {cfg.capital:,.0f} USD, {', '.join(cfg.symbols)}) and {ev}")


def c_screen(a):
    from validate_quotes import Gate
    d, cfg_path = paths(a)
    cfg = sg.Config.load(cfg_path)
    gate = Gate()
    rows = []
    for sym in [s.strip().upper() for s in (a.symbols or SCREEN).split(",") if s.strip()]:
        try:
            ch = gate.call(eq.fetch_cboe, sym)
        except (OSError, ValueError) as e:
            print(f"{sym}: no chain ({e})")
            continue
        S = ch.spot
        oi = sum(q.open_interest for q in ch.quotes if (q.expiry - ch.now).days <= 45)
        near = [q for q in ch.quotes if a.min_days <= (q.expiry - ch.now).total_seconds() / 86400 <= a.max_days
                and abs(math.log(q.strike / S)) <= 0.15]
        liquid = [q for q in near if q.bid and q.ask and q.open_interest >= cfg.min_oi]
        spreads = sorted(q.ask - q.bid for q in liquid)
        rel = sorted((q.ask - q.bid) / (0.5 * (q.ask + q.bid)) for q in liquid)
        ks = sorted({q.strike for q in near})
        step = sorted(b_ - a_ for a_, b_ in zip(ks, ks[1:]))
        med = lambda v: v[len(v) // 2] if v else math.nan              # noqa: E731
        ok = (S <= a.max_price and oi >= SCREEN_OI and len(liquid) >= SCREEN_STRIKES
              and (med(spreads) <= cfg.max_spread + 1e-9 or med(rel) <= cfg.max_spread_rel))
        rows.append((sym, S, oi, len(liquid), med(spreads), med(rel), med(step) / S if step else math.nan, ok))
    print(f"{'symbol':7s} {'stock':>8s} {'OI 45 d':>10s} {'liquid':>6s} {'spread':>7s} {'rel':>6s} {'step':>6s}  pass")
    for sym, S, oi, n, sp, rl, stp, ok in sorted(rows, key=lambda r: (not r[-1], -r[2])):
        print(f"{sym:7s} {S:8.2f} {oi:10,.0f} {n:6d} {f2(sp):>7s} {f2(rl * 100 if rl == rl else None, '.0f'):>5s}% "
              f"{f2(stp * 100 if stp == stp else None, '.1f'):>5s}%  {'yes' if ok else 'no'}")
    print(f"pass: the stock under {a.max_price:g}, {SCREEN_OI:,.0f} contracts open within 45 days, {SCREEN_STRIKES} "
          f"two-sided strikes with {cfg.min_oi:.0f} open within 15 % ({a.min_days:g}-{a.max_days:g} days), their "
          f"median spread within {cfg.max_spread:.2f} or {cfg.max_spread_rel:.0%} of the mid; step: the strikes' gap "
          f"near the money")
    if a.set:
        cfg.symbols = [r[0] for r in rows if r[-1]]
        cfg.save(cfg_path)
        print(f"{cfg_path}: symbols {', '.join(cfg.symbols)}")


def c_scan(a):
    st = make(a)
    if a.model:
        st.cfg.model = a.model
    L, cl = board(a.port, print, st.cfg.model)
    try:
        t0 = time.time()
        books = st.scan(cl)
    finally:
        release(L)
    show(books, a.top)
    print(f"\n({st.cfg.model}; {time.time() - t0:.0f} s; nothing sent or recorded)")


def c_compare(a):
    """The models on the same chains (fetched once): each scanned, the bitstreams switched between them with
    --program (the LSV build left on the board), the report into <dir>/models_<time>.txt."""
    st = make(a)
    st.market.freeze()
    if a.bates_jumps:
        st.cfg.bates_jumps = a.bates_jumps
    models = [m.strip() for m in a.models.split(",") if m.strip()]
    bad = [m for m in models if m not in sg.MODELS]
    if bad:
        sys.exit(f"error: models {bad}: of {', '.join(sg.MODELS)}")
    kind = lambda m: "lsv" if m == "lsv" else "pde"                              # noqa: E731
    now = build_on(a.port) if a.port != "none" else None
    board_models = [m for m in models if m != "desk"]
    order = ([m for m in models if m == "desk"]
             + sorted(board_models, key=lambda m: (kind(m) != now, models.index(m))))
    results = {}
    for m in order:
        if m != "desk" and a.port != "none" and build_on(a.port) != kind(m):
            if not a.program:
                print(f"{m}: the board does not run the {kind(m)} build (--program loads it): the desk's prices")
            elif not program(kind(m), print):
                print(f"{m}: the desk's prices")
        st.cfg.model = m
        L, cl = board(a.port, print, m)
        t0 = time.time()
        try:
            results[m] = st.scan(cl, session_open=st.market.clock(sg.utcnow())["is_open"])
        finally:
            release(L)
        print(f"{m}: {len(results[m])} underlyings in {time.time() - t0:.0f} s", flush=True)
    if a.program and a.port != "none" and build_on(a.port) != "lsv":
        program("lsv", print)
    text = sg.compare_books(results, models)
    d, _ = paths(a)
    path = os.path.join(d, f"models_{sg.utcnow().astimezone(eq.NY):%Y-%m-%d_%H%M}.txt")
    with open(path, "w") as f:
        f.write(f"strategy.py compare: {', '.join(models)} on Cboe's chains (fetched once); the board left on "
                f"{build_on(a.port) if a.port != 'none' else 'none'}\n\n" + text)
    print(text)
    print(f"(written to {path})")


def c_run(a):
    st = make(a, a.mode)
    if a.model:
        st.cfg.model = a.model
    st.state["mode"] = st.broker.name
    st.save_state()
    say = st.say
    say(f"run: {st.broker.name}{f' ({st.cfg.label})' if st.cfg.label else ''}, {', '.join(st.cfg.symbols)}, a cycle "
        f"every {st.cfg.every:g} min, capital "
        f"{st.cfg.capital:,.0f} USD (per trade {st.cfg.risk_trade:.1%}, per underlying {st.cfg.risk_name:.0%}, in all "
        f"{st.cfg.risk_total:.0%})")
    done = 0
    while done < a.sessions:
        now = sg.utcnow()
        clk = st.market.clock(now)
        opened = dt.datetime.combine(now.astimezone(eq.NY).date(), dt.time(9, 46), eq.NY)
        if not clk["is_open"] or now < opened:
            start = clk["next_open"] + dt.timedelta(minutes=16) if not clk["is_open"] else opened
            say(f"waiting for the session: the first cycle at {start.astimezone(eq.NY):%Y-%m-%d %H:%M} New York")
            time.sleep(max((start - sg.utcnow()).total_seconds(), 1.0))
            continue
        end = clk["next_close"] + dt.timedelta(minutes=20)       # (Cboe's chain shows the close by then)
        while True:
            t = sg.utcnow()
            L, cl = board(a.port, say, st.cfg.model)
            try:
                st.cycle(cl)
            finally:
                release(L)
            if t >= end:
                break
            nxt = min(t + dt.timedelta(minutes=st.cfg.every), end)
            time.sleep(max((nxt - sg.utcnow()).total_seconds(), 1.0))
        done += 1
        say(f"session {done} of {a.sessions} done\n{st.status()}\n{st.report()}")


def c_status(a):
    print(make(a).status())


def c_report(a):
    print(make(a).report())


def c_stop(a):
    d, _ = paths(a)
    open(os.path.join(d, "STOP"), "w").close()
    print(f"{d}/STOP: no new positions (the open ones are still managed); resume removes it")


def c_resume(a):
    d, _ = paths(a)
    p = os.path.join(d, "STOP")
    if os.path.exists(p):
        os.remove(p)
    print("new positions allowed again")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--dir", default=DIR)
    cmds = p.add_subparsers(dest="cmd", required=True)
    x = cmds.add_parser("init")
    x.add_argument("--capital", type=float, default=sg.Config.capital)
    x.add_argument("--symbols", default=None)
    x.set_defaults(fn=c_init)
    x = cmds.add_parser("screen")
    x.add_argument("--symbols", default=None, help=f"default: {SCREEN}")
    x.add_argument("--max-price", type=float, default=30.0)
    x.add_argument("--min-days", type=float, default=sg.Config.min_days)
    x.add_argument("--max-days", type=float, default=sg.Config.max_days)
    x.add_argument("--set", action="store_true", help="those passing become config.json's symbols")
    x.set_defaults(fn=c_screen)
    x = cmds.add_parser("scan")
    x.add_argument("--symbols", default=None, help="instead of config.json's")
    x.add_argument("--port", default="auto", help="the board: auto, a port, sim (the simulator: slow), none")
    x.add_argument("--top", type=int, default=6, help="candidates shown per underlying")
    x.add_argument("--model", default=None, choices=sg.MODELS, help="instead of config.json's (default lsv)")
    x.set_defaults(fn=c_scan)
    x = cmds.add_parser("compare", help="the models side by side on the same chains")
    x.add_argument("--models", default="desk,lsv,heston,bates")
    x.add_argument("--symbols", default=None, help="instead of config.json's")
    x.add_argument("--port", default="auto")
    x.add_argument("--program", action="store_true",
                   help="program the board with the bitstream each model needs (the LSV build left on it)")
    x.add_argument("--bates-jumps", default=None, choices=["auto", "one", "intensity", "law"])
    x.set_defaults(fn=c_compare)
    x = cmds.add_parser("run")
    x.add_argument("--mode", default="dry", choices=["dry", "paper"])
    x.add_argument("--sessions", type=int, default=1)
    x.add_argument("--port", default="auto")
    x.add_argument("--model", default=None, choices=sg.MODELS, help="instead of config.json's (default lsv)")
    x.set_defaults(fn=c_run)
    for name, fn in (("status", c_status), ("report", c_report), ("stop", c_stop), ("resume", c_resume)):
        cmds.add_parser(name).set_defaults(fn=fn)
    a = p.parse_args()
    try:
        a.fn(a)
    except (sg.StrategyError, ap.AlpacaError) as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
