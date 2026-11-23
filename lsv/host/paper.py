#!/usr/bin/env python3
"""Paper trading: crypto options on Deribit (simulated here on Deribit's live market, no account) and US stock
options on Alpaca (Alpaca's own paper account).  lsv/docs/paper.md explains both.

Deribit (USDC-settled options: BTC_USDC-..., 0.01 BTC the minimum; ETH_USDC-..., 0.1 ETH):
    python3 -s lsv/host/paper.py deribit init [--cash 1000]          # a paper account in ~/lsv_runs/paper
    python3 -s lsv/host/paper.py deribit chain BTC 23OCT26 [--puts] [--width 10]
    python3 -s lsv/host/paper.py deribit quote BTC_USDC-23OCT26-86000-C
    python3 -s lsv/host/paper.py deribit sell BTC_USDC-23OCT26-86000-C 0.01 [--limit 850] [--days 2]
    python3 -s lsv/host/paper.py deribit buy BTC_USDC-23OCT26-87000-C 0.01
    python3 -s lsv/host/paper.py deribit spread BTC_USDC-23OCT26-86000-C BTC_USDC-23OCT26-87000-C 0.01
    python3 -s lsv/host/paper.py deribit close BTC_USDC-23OCT26-86000-C [0.01]
    python3 -s lsv/host/paper.py deribit status | history | mark | cancel ID

Alpaca (OCC symbols: AAPL261023C00250000; whole contracts of 100 shares):
    python3 -s lsv/host/paper.py alpaca init                          # ~/.config/lsv/alpaca.env, keys left empty
    python3 -s lsv/host/paper.py alpaca account
    python3 -s lsv/host/paper.py alpaca chain AAPL 2026-10-23 [--puts] [--width 10] [--marks desk|lsv|none]
    python3 -s lsv/host/paper.py alpaca sell AAPL261023C00260000 1 [--limit 1.25] [--gtc]
    python3 -s lsv/host/paper.py alpaca spread AAPL261023C00260000 AAPL261023C00265000 1 [--net -0.80]
    python3 -s lsv/host/paper.py alpaca combo buy AAPL261023C00255000 sell 2 AAPL261023C00260000 \\
        buy AAPL261023C00265000 [--qty 1] [--net 0.40]                # two to four legs as one order
    python3 -s lsv/host/paper.py alpaca close AAPL261023C00260000 [AAPL261023C00265000 ...] [--net ...]
    python3 -s lsv/host/paper.py alpaca status [--marks desk|lsv|none] | orders | cancel ID

The stock options' marks (--marks, lsvfpga/equity_marks.py): "desk", Black-Scholes American at the vol of the desk
surface fitted to the chain's European equivalents (--quotes: Alpaca's quotes now, or Cboe's delayed chain; the
computer, about 10 s); "lsv", the LSV engine's American prices as well (the board, --port: the stochastic part
fitted there, then two backward marches an option).

--dir (default ~/lsv_runs) holds the records; lsv_service.py looks at both accounts every cycle.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import alpaca as ap  # noqa: E402
from lsvfpga import paper as pp  # noqa: E402

MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
QUOTES_HELP = ("the marks' chain: Alpaca's quotes now (free: its indicative feed; with Algo Trader Plus: OPRA's) or "
               "Cboe's delayed chain (the real quotes, 15 minutes old)")


def _n(v, fmt=",.2f", none="-"):
    return none if v is None or (isinstance(v, float) and not math.isfinite(v)) else format(float(v), fmt)


def deribit_day(s: str) -> str:
    """23OCT26 or 2026-10-23 -> Deribit's 23OCT26."""
    s = s.strip().upper()
    if "-" in s:
        d = dt.date.fromisoformat(s)
        return f"{d.day}{MONTHS[d.month - 1]}{d:%y}"
    return s.lstrip("0")


