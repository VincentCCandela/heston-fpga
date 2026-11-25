#!/usr/bin/env python3
"""One cycle of the strategy on recorded inputs, through the pipeline in C (sw/main.c), on this computer or on the
board's own processor:

    python3 -s tools/run_cycle.py --where host     # build/sw_host/strategy, the engine on the board over USB
    python3 -s tools/run_cycle.py --where board    # the board's processor (loaded; tools/board_listen.c feeds and reads)
    ... --model bates                              # build/sw_host/strategy_bates, build/soc/strategy_bates.words
    ... --model lsv                                # the LSV build (2 Mbaud): build/sw_host/strategy_lsv, ...
    ... --model rb                                 # rough Bergomi: build/sw_host/strategy_rb, ... (BUS=sim:rb: the
                                                   #   simulator instead of the board)
    ... --records build/sim_fetch.bin              # the records in a file instead (esp01s/test/sim_fetch.c's: the
                                                   #   module's fetcher on this computer, the live sources)

The inputs: recorded Cboe chains (~/lsv_runs/equities), closes from a fixed random walk, a Treasury row, at
11:00 New York on the chains' day, the market open.  Prints each book (its stages' times, its fit), the
candidates passing and the orders, and writes the records to build/cycle/<model>_<where>.json.
"""
import argparse
import datetime as dt
import json
import math
import os
import random
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from board_live import listener, start_program  # noqa: E402
from hestonfpga import board_records as br  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402

CHAINS = os.path.expanduser("~/lsv_runs/equities")
SYMBOLS = ["SOFI", "F", "AMC", "INTC", "PFE", "T"]
CURVE = {"1 Mo": "4.21", "1.5 Month": "4.18", "2 Mo": "4.15", "3 Mo": "4.10", "4 Mo": "4.05", "6 Mo": "3.95",
         "1 Yr": "3.80", "2 Yr": "3.60", "3 Yr": "3.55", "5 Yr": "3.62", "7 Yr": "3.78", "10 Yr": "4.01",
         "20 Yr": "4.55", "30 Yr": "4.62"}
OUT = os.path.join(ROOT, "build", "cycle")
SYMBOL_INPUTS = []                                 # inputs()'s, for tools/compare_split.py's Python market


def inputs(streamed=False):
    syms = []
    now = None
    for s in SYMBOLS:
        ch = eq.read_chain(os.path.join(CHAINS, f"cboe_{s.lower()}_options_2026-10-16.csv"))
        rng = random.Random(s)
        c, closes = ch.spot, []
        day = ch.now.astimezone(eq.NY).date()
        for k in range(30):
            closes.append((day - dt.timedelta(days=30 - k), round(c, 4)))
            c *= math.exp(rng.gauss(0.0, 0.015))
        syms.append(br.SymbolInput(s, ch, None, closes, [], []))
        now = max(now or ch.now, ch.now)
    day = now.astimezone(eq.NY).date()
    at = dt.datetime.combine(day, dt.time(11, 0), eq.NY).astimezone(eq.UTC)
    SYMBOL_INPUTS[:] = syms
    return br.encode_cycle(at, True, day, CURVE, syms, streamed=streamed), at


def run_host(data, model):
    exe = os.path.join(ROOT, "build", "sw_host", "strategy" if model == "heston" else f"strategy_{model}")
    os.makedirs(OUT, exist_ok=True)
    fin, fout = os.path.join(OUT, "in.bin"), os.path.join(OUT, "host_out.bin")
    with open(fin, "wb") as f:
        f.write(data)
    t0 = time.time()
    env = dict(os.environ, IO_IN=fin, IO_OUT=fout,
               BUS=os.environ.get("BUS", "/dev/ttyUSB0@2000000" if model == "lsv" else "/dev/ttyUSB0"))
    subprocess.run([exe], env=env, check=True)
    secs = time.time() - t0
    raw = open(fout, "rb").read()
    words = [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)]
    return words, secs


