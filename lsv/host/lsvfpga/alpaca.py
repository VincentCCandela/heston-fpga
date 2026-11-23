"""Paper trading of US stock options on Alpaca's paper account: Alpaca keeps the account, fills the orders against
the market's best prices and handles expiry (an option in the money by $0.01 or more is exercised); this module
sends the orders and records what the account holds.  Only Alpaca's paper endpoint is used: live trading is refused.

    ~/.config/lsv/alpaca.env (chmod 600), KEY=VALUE lines:
        ALPACA_KEY_ID=...          # the paper account's API key and secret (Alpaca's dashboard: the paper
        ALPACA_SECRET_KEY=...      # account, then API keys; they differ from a live account's)
    python3 -s lsv/host/paper.py alpaca init       # writes the file without the keys, owner-only

Alpaca's rules for options (its "levels"): covered calls and cash-secured puts (1); buying calls and puts (2);
orders of two to four legs (legs_order), every short leg covered by a long one in the same order (3).  A call sold
alone, uncovered, is never allowed.  Quantities are whole contracts of 100 shares; orders are market or limit, for
the day or until cancelled.  Without a market-data subscription the option quotes are Alpaca's free "indicative"
feed (real-time, but the quotes modified and the trades delayed); with Algo Trader Plus they are OPRA's.  The paper
account itself fills against the market's best prices.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Sequence, Tuple

CONFIG = os.path.expanduser("~/.config/lsv/alpaca.env")
TRADING = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
KEYS = ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")
MAX_LEGS = 4                                # Alpaca's multi-leg orders: two to four legs

EQUITY_HEADER = "time_utc,equity,cash,long_value,short_value,options_buying_power,positions,open_orders"
POSITIONS_HEADER = "time_utc,symbol,qty,avg_entry_price,current_price,market_value,unrealized_pl"


class AlpacaError(Exception):
    pass


def load(path: str = CONFIG) -> Dict[str, str]:
    """The keys: the file's KEY=VALUE lines, then the environment's over them."""
    cfg: Dict[str, str] = {}
    if os.path.exists(path):
        if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise AlpacaError(f"{path} can be read by others: chmod 600 {path}")
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    for k in KEYS:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def init(path: str = CONFIG) -> str:
    """Write the key file (owner-only) with empty lines for its owner to fill in."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        raise AlpacaError(f"{path} exists; edit it instead")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# lsv/host/lsvfpga/alpaca.py: Alpaca's PAPER account (paper-api.alpaca.markets).  Owner-only.\n"
                "# Alpaca's dashboard: the paper account, then API keys (a paper account's keys, not a live one's).\n"
                "ALPACA_KEY_ID=\nALPACA_SECRET_KEY=\n")
    return path


def ready(cfg: Optional[Dict[str, str]] = None) -> Optional[str]:
    """None if the keys are there, else what is missing."""
    try:
        cfg = load() if cfg is None else cfg
    except AlpacaError as e:
        return str(e)
    missing = [k for k in KEYS if not cfg.get(k)]
    return f"{CONFIG}: {', '.join(missing)} not set (paper.py alpaca init writes the file)" if missing else None


def occ(underlying: str, expiry: dt.date, call: bool, strike: float) -> str:
    """The OCC symbol: AAPL Jan 19 2024 100 call = AAPL240119C00100000."""
    return f"{underlying.upper()}{expiry:%y%m%d}{'C' if call else 'P'}{int(round(strike * 1000)):08d}"


def parse_occ(symbol: str):
    """(underlying, expiry date, call, strike) of an OCC symbol."""
    s = symbol.strip().upper()
    body, root = s[-15:], s[:-15]
    if len(s) < 16 or body[6] not in "CP" or not body[:6].isdigit() or not body[7:].isdigit():
        raise AlpacaError(f"{symbol} is not an option symbol (e.g. AAPL261023C00250000)")
    return root, dt.datetime.strptime(body[:6], "%y%m%d").date(), body[6] == "C", int(body[7:]) / 1000.0


def single(symbol: str, side: str, qty: int, limit: Optional[float] = None, tif: str = "day",
           intent: Optional[str] = None) -> dict:
    o = dict(symbol=symbol, qty=str(int(qty)), side=side, type="limit" if limit is not None else "market",
             time_in_force=tif)
    if limit is not None:
        o["limit_price"] = f"{limit:.2f}"
    if intent:
        o["position_intent"] = intent
    return o