# ---- Deribit -------------------------------------------------------------------------------------------------
def d_chain(a, mkt):
    day = deribit_day(a.expiry)
    pre = f"{a.cur.upper()}_USDC-{day}-"
    rows = [r for r in mkt.summary("USDC") if r["instrument_name"].startswith(pre)
            and r["instrument_name"].endswith("-P" if a.puts else "-C")]
    if not rows:
        sys.exit(f"Deribit lists no {a.cur.upper()}_USDC options expiring {day}")
    F = float(rows[0]["underlying_price"])
    now = pp.utcnow()
    inst = mkt.instrument(rows[0]["instrument_name"])
    exp = dt.datetime.fromtimestamp(inst["expiration_timestamp"] / 1000, dt.timezone.utc)
    print(f"{pre[:-1]} {'puts' if a.puts else 'calls'}, expiry {exp:%Y-%m-%d %H:%M} UTC "
          f"({(exp - now).total_seconds() / 86400:.1f} days), forward {F:,.2f}.  Prices in USDC per 1 "
          f"{a.cur.upper()}, as Deribit quotes them (the minimum, {float(inst['min_trade_amount']):g}, costs that much "
          f"of it).  Ours: the service's vols at each strike, priced at Deribit's forward now")
    print(f"{'strike':>9} {'bid':>9} {'ask':>9} {'mark':>9} {'mark iv':>8} {'ours desk':>10} {'ours LSV':>9}")
    for r in sorted(rows, key=lambda r: float(r["instrument_name"].split("-")[2])):
        K = float(r["instrument_name"].split("-")[2])
        if abs(K / F - 1) > a.width / 100:
            continue
        o = pp.our_marks(a.dir, r["instrument_name"], now, float(r["underlying_price"])) or {}
        print(f"{K:>9,.0f} {_n(r.get('bid_price')):>9} {_n(r.get('ask_price')):>9} {_n(r.get('mark_price')):>9} "
              f"{_n(r.get('mark_iv'), '.1f'):>8} {_n(o.get('desk')):>10} {_n(o.get('lsv')):>9}")


def d_quote(a, mkt):
    name = a.instrument.upper()
    inst, meta = pp.instrument_meta(mkt, name)
    t = mkt.ticker(name)
    now = pp.utcnow()
    S = float(t.get("underlying_price") or t["index_price"])
    o = pp.our_marks(a.dir, name, now, S) or {}
    m = float(t["mark_price"])
    lot = float(inst["min_trade_amount"])
    g = t.get("greeks") or {}
    print(f"{name}: {meta['type']} {meta['strike']:,.0f}, expiry {meta['expiry_utc']}, underlying {S:,.2f} "
          f"(index {float(t['index_price']):,.2f})")
    print(f"  bid {_n(t.get('best_bid_price'))} ({_n(t.get('best_bid_amount'), 'g')})  ask "
          f"{_n(t.get('best_ask_price'))} ({_n(t.get('best_ask_amount'), 'g')})  mark {m:,.2f}  iv "
          f"{_n(t.get('bid_iv'), '.1f')}/{_n(t.get('ask_iv'), '.1f')}/{_n(t.get('mark_iv'), '.1f')} (bid/ask/mark)")
    print(f"  ours: desk {_n(o.get('desk'))}, LSV {_n(o.get('lsv'))}" +
          (f" (the service's vols of {o['age_min']:.0f} min ago at this strike, at the forward now)" if o
           else " (none: no marks of the service for it)"))
    print(f"  greeks per 1 unit: delta {_n(g.get('delta'), '.4f')}, gamma {_n(g.get('gamma'), '.6f')}, vega "
          f"{_n(g.get('vega'), '.2f')}, theta {_n(g.get('theta'), '.2f')} per day")
    im, mm = pp.margin(-lot, meta["strike"], meta["type"] == "call", S, m)
    fee = pp.trade_fee(inst, float(t["index_price"]), m, lot)
    print(f"  the minimum, {lot:g}: worth {lot * m:,.2f} USDC at the mark; fee {fee:.2f}; selling it needs about "
          f"{im:,.2f} of initial margin ({mm:,.2f} maintenance; estimate)")


