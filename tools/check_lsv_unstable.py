#!/usr/bin/env python3
"""The board's LSV on a cheap stock's chain whose quotes move by a cent here and there, as they do between two cycles:
the pipeline for this computer (build/sw_host/strategy_lsv, sw/build_strategies.py) with the board's LSV engine over USB
(the LSV build on the board, its processor not using the engine), one chain moved many ways.

    python3 -s tools/check_lsv_unstable.py                       # AMC's recorded chain of 16 October, 40 ways
    python3 -s tools/check_lsv_unstable.py --records FILE --cases 80
                                                                 # a cycle's records of one name (esp01s/test/sim_fetch.c)

AMC trades near $3 and its options in cents, so a cent is 5 to 50 % of a far option's price. Some of the desk surfaces
these quotes give have smiles that cross far out in the wings, a local variance there that the engine's march does
not hold (unstable at 1200 steps, narrowed too: 25 November 2026, 13:22 and 13:35, two cycles of 31). The program then
prices that name at the desk's prices (sw/lib/model_lsv.c: -13, the say record "the desk's prices"). Checked: every
book keeps its legs, a book on the engine fits its quotes, and one at the desk's prices says so.
"""
import argparse
import os
import random
import struct
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from hestonfpga import board_records as br  # noqa: E402

QUOTE = struct.Struct("<iiBBiiIIIIii")             # rec_quote (sw/lib/records.h)
CENT = 100                                         # a price's units: ten-thousandths of a dollar


def records(data):
    i = 0
    while i < len(data):
        kind, _, n = struct.unpack_from("<BBH", data, i)
        yield kind, data[i + 4:i + 4 + n]
        i += 4 + n


def moved(data, seed, p_cent=0.35, p_drop=0.03, p_wide=0.1, spot=0.005):
    """The cycle with each bid and ask a cent up or down at p_cent, a bid gone at p_drop, an ask up to 8 cents wider at
    p_wide, and the stock within +-spot of its price (the chain's moment as it was)."""
    r = random.Random(seed)
    f = 1.0 + r.uniform(-spot, spot)
    out = b""
    for kind, p in records(data):
        if kind == br.REC_QUOTES:
            qs = b""
            for i in range(0, len(p), QUOTE.size):
                q = list(QUOTE.unpack_from(p, i))
                if q[4] and r.random() < p_cent:
                    q[4] = max(q[4] + r.choice((-CENT, CENT)), 0)
                if q[5] and r.random() < p_cent:
                    q[5] = max(q[5] + r.choice((-CENT, CENT)), 0)
                if r.random() < p_wide:
                    q[5] += r.randint(1, 8) * CENT
                if r.random() < p_drop:
                    q[4] = 0
                if q[5] and q[5] <= q[4]:
                    q[5] = q[4] + CENT
                qs += QUOTE.pack(*q)
            p = qs
        elif kind in (br.REC_CHAIN_END, br.REC_CHAIN):
            now, s, b, a = struct.unpack_from("<qqqq", p, 8)
            p = p[:8] + struct.pack("<qqqq", now, int(s * f), int(b * f), int(a * f)) + p[40:]
        elif kind == br.REC_STOCK:
            price, t = struct.unpack_from("<qq", p, 8)
            p = p[:8] + struct.pack("<qq", int(price * f), t)
        out += br.rec(kind, p)
    return out


def recorded_amc():
    import run_cycle
    run_cycle.SYMBOLS[:] = ["AMC"]
    return run_cycle.inputs(streamed=True)[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--records", help="a cycle's input records (default: AMC's recorded chain of 16 October)")
    ap.add_argument("--cases", type=int, default=40)
    ap.add_argument("--seed", type=int, default=0, help="the first case's")
    a = ap.parse_args()
    data = open(a.records, "rb").read() if a.records else recorded_amc()
    exe = os.path.join(ROOT, "build", "sw_host", "strategy_lsv")
    work = os.path.join(ROOT, "build", "cycle")
    os.makedirs(work, exist_ok=True)
    fin, fout = os.path.join(work, "unstable_in.bin"), os.path.join(work, "unstable_out.bin")
    env = dict(os.environ, IO_IN=fin, IO_OUT=fout, BUS=os.environ.get("BUS", "/dev/ttyUSB0@2000000"))
    engine = desk = bad = 0
    for seed in range(a.seed, a.seed + a.cases):
        with open(fin, "wb") as f:
            f.write(moved(data, seed) if seed else data)
        r = subprocess.run([exe], env=env, capture_output=True, text=True, timeout=600)
        raw = open(fout, "rb").read() if os.path.exists(fout) else b""
        recs, _ = br.decode_out([int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)])
        books = [x for x in recs if x["type"] == "book"]
        said = {x["symbol"] for x in recs if x["type"] == "say" and x["code"] == 2}
        for b in books:
            if b["board"]:
                ok = b["legs"] > 0 and b["fit_n"] > 0 and b["fit_rms"] < 0.01
                engine += 1
                how = f"the engine's prices, fit {b['fit_rms'] * 100:.3f} vol points rms, {b['fit_inside']}/{b['fit_n']} inside"
            else:
                ok = b["legs"] > 0 and b["symbol"] in said
                desk += 1
                how = "the desk's prices (the engine unstable)" if b["symbol"] in said else "no prices, and no word why"
            bad += not ok
            print(f"[{'ok  ' if ok else 'FAIL'}] case {seed}: {b['symbol']} {b['legs']} legs, {how}", flush=True)
        if r.returncode or not books:
            bad += 1
            print(f"[FAIL] case {seed}: the program ended with {r.returncode}, {len(books)} books: {r.stderr[-300:]}")
    print(f"{engine} books at the engine's prices, {desk} at the desk's; {'PASS' if not bad else f'{bad} FAILED'}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
