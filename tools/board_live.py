#!/usr/bin/env python3
"""The strategy on the board alone (docs/all_on_board.md): the board's processor fed by the ESP-01S's fetcher
(esp01s/main/fetch.c), this computer only taking what the processor sends - its books, candidates and orders - out of
the orders ring over USB.  Nothing is fed from here.

    python3 -s tools/board_live.py --model lsv --load          # the program loaded and started, then followed
    python3 -s tools/board_live.py --model lsv                 # a program already running, followed
    ... --module http://<the module's address> --fetch-now     # and a cycle asked of the module at once
    ... --cycles 2                                             # stop after two cycles (default: run until ^C)

The bitstream must be the model's processor build (lsv/quartus lsv_soc_c5g, quartus heston_soc_c5g or
bates_soc_c5g, rbergomi/quartus rbergomi_soc_c5g), and SW1 down (up, the USB socket is the module's).  Every record
goes, as it comes, to build/live/<New York date>_<model>.jsonl.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import board_records as br  # noqa: E402
from hestonfpga import cpu as cp  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402
from hestonfpga import link as lk  # noqa: E402

SAY = {1: "stale chain", 2: "the desk's prices (the engine failed)", 3: "waiting for the close", 4: "stopped",
       5: "the day's loss limit", 6: "no book", 7: "the input was malformed: dropped to the next cycle",
       8: "the chain had more quotes than the board holds (the ones it used least dropped)"}


def show(r, t0):
    t = f"{time.time() - t0:7.1f} s"
    k = r["type"]
    if k == "book":
        ms = r["ms"]
        print(f"{t}  book  {r['symbol']:5s} {r['legs']:3d} legs, {r['window']} expiries traded; fit "
              f"{r['fit_rms'] * 100:5.2f} vol points rms, {r['fit_inside']}/{r['fit_n']} inside; {ms['symbol'] / 1000:.1f} s",
              flush=True)
    elif k == "candidate" and r.get("why") == 0:
        legs = " ".join(f"{'+' if l['side'] > 0 else '-'}{'C' if l['call'] else 'P'}{l['strike']:g}" for l in r["legs"])
        print(f"{t}  candidate passing: {r['symbol']} {r['kind']} {legs}: credit {r['credit']:.3f}, edge {r['edge']:.3f}",
              flush=True)
    elif k == "order":
        legs = " ".join(f"{'+' if l['side'] > 0 else '-'}{'C' if l['call'] else 'P'}{l['K']:g}" for l in r["legs"])
        print(f"{t}  ORDER {r['id']}: {r['symbol']} {r['kind']} {legs} x{r['qty']} at {r['limit']:.2f}", flush=True)
    elif k == "say":
        print(f"{t}  note: {SAY.get(r['code'], r['code'])} {r.get('symbol', '')} {r.get('a', '')}", flush=True)
    elif k in ("opened", "closed", "cancel"):
        print(f"{t}  {k}: {r}", flush=True)
    elif k == "equity":
        print(f"{t}  the cycle's end: {r.get('positions')} positions, {r.get('orders')} orders open, realized "
              f"{r.get('realized', 0):.2f}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", choices=["heston", "bates", "lsv", "rb"], default="lsv")
    ap.add_argument("--load", action="store_true", help="load build/soc/strategy_<model>.words and start it")
    ap.add_argument("--program", help="another program to load")
    ap.add_argument("--module", help="the module's status page, http://<address> (the fetcher has no mDNS name)")
    ap.add_argument("--fetch-now", action="store_true", help="ask the module for a cycle at once")
    ap.add_argument("--cycles", type=int, default=0, help="stop after this many cycles (0: run until ^C)")
    a = ap.parse_args()
    if a.fetch_now and not a.module:
        ap.error("--fetch-now needs --module")

    L = lk.Link(lk.SerialTransport("/dev/ttyUSB0", baud=2000000 if a.model == "lsv" else 1000000, timeout=10.0))
    L.sync()
    c = cp.Cpu(L)
    if a.load:
        program = a.program or os.path.join(ROOT, "build", "soc", f"strategy_{a.model}.words")
        c.stop()
        c.load(cp.read_words(program))
        c.start()
        print(f"loaded and started {os.path.relpath(program, ROOT)}", flush=True)
    st = c.status()
    if not st["running"]:
        raise SystemExit(f"the processor is not running: {st}")
    if a.fetch_now:
        time.sleep(3)                                   # the module in step with the processor's counts first
        with urllib.request.urlopen(a.module.rstrip("/") + "/fetch", timeout=10) as f:
            print("the module: " + f.read().decode("utf-8", "replace").splitlines()[0], flush=True)

    day = dt.datetime.now(eq.NY).date().isoformat()
    os.makedirs(os.path.join(ROOT, "build", "live"), exist_ok=True)
    path = os.path.join(ROOT, "build", "live", f"{day}_{a.model}.jsonl")
    out = open(path, "a")
    print(f"following the processor (progress 0x{st['progress']:08x}); records to {os.path.relpath(path, ROOT)}",
          flush=True)
    t0 = time.time()
    words, cycles, last_prog = [], 0, None
    try:
        while True:
            words += c.orders()
            recs, words = br.decode_out(words)
            for r in recs:
                r["received"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
                out.write(json.dumps(r, default=str) + "\n")
                out.flush()
                show(r, t0)
                if r["type"] == "equity":
                    cycles += 1
            if a.cycles and cycles >= a.cycles:
                break
            st = c.status()
            if st["trapped"] or st["done"]:
                raise SystemExit(f"the processor stopped: {st}")
            if st["progress"] != last_prog:
                last_prog = st["progress"]
                print(f"{time.time() - t0:7.1f} s  progress 0x{last_prog:08x}", flush=True)
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    print(f"{cycles} cycles in {time.time() - t0:.0f} s; the records in {os.path.relpath(path, ROOT)}")


if __name__ == "__main__":
    main()