Leg = Tuple[str, str, int, str]             # (side, OCC symbol, ratio, position_intent)


def parse_legs(words: Sequence[str]) -> List[Tuple[str, str, int]]:
    """A multi-leg order's legs from words, "buy SYM sell 2 SYM buy SYM" -> [(side, OCC symbol, ratio)]: each leg
    buy or sell, a whole number before the symbol for a ratio other than 1."""
    out, i = [], 0
    while i < len(words):
        side = words[i].lower()
        if side not in ("buy", "sell"):
            raise AlpacaError(f"{words[i]!r}: each leg starts with buy or sell (buy SYMBOL, sell 2 SYMBOL)")
        i += 1
        ratio = 1
        if i < len(words) and words[i].isdigit():
            ratio, i = int(words[i]), i + 1
        if i >= len(words):
            raise AlpacaError(f"{side}: no option symbol after it")
        parse_occ(words[i])
        out.append((side, words[i].upper(), ratio))
        i += 1
    return out


def intent(side: str, symbol: str, held: Dict[str, float]) -> str:
    """A leg's position_intent from what the account holds (symbol -> quantity, negative short): selling a symbol
    held long, or buying one held short, closes it; anything else opens."""
    q = held.get(symbol, 0.0)
    if side == "sell":
        return "sell_to_close" if q > 0 else "sell_to_open"
    return "buy_to_close" if q < 0 else "buy_to_open"


def legs_order(legs: Sequence[Leg], qty: int, net: float, tif: str = "day") -> dict:
    """Two to four legs as one order (Alpaca's "mleg"), qty of the whole, at a net limit price per share of the
    whole (each leg's price times its ratio, the bought less the sold): positive a debit (paid), negative a credit
    (received).  Alpaca's rules checked here: two to four legs, no symbol twice, the ratios whole and in lowest
    terms (1:2, not 2:4).  Its level 3 rule, every short leg covered by a long one in the same order, it applies
    itself."""
    if not 2 <= len(legs) <= MAX_LEGS:
        raise AlpacaError(f"{len(legs)} leg{'' if len(legs) == 1 else 's'}: an order of legs takes 2 to {MAX_LEGS}")
    syms = [s for _, s, _, _ in legs]
    if len(set(syms)) < len(syms):
        raise AlpacaError("a symbol twice in one order")
    ratios = [int(r) for _, _, r, _ in legs]
    if min(ratios) < 1 or math.gcd(*ratios) != 1:
        raise AlpacaError(f"ratios {':'.join(map(str, ratios))}: whole numbers in lowest terms (1:2, not 2:4)")
    for side, s, _, pi in legs:
        parse_occ(s)
        if side not in ("buy", "sell") or pi not in (f"{side}_to_open", f"{side}_to_close"):
            raise AlpacaError(f"{side} {s} ({pi}): buy or sell, to open or to close")
    if int(qty) < 1:
        raise AlpacaError(f"a quantity of {qty}")
    return dict(order_class="mleg", qty=str(int(qty)), type="limit", limit_price=f"{net:.2f}", time_in_force=tif,
                legs=[dict(symbol=s, ratio_qty=str(int(r)), side=side, position_intent=pi)
                      for side, s, r, pi in legs])


def spread(sell_symbol: str, buy_symbol: str, qty: int, net: float, tif: str = "day", close: bool = False) -> dict:
    """Two legs as one order (legs_order): sell one option, buy another, at a net price per share, positive for a
    debit (paid), negative for a credit (received).  close: the legs close a spread instead of opening it (the
    sold leg is then the one held long)."""
    act = "close" if close else "open"
    return legs_order([("sell", sell_symbol, 1, f"sell_to_{act}"), ("buy", buy_symbol, 1, f"buy_to_{act}")],
                      qty, net, tif)


def natural_net(legs: Sequence[Leg], snaps: Dict[str, dict]) -> Optional[float]:
    """An order's net price at the market now, per share of the whole: each leg bought at its ask and sold at its
    bid, times its ratio; positive a debit.  None if a leg has no such quote."""
    net = 0.0
    for side, s, r, _ in legs:
        q = (snaps.get(s) or {}).get("latestQuote") or {}
        p = float(q.get("ap" if side == "buy" else "bp") or 0)
        if p <= 0:
            return None
        net += r * p if side == "buy" else -r * p
    return round(net, 2)


