"""Paper trading on Deribit's USDC-settled options, with no account and no money: public market data only.

    orders     filled against Deribit's live order book: at market, the book walked from the best price; a limit
               order fills at its price once the other side of the market reaches it (checked whenever the account
               is looked at: every cycle of lsv_service.py, every command of paper.py).  Deribit's amounts: whole
               multiples of the instrument's minimum (0.01 BTC for BTC_USDC, 0.1 ETH for ETH_USDC), prices on its
               ticks
    fees       Deribit's: a trade pays the instrument's commission (0.03 % of the underlying) and at most 12.5 % of
               the option's price; an option that pays at expiry pays a delivery fee of 0.015 % of the underlying,
               at most 12.5 % of what it pays, except daily options.  A spread's legs pay one fee each (Deribit's
               discount for combinations is left out)
    margin     an estimate of Deribit's standard margin, each short option alone (the legs of a spread are not
               offset): initial max(0.15 S - OTM, 0.10 S) + mark, maintenance 0.075 S + mark, per unit, S the
               option's underlying (its expiry's forward).  An order is refused when the cash after it would not
               cover the initial margin; an account below the maintenance margin is where Deribit would start
               closing positions (lsv_service.py raises an alert)
    marks      Deribit's mark price, bid and ask; the service's own marks (the desk surface's and the LSV model's,
               from <dir>/latest_<CUR>.json) for BTC and ETH
    settlement at Deribit's delivery price of the option's index on its expiry day (published after 08:00 UTC)

Everything is in USDC, prices per one unit of the underlying as Deribit quotes them.  The account lives in
<dir>/paper/: account.json (cash, positions, open orders), trades.csv (every fill and settlement), marks.csv and
equity.csv (one line per position and one per look); a lock file makes the service and paper.py take turns.
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import fcntl
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

DERIBIT = "https://www.deribit.com/api/v2/"
FEE_CAP = 0.125            # a trade's or a delivery's fee: at most this fraction of the option's price
DELIVERY_FEE = 0.00015     # of the underlying, for an option that pays at expiry (not daily options)
IM_BASE, IM_FLOOR, MM_BASE = 0.15, 0.10, 0.075      # the standard margin of a short option (module docstring)
YEAR = 365.0 * 86400.0
EPS = 1e-9

TRADES_HEADER = "time_utc,id,instrument,side,amount,price,fee,kind,cash_after,note"
MARKS_HEADER = ("time_utc,instrument,amount,avg_price,bid,ask,mark,desk,lsv,underlying,pnl_mark,pnl_close,"
                "im_est,mm_est")
EQUITY_HEADER = "time_utc,cash,positions_mark,equity,pnl,realized,fees,im_est,mm_est,positions,open_orders"


class PaperError(Exception):
    """An order that cannot be done, said in words (paper.py prints it)."""


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---- market data ---------------------------------------------------------------------------------------------
class Deribit:
    """Deribit's public API (no account).  Raises PaperError for what Deribit refuses, OSError for the network."""

    def __init__(self, base: str = DERIBIT, timeout: float = 15.0):
        self.base, self.timeout = base, timeout
        self._inst: Dict[str, dict] = {}
        self._delivery: Dict[str, Dict[str, float]] = {}

    def _get(self, method: str, **params):
        url = self.base + method + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "heston-fpga/1.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as f:
                js = json.load(f)
        except urllib.error.HTTPError as e:
            try:
                msg = json.load(e).get("error", {}).get("message", str(e))
            except ValueError:
                msg = str(e)
            raise PaperError(f"Deribit: {msg} ({method} {params})") from None
        if "result" not in js:
            raise PaperError(f"Deribit: {js.get('error', js)}")
        return js["result"]

    def instrument(self, name: str) -> dict:
        if name not in self._inst:
            self._inst[name] = self._get("public/get_instrument", instrument_name=name)
        return self._inst[name]

    def ticker(self, name: str) -> dict:
        return self._get("public/ticker", instrument_name=name)

    def book(self, name: str, depth: int = 20) -> dict:
        return self._get("public/get_order_book", instrument_name=name, depth=depth)

    def summary(self, currency: str = "USDC") -> List[dict]:
        return self._get("public/get_book_summary_by_currency", currency=currency, kind="option")

    def delivery_price(self, index: str, day: dt.date, now: Optional[dt.datetime] = None) -> Optional[float]:
        """The index's delivery price on that day (None until Deribit publishes it, after 08:00 UTC)."""
        key = day.isoformat()
        got = self._delivery.setdefault(index, {})
        if key not in got:
            back = max(10, min(1000, ((now or utcnow()).date() - day).days + 5))
            for r in self._get("public/get_delivery_prices", index_name=index, count=back)["data"]:
                got[r["date"]] = float(r["delivery_price"])
        return got.get(key)