def d_status(a, mkt):
    with pp.locked(a.dir):
        acct = pp.Account.load(a.dir)
        events, waiting = acct.catch_up(mkt)
        v = acct.value(mkt, pp.utcnow())
        acct.save()
    for e in events:
        print(f"  {e}")
    s = acct.s
    print(f"Paper account (USDC), opened {s['created_utc'][:16].replace('T', ' ')} UTC with {s['start_cash']:,.2f}")
    print(f"  equity {v['equity']:,.2f} = cash {v['cash']:,.2f} + positions {v['positions_mark']:+,.2f} at "
          f"Deribit's marks;  P&L {v['pnl']:+,.2f} (realized {s['realized']:+,.2f}, fees {s['fees']:.2f})")
    print(f"  margin (estimate of Deribit's standard margin): initial {v['im']:,.2f}, maintenance {v['mm']:,.2f}; "
          f"cash free of it {v['free']:,.2f}")
    if v["rows"]:
        print(f"  {'instrument':28s} {'amount':>7} {'entry':>9} {'bid':>9} {'ask':>9} {'mark':>9} {'desk':>9} "
              f"{'LSV':>9} {'P&L mark':>9} {'close now':>9}")
        for r in v["rows"]:
            print(f"  {r['instrument']:28s} {r['amount']:>+7g} {r['avg_price']:>9,.2f} {_n(r['bid']):>9} "
                  f"{_n(r['ask']):>9} {_n(r['mark']):>9} {_n(r['desk']):>9} {_n(r['lsv']):>9} "
                  f"{_n(r['pnl_mark'], '+,.2f'):>9} {_n(r['pnl_close'], '+,.2f'):>9}")
    for n in waiting:
        print(f"  {n}: expired, waiting for Deribit's delivery price")
    for o in acct.orders:
        print(f"  open order #{o['id']}: {o['side']} {o['amount']:g} {o['instrument']} at {o['limit']:,.2f}, until "
              f"{o['until_utc'][:16].replace('T', ' ')} UTC")


def d_trade(a, mkt):
    name = a.instrument.upper()
    with pp.locked(a.dir):
        acct = pp.Account.load(a.dir)
        for e in acct.catch_up(mkt)[0]:
            print(f"  {e}")
        if a.limit is not None:
            out = acct.place(mkt, a.what, name, a.amount, a.limit, a.days)
        else:
            out = acct.trade(mkt, [(a.what, name, a.amount)])
    print("\n".join(out))


def d_spread(a, mkt):
    with pp.locked(a.dir):
        acct = pp.Account.load(a.dir)
        for e in acct.catch_up(mkt)[0]:
            print(f"  {e}")
        out = acct.trade(mkt, [("sell", a.sell.upper(), a.amount), ("buy", a.buy.upper(), a.amount)], note="spread")
    print("\n".join(out))


def d_close(a, mkt):
    name = a.instrument.upper()
    with pp.locked(a.dir):
        acct = pp.Account.load(a.dir)
        for e in acct.catch_up(mkt)[0]:
            print(f"  {e}")
        p = acct.positions.get(name)
        if not p:
            sys.exit(f"no position in {name}")
        amount = a.amount if a.amount else abs(p["amount"])
        if amount > abs(p["amount"]) + pp.EPS:
            sys.exit(f"the position is {p['amount']:+g}; {amount:g} is more than that")
        out = acct.trade(mkt, [("buy" if p["amount"] < 0 else "sell", name, amount)], note="close")
    print("\n".join(out))


def d_cancel(a, mkt):
    with pp.locked(a.dir):
        print(pp.Account.load(a.dir).cancel(a.id))


def d_history(a, mkt):
    path = os.path.join(pp.paper_dir(a.dir), "trades.csv")
    if not os.path.exists(path):
        print("no trades yet")
        return
    for r in csv.DictReader(open(path)):
        print(f"{r['time_utc'][:16].replace('T', ' ')}  #{r['id']:>3} {r['kind']:10s} {r['side']:4s} {r['amount']:>6} "
              f"{r['instrument']:28s} at {float(r['price']):>10,.2f}  fee {float(r['fee']):6.2f}  cash after "
              f"{float(r['cash_after']):>10,.2f}  {r['note']}")


