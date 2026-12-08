#!/usr/bin/env python3
"""The module's feed parsers (esp01s/main/feeds.c, jstream.c, recenc.c) on the PC against the Python's readers of
the same responses (host/hestonfpga/equity.py chain_from_alpaca, alpaca_dividend_history, RateCurve; the
strategy's Market.closes, clock) and host/hestonfpga/board_records.py's encoding: every record byte the same,
whatever the chunks the responses arrive in.

    python3 -s esp01s/test/test_feeds.py
"""
import datetime as dt
import decimal
import glob
import json
import math
import os
import random
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import board_records as br  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402

UTC = dt.timezone.utc


def build(tmp):
    exe = os.path.join(tmp, "test_feeds")
    main = os.path.join(ROOT, "esp01s", "main")
    subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", "-I", main, "-o", exe, os.path.join(HERE, "test_feeds.c")]
                   + [os.path.join(main, f) for f in ("feeds.c", "jstream.c", "recenc.c")], check=True)
    return exe


def run(exe, *args):
    return subprocess.run([exe] + [str(a) for a in args], capture_output=True, text=True, check=True).stdout


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    return ok


def test_dec(exe):
    rng = random.Random(1)
    bad = []
    texts = ["0", "-0.0", "13.5", "0.105", "0.00005", "0.00015", "1e-05", "2.5E+2", "-1.23456789", "99999.99995",
             "12345678.12345", "0.0000500000001", "7"]
    for _ in range(300):
        i = rng.randrange(0, 10 ** rng.randrange(1, 7))
        fr = "".join(rng.choice("0123456789") for _ in range(rng.randrange(0, 9)))
        texts.append(f"{'-' if rng.random() < 0.2 else ''}{i}{'.' + fr if fr else ''}")
    for t in texts:
        for scale in (4, 6, 0):
            want = int((decimal.Decimal(t).scaleb(scale)).to_integral_value(decimal.ROUND_HALF_EVEN))
            got = run(exe, "dec", t, scale).strip()
            if got != str(want):
                bad.append((t, scale, got, want))
    return check("decimal text to fixed point (round half even), as Python's Decimal", not bad,
                 f"{len(texts) * 3} cases" + (f", e.g. {bad[:3]}" if bad else ""))


