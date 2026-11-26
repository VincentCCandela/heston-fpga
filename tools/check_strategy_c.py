#!/usr/bin/env python3
"""The strategy's candidates in C (sw/lib/strategy.c) against the Python's (lsv/host/lsvfpga/strategy.py) on the
same books: the Python's Strategy builds every book of recorded Cboe chains (the desk's prices: no engine), then
both the Python and the C (sw/host/test_strategy_logic.c, reading the books' legs, chances, vols, events) make the
candidates; every candidate, its numbers and what keeps it out, compared.  This checks the strategy's logic alone:
the numbers that feed it are the Python's on both sides.

    python3 -s tools/check_strategy_c.py
"""
import datetime as dt
import math
import os
import random
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
from hestonfpga import equity as eq  # noqa: E402
from lsvfpga import strategy as stg  # noqa: E402

CHAINS = os.path.expanduser("~/lsv_runs/equities")
SYMBOLS = ["SOFI", "F", "AMC", "INTC", "PFE", "T"]
BUILD = os.path.join(ROOT, "build", "sw_host")
WHY = [("open interest", 1), ("spread", 2), ("no risk", 4), ("credit to width", 16), ("credit", 8), ("edge", 32),
       ("chance of the most loss", 64), ("realized vol: none", 128), ("implied to realized vol", 256), ("event", 512),
       ("ex-dividend", 1024)]
CURVE = {"1 Mo": "4.21", "1.5 Month": "4.18", "2 Mo": "4.15", "3 Mo": "4.10", "4 Mo": "4.05", "6 Mo": "3.95",
         "1 Yr": "3.80", "2 Yr": "3.60", "3 Yr": "3.55", "5 Yr": "3.62", "7 Yr": "3.78", "10 Yr": "4.01",
         "20 Yr": "4.55", "30 Yr": "4.62"}


class RecordedMarket(stg.Market):
    """The Market of a recorded moment: the chains from files, closes from a fixed random walk, the curve given."""
    def __init__(self, chains, curve):
        super().__init__(None)
        self._chains, self._curve = chains, curve

    def chain(self, symbol):
        return self._chains[symbol]

    def stock_now(self, symbol):
        return None

    def closes(self, symbol, day):
        rng = random.Random(symbol)
        c, out = self._chains[symbol].spot, []
        for _ in range(30):
            out.append(c)
            c *= math.exp(rng.gauss(0.0, 0.015))          # some candidates pass the vrp filter
        return out[::-1]

    def curve(self, now):
        return self._curve

    def divs(self, symbol, now):
        return []

    def events(self):
        return {}


def ts(x):
    return int(x.timestamp())


def why_bits(why):
    bits = 0
    for w in why:
        for text, b in WHY:
            if w.startswith(text):
                bits |= b
                break
        else:
            raise ValueError(f"an unknown reason: {w!r}")
    return bits


def write_books(books, f):
    for b in books.values():
        em = b.em
        f.write(f"BOOK {b.symbol} {ts(b.chain.now)} {b.chain.spot!r} {b.S1!r} {b.rv!r}\n")
        for e in b.window:
            f.write(f"WIN {ts(e)}\n")
        for l in b.legs.values():
            _, day, call, K = eq.parse_occ(l.symbol)
            f.write(f"LEG {(day - dt.date(1970, 1, 1)).days} {int(round(K * 1000))} {int(call)} {ts(l.expiry)} "
                    f"{l.T!r} {l.K!r} {l.bid or 0.0!r} {l.ask or 0.0!r} {l.oi!r} {l.vol!r} {int(l.held)} "
                    f"{l.fair0!r} {l.fair1!r} {l.delta!r} {int(l.source == 'lsv')}\n")
        for e, (K, P) in b.above.items():
            for k, p in zip(K, P):
                f.write(f"ABOVE {ts(e)} {float(k)!r} {float(p)!r}\n")
        for e in b.window:                              # the at-the-money vols the candidates' vrp uses
            T = em.expiry_T(e)
            v = b.atm_vol(e)
            f.write(f"ATM {T!r} {v * v * T!r}\n")
        for v in b.events:
            f.write(f"EVENT {ts(v['expiry'])}\n")
        for x in b.exdates:
            f.write(f"EXDATE {ts(x)}\n")
        f.write("END\n")