def d_mark(a, mkt):
    lk = pp.look(a.dir, mkt)
    for e in lk.events:
        print(f"  {e}")
    print(lk.line)
    if lk.alert:
        print(f"ALERT: {lk.alert}")


def d_init(a, mkt):
    acct = pp.Account.create(a.dir, a.cash)
    print(f"a paper account with {a.cash:,.2f} USDC in {acct.dir}")


# ---- Alpaca --------------------------------------------------------------------------------------------------
def a_init(a):
    path = ap.init()
    print(f"wrote {path} (owner-only), the keys left empty.  Put your Alpaca PAPER account's API key and secret in "
          f"it (Alpaca's dashboard: the paper account, then API keys), then: paper.py alpaca account")


def a_account(a, api):
    acct, clk = api.account(), api.clock()
    print(f"Alpaca paper account {acct.get('account_number')}: equity {_n(acct.get('equity'))} USD, cash "
          f"{_n(acct.get('cash'))}, options buying power {_n(acct.get('options_buying_power'))}; options level "
          f"{acct.get('options_trading_level')} (approved {acct.get('options_approved_level')})")
    print(f"market {'open' if clk.get('is_open') else 'closed'}; next open {clk.get('next_open')}, next close "
          f"{clk.get('next_close')}")


def a_chain(a, api):
    st = api.stock(a.symbol)
    S = float((st.get("latestTrade") or {}).get("p") or (st.get("dailyBar") or {}).get("c"))
    kind = "put" if a.puts else "call"
    snaps = api.chain(a.symbol, a.expiry, kind, S * (1 - a.width / 100), S * (1 + a.width / 100))
    print(f"{a.symbol.upper()} {kind}s expiring {a.expiry}; the stock at {S:,.2f} (IEX).  Prices per share; a "
          f"contract is 100 shares.  Option quotes: Alpaca's {'' if snaps else 'no '}data (the free feed is "
          f"indicative)")
    syms = sorted(snaps, key=lambda s: ap.parse_occ(s)[3])
    marks = position_marks(syms, a.marks, a.port, a.quotes) if a.marks != "none" and syms else {}
    desk = any("desk" in m for m in marks.values())
    lsv = any("lsv" in m for m in marks.values())
    print(f"{'symbol':22s} {'strike':>8} {'bid':>7} {'ask':>7} {'last':>7} {'iv':>6} {'delta':>6}"
          + (f" {'desk':>8} {'vol':>6}" if desk else "") + (f" {'LSV':>8} {'premium':>8} {'mdelta':>6}" if lsv else ""))
    for sym in syms:
        sn = snaps[sym]
        q, tr, g = sn.get("latestQuote") or {}, sn.get("latestTrade") or {}, sn.get("greeks") or {}
        m = marks.get(sym, {})
        line = (f"{sym:22s} {ap.parse_occ(sym)[3]:>8,.2f} {_n(q.get('bp')):>7} {_n(q.get('ap')):>7} "
                f"{_n(tr.get('p')):>7} {_n(sn.get('impliedVolatility'), '.2f'):>6} {_n(g.get('delta'), '.2f'):>6}")
        if desk:
            line += f" {_n(m.get('desk'), ',.3f'):>8} {_n(m['vol'] * 100 if 'vol' in m else None, '.2f'):>6}"
        if lsv:
            line += (f" {_n(m.get('lsv'), ',.3f'):>8} {_n(m.get('premium'), ',.3f'):>8} "
                     f"{_n(m.get('delta'), '+.2f'):>6}")
            if m.get("lsv_note"):
                line += f"  (not a mark: {m['lsv_note']})"
        print(line)
    if lsv:
        print("LSV: the engine's American price and its early-exercise premium; mdelta: its delta under the model's "
              "own dynamics (the leverage frozen as a function of the level), not Black's")


def a_order(a, api):
    sym = a.symbol.upper()
    ap.parse_occ(sym)
    o = api.submit(ap.single(sym, a.what, a.qty, a.limit, "gtc" if a.gtc else "day"))
    print(f"order {o.get('id')}: {o.get('side')} {o.get('qty')} {o.get('symbol')} {o.get('type')}"
          f"{' at ' + str(o.get('limit_price')) if o.get('limit_price') else ''}: {o.get('status')}")


