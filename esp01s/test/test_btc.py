#!/usr/bin/env python3
"""The bitcoin build's parsers (esp01s/main/feeds_btc.c), compiled here with gcc, against this file's own reading of
the same replies: Deribit's saved replies (esp01s/test/btc_samples/), replies made up to be wrong in every way the
parsers check for, and with --live fresh ones from Deribit.  Each reply is fed in pieces of random sizes, as it
arrives over TLS, with several seeds.  Every value must be the same, to the unit.

    python3 esp01s/test/test_btc.py [--live]

This is a check on this computer of the module's code; on the board nothing here runs.
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from decimal import ROUND_HALF_EVEN, Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(os.path.dirname(HERE), "main")
SAMPLES = os.path.join(HERE, "btc_samples")
REC_NONE = -2147483648
MON = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


def fixed(x, scale):
    """recenc.c's dec_fixed: the number times 10^scale, rounded half to even; None if it does not fit 63 bits"""
    v = int((Decimal(x) * (Decimal(10) ** scale)).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    return v if -(1 << 63) < v < (1 << 63) else None


def days_from_civil(y, m, d):
    y -= m <= 2
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def num(v):
    return isinstance(v, Decimal) and not isinstance(v, bool)


def dollars(btc, fwd):
    if btc is None or fwd is None or btc <= 0 or fwd <= 0 or btc > 1000000 or fwd > 100000000000:
        return 0
    v = (btc * fwd + 5000) // 10000
    return 0 if v > 0x7FFFFFFF else v


def name_of(n):
    m = re.fullmatch(r"([^-]+)-(\d{1,2})([A-Z]{3})(\d\d)-([^-]+)-([CP])", n)
    if not m or m[3] not in MON or not 1 <= int(m[2]) <= 31:
        return None
    try:
        k = fixed(m[5], 3)
    except Exception:
        return None
    if k is None or not 0 < k <= 0x7FFFFFFF:
        return None
    return days_from_civil(2000 + int(m[4]), MON[m[3]], int(m[2])), k, int(m[6] == "C")


def expect_book(text, max_day, k_lo, k_hi):
    doc = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    quotes, kept, skipped, bad, newest = [], 0, 0, 0, 0
    rows = doc.get("result") if isinstance(doc, dict) else None
    for o in rows if isinstance(rows, list) else []:
        if not isinstance(o, dict):
            continue
        name = o.get("instrument_name")
        parsed = name_of(name) if isinstance(name, str) and len(name) < 160 else None
        fwd = fixed(o["underlying_price"], 4) if num(o.get("underlying_price")) else None
        if parsed is None or fwd is None or fwd <= 0:
            bad += 1
            continue
        t = fixed(o["creation_timestamp"], 0) if num(o.get("creation_timestamp")) else None
        if t is not None and t > 0:
            newest = max(newest, t // 1000)
        day, k, call = parsed
        if day > max_day or k < k_lo or k > k_hi:
            skipped += 1
            continue

        def price(key):
            return fixed(o[key], 4) if num(o.get(key)) else None

        def count(key):
            v = fixed(o[key], 0) if num(o.get(key)) else 0
            return 0 if v is None or v < 0 else min(v, 0xFFFFFFFF)

        last = dollars(price("last"), fwd)
        quotes.append(f"q {day} {k} {call} {dollars(price('bid_price'), fwd)} {dollars(price('ask_price'), fwd)} "
                      f"{count('open_interest')} {count('volume')} {last if last > 0 else REC_NONE} {REC_NONE}")
        kept += 1
    return quotes, [f"kept {kept}", f"skipped {skipped}", f"bad {bad}", f"newest {newest}"]


def expect_closes(text, until):
    r = json.loads(text, parse_float=Decimal, parse_int=Decimal)["result"]
    ticks = [fixed(t, 0) // 1000 if num(t) and fixed(t, 0) > 0 else 0 for t in r.get("ticks", [])][:70]
    vals = [fixed(c, 4) if num(c) and fixed(c, 4) > 0 else 0 for c in r.get("close", [])][:70]
    if len(ticks) != len(vals):
        return []
    out = [(t + 86400) // 86400 for t, v in zip(ticks, vals)]
    kept = [f"c {d} {v}" for t, v, d in zip(ticks, vals, out) if t and v and t + 86400 <= until]
    return kept[-64:]


def run(exe, args):
    r = subprocess.run([exe, *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        return None, r.returncode
    return r.stdout.splitlines(), 0


def test_book(exe, label, path, max_day, k_lo, k_hi, seeds=(1, 7, 99)):
    text = open(path, encoding="utf-8").read()
    want_q, want_n = expect_book(text, max_day, k_lo, k_hi)
    for seed in seeds:
        out, rc = run(exe, ["book", max_day, k_lo, k_hi, path, seed])
        if out is None:
            check(f"{label}, seed {seed}", False, f"exit {rc}")
            return
        got_q = [l for l in out if l.startswith("q ")]
        got_n = [l for l in out if l.split()[0] in ("kept", "skipped", "bad", "newest")]
        err = [l for l in out if l.startswith("error")]
        same = got_q == want_q and got_n == want_n and err == ["error 0"]
        if not same:
            diff = next((f"quote {i}: {a!r} != {b!r}" for i, (a, b) in enumerate(zip(got_q, want_q)) if a != b),
                        f"{len(got_q)} quotes vs {len(want_q)}; {got_n} vs {want_n}; {err}")
            check(f"{label}, seed {seed}", False, diff)
            return
    check(label, True, f"{len(want_q)} quotes the same to the unit, " + ", ".join(want_n) + f", {len(seeds)} ways cut")


def made_up(tmp):
    """replies wrong in every way the parsers check for"""
    good = {"instrument_name": "BTC-25DEC26-60000-C", "bid_price": 0.0215, "ask_price": 0.0225, "last": 0.022,
            "underlying_price": 44213.46, "open_interest": 22.5, "volume": 3.7, "creation_timestamp": 1796437301409,
            "greeks": {"delta": 0.5, "nested": [1, 2, {"x": "y"}]}}
    rows = [good,
            dict(good, bid_price=None, last=None),                                   # no bid, no last trade
            dict(good, instrument_name="BTC-5DEC26-59500-P", bid_price="0.01"),      # a bid as text: none
            dict(good, instrument_name="BTC-5XYZ26-59500-P"),                        # no such month
            dict(good, instrument_name="BTC-32DEC26-1000-C"),                        # no such day
            dict(good, instrument_name="BTC-5DEC26--P"),                             # no strike
            dict(good, instrument_name="BTC-5DEC26-59500-X"),                        # neither call nor put
            dict(good, instrument_name="BTC5DEC2659500P"),
            dict(good, instrument_name="BTC-5DEC26-59500-PP"),
            dict(good, instrument_name="BTC-" + "9" * 200 + "-C"),                   # longer than a scalar's room
            dict(good, instrument_name=12345),                                       # not text
            {k: v for k, v in good.items() if k != "underlying_price"},              # no forward
            dict(good, underlying_price=0),
            dict(good, underlying_price=None),
            dict(good, bid_price=5000.0, ask_price=0.00005),                         # too large; rounds to 0 (half even)
            dict(good, ask_price=0.00015),                                           # rounds half to even: 2
            dict(good, underlying_price=99999999999.99, ask_price=99.0),             # does not fit a quote
            dict(good, open_interest=-3, volume=1e12),                               # counts clamped
            dict(good, instrument_name="BTC-25DEC30-60000-C"),                       # past the chain's days
            dict(good, instrument_name="BTC-25DEC26-1000-C"),                        # below the strikes
            dict(good, instrument_name="BTC-25DEC26-900000-P"),                      # above them
            dict(good, instrument_name="BTC-6DEC26-61500.5-C", creation_timestamp=1796437999999),
            dict(good, creation_timestamp=None),
            "not an object", [1, 2], None]
    files = []
    for i, doc in enumerate([{"jsonrpc": "2.0", "result": rows, "usIn": 1, "usOut": 2, "testnet": False},
                             {"result": {"not": "a list"}}, {"result": []}, {"error": {"code": 10}}]):
        p = os.path.join(tmp, f"made_up_{i}.json")
        open(p, "w").write(json.dumps(doc))
        files.append(p)
    return files


def main():
    live = "--live" in sys.argv[1:]
    tmp = tempfile.mkdtemp(prefix="test-btc-")
    exe = os.path.join(tmp, "test_btc")
    r = subprocess.run(["gcc", "-std=c99", "-Wall", "-Wextra", "-Werror", "-O1", "-I", MAIN, "-o", exe,
                        os.path.join(HERE, "test_btc.c"), os.path.join(MAIN, "feeds_btc.c"),
                        os.path.join(MAIN, "jstream.c"), os.path.join(MAIN, "recenc.c")], capture_output=True, text=True)
    check("feeds_btc.c builds with -Wall -Wextra -Werror", r.returncode == 0, r.stderr[-800:])
    if r.returncode:
        sys.exit(1)
    sets = [("saved", SAMPLES)]
    if live:
        d = os.path.join(tmp, "live")
        os.makedirs(d)
        now = int(time.time())
        base = "https://www.deribit.com/api/v2/public/"
        for name, q in [("time", "get_time"), ("index", "get_index_price?index_name=btc_usd"),
                        ("chart", f"get_tradingview_chart_data?instrument_name=BTC-PERPETUAL&start_timestamp="
                                  f"{(now - 61 * 86400)}000&end_timestamp={now}000&resolution=1D"),
                        ("book", "get_book_summary_by_currency?currency=BTC&kind=option")]:
            with urllib.request.urlopen(base + q, timeout=60) as resp:
                open(os.path.join(d, name + ".json"), "wb").write(resp.read())
        sets.append(("live", d))
    for label, d in sets:
        t = json.load(open(os.path.join(d, "time.json")), parse_int=Decimal)
        out, _ = run(exe, ["time", os.path.join(d, "time.json"), 3])
        check(f"{label}: the time", out == ["error 0", f"now {int(t['result']) // 1000}"], out)
        ix = json.load(open(os.path.join(d, "index.json")), parse_float=Decimal, parse_int=Decimal)
        out, _ = run(exe, ["index", os.path.join(d, "index.json"), 5])
        check(f"{label}: the index", out == ["error 0", f"price {fixed(ix['result']['index_price'], 4)}"], out)
        text = open(os.path.join(d, "chart.json")).read()
        until = int(json.loads(text)["usOut"]) // 1000000
        want = expect_closes(text, until)
        for seed in (2, 11):
            out, _ = run(exe, ["closes", until, os.path.join(d, "chart.json"), seed])
            got = [l for l in out if l.startswith("c ")]
            ok = got == want and out[:2] == ["error 0", "bad 0"] and len(want) >= 55
        check(f"{label}: the daily closes", ok, f"{len(got)} closes made by the reply's time, the last {got[-1:]}")
        book = os.path.join(d, "book.json")
        doc = json.load(open(book), parse_float=Decimal, parse_int=Decimal)
        S = Decimal(doc["result"][0]["underlying_price"])
        today = int(doc["usOut"]) // 1000000 // 86400
        k_lo, k_hi = int(S * Decimal("0.30119421191220214") * 1000 + Decimal("0.5")), \
            int(S * Decimal("3.3201169227365472") * 1000 + Decimal("0.5"))
        test_book(exe, f"{label}: every BTC option, the chain's ranges", book, today + 400, k_lo, k_hi)
        test_book(exe, f"{label}: every BTC option, narrow ranges", book, today + 30, k_lo * 2, k_hi // 2)
    for i, p in enumerate(made_up(tmp)):
        test_book(exe, f"made-up reply {i}", p, days_from_civil(2027, 12, 31), 10000 * 1000, 500000 * 1000,
                  seeds=(1, 5, 9, 13))
    print("PASS" if all(results) else "FAIL")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