def alpaca_chain(tmp, exe):
    paths = sorted(glob.glob(os.path.expanduser("~/lsv_runs/equities/cboe_sofi_options_*.csv")))
    ch = eq.read_chain(paths[-1])
    rng = random.Random(2)
    newest = dt.datetime(2026, 10, 16, 19, 59, 30, tzinfo=UTC)
    snaps = {}
    for q in ch.quotes:
        t = newest - dt.timedelta(seconds=rng.randrange(0, 3600))
        if rng.random() < 0.03:
            t = newest - dt.timedelta(hours=13)                  # stale: left out
        lq = {"ap": q.ask, "as": int(q.ask_size), "bp": q.bid if q.bid else 0, "bs": int(q.bid_size),
              "t": t.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"}
        sn = {"latestQuote": lq, "impliedVolatility": 0.5, "greeks": {"delta": 0.1}}
        if q.last:
            sn["latestTrade"] = {"p": q.last, "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "x": "C"}
        snaps[q.symbol] = sn
    S = ch.spot
    lo, hi = round(S * math.exp(-1.2), 2), round(S * math.exp(1.2), 2)
    last_day = newest.astimezone(eq.NY).date() + dt.timedelta(days=eq.ALPACA_DAYS)

    class Api:
        def stock(self, symbol):
            return {"latestTrade": {"p": S}, "latestQuote": {"bp": ch.stock_bid, "ap": ch.stock_ask}}

        def snapshots(self, symbol, **f):
            out = {}
            for sym, sn in snaps.items():
                _, day, _, K = eq.parse_occ(sym)
                if lo <= K <= hi and day <= last_day:
                    out[sym] = sn
            return out
    py = eq.chain_from_alpaca(Api(), "SOFI")
    t0 = int(newest.timestamp()) - 700                            # the moment the trades' times are told from
    want = []
    for q in py.quotes:
        root, day, call, K = eq.parse_occ(q.symbol)
        want.append(br.QUOTE.pack(br.day_of(day), int(round(K * 1000)), int(call), int(root.upper() != "SOFI"),
                                  br.fixed(q.bid, 10000) if q.bid else 0, br.fixed(q.ask, 10000) if q.ask else 0,
                                  int(q.bid_size), int(q.ask_size), 0, 0,
                                  br.fixed(q.last, 10000) if q.last else br.REC_NONE,
                                  int(q.last_time.timestamp()) - t0 if q.last and q.last_time else br.REC_NONE).hex())
    path = os.path.join(tmp, "snapshots.json")
    with open(path, "w") as f:
        json.dump({"snapshots": snaps, "next_page_token": "dG9rZW4="}, f)
    ok = True
    for chunk in (1, 7, 4096):
        out = run(exe, "chain", path, chunk, "SOFI", (last_day - dt.date(1970, 1, 1)).days, int(round(lo * 1000)),
                  int(round(hi * 1000)), int((newest - eq.ALPACA_STALE).timestamp()), t0)
        got = [ln.split()[1] for ln in out.splitlines() if ln.startswith("Q ")]
        summ = [ln for ln in out.splitlines() if ln.startswith("CHAIN")][0].split()
        ok &= check(f"Alpaca's option chain in chunks of {chunk} bytes", got == want and summ[1] == "0"
                    and int(summ[9]) == int(py.now.timestamp()) and summ[11] == '"dG9rZW4="',
                    f"{len(got)} quotes as the Python's {len(want)} (encoded byte for byte), {summ[5]} left out; "
                    f"the chain's moment {'the same' if int(summ[9]) == int(py.now.timestamp()) else 'DIFFERENT'}")
    return ok


def alpaca_oi(tmp, exe):
    """The chain's open interest from Alpaca's contracts (a page of them made from a recorded chain: open interest
    as text, null, "0", a symbol that is not an option's, strikes and expiries beyond the chain's) against
    equity.alpaca_open_interest, each entry as the processor's REC_OI takes it."""
    paths = sorted(glob.glob(os.path.expanduser("~/lsv_runs/equities/cboe_sofi_options_*.csv")))
    ch = eq.read_chain(paths[-1])
    rng = random.Random(3)
    S = ch.spot
    lo, hi = round(S * math.exp(-1.2), 2), round(S * math.exp(1.2), 2)
    last_day = ch.now.astimezone(eq.NY).date() + dt.timedelta(days=eq.ALPACA_DAYS)
    contracts = []
    for q in ch.quotes:
        r = rng.random()
        oi = None if r < 0.15 else "0" if r < 0.2 else str(rng.randrange(1, 250000))
        contracts.append({"id": "x", "symbol": q.symbol, "name": q.symbol + " Call", "status": "active",
                          "tradable": True, "expiration_date": "y", "root_symbol": "SOFI", "type": "call",
                          "strike_price": str(q.strike), "multiplier": "100", "size": "100", "open_interest": oi,
                          "open_interest_date": "2026-10-15", "close_price": None, "ppind": True})
    contracts.insert(5, dict(contracts[0], symbol="NOT-AN-OPTION", open_interest="77"))

    class Api:
        trading = "https://trading"

        def _req(self, method, url, params):
            out = []
            for c in contracts:
                try:
                    _, day, _, K = eq.parse_occ(c["symbol"])
                except ValueError:
                    out.append(c)                                 # the module's parser counts it unreadable
                    continue
                if lo <= K <= hi and day <= last_day:
                    out.append(c)
            return {"option_contracts": out, "next_page_token": None}
    want = []
    for sym, n in eq.alpaca_open_interest(Api(), "SOFI", last_day, lo, hi).items():
        root, day, call, K = eq.parse_occ(sym)
        want.append(struct.pack("<iiBBI", br.day_of(day), int(round(K * 1000)), int(call), int(root.upper() != "SOFI"),
                                n).hex())
    path = os.path.join(tmp, "contracts.json")
    with open(path, "w") as f:
        json.dump(Api()._req("GET", "", {}) | {"next_page_token": "Mg=="}, f)
    ok = True
    for chunk in (1, 13, 4096):
        out = run(exe, "oi", path, chunk, "SOFI", (last_day - dt.date(1970, 1, 1)).days, int(round(lo * 1000)),
                  int(round(hi * 1000)))
        got = [ln.split()[1] for ln in out.splitlines() if ln.startswith("O ")]
        summ = [ln for ln in out.splitlines() if ln.startswith("OI ")][0].split()
        ok &= check(f"the chain's open interest (Alpaca's contracts) in chunks of {chunk} bytes",
                    got == want and summ[1] == "0" and summ[7] == "1" and summ[9] == '"Mg=="',
                    f"{len(got)} entries as the Python's {len(want)} (byte for byte), of {summ[3]} contracts, "
                    f"{summ[7]} unreadable")
    return ok


def small_feeds(tmp, exe):
    ok = True
    p = os.path.join(tmp, "stock.json")
    json.dump({"symbol": "SOFI", "latestTrade": {"t": "2026-10-16T19:59:58.5Z", "p": 14.4415, "s": 100},
               "latestQuote": {"bp": 14.44, "ap": 14.45, "t": "x"}, "dailyBar": {"c": 14.43, "t": "y"},
               "prevDailyBar": {"c": 13.0}}, open(p, "w"))
    for chunk in (1, 64):
        f = run(exe, "stock", p, chunk).split()
        ok &= check(f"the stock's snapshot (chunks of {chunk})", f[1:] == ["0", "144415", "144400", "144500",
                                                                          str(int(dt.datetime(2026, 10, 16, 19, 59, 58, tzinfo=UTC).timestamp())), "144300"], " ".join(f))
    p = os.path.join(tmp, "clock.json")
    json.dump({"timestamp": "2026-10-16T11:00:00.264-04:00", "is_open": True, "next_open": "2026-10-19T09:30:00-04:00",
               "next_close": "2026-10-16T16:00:00-04:00"}, open(p, "w"))
    f = run(exe, "clock", p, 3).split()
    want = ["0", "1"] + [str(int(dt.datetime.fromisoformat(s).timestamp())) for s in
                         ("2026-10-16T11:00:00-04:00", "2026-10-19T09:30:00-04:00", "2026-10-16T16:00:00-04:00")]
    ok &= check("the market's clock", f[1:] == want, " ".join(f))
    # an asset: its options trade early and late when its attributes have "has_options_extended_hours" (Alpaca's
    # /v2/assets/<symbol>, as INTC's and SOFI's read on 7 December 2026); the word anywhere else does not count
    intc = {"id": "a4778ba9", "class": "us_equity", "exchange": "NASDAQ", "symbol": "INTC", "name": "Intel Corporation",
            "status": "active", "tradable": True, "marginable": True, "maintenance_margin_requirement": 30,
            "margin_requirement_long": "30", "margin_requirement_short": "30", "shortable": True, "easy_to_borrow": True,
            "fractionable": True, "attributes": ["fractional_eh_enabled", "has_options", "has_options_extended_hours",
                                                 "overnight_tradable"]}
    sofi = dict(intc, symbol="SOFI", attributes=["fractional_eh_enabled", "has_options", "overnight_tradable"])
    odd = dict(sofi, name="has_options_extended_hours", notes={"attributes": "has_options_extended_hours"})
    for name, a, want in (("INTC", intc, "1"), ("SOFI", sofi, "0"), ("the word elsewhere", odd, "0"),
                          ("no attributes", {"symbol": "T"}, "0")):
        p = os.path.join(tmp, "asset.json")
        json.dump(a, open(p, "w"))
        for chunk in (1, 7):
            f = run(exe, "asset", p, chunk).split()
            ok &= check(f"an asset's options early and late: {name} (chunks of {chunk})", f[1:] == ["0", want], " ".join(f))
    bars = [{"t": (dt.date(2026, 9, 1) + dt.timedelta(days=i)).isoformat() + "T04:00:00Z", "o": 1, "c": 13 + i / 7.0,
             "v": 1000} for i in range(50)]
    p = os.path.join(tmp, "bars.json")
    json.dump({"bars": bars, "symbol": "SOFI", "next_page_token": None}, open(p, "w"))
    before = dt.date(2026, 10, 16)
    want = [f"{(dt.date.fromisoformat(b['t'][:10]) - dt.date(1970, 1, 1)).days}:{br.fixed(b['c'], 10000)}"
            for b in bars if dt.date.fromisoformat(b["t"][:10]) < before]
    f = run(exe, "bars", p, 5, (before - dt.date(1970, 1, 1)).days).split()
    ok &= check("daily bars: the closes before the day (Market.closes)", f[1] == "0" and f[5:] == want,
                f"{len(want)} closes")
    divs = [{"ex_date": "2026-03-05", "rate": 0.13, "special": False, "foreign": False},
            {"ex_date": "2026-06-04", "rate": 0.135, "special": True, "foreign": False},
            {"foreign": False, "special": False, "rate": 0.14, "ex_date": "2026-09-03", "id": "x"}]
    p = os.path.join(tmp, "divs.json")
    json.dump({"corporate_actions": {"cash_dividends": divs, "forward_splits": [{"ex_date": "2026-01-01"}]},
               "next_page_token": None}, open(p, "w"))
    f = run(exe, "divs", p, 2).split()
    want = [f"{(dt.date.fromisoformat(d['ex_date']) - dt.date(1970, 1, 1)).days}:{br.fixed(d['rate'], 1000000)}"
            for d in divs if not d["special"] and not d["foreign"]]
    ok &= check("cash dividends (special and foreign left out)", f[1] == "0" and f[3:] == want, " ".join(f[2:]))
    rows = ["Date,\"1 Mo\",\"1.5 Month\",\"2 Mo\",\"3 Mo\",\"4 Mo\",\"6 Mo\",\"1 Yr\",\"2 Yr\",\"3 Yr\",\"5 Yr\",\"7 Yr\","
            "\"10 Yr\",\"20 Yr\",\"30 Yr\"",
            "10/19/2026,4.30,4.29,4.25,4.20,4.15,4.05,3.90,3.70,3.62,3.70,3.85,4.05,4.60,4.66",
            "10/16/2026,4.21,,4.15,4.10,4.05,3.95,3.80,3.60,3.55,3.62,3.78,4.01,4.55,4.62",
            "10/15/2026,4.20,4.17,4.14,4.09,4.04,3.94,3.79,3.59,3.54,3.61,3.77,4.00,4.54,4.61"]
    p = os.path.join(tmp, "curve.csv")
    open(p, "w").write("\r\n".join(rows) + "\r\n")
    until = dt.date(2026, 10, 16)
    import csv
    import io
    best = max((r for r in csv.DictReader(io.StringIO("\n".join(rows)))
                if dt.datetime.strptime(r["Date"], "%m/%d/%Y").date() <= until),
               key=lambda r: dt.datetime.strptime(r["Date"], "%m/%d/%Y").date())
    want = [f"{br.TENOR_NAMES.index(k)}:{br.fixed(v, 10000)}" for k, v in best.items()
            if k in br.TENOR_NAMES and v not in ("", None)]
    f = run(exe, "curve", p, 11, (until - dt.date(1970, 1, 1)).days).split()
    ok &= check("the Treasury's curve: the newest row up to the day, a blank tenor left out (board_records)",
                f[1] == "1" and int(f[2]) == (until - dt.date(1970, 1, 1)).days and f[3:] == want, " ".join(f[3:6]))
    return ok


def main():
    with tempfile.TemporaryDirectory() as tmp:
        exe = build(tmp)
        ok = test_dec(exe)
        ok &= alpaca_chain(tmp, exe)
        ok &= alpaca_oi(tmp, exe)
        ok &= small_feeds(tmp, exe)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