def a_spread(a, api):
    s, b = a.sell.upper(), a.buy.upper()
    for x in (s, b):
        ap.parse_occ(x)
    net = a.net
    if net is None:                                    # the natural price: sell at the bid, buy at the ask
        q = api.quotes([s, b])
        bid = float(((q.get(s) or {}).get("latestQuote") or {}).get("bp") or 0)
        ask = float(((q.get(b) or {}).get("latestQuote") or {}).get("ap") or 0)
        if not bid or not ask:
            sys.exit("no quotes for both legs: give the net price with --net (negative: a credit)")
        net = round(ask - bid, 2)
    o = api.submit(ap.spread(s, b, a.qty, net, "gtc" if a.gtc else "day", close=a.closing))
    print(f"order {o.get('id')}: sell {s} / buy {b}, {a.qty} at a net {net:+.2f} per share "
          f"({'credit' if net < 0 else 'debit'}): {o.get('status')}")


def legs_text(legs) -> str:
    return " / ".join(f"{side}{f' {r}' if r != 1 else ''} {s}{' (closing)' if pi.endswith('_close') else ''}"
                      for side, s, r, pi in legs)


def a_combo(a, api):
    held = {p["symbol"]: float(p["qty"]) for p in api.positions()}
    legs = [(side, s, r, ap.intent(side, s, held)) for side, s, r in ap.parse_legs(a.legs)]
    net = a.net
    if net is None:                                    # the natural price: each leg bought at its ask, sold at its bid
        net = ap.natural_net(legs, api.quotes([s for _, s, _, _ in legs]))
        if net is None:
            sys.exit("no quotes for every leg: give the net price with --net (negative: a credit)")
    o = api.submit(ap.legs_order(legs, a.qty, net, "gtc" if a.gtc else "day"))
    print(f"order {o.get('id')}: {legs_text(legs)}, {a.qty} at a net {net:+.2f} per share "
          f"({'credit' if net < 0 else 'debit'}): {o.get('status')}")


def a_close(a, api):
    if a.others:                                        # a spread or a combination: all its legs in one order
        held = {p["symbol"]: float(p["qty"]) for p in api.positions()}
        syms = [s.upper() for s in [a.symbol] + a.others]
        legs, qty = ap.closing_legs(syms, held)
        net = a.net
        if net is None:                                 # the natural price, as a_combo's
            net = ap.natural_net(legs, api.quotes(syms))
            if net is None:
                sys.exit("no quotes for every leg: give the net price with --net (negative: a credit)")
        o = api.submit(ap.legs_order(legs, qty, net))
        print(f"order {o.get('id')}: closing, {legs_text(legs)}, {qty} at a net {net:+.2f} per share: "
              f"{o.get('status')}")
    else:
        o = api.close(a.symbol.upper())
        print(f"order {o.get('id')}: {o.get('side')} {o.get('qty')} {o.get('symbol')} at market: {o.get('status')}")


def a_status(a, api):
    acct = api.account()
    print(f"equity {_n(acct.get('equity'))} USD (yesterday {_n(acct.get('last_equity'))}), cash "
          f"{_n(acct.get('cash'))}, options buying power {_n(acct.get('options_buying_power'))}")
    pos = api.positions()
    marks = {}
    if getattr(a, "marks", "none") != "none":
        marks = position_marks([p["symbol"] for p in pos if len(p["symbol"]) > 15], a.marks, a.port, a.quotes)
    for p in pos:
        m = marks.get(p["symbol"])
        extra = ""
        if m:
            extra = (f"  desk {_n(m.get('desk'), ',.3f')}" + (f"  LSV {_n(m.get('lsv'), ',.3f')}" if "lsv" in m else "")
                     + (f" (not a mark: {m['lsv_note']})" if m.get("lsv_note") else ""))
        print(f"  {p['symbol']:22s} {float(p['qty']):>+5g}  entry {_n(p.get('avg_entry_price'))}  now "
              f"{_n(p.get('current_price'))}  value {_n(p.get('market_value'))}  P&L {_n(p.get('unrealized_pl'), '+,.2f')}"
              + extra)
    a_orders(a, api)