def main():
    os.makedirs(BUILD, exist_ok=True)
    exe = os.path.join(BUILD, "test_strategy_logic")
    lib = [os.path.join(ROOT, "sw", "lib", f) for f in ("strategy.c", "desk.c", "carry.c", "american.c", "black.c",
                                                        "surface.c", "lm.c", "tm.c", "marks.c", "chain.c")]
    objs = [os.path.join(BUILD, f) for f in os.listdir(BUILD) if f[:2] in ("e_", "s_") and f.endswith(".o")]
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-Wall", "-Wextra", "-Wno-unused-parameter", "-I",
                    os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"), "-o", exe,
                    os.path.join(ROOT, "sw", "host", "test_strategy_logic.c")] + lib + objs + ["-lm"], check=True)
    orders = os.path.join(BUILD, "test_orders")              # how long an order stands, how it is filled
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-Wall", "-Wextra", "-Wno-unused-parameter", "-I",
                    os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"), "-o", orders,
                    os.path.join(ROOT, "sw", "host", "test_orders.c")] + lib[1:] + objs + ["-lm"], check=True)
    r = subprocess.run([orders], capture_output=True, text=True)
    print(r.stdout, end="")
    if r.returncode:
        sys.exit(1)
    chains = {}
    for s in SYMBOLS:
        p = os.path.join(CHAINS, f"cboe_{s.lower()}_options_2026-10-16.csv")
        if os.path.exists(p):
            chains[s] = eq.read_chain(p)
    market = RecordedMarket(chains, eq.RateCurve.from_treasury_row(CURVE))
    cfg = stg.Config()
    cfg.symbols = list(chains)
    cfg.model = "desk"
    with tempfile.TemporaryDirectory() as d:
        st = stg.Strategy(cfg, d, market, stg.DryBroker(), log=lambda *_: None)
        now = max(ch.now for ch in chains.values())
        books = st.scan(None, now=now, session_open=False)
        path = os.path.join(d, "books.txt")
        with open(path, "w") as f:
            write_books(books, f)
        out = subprocess.run([exe, path], capture_output=True, text=True, check=True).stdout
    c_cands = {}
    for line in out.splitlines():
        parts = line.split()
        sym, e, kind, nl = parts[1], int(parts[2]), int(parts[3]), int(parts[4])
        legs = tuple(tuple(int(v) for v in x.split(":")) for x in parts[5:5 + nl])
        vals = [float(v) for v in parts[5 + nl:14 + nl]]
        c_cands[(sym, e, kind, legs)] = (vals, int(parts[14 + nl]))
    kinds = {"put": 0, "call": 1, "condor": 2}
    n = same_why = 0
    worst = 0.0
    missing = []
    for b in books.values():
        for c in b.cands:
            legs = tuple((s, int(l.call), int(round(l.K * 1000))) for s, l in c.legs)
            key = (b.symbol, ts(c.expiry), kinds[c.kind], legs)
            if key not in c_cands:
                missing.append(key)
                continue
            vals, bits = c_cands.pop(key)
            py = [c.mid0, c.nat0, c.fair0, c.fair1, c.width, c.p_max, c.p_loss, c.p_full, c.vrp]
            for a, bb in zip(py, vals):
                if math.isfinite(a) or math.isfinite(bb):
                    worst = max(worst, abs(a - bb) if math.isfinite(a) and math.isfinite(bb) else math.inf)
            n += 1
            same_why += why_bits(c.why) == bits
    # the entries: the same books, a fresh state, 11:00 New York on the chains' day; the board enters each book's
    # candidates once it is built (sw/lib/strategy.c st_book_done), so the Python's _enter is given one book at a time
    with tempfile.TemporaryDirectory() as d:
        st = stg.Strategy(cfg, d, market, stg.DryBroker(), log=lambda *_: None)
        day = now.astimezone(eq.NY).date()
        at = dt.datetime.combine(day, dt.time(11, 0), eq.NY).astimezone(eq.UTC)
        for sym, b in books.items():
            st._enter({sym: b}, at)
        py_orders = [o for o in st.state["orders"]]
        path = os.path.join(d, "books.txt")
        with open(path, "w") as f:
            write_books(books, f)
        out = subprocess.run([exe, path, str(ts(at))], capture_output=True, text=True, check=True).stdout
    c_orders = []
    for line in out.splitlines():
        if not line.startswith("O "):
            continue
        p_ = line.split()
        legs = tuple((int(x.split(":")[0]), int(x.split(":")[1]), int(x.split(":")[2])) for x in p_[8:])
        tg = [float(x.split(":")[3]) for x in p_[8:]]
        c_orders.append((p_[1], int(p_[2]), int(p_[3]), int(p_[4]), float(p_[6]), legs, tg))
    same_orders = len(py_orders) == len(c_orders)
    worst_o = 0.0
    for o, co in zip(py_orders, c_orders):
        legs = tuple((s_, int(c_), int(round(K * 1000))) for s_, _, K, c_ in o["legs"])
        key = (o["symbol"], ts(dt.datetime.fromisoformat(o["expiry"])), kinds[o["kind"]], o["qty"], legs)
        if key != (co[0], co[1], co[2], co[3], co[5]):
            same_orders = False
            print("  order differs:", key, co[:4], co[5])
            continue
        worst_o = max([worst_o, abs(o["limit"] - co[4])] + [abs(a - b) for a, b in zip(o["targets"], co[6])])
    print(f"[{'ok  ' if same_orders and worst_o < 1e-12 else 'FAIL'}] the entries at 11:00: {len(py_orders)} orders by "
          f"the Python, {len(c_orders)} by the C, {'the same structures and quantities' if same_orders else 'DIFFERENT'};"
          f" limits and the legs' targets to {worst_o:.1e}")
    for o in py_orders[:4]:
        print(f"    {o['symbol']} {o['kind']} {o['key']} x{o['qty']} at {o['limit']:.2f}")
    ok = not missing and not c_cands and same_why == n and worst < 1e-12 and same_orders and worst_o < 1e-12
    print(f"[{'ok  ' if ok else 'FAIL'}] the strategy's candidates in C against the Python's on {len(books)} books of "
          f"recorded chains ({', '.join(books)}): {n} candidates, {len(missing)} only the Python's, {len(c_cands)} only "
          f"the C's; numbers to {worst:.1e}; what keeps each out the same for {same_why} of {n}")
    for k in missing[:5]:
        print("  only the Python's:", k)
    for k in list(c_cands)[:5]:
        print("  only the C's:", k)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