def closing_legs(symbols: Sequence[str], held: Dict[str, float]) -> Tuple[List[Leg], int]:
    """The legs that close the positions in `symbols` as one order, and the order's quantity: each leg the side
    opposite to what is held, the ratios the held quantities in lowest terms and the quantity their common divisor
    (3 iron condors: four legs of ratio 1, quantity 3; a butterfly held +3 / -6 / +3: ratios 1:2:1, quantity 3)."""
    missing = [s for s in symbols if not held.get(s)]
    if missing:
        raise AlpacaError(f"the account holds no {', '.join(missing)}")
    qs = [int(round(abs(held[s]))) for s in symbols]
    g = math.gcd(*qs)
    return [("sell", s, q // g, "sell_to_close") if held[s] > 0 else ("buy", s, q // g, "buy_to_close")
            for s, q in zip(symbols, qs)], g


class Alpaca:
    """Alpaca's paper trading API and its market data, with the paper account's keys."""

    def __init__(self, cfg: Optional[Dict[str, str]] = None, trading: str = TRADING, data: str = DATA,
                 timeout: float = 20.0, transport=None):
        cfg = load() if cfg is None else cfg
        why = ready(cfg)
        if why:
            raise AlpacaError(why)
        if not trading.startswith("https://paper-api.alpaca.markets") and transport is None:
            raise AlpacaError(f"{trading} is not Alpaca's paper endpoint: this tool trades on paper only")
        self.trading, self.data, self.timeout = trading.rstrip("/"), data.rstrip("/"), timeout
        self.headers = {"APCA-API-KEY-ID": cfg["ALPACA_KEY_ID"], "APCA-API-SECRET-KEY": cfg["ALPACA_SECRET_KEY"],
                        "Accept": "application/json", "User-Agent": "heston-fpga/1.0"}
        self.transport = transport              # tests: (method, url, body) -> (status, json)

    def _req(self, method: str, url: str, params: Optional[dict] = None, body: Optional[dict] = None):
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if self.transport is not None:
            status, js = self.transport(method, url, body)
            if status >= 400:
                raise AlpacaError(f"Alpaca: {js.get('message', js) if isinstance(js, dict) else js} ({status})")
            return js
        data = json.dumps(body).encode() if body is not None else None
        headers = dict(self.headers, **({"Content-Type": "application/json"} if body is not None else {}))
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as f:
                raw = f.read()
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode() or "{}").get("message", str(e))
            except ValueError:
                msg = str(e)
            raise AlpacaError(f"Alpaca: {msg} ({e.code})") from None
        return json.loads(raw) if raw else None

    # ---- the account ----
    def account(self) -> dict:
        return self._req("GET", self.trading + "/v2/account")

    def clock(self) -> dict:
        return self._req("GET", self.trading + "/v2/clock")

    def positions(self) -> List[dict]:
        return self._req("GET", self.trading + "/v2/positions")

    def orders(self, status: str = "open", after: Optional[str] = None, limit: int = 100) -> List[dict]:
        return self._req("GET", self.trading + "/v2/orders",
                         dict(status=status, after=after, limit=limit, nested="true", direction="desc"))

    def fills(self, after: Optional[str] = None) -> List[dict]:
        return self._req("GET", self.trading + "/v2/account/activities/FILL",
                         dict(after=after, direction="asc", page_size=100))

    def submit(self, order: dict) -> dict:
        return self._req("POST", self.trading + "/v2/orders", body=order)

    def order(self, oid: str) -> dict:
        return self._req("GET", self.trading + f"/v2/orders/{oid}", dict(nested="true"))

    def cancel(self, oid: str):
        return self._req("DELETE", self.trading + f"/v2/orders/{oid}")

    def close(self, symbol: str) -> dict:
        return self._req("DELETE", self.trading + f"/v2/positions/{urllib.parse.quote(symbol)}")

    def contracts(self, underlying: str, expiration_date: Optional[str] = None, kind: Optional[str] = None) -> List[dict]:
        out, token = [], None
        while True:
            js = self._req("GET", self.trading + "/v2/options/contracts",
                           dict(underlying_symbols=underlying.upper(), expiration_date=expiration_date, type=kind,
                                limit=1000, page_token=token))
            got = js.get("option_contracts") or []
            out += got
            new = js.get("next_page_token") or js.get("page_token")
            if not new or new == token or not got:
                return out
            token = new

    # ---- market data ----
    def snapshots(self, underlying: str, **filters) -> Dict[str, dict]:
        """symbol -> snapshot (latestQuote bp/ap/bs/as/t, latestTrade p, ...) of an underlying's options, every page;
        filters: Alpaca's (expiration_date, expiration_date_lte, type, strike_price_gte, strike_price_lte, feed).
        Its feed without a subscription is the free indicative one, with Algo Trader Plus OPRA's."""
        out, token = {}, None
        while True:
            js = self._req("GET", self.data + f"/v1beta1/options/snapshots/{underlying.upper()}",
                           dict(filters, limit=1000, page_token=token))
            out.update(js.get("snapshots") or {})
            token = js.get("next_page_token")
            if not token:
                return out

    def chain(self, underlying: str, expiration_date: str, kind: Optional[str] = None,
              strike_gte: Optional[float] = None, strike_lte: Optional[float] = None) -> Dict[str, dict]:
        """symbol -> snapshot of one expiry's options (snapshots())."""
        return self.snapshots(underlying, expiration_date=expiration_date, type=kind, strike_price_gte=strike_gte,
                              strike_price_lte=strike_lte)

    def quotes(self, symbols: List[str]) -> Dict[str, dict]:
        js = self._req("GET", self.data + "/v1beta1/options/snapshots", dict(symbols=",".join(symbols)))
        return js.get("snapshots") or {}

    def stock(self, symbol: str) -> dict:
        return self._req("GET", self.data + f"/v2/stocks/{symbol.upper()}/snapshot", dict(feed="iex"))

    def bars(self, symbol: str, start: str, timeframe: str = "1Day") -> List[dict]:
        """The stock's bars from `start` (2026-09-01) on, oldest first (o, h, l, c, v, t), from IEX's feed (free)."""
        out, token = [], None
        while True:
            js = self._req("GET", self.data + f"/v2/stocks/{symbol.upper()}/bars",
                           dict(timeframe=timeframe, start=start, feed="iex", adjustment="all", limit=1000,
                                page_token=token))
            out += js.get("bars") or []
            token = js.get("next_page_token")
            if not token:
                return out