# ---- prices --------------------------------------------------------------------------------------------------
def black(F: float, K: float, T: float, vol: float, call: bool) -> float:
    """Black's price, undiscounted (as the chain's), per unit of the underlying."""
    if T <= 0.0 or vol <= 0.0:
        return max(F - K, 0.0) if call else max(K - F, 0.0)
    s = vol * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * s * s) / s

    def N(x):
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    c = F * N(d1) - K * N(d1 - s)
    return c if call else c - F + K


def tick_of(inst: dict, price: float) -> float:
    t = float(inst["tick_size"])
    for st in inst.get("tick_size_steps") or []:
        if price > float(st["above_price"]) + EPS:
            t = float(st["tick_size"])
    return t


def trade_fee(inst: dict, index_price: float, price: float, amount: float, maker: bool = False) -> float:
    rate = float(inst["maker_commission" if maker else "taker_commission"])
    return min(rate * index_price * amount, FEE_CAP * price * amount)


def delivery_fee(period: str, S: float, value: float, amount: float) -> float:
    if period == "day" or value <= 0.0:
        return 0.0
    return min(DELIVERY_FEE * S * amount, FEE_CAP * value * amount)


def margin(amount: float, strike: float, call: bool, S: float, mark: float) -> Tuple[float, float]:
    """(initial, maintenance) of a position, the estimate of Deribit's standard margin: 0 for a long option."""
    if amount >= 0.0:
        return 0.0, 0.0
    a = -amount
    otm = max(strike - S, 0.0) if call else max(S - strike, 0.0)
    return a * (max(IM_BASE * S - otm, IM_FLOOR * S) + mark), a * (MM_BASE * S + mark)


def payoff(strike: float, call: bool, S: float) -> float:
    return max(S - strike, 0.0) if call else max(strike - S, 0.0)


def our_marks(run_dir: str, name: str, now: dt.datetime, F_now: Optional[float] = None) -> Optional[dict]:
    """The service's marks of a USDC option, from <run_dir>/latest_<CUR>.json: the desk surface's and the LSV
    model's prices (USDC per unit), at the listed inverse option of the same expiry and strike, or between two
    strikes of that expiry (vols linear in k).  With F_now (Deribit's forward now) each strike keeps the
    snapshot's vol and is priced at F_now: the snapshot is up to a cycle old, and a few minutes' move of the
    forward would otherwise show as a difference of marks.  None for another currency, an expiry the service did
    not price, or a strike outside its quotes."""
    cur = name.split("_")[0]
    try:
        with open(os.path.join(run_dir, f"latest_{cur}.json")) as f:
            js = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        _, day, k_s, t = name.split("-")
    except ValueError:
        return None
    K, call = float(k_s), t == "C"
    rows = [q for q in js.get("quotes_table") or [] if q["instrument"].split("-")[1] == day]
    if not rows:
        return None
    snap = parse_time(js["snapshot_utc"])
    T = max(float(rows[0]["T"]) - (now - snap).total_seconds() / YEAR, 0.0)
    F = float(rows[0]["instrument"].split("-")[2]) / math.exp(float(rows[0]["k"]))      # k = ln(K / F)
    k = math.log(K / F)
    exact = [q for q in rows if float(q["instrument"].split("-")[2]) == K]
    out = dict(F=F, T=T, age_min=(now - snap).total_seconds() / 60.0, desk=None, lsv=None)

    def iv_at(field):
        pts = sorted({(float(q["k"]), float(q[field])) for q in rows if q.get(field) not in (None, "")
                      and math.isfinite(float(q[field]))})
        if exact:
            v = [float(q[field]) for q in exact if q.get(field) not in (None, "") and math.isfinite(float(q[field]))]
            if v:
                return sum(v) / len(v)
        for (k0, v0), (k1, v1) in zip(pts, pts[1:]):
            if k0 <= k <= k1:
                return v0 if k1 == k0 else v0 + (v1 - v0) * (k - k0) / (k1 - k0)
        return None
    Fp = F_now or F
    out["F_used"] = Fp
    dv = iv_at("desk_iv")
    if dv is not None:
        out["desk"] = black(Fp, K, T, dv, call)
    same = [q for q in exact if (q["type"] == "call") == call and q.get("lsv_price_fwd") not in (None, "")
            and math.isfinite(float(q["lsv_price_fwd"]))]
    if same and js.get("lsv_ok") and not F_now:
        out["lsv"] = float(same[0]["lsv_price_fwd"]) * F
    elif js.get("lsv_ok"):
        lv = iv_at("lsv_iv")
        if lv is not None:
            out["lsv"] = black(Fp, K, T, lv, call)
    return out


