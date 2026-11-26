#!/usr/bin/env python3
"""A paper trade from its order to its close, through the strategy's program on the board alone or on this computer (the
engine on the board over USB): SOFI's recorded chain of 16 October, cycle after cycle twelve minutes apart on live-like
times, the two legs' quotes moved by hand so that

    1  the strategy sells a put spread                     5  asks a cent more again, and the market takes it: closed
    2  the market pays its price: filled, held             6  nothing held, nothing on order
    3  half the credit is gone: it orders the close           (cycle 4: not filled, cancelled, a cent more asked)

    python3 -s tools/check_trade.py --where board|host [--model lsv]

Checked: the records say just that, and the money at the end.  Each order goes out once its underlying is priced, not at
the cycle's end.  And the first cycle again with the chain's newest quote 30 s before the cycle's start (the order as
before) and 300 s before it (no order, the say record "no orders on these prices": sw/lib/strategy.c max_quote_age, 120 s
at the moment the chain has been read; on the board the computer's feed of the chain adds about a minute to that).
Last, the session closing 5 s after the cycle's start, as on an early close: the book is priced after it, no order.
"""
import argparse
import dataclasses
import datetime as dt
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import run_cycle as rc  # noqa: E402
from hestonfpga import board_records as br  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402


def cycles(order=None, age=-30, close_in=None):
    """The input records of the cycles: the first as recorded; the next five once the order's legs are known.  age: the
    chain's newest quote's, seconds before the cycle begins (-30: after it, the time the module takes to fetch it);
    close_in: the session's close that many seconds after the cycle's start (None: 16:00)."""
    _, at = rc.inputs()
    base = rc.SYMBOL_INPUTS[0]
    day = at.astimezone(eq.NY).date()
    close = dt.datetime.combine(day, dt.time(16, 0), eq.NY).astimezone(eq.UTC)
    if close_in is not None:
        close = at + dt.timedelta(seconds=close_in)
    out = b""
    # (the sold leg's bid and ask, the bought leg's), None: as recorded
    moves = [None, (0.23, 0.24, 0.11, 0.12), (0.05, 0.06, 0.02, 0.03), (0.05, 0.06, 0.02, 0.03), (0.05, 0.06, 0.02, 0.03),
             (0.05, 0.06, 0.02, 0.03)]
    for k, mv in enumerate(moves if order else moves[:1]):
        now = at + dt.timedelta(minutes=12 * k)
        qs = []
        for q in base.chain.quotes:
            if mv and order:
                for i, leg in enumerate(order["legs"]):
                    if eq.parse_occ(q.symbol)[1:] == (leg["day"], leg["call"], leg["strike"]):
                        q = dataclasses.replace(q, bid=mv[0] if leg["side"] < 0 else mv[2], ask=mv[1] if leg["side"] < 0 else mv[3],
                                                last=None, last_time=None)
            qs.append(q)
        ch = dataclasses.replace(base.chain, now=now - dt.timedelta(seconds=age), quotes=qs)
        out += br.encode_cycle(now, True, day, rc.CURVE, [dataclasses.replace(base, chain=ch)], next_close=close)
    return out


def run(data, where, model, n):
    if where == "host":
        words, _ = rc.run_host(data, model)
    else:
        words, _ = rc.run_board(data, os.path.join(ROOT, "build", "soc", f"strategy_{model}.words"), model, n)
    return br.decode_out(words)[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--where", choices=["host", "board"], default="host")
    ap.add_argument("--model", choices=["heston", "bates", "lsv", "rb"], default="lsv")
    a = ap.parse_args()
    first = [r for r in run(cycles(), "host", a.model, 1) if r["type"] == "order"]
    if not first:
        sys.exit("the first cycle sends no order: nothing to follow")
    recs = run(cycles(first[0]), a.where, a.model, 6)
    by = []                                                  # the records of each cycle but the candidates and books
    cur = []
    for r in recs:
        if r["type"] in ("order", "cancel", "opened", "closed", "equity"):
            cur.append(r)
        if r["type"] == "equity":
            by.append(cur)
            cur = []
    bad = 0

    def check(ok, what):
        nonlocal bad
        bad += not ok
        print(f"[{'ok  ' if ok else 'FAIL'}] {what}")

    kinds = [[r["type"] for r in c] for c in by]
    for k, c in enumerate(by):
        print(f"  cycle {k + 1}: " + "; ".join(
            f"order {r['id']} to {'open' if r['opening'] else 'close'} at {r['limit']:.2f}" if r["type"] == "order" else
            f"order {r['order']} cancelled" if r["type"] == "cancel" else
            f"order {r['order']} filled, position {r['position']} for {r['credit']:.2f}" if r["type"] == "opened" else
            f"position {r['position']} closed for {r['debit']:.2f}, {r['pnl']:+.2f}" if r["type"] == "closed" else
            f"the end: {r['positions']} held, {r['orders']} orders, realized {r['realized']:.2f}" for r in c))
    check(len(by) == 6, f"{len(by)} cycles")
    if len(by) == 6:
        o1 = by[0][0]
        check(kinds[0] == ["order", "equity"] and o1["opening"], "1: an order to open")
        check(o1["placed"] > by[0][-1]["now"] and o1["placed"] < by[1][-1]["now"], "1: sent once SOFI was priced, before the next cycle began")
        check(kinds[1] == ["opened", "equity"] and by[1][0]["order"] == o1["id"] and by[1][0]["credit"] == o1["limit"],
              "2: filled at its price, and held")
        check(by[1][-1]["positions"] == 1 and by[1][-1]["orders"] == 0, "2: one position, no order")
        check(kinds[2] == ["order", "equity"] and not by[2][0]["opening"], "3: an order to close")
        check(kinds[3] == ["cancel", "order", "equity"] and not by[3][1]["opening"]
              and abs(by[3][1]["limit"] - by[2][0]["limit"] - 0.01) < 1e-9, "4: not filled, cancelled, a cent more asked")
        check(kinds[4] == ["closed", "equity"] and abs(by[4][0]["debit"] - by[3][1]["limit"]) < 1e-9, "5: filled: closed")
        want = (o1["limit"] - by[4][0]["debit"]) * 100
        check(by[4][-1]["positions"] == 0 and abs(by[4][-1]["realized"] - want) < 1e-9, f"5: nothing held; realized {want:.2f}")
        check(kinds[5] == ["equity"] and by[5][-1]["orders"] == 0, "6: nothing held, nothing on order")
    for age, want in ((30, True), (300, False)):
        recs = run(cycles(age=age), a.where, a.model, 1)
        orders = [r for r in recs if r["type"] == "order"]
        said = [r for r in recs if r["type"] == "say" and r["code"] == 9]
        if want:
            check(len(orders) == 1 and not said, f"the chain's newest quote {age} s before the cycle: the order as before")
        else:
            check(not orders and len(said) == 1 and said[0]["a"] >= age,
                  f"the chain's newest quote {age} s before the cycle: no order, the board says so ({said[0]['a']:.0f} s "
                  "old when read)" if said else f"the chain's newest quote {age} s before the cycle: no order, the board says so")
    recs = run(cycles(close_in=5), a.where, a.model, 1)
    check(not [r for r in recs if r["type"] == "order"] and [r for r in recs if r["type"] == "book"],
          "the session closed 5 s into the cycle: SOFI priced after it, no order")
    print("PASS" if not bad else "FAIL")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