def position_marks(symbols, kind: str = "desk", port: str = "auto", quotes: str = "alpaca") -> dict:
    """{OCC symbol: {"desk": USD, "vol": ..., "lsv": USD, ...}} for stock options (lsvfpga/equity_marks.py
    book_marks): per underlying one desk surface on its chain now (quotes: Alpaca's or Cboe's), and with kind
    "lsv" the engine's American prices (the board, or the simulator: minutes an option)."""
    from lsvfpga.equity_marks import book_marks

    def say(m):
        print(f"  marks: {m}", flush=True)
    if kind != "lsv":
        return book_marks(symbols, log=say, quotes=quotes)
    from lsvfpga import session
    from lsvfpga.client import LsvClient
    L, info = session.connect(port)
    try:
        if info["simulated"]:
            print(f"  (no board: {info['note']}; the simulator takes minutes an option)", flush=True)
        return book_marks(symbols, LsvClient(L, info), log=say, quotes=quotes)
    finally:
        session.close(L)


def a_orders(a, api):
    for o in api.orders("all" if getattr(a, "all", False) else "open"):
        legs = o.get("legs") or []
        what = (" / ".join(f"{l_['side']}{'' if str(l_.get('ratio_qty', '1')) == '1' else ' ' + str(l_['ratio_qty'])}"
                           f" {l_['symbol']}" for l_ in legs) if legs
                else f"{o.get('side')} {o.get('symbol')}")
        print(f"  {o['id'][:8]} {o.get('status'):10s} {what} x{o.get('qty')} {o.get('type')}"
              f"{' at ' + str(o.get('limit_price')) if o.get('limit_price') else ''}  {o.get('submitted_at', '')[:16]}")