def instrument_meta(market: "Deribit", name: str) -> Tuple[dict, dict]:
    """Deribit's description of a USDC-settled option, and what a position keeps of it."""
    try:
        inst = market.instrument(name)
    except PaperError:
        hint = ""
        parts = name.split("-")
        if len(parts) == 4 and "_" not in parts[0]:
            hint = f"; paper trading uses Deribit's USDC-settled options, e.g. {parts[0]}_USDC-{'-'.join(parts[1:])}"
        raise PaperError(f"Deribit has no instrument {name}{hint}") from None
    if inst.get("kind") != "option" or inst.get("settlement_currency") != "USDC":
        parts = name.split("-")
        hint = (f": its USDC-settled twin is {parts[0]}_USDC-{'-'.join(parts[1:])}"
                if len(parts) == 4 and "_" not in parts[0] and inst.get("kind") == "option" else "")
        raise PaperError(f"{name} is not a USDC-settled option (paper trading keeps its account in USDC){hint}")
    exp = dt.datetime.fromtimestamp(inst["expiration_timestamp"] / 1000.0, dt.timezone.utc)
    meta = dict(instrument=name, strike=float(inst["strike"]), type=inst["option_type"], expiry_utc=iso(exp),
                index=inst["price_index"], period=inst.get("settlement_period", ""),
                min_amount=float(inst["min_trade_amount"]), underlying=name.split("_")[0])
    return inst, meta


# ---- the account ---------------------------------------------------------------------------------------------
def paper_dir(run_dir: str) -> str:
    return os.path.join(os.path.expanduser(run_dir), "paper")


def exists(run_dir: str) -> bool:
    return os.path.exists(os.path.join(paper_dir(run_dir), "account.json"))