def _append(path: str, header: str, row: list):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        if new:
            f.write(header + "\n")
        csv.writer(f).writerow(row)


def look(run_dir: str, api: Optional[Alpaca] = None, now: Optional[dt.datetime] = None):
    """The paper account's equity and positions into <run_dir>/paper/alpaca_equity.csv and alpaca_positions.csv,
    and its fills since the last look (lsv_service.py notifies them): (line, events)."""
    api = api or Alpaca()
    now = now or dt.datetime.now(dt.timezone.utc)
    d = os.path.join(os.path.expanduser(run_dir), "paper")
    os.makedirs(d, exist_ok=True)
    acct, pos, opn = api.account(), api.positions(), api.orders("open")
    t = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    _append(os.path.join(d, "alpaca_equity.csv"), EQUITY_HEADER,
            [t, acct.get("equity"), acct.get("cash"), acct.get("long_market_value"), acct.get("short_market_value"),
             acct.get("options_buying_power"), len(pos), len(opn)])
    for p in pos:
        _append(os.path.join(d, "alpaca_positions.csv"), POSITIONS_HEADER,
                [t, p.get("symbol"), p.get("qty"), p.get("avg_entry_price"), p.get("current_price"),
                 p.get("market_value"), p.get("unrealized_pl")])
    state_path = os.path.join(d, "alpaca_state.json")
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    events = []
    after = state.get("last_fill")
    if after:
        for f_ in api.fills(after):
            events.append(f"{f_.get('side')} {f_.get('qty')} {f_.get('symbol')} at {f_.get('price')} "
                          f"({f_.get('transaction_time', '')[:16].replace('T', ' ')} UTC)")
            after = max(after, f_.get("transaction_time") or after)
    else:
        after = t
    state["last_fill"] = after
    tmp = f"{state_path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, state_path)
    eq = float(acct.get("equity") or 0)
    last = float(acct.get("last_equity") or eq)
    line = (f"alpaca paper: equity {eq:,.2f} USD ({eq - last:+,.2f} today), {len(pos)} position"
            f"{'' if len(pos) == 1 else 's'}, {len(opn)} open order{'' if len(opn) == 1 else 's'}")
    return line, events
