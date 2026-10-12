"""Market-data sources: live trades over websockets, the option chain over
HTTPS, and recorded files for replay.

Every trade source yields (time_s, price, size) with time in seconds since
the Unix epoch.  Each venue has a pure parser (one decoded JSON message ->
list of trades) and shares one reconnecting websocket loop.

STATUS - read this before trusting it.  URLs, subscribe requests and
message layouts were checked against each venue's API documentation on
2026-10-04, and the parsers are unit-tested (host/selftest.py) on the
documentation's own example messages; the Deribit REST parser also on a real
response saved in host/data/.  The websocket loop itself has NOT been run
against the live endpoints: the machine this was written on could not open
connections to them.  Expect to spend a few minutes on first contact -
`python3 host/live.py --probe <venue>` prints what a feed sends.

All four feeds are free and need no account:

    coinbase   wss://ws-feed.exchange.coinbase.com     channel "matches"      BTC-USD
               (the venue warns that this channel may drop messages under load)
    kraken     wss://ws.kraken.com/v2                  channel "trade"        BTC/USD
    deribit    wss://www.deribit.com/ws/api/v2             trades.<inst>.100ms    BTC-PERPETUAL
               (trades batched every 100 ms; the unbatched "raw" interval needs an account)
    binance    wss://stream.binance.com:9443/ws        <symbol>@trade         BTCUSDT
               (not served to US addresses; binance.us runs the same protocol
               at wss://stream.binance.us:9443/ws)
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import json
import urllib.request
from typing import AsyncIterator, Callable, Dict, Iterator, List, Optional, Tuple

from . import market

Trade = Tuple[float, float, float]


def iso_to_epoch(ts: str) -> float:
    """'2023-09-25T07:49:37.708706Z' -> seconds since the epoch (any number of fraction digits)."""
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1]
    if "+" in s[10:]:
        s = s[:s.index("+", 10)]
    frac = 0.0
    if "." in s:
        s, f = s.split(".", 1)
        frac = float("0." + f) if f else 0.0
    d = dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return d.timestamp() + frac


# ----------------------------------------------------------------------
# parsers
# ----------------------------------------------------------------------
def parse_coinbase(msg: dict) -> List[Trade]:
    if msg.get("type") in ("match", "last_match"):
        return [(iso_to_epoch(msg["time"]), float(msg["price"]), float(msg["size"]))]
    return []


def parse_kraken(msg: dict) -> List[Trade]:
    if msg.get("channel") == "trade" and msg.get("type") in ("update", "snapshot"):
        return [(iso_to_epoch(d["timestamp"]), float(d["price"]), float(d["qty"])) for d in msg.get("data", [])]
    return []


def parse_deribit(msg: dict) -> List[Trade]:
    p = msg.get("params")
    if msg.get("method") == "subscription" and p and str(p.get("channel", "")).startswith("trades."):
        return [(d["timestamp"] / 1000.0, float(d["price"]), float(d["amount"])) for d in p.get("data", [])]
    return []


def parse_binance(msg: dict) -> List[Trade]:
    if msg.get("e") == "trade":
        return [(msg["T"] / 1000.0, float(msg["p"]), float(msg["q"]))]
    return []


VENUES: Dict[str, dict] = {
    "coinbase": dict(
        url=lambda sym: "wss://ws-feed.exchange.coinbase.com",
        subscribe=lambda sym: {"type": "subscribe", "product_ids": [sym], "channels": ["matches"]},
        parse=parse_coinbase, symbol="BTC-USD"),
    "kraken": dict(
        url=lambda sym: "wss://ws.kraken.com/v2",
        subscribe=lambda sym: {"method": "subscribe", "params": {"channel": "trade", "symbol": [sym], "snapshot": False}},
        parse=parse_kraken, symbol="BTC/USD"),
    "deribit": dict(
        url=lambda sym: "wss://www.deribit.com/ws/api/v2",
        subscribe=lambda sym: {"jsonrpc": "2.0", "id": 1, "method": "public/subscribe",
                               "params": {"channels": [f"trades.{sym}.100ms"]}},
        parse=parse_deribit, symbol="BTC-PERPETUAL"),
    "binance": dict(
        url=lambda sym: f"wss://stream.binance.com:9443/ws/{sym.lower()}@trade",
        subscribe=lambda sym: None,
        parse=parse_binance, symbol="BTCUSDT"),
}


async def live_trades(venue: str, symbol: Optional[str] = None, reconnect: bool = True,
                      on_status: Optional[Callable[[str], None]] = None,
                      url: Optional[str] = None) -> AsyncIterator[Trade]:
    """Trades from a venue's public websocket, reconnecting with back-off.
    `url` overrides the venue's address (binance.us, a test server, ...)."""
    import websockets                       # pip install websockets

    v = VENUES[venue]
    sym = symbol or v["symbol"]
    target = url or v["url"](sym)
    back = 1.0
    while True:
        try:
            async with websockets.connect(target, ping_interval=20, max_queue=8192) as ws:
                sub = v["subscribe"](sym)
                if sub is not None:
                    await ws.send(json.dumps(sub))
                if on_status:
                    on_status(f"{venue}: connected to {target}" + (f", subscribed to {sym}" if sub is not None else ""))
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        trades = v["parse"](msg)
                        if trades:
                            back = 1.0          # data is flowing: forget earlier failures
                        for tr in trades:
                            yield tr
            err = "connection closed by the venue"
        except asyncio.CancelledError:
            raise
        except Exception as e:              # network errors of every kind
            if not reconnect:
                raise
            err = f"{type(e).__name__}: {e}"
        if not reconnect:
            return
        if on_status:
            on_status(f"{venue}: {err}; reconnecting in {back:.0f} s")
        await asyncio.sleep(back)
        back = min(2.0 * back, 30.0)