def run_board(data, program, model, cycles=1):
    from hestonfpga import cpu as cp
    from hestonfpga import link as lk
    exe = listener()
    os.makedirs(OUT, exist_ok=True)
    fin, fout = os.path.join(OUT, "in.bin"), os.path.join(OUT, "board_out.bin")
    with open(fin, "wb") as f:
        f.write(data)
    baud = 2000000 if model == "lsv" else 1000000
    L = lk.Link(lk.SerialTransport("/dev/ttyUSB0", baud=baud, timeout=10.0))
    L.sync()
    start_program(cp.Cpu(L), program)
    t0 = time.time()
    L.t.close()
    # the inputs fed and the records read by the reader in C (tools/board_listen.c); 1: it missed some
    lines = os.path.join(OUT, f"{model}_board.jsonl")    # the same records as the reader prints them, with their times
    if os.path.exists(lines):
        os.remove(lines)
    r = subprocess.run([exe, "--baud", str(baud), "--feed", fin, "--raw", fout, "--jsonl", lines, "--cycles", str(cycles)],
                       capture_output=True, text=True, timeout=3600)
    secs = time.time() - t0
    with open(os.path.join(OUT, f"{model}_board.log"), "w") as f:
        f.write(r.stdout + r.stderr)
    print("  " + "\n  ".join(r.stdout.strip().splitlines()[-2:]))
    if r.returncode:
        raise SystemExit(f"the reader ended with {r.returncode}:\n{(r.stdout + r.stderr)[-2000:]}")
    raw = open(fout, "rb").read()
    return [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)], secs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--where", choices=["host", "board"], default="host")
    ap.add_argument("--model", choices=["heston", "bates", "lsv", "rb"], default="heston")
    ap.add_argument("--program", help="the board's program (default build/soc/strategy_<model>.words)")
    ap.add_argument("--streamed", action="store_true", help="the chains as the ESP-01S streams them (REC_CHAIN_END)")
    ap.add_argument("--tag", default="", help="a suffix for the records' file")
    ap.add_argument("--records", help="the input records from this file instead (esp01s/test/sim_fetch.c's)")
    a = ap.parse_args()
    a.program = a.program or os.path.join(ROOT, "build", "soc", f"strategy_{a.model}.words")
    if a.records:
        data = open(a.records, "rb").read()
        print(f"{len(data)} bytes of input records from {a.records}")
    else:
        data, at = inputs(a.streamed)
        print(f"{len(data)} bytes of input records: {len(SYMBOLS)} chains, at {at.astimezone(eq.NY):%Y-%m-%d %H:%M} "
              f"New York")
    words, secs = run_host(data, a.model) if a.where == "host" else run_board(data, a.program, a.model)
    recs, rest = br.decode_out(words)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{a.model}_{a.where}{a.tag}.json"), "w") as f:
        json.dump(recs, f, indent=1, default=str)
    with open(os.path.join(OUT, f"{a.model}_{a.where}{a.tag}_seconds.txt"), "w") as f:
        f.write(f"{secs:.1f}\n")
    books = [r for r in recs if r["type"] == "book"]
    cands = [r for r in recs if r["type"] == "candidate"]
    orders = [r for r in recs if r["type"] == "order"]
    print(f"{a.model}, the cycle on the {a.where}: {secs:.1f} s, {len(recs)} records")
    for b in books:
        ms = b["ms"]
        print(f"  {b['symbol']:5s} {b['legs']:3d} legs, {b['window']} expiries traded; fit {b['fit_rms'] * 100:5.2f} vol "
              f"points rms, {b['fit_inside']}/{b['fit_n']} inside, {b['fit_solves']} solves; ms: carry {ms['carry']}, "
              f"equivalents {ms['equivalents']}, surface {ms['surface']}, model {ms['model']}, book {ms['book']}, "
              f"all {ms['symbol']}")
    passing = [c for c in cands if c["why"] == 0]
    print(f"  {len(cands)} candidates, {len(passing)} passing; {len(orders)} orders")
    for o in orders:
        legs = " ".join(f"{'+' if l['side'] > 0 else '-'}{'C' if l['call'] else 'P'}{l['K']:g}" for l in o["legs"])
        print(f"    order {o['id']}: {o['symbol']} {o['kind']} {legs} x{o['qty']} at {o['limit']:.2f}")


if __name__ == "__main__":
    main()