@contextlib.contextmanager
def locked(run_dir: str, wait: float = 60.0):
    """The account for this process alone (the service's look and paper.py's commands take turns)."""
    d = paper_dir(run_dir)
    os.makedirs(d, exist_ok=True)
    fd = os.open(os.path.join(d, ".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    t0 = time.time()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() - t0 > wait:
                    raise PaperError(f"the paper account in {d} is busy (another paper.py or the service)")
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def _append(path: str, header: str, row: list):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            f.write(header + "\n")
        w.writerow(row)


class Account:
    def __init__(self, run_dir: str, state: dict):
        self.run_dir = os.path.expanduser(run_dir)
        self.dir = paper_dir(run_dir)
        self.s = state

    # -- files --
    @classmethod
    def create(cls, run_dir: str, cash: float, now: Optional[dt.datetime] = None) -> "Account":
        if exists(run_dir):
            raise PaperError(f"{paper_dir(run_dir)} has an account already; move that directory away for a new one")
        os.makedirs(paper_dir(run_dir), exist_ok=True)
        acct = cls(run_dir, dict(version=1, created_utc=iso(now or utcnow()), currency="USDC", start_cash=cash,
                                 cash=cash, realized=0.0, fees=0.0, positions={}, orders=[], next_id=1))
        acct.save()
        return acct

    @classmethod
    def load(cls, run_dir: str) -> "Account":
        try:
            with open(os.path.join(paper_dir(run_dir), "account.json")) as f:
                return cls(run_dir, json.load(f))
        except FileNotFoundError:
            raise PaperError(f"no paper account in {paper_dir(run_dir)}: paper.py init makes one") from None

    def save(self):
        path = os.path.join(self.dir, "account.json")
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, path)

    @property
    def positions(self) -> Dict[str, dict]:
        return self.s["positions"]

    @property
    def orders(self) -> List[dict]:
        return self.s["orders"]

    # -- bookkeeping --
    def _record(self, now, oid, name, side, amount, price, fee, kind, note=""):
        _append(os.path.join(self.dir, "trades.csv"), TRADES_HEADER,
                [iso(now), oid, name, side, f"{amount:g}", f"{price:.6g}", f"{fee:.6f}", kind,
                 f"{self.s['cash']:.6f}", note])

    def book_trade(self, meta: dict, qty: float, price: float, fee: float, kind: str, now: dt.datetime,
                   oid: int = 0, note: str = ""):
        """A fill of qty units (+ bought, - sold) at price: the cash, the position, the realized P&L, the fees."""
        name = meta["instrument"]
        pos = self.positions.get(name)
        old = pos["amount"] if pos else 0.0
        new = old + qty
        if pos and abs(old) > EPS and (old > 0) != (qty > 0):          # reduces it, perhaps past zero
            closed = min(abs(qty), abs(old))
            self.s["realized"] += closed * (price - pos["avg_price"]) * (1.0 if old > 0 else -1.0)
            avg = price if abs(qty) > abs(old) + EPS else pos["avg_price"]
        else:
            avg = price if not pos or abs(old) < EPS else (abs(old) * pos["avg_price"] + abs(qty) * price) / abs(new)
        self.s["cash"] += -qty * price - fee
        self.s["fees"] += fee
        if abs(new) < EPS:
            self.positions.pop(name, None)
        else:
            p = dict(meta) if not pos else pos
            p.update(amount=round(new, 9), avg_price=avg)
            p.setdefault("opened_utc", iso(now))
            self.positions[name] = p
        self._record(now, oid, name, "buy" if qty > 0 else "sell", abs(qty), price, fee, kind, note)

    # -- valuation --
    def value(self, market: "Deribit", now: dt.datetime, with_ours: bool = True) -> dict:
        """Every position at Deribit's marks (and the service's), the equity and the margin estimate."""
        rows, im, mm, val = [], 0.0, 0.0, 0.0
        for name, p in sorted(self.positions.items()):
            t = None
            try:
                t = market.ticker(name)
            except (PaperError, OSError):
                pass
            call = p["type"] == "call"
            if t is not None and t.get("mark_price") is not None:
                mark, bid, ask = float(t["mark_price"]), t.get("best_bid_price"), t.get("best_ask_price")
                S = float(t.get("underlying_price") or t.get("index_price"))
                p.update(last_mark=mark, last_underlying=S)
            else:                                   # expired, or Deribit unreachable: the last known
                mark, bid, ask, S = p.get("last_mark", p["avg_price"]), None, None, p.get("last_underlying", 0.0)
            a = p["amount"]
            i, m = margin(a, p["strike"], call, S, mark)
            im, mm, val = im + i, mm + m, val + a * mark
            close = ask if a < 0 else bid
            ours = our_marks(self.run_dir, name, now, S if t is not None else None) if with_ours else None
            rows.append(dict(instrument=name, amount=a, avg_price=p["avg_price"], bid=bid or None, ask=ask or None,
                             mark=mark, desk=(ours or {}).get("desk"), lsv=(ours or {}).get("lsv"), underlying=S,
                             pnl_mark=a * (mark - p["avg_price"]),
                             pnl_close=None if not close else a * (float(close) - p["avg_price"]),
                             im=i, mm=m, expiry_utc=p["expiry_utc"], greeks=(t or {}).get("greeks")))
        eq = self.s["cash"] + val
        return dict(rows=rows, cash=self.s["cash"], positions_mark=val, equity=eq, pnl=eq - self.s["start_cash"],
                    im=im, mm=mm, free=self.s["cash"] - im)

    # -- orders --
    def _meta(self, market: "Deribit", name: str) -> Tuple[dict, dict]:
        return instrument_meta(market, name)

    @staticmethod
    def _check_amount(inst: dict, name: str, amount: float):
        step = float(inst["min_trade_amount"])
        n = amount / step
        if amount < step - EPS or abs(n - round(n)) > 1e-6:
            raise PaperError(f"{name} trades in whole multiples of {step:g} {name.split('_')[0]} "
                             f"(the minimum); {amount:g} is not one")

    def _walk(self, market: "Deribit", name: str, side: str, amount: float, limit: Optional[float] = None) -> float:
        """The average price of amount sold into the bids (bought from the asks), from the best price on; with a
        limit, only at that price or better."""
        b = market.book(name)
        levels = b["bids"] if side == "sell" else b["asks"]
        if not levels:
            raise PaperError(f"nobody {'bids for' if side == 'sell' else 'offers'} {name} now")
        left, cost = amount, 0.0
        for price, size in levels:
            if limit is not None and (float(price) < limit - EPS if side == "sell" else float(price) > limit + EPS):
                break
            take = min(left, float(size))
            cost += take * float(price)
            left -= take
            if left <= EPS:
                return cost / amount
        where = "" if limit is None else f" at {limit:,.2f} or better"
        raise PaperError(f"the book of {name} has only {amount - left:g} on the {'bid' if side == 'sell' else 'ask'} "
                         f"side{where}")

    def _margin_after(self, market, now, fills: List[Tuple[dict, float, float, float]]) -> Tuple[float, float]:
        """(cash, initial margin) after these fills (meta, qty, price, fee), at Deribit's marks of now."""
        cash = self.s["cash"] - sum(q * p + f for _, q, p, f in fills)
        amounts = {n: p["amount"] for n, p in self.positions.items()}
        metas = {n: p for n, p in self.positions.items()}
        for meta, q, _, _ in fills:
            amounts[meta["instrument"]] = amounts.get(meta["instrument"], 0.0) + q
            metas.setdefault(meta["instrument"], meta)
        im = 0.0
        for n, a in amounts.items():
            if a < -EPS:
                t = market.ticker(n)
                S = float(t.get("underlying_price") or t.get("index_price"))
                im += margin(a, metas[n]["strike"], metas[n]["type"] == "call", S, float(t["mark_price"]))[0]
        return cash, im

    def _need_margin(self, market, now, fills):
        cash, im = self._margin_after(market, now, fills)
        if cash < im - EPS:
            raise PaperError(f"not enough margin: the cash after it would be {cash:,.2f} USDC against an initial "
                             f"margin of {im:,.2f} (an estimate of Deribit's standard margin)")

    def trade(self, market: "Deribit", legs: List[tuple], now: Optional[dt.datetime] = None,
              note: str = "") -> List[str]:
        """At market, every leg or none: [(side, instrument, amount)], or (side, instrument, amount, limit) for a
        leg that takes only prices at its limit or better."""
        now = now or utcnow()
        fills = []
        for leg in legs:
            side, name, amount = leg[:3]
            limit = leg[3] if len(leg) > 3 else None
            if side not in ("buy", "sell"):
                raise PaperError(f"buy or sell, not {side}")
            inst, meta = self._meta(market, name)
            if parse_time(meta["expiry_utc"]) <= now:
                raise PaperError(f"{name} has expired")
            self._check_amount(inst, name, amount)
            price = self._walk(market, name, side, amount, limit)
            idx = float(market.ticker(name)["index_price"])
            fee = trade_fee(inst, idx, price, amount)
            fills.append((meta, amount if side == "buy" else -amount, price, fee))
        self._need_margin(market, now, fills)
        out = []
        for meta, q, price, fee in fills:
            oid = self.s["next_id"]
            self.s["next_id"] += 1
            self.book_trade(meta, q, price, fee, "market", now, oid, note)
            out.append(f"#{oid} {'bought' if q > 0 else 'sold'} {abs(q):g} {meta['instrument']} at {price:,.2f} "
                       f"(fee {fee:.2f}): {abs(q) * price:,.2f} USDC {'paid' if q > 0 else 'received'}")
        self.save()
        return out

    def place(self, market: "Deribit", side: str, name: str, amount: float, limit: float,
              days: Optional[float] = None, now: Optional[dt.datetime] = None) -> List[str]:
        """A limit order.  One the market can fill now trades at once, at the market's prices (at the limit or
        better), as on Deribit; another waits, and fills at its price once the market's best bid (to sell) or ask
        (to buy) reaches it."""
        now = now or utcnow()
        if side not in ("buy", "sell"):
            raise PaperError(f"buy or sell, not {side}")
        inst, meta = self._meta(market, name)
        if parse_time(meta["expiry_utc"]) <= now:
            raise PaperError(f"{name} has expired")
        self._check_amount(inst, name, amount)
        tk = tick_of(inst, limit)
        if limit <= 0 or abs(limit / tk - round(limit / tk)) > 1e-6:
            raise PaperError(f"{name}'s prices go in steps of {tk:g} USDC at that level; {limit:g} is not one")
        t = market.ticker(name)
        best = t.get("best_bid_price") if side == "sell" else t.get("best_ask_price")
        if best and (float(best) >= limit - EPS if side == "sell" else float(best) <= limit + EPS):
            return self.trade(market, [(side, name, amount, limit)], now, note=f"limit {limit:g}, filled at once")
        q = amount if side == "buy" else -amount
        self._need_margin(market, now, [(meta, q, limit, trade_fee(inst, float(t["index_price"]), limit, amount,
                                                                   maker=True))])
        until = min(parse_time(meta["expiry_utc"]), now + dt.timedelta(days=days)) if days else \
            parse_time(meta["expiry_utc"])
        oid = self.s["next_id"]
        self.s["next_id"] += 1
        self.orders.append(dict(id=oid, side=side, instrument=name, amount=amount, limit=limit, placed_utc=iso(now),
                                until_utc=iso(until), meta=meta))
        self.save()
        return [f"#{oid} waiting: {side} {amount:g} {name} at {limit:,.2f} until {until:%m-%d %H:%M} UTC (it fills "
                f"once the market's best {'bid' if side == 'sell' else 'ask'} reaches it)"]

    def cancel(self, oid: int, now: Optional[dt.datetime] = None) -> str:
        for o in self.orders:
            if o["id"] == oid:
                self.orders.remove(o)
                self.save()
                return f"#{oid} cancelled: {o['side']} {o['amount']:g} {o['instrument']} at {o['limit']:,.2f}"
        raise PaperError(f"no open order #{oid}")

    def _fill_orders(self, market: "Deribit", now: dt.datetime, only: Optional[int] = None) -> List[str]:
        events = []
        for o in list(self.orders):
            if only is not None and o["id"] != only:
                continue
            if parse_time(o["until_utc"]) <= now:
                self.orders.remove(o)
                events.append(f"#{o['id']} expired unfilled: {o['side']} {o['amount']:g} {o['instrument']} at "
                              f"{o['limit']:,.2f}")
                continue
            try:
                t = market.ticker(o["instrument"])
            except (PaperError, OSError):
                continue
            if o["side"] == "sell":
                hit = t.get("best_bid_price") and float(t["best_bid_price"]) >= o["limit"] - EPS and \
                    float(t.get("best_bid_amount") or 0) >= o["amount"] - EPS
            else:
                hit = t.get("best_ask_price") and float(t["best_ask_price"]) <= o["limit"] + EPS and \
                    float(t.get("best_ask_amount") or 0) >= o["amount"] - EPS
            if not hit:
                continue
            inst = market.instrument(o["instrument"])
            fee = trade_fee(inst, float(t["index_price"]), o["limit"], o["amount"], maker=True)
            q = o["amount"] if o["side"] == "buy" else -o["amount"]
            self.orders.remove(o)
            try:
                self._need_margin(market, now, [(o["meta"], q, o["limit"], fee)])
            except PaperError as e:
                events.append(f"#{o['id']} cancelled at its fill: {e}")
                continue
            self.book_trade(o["meta"], q, o["limit"], fee, "limit", now, o["id"])
            events.append(f"#{o['id']} filled: {'bought' if q > 0 else 'sold'} {o['amount']:g} {o['instrument']} at "
                          f"{o['limit']:,.2f} (fee {fee:.2f})")
        return events

    def _settle(self, market: "Deribit", now: dt.datetime) -> Tuple[List[str], List[str]]:
        """Expired positions at Deribit's delivery price: (events, the ones still waiting for it)."""
        events, waiting = [], []
        for name, p in list(self.positions.items()):
            exp = parse_time(p["expiry_utc"])
            if exp > now:
                continue
            try:
                S = market.delivery_price(p["index"], exp.date(), now)
            except (PaperError, OSError):
                S = None
            if S is None:
                waiting.append(name)
                continue
            call = p["type"] == "call"
            v = payoff(p["strike"], call, S)
            a = p["amount"]
            fee = delivery_fee(p.get("period", ""), S, v, abs(a))
            meta = {k: p[k] for k in ("instrument", "strike", "type", "expiry_utc", "index", "period", "min_amount",
                                      "underlying") if k in p}
            self.book_trade(meta, -a, v, fee, "settlement", now, 0, f"delivery price {S:.2f}")
            events.append(f"{name} expired at a delivery price of {S:,.2f}: {'worth nothing' if v <= 0 else f'worth {v:,.2f}'}"
                          f"; {'paid' if a < 0 else 'received'} {abs(a) * v:,.2f} USDC (delivery fee {fee:.2f})")
        for o in list(self.orders):
            if o["instrument"] not in self.positions and parse_time(o["meta"]["expiry_utc"]) <= now:
                self.orders.remove(o)
        return events, waiting

    def catch_up(self, market: "Deribit", now: Optional[dt.datetime] = None) -> Tuple[List[str], List[str]]:
        """Settle what expired, fill or drop the limit orders: (events, positions waiting for their settlement)."""
        now = now or utcnow()
        events, waiting = self._settle(market, now)
        events += self._fill_orders(market, now)
        if events:
            self.save()
        return events, waiting


class Look:
    """What a look at the account found (lsv_service.py logs and notifies it)."""

    def __init__(self, events, waiting, val, alert):
        self.events, self.waiting, self.val, self.alert = events, waiting, val, alert

    @property
    def line(self) -> str:
        v = self.val
        return (f"paper: equity {v['equity']:,.2f} USDC (P&L {v['pnl']:+,.2f}), {len(v['rows'])} position"
                f"{'' if len(v['rows']) == 1 else 's'}, margin {v['im']:,.2f} initial / {v['mm']:,.2f} maintenance "
                f"(estimate)" + (f"; {len(self.events)} event{'s' if len(self.events) > 1 else ''}" if self.events else ""))


def look(run_dir: str, market: Optional[Deribit] = None, now: Optional[dt.datetime] = None,
         record: bool = True) -> Look:
    """Settle, fill, value and (record) write marks.csv and equity.csv: what the service does every cycle."""
    market = market or Deribit()
    now = now or utcnow()
    with locked(run_dir):
        acct = Account.load(run_dir)
        events, waiting = acct.catch_up(market, now)
        val = acct.value(market, now)
        acct.save()
        if record:
            for r in val["rows"]:
                _append(os.path.join(acct.dir, "marks.csv"), MARKS_HEADER,
                        [iso(now), r["instrument"], f"{r['amount']:g}", f"{r['avg_price']:.6g}", _f(r["bid"]),
                         _f(r["ask"]), _f(r["mark"]), _f(r["desk"]), _f(r["lsv"]), _f(r["underlying"]),
                         _f(r["pnl_mark"]), _f(r["pnl_close"]), _f(r["im"]), _f(r["mm"])])
            _append(os.path.join(acct.dir, "equity.csv"), EQUITY_HEADER,
                    [iso(now), _f(val["cash"]), _f(val["positions_mark"]), _f(val["equity"]), _f(val["pnl"]),
                     _f(acct.s["realized"]), _f(acct.s["fees"]), _f(val["im"]), _f(val["mm"]), len(val["rows"]),
                     len(acct.orders)])
    alert = None
    if val["rows"] and val["equity"] < val["mm"] - EPS:
        alert = (f"the paper account is below the maintenance margin: equity {val['equity']:,.2f} USDC against "
                 f"{val['mm']:,.2f} (estimate); Deribit would start closing its positions")
    return Look(events, waiting, val, alert)


def _f(v) -> str:
    return "" if v is None else f"{float(v):.6g}"