# ----------------------------------------------------------------------
# option chain (Deribit REST)
# ----------------------------------------------------------------------
DERIBIT_SUMMARY = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={cur}&kind=option"


def chain_from_response(js: dict) -> Tuple[List[market.OptionRow], dt.datetime]:
    """Decoded get_book_summary_by_currency response -> (rows, snapshot time)."""
    if not isinstance(js, dict) or not isinstance(js.get("result"), list):
        err = js.get("error") if isinstance(js, dict) else None
        raise ValueError("Deribit: " + (str(err.get("message", err)) if isinstance(err, dict) else "unexpected response"))
    res = js["result"]
    if not res:
        raise ValueError("Deribit: the response lists no options")
    stamps = [e["creation_timestamp"] for e in res if e.get("creation_timestamp")]
    if stamps:
        ms = max(stamps)
    elif "usOut" in js:
        ms = js["usOut"] / 1000.0
    else:
        raise ValueError("the response carries no timestamp")
    return market.rows_from_summary(res), dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone.utc)


def fetch_deribit_chain(currency: str = "BTC", timeout: float = 15.0,
                        url: Optional[str] = None) -> Tuple[List[market.OptionRow], dt.datetime]:
    """Every option of a currency in one HTTPS request (public, no account).
    Raises OSError on network and HTTP errors, ValueError on a response that
    is not a chain.  `url` replaces Deribit's address (a test server)."""
    req = urllib.request.Request(url or DERIBIT_SUMMARY.format(cur=currency),
                                 headers={"User-Agent": "heston-fpga/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        try:
            js = json.load(f)
        except ValueError:
            raise ValueError("Deribit: the response is not JSON") from None
    return chain_from_response(js)


DERIBIT_TRADES = ("https://{host}/api/v2/public/get_last_trades_by_currency_and_time?currency={cur}&kind=option"
                  "&start_timestamp={t0}&end_timestamp={t1}&count=1000&sorting=asc")


def fetch_deribit_option_trades(currency: str, start: dt.datetime, end: dt.datetime, timeout: float = 30.0,
                                url: Optional[str] = None) -> List[dict]:
    """Every option trade of a currency between two times (public, no account): Deribit's trade records
    (instrument_name, price in the underlying, iv in per cent, index_price, amount, timestamp in ms, ...).
    The archive (history.deribit.com) is asked first, the live API if it has nothing; pages of 1000 are
    followed.  `url` replaces the address, with {host} {cur} {t0} {t1} in it (a test server)."""
    t0, t1 = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    for host in ("history.deribit.com", "www.deribit.com"):
        out: List[dict] = []
        t = t0
        while True:
            req = urllib.request.Request((url or DERIBIT_TRADES).format(host=host, cur=currency, t0=t, t1=t1),
                                         headers={"User-Agent": "heston-fpga/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as f:
                res = json.load(f).get("result", {})
            page = res.get("trades", [])
            out += page
            if not res.get("has_more") or not page:
                break
            t = int(page[-1]["timestamp"]) + 1
        if out:
            seen = set()
            return [tr for tr in out if not (tr["trade_id"] in seen or seen.add(tr["trade_id"]))]
    return []


# ----------------------------------------------------------------------
# recorded files
# ----------------------------------------------------------------------
def read_trades_csv(path: str) -> Iterator[Trade]:
    """time_s,price,size per line ('#' comments and a header line are skipped)."""
    with open(path) as f:
        for line in f:
            if not line.strip() or line.startswith("#") or not (line[0].isdigit() or line[0] == "-"):
                continue
            p = line.strip().split(",")
            yield float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 and p[2] else 0.0


def read_bars_csv(path: str) -> Tuple[List[float], List[float]]:
    """tick_ms,open,high,low,close per line -> (bar start times in s, closes)."""
    t: List[float] = []
    c: List[float] = []
    with open(path) as f:
        for row in csv.reader(l for l in f if l.strip() and not l.startswith("#")):
            if not row[0][0].isdigit():
                continue
            t.append(float(row[0]) / 1000.0)
            c.append(float(row[4]))
    return t, c


class TradeRecorder:
    """Appends trades to a CSV that read_trades_csv can replay."""
    def __init__(self, path: str):
        self.f = open(path, "a", buffering=1)
        if self.f.tell() == 0:
            self.f.write("time_s,price,size\n")

    def add(self, t: float, price: float, size: float):
        self.f.write(f"{t:.6f},{price:.10g},{size:.10g}\n")

    def close(self):
        self.f.close()