def a_cancel(a, api):
    api.cancel(a.id)
    print(f"cancelled {a.id}")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--dir", default="~/lsv_runs", help="the records (and the service's marks)")
    venues = p.add_subparsers(dest="venue", required=True)

    d = venues.add_parser("deribit", help="crypto options, simulated on Deribit's live market")
    ds = d.add_subparsers(dest="cmd", required=True)
    x = ds.add_parser("init")
    x.add_argument("--cash", type=float, default=1000.0, help="USDC to start with")
    x.set_defaults(fn=d_init)
    x = ds.add_parser("chain")
    x.add_argument("cur", help="BTC or ETH")
    x.add_argument("expiry", help="23OCT26 or 2026-10-23")
    x.add_argument("--puts", action="store_true")
    x.add_argument("--width", type=float, default=10.0, help="strikes within this many per cent of the forward")
    x.set_defaults(fn=d_chain)
    x = ds.add_parser("quote")
    x.add_argument("instrument")
    x.set_defaults(fn=d_quote)
    for what in ("buy", "sell"):
        x = ds.add_parser(what)
        x.add_argument("instrument")
        x.add_argument("amount", type=float, help="in the underlying (BTC, ETH), a multiple of the minimum")
        x.add_argument("--limit", type=float, default=None, help="a limit price (USDC per unit) instead of market")
        x.add_argument("--days", type=float, default=None, help="a limit order's life (default: to expiry)")
        x.set_defaults(fn=d_trade, what=what)
    x = ds.add_parser("spread", help="sell one option and buy another, at market, both or neither")
    x.add_argument("sell")
    x.add_argument("buy")
    x.add_argument("amount", type=float)
    x.set_defaults(fn=d_spread)
    x = ds.add_parser("close")
    x.add_argument("instrument")
    x.add_argument("amount", type=float, nargs="?", default=None)
    x.set_defaults(fn=d_close)
    x = ds.add_parser("cancel")
    x.add_argument("id", type=int)
    x.set_defaults(fn=d_cancel)
    for name, fn in (("status", d_status), ("history", d_history), ("mark", d_mark)):
        ds.add_parser(name).set_defaults(fn=fn)

    al = venues.add_parser("alpaca", help="US stock options on Alpaca's paper account")
    als = al.add_subparsers(dest="cmd", required=True)
    als.add_parser("init").set_defaults(afn=a_init)
    als.add_parser("account").set_defaults(afn=a_account)
    x = als.add_parser("chain")
    x.add_argument("symbol")
    x.add_argument("expiry", help="2026-10-23")
    x.add_argument("--puts", action="store_true")
    x.add_argument("--width", type=float, default=10.0)
    x.add_argument("--marks", default="desk", choices=["desk", "lsv", "none"],
                   help="the desk's American marks (the computer), the LSV engine's too (the board), or none")
    x.add_argument("--port", default="auto", help="the board (lsv marks)")
    x.add_argument("--quotes", default="alpaca", choices=["alpaca", "cboe"], help=QUOTES_HELP)
    x.set_defaults(afn=a_chain)
    for what in ("buy", "sell"):
        x = als.add_parser(what)
        x.add_argument("symbol", help="OCC, e.g. AAPL261023C00250000")
        x.add_argument("qty", type=int, help="contracts (100 shares each)")
        x.add_argument("--limit", type=float, default=None, help="per share; market without it")
        x.add_argument("--gtc", action="store_true", help="until cancelled (default: the day)")
        x.set_defaults(afn=a_order, what=what)
    x = als.add_parser("spread", help="sell one option and buy another as one order (Alpaca's level 3)")
    x.add_argument("sell")
    x.add_argument("buy")
    x.add_argument("qty", type=int)
    x.add_argument("--net", type=float, default=None,
                   help="net price per share: negative a credit, positive a debit (default: bid and ask now)")
    x.add_argument("--gtc", action="store_true")
    x.add_argument("--closing", action="store_true", help="the legs close a spread held")
    x.set_defaults(afn=a_spread)
    x = als.add_parser("combo", help="two to four legs as one order (Alpaca's level 3): butterflies, condors, iron "
                                     "condors and flies, backspreads")
    x.add_argument("legs", nargs="+", metavar="LEG",
                   help="buy SYMBOL or sell SYMBOL, a ratio before the symbol if not 1: buy A sell 2 B buy C")
    x.add_argument("--qty", type=int, default=1, help="how many of the whole (default 1)")
    x.add_argument("--net", type=float, default=None,
                   help="net price per share of the whole: negative a credit, positive a debit (default: bid and "
                        "ask now)")
    x.add_argument("--gtc", action="store_true")
    x.set_defaults(afn=a_combo)
    x = als.add_parser("close")
    x.add_argument("symbol")
    x.add_argument("others", nargs="*", default=[],
                   help="the other legs of a spread or combination held (up to three): all closed in one order")
    x.add_argument("--net", type=float, default=None,
                   help="with legs: the net price per share (default: bid and ask now)")
    x.set_defaults(afn=a_close)
    x = als.add_parser("status")
    x.add_argument("--marks", default="none", choices=["desk", "lsv", "none"],
                   help="mark the positions: the desk's, the LSV engine's too")
    x.add_argument("--port", default="auto")
    x.add_argument("--quotes", default="alpaca", choices=["alpaca", "cboe"], help=QUOTES_HELP)
    x.set_defaults(afn=a_status)
    x = als.add_parser("orders")
    x.add_argument("--all", action="store_true")
    x.set_defaults(afn=a_orders)
    x = als.add_parser("cancel")
    x.add_argument("id")
    x.set_defaults(afn=a_cancel)

    a = p.parse_args()
    a.dir = os.path.expanduser(a.dir)
    try:
        if a.venue == "deribit":
            a.fn(a, pp.Deribit())
        elif a.afn is a_init:
            a_init(a)
        else:
            a.afn(a, ap.Alpaca())
    except (pp.PaperError, ap.AlpacaError) as e:
        sys.exit(f"error: {e}")
    except OSError as e:
        sys.exit(f"error: the network: {e}")


if __name__ == "__main__":
    main()
