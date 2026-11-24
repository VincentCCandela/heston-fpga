"""US stock and ETF options: American, settled in shares, expiring at 16:00 New York time.  The chain from Cboe's
free delayed quotes or Alpaca's market data, the carry (Treasury rates, dividends, the forwards the options imply)
and the European-equivalent quotes the desk surface fits.

    ch = fetch_cboe("SPY")                                   # EquityChain: the quotes, the stock, their time
    ch = chain_from_alpaca(lsvfpga.alpaca.Alpaca(), "SPY")   # (or Alpaca's quotes now)
    curve = RateCurve.fetch(ch.now)                          # zero rates from the Treasury's yield curve
    divs = project_dividends(history, ch.now)                # cash dividends paid -> the ones to expect
    carry = Carry.fit(ch, curve, divs)                       # forwards implied at every expiry
    rows, am = european_rows(ch, carry, expiries)            # market.OptionRow for surface.fit; the American quotes

The model in which the quotes are de-Americanized is Black-Scholes in the forward frame: x = ln(S_t / F(t)),
F(t) the forward curve, which drops at each ex-dividend date by the dividend as a fraction of the forward then
(a proportional dividend: x itself does not jump).  An option's early-exercise value at t, in units of
D(T) F(T) (the maturity's discount factor times its forward, the unit European prices are in):

    put   (k a(t) - b(t) e^x)^+        call  (b(t) e^x - k a(t))^+        k = K / F(T)
    a(t) = D(t) / D(T)                 b(t) = D(t) F(t) / (D(T) F(T))

a is what the strike earns until T, b what the stock pays out until T (its dividends and the carry the forwards
imply beyond the rate).  A binomial tree in x (a martingale for e^x) prices the American and the European
option on the same nodes; their difference, the early-exercise premium, comes off each American bid and ask.
The forwards are those that make the European equivalents of the calls and puts around the money agree with
put-call parity, by a few rounds of the same.

Time is calendar time, 365 days a year (market.YEAR_SECONDS), as for every other chain.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import urllib.request
import zoneinfo
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .market import YEAR_SECONDS, OptionRow

NY = zoneinfo.ZoneInfo("America/New_York")
UTC = dt.timezone.utc
CBOE = "https://cdn-api.cboe.com/api/global/delayed_quotes/options/{sym}.json"
TREASURY = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
            "{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv")
CBOE_DELAY = dt.timedelta(minutes=15)       # Cboe's delayed quotes are this old during the session
TREE_STEPS = 300                            # the de-Americanization tree's time steps
ATM_BAND = 0.10                             # strikes within this of the forward (ln K/F) imply it (wider, to 0.3,
                                            # where its strikes are sparse: AMC's are 50 cents apart at $2.88) ...
ATM_MIN = 3                                 # ... at least this many call-put pairs with two-sided quotes
FORWARD_ROUNDS = 3                          # rounds of parity and premium per expiry
FORWARD_TREE_STEPS = 200                    # (the premium of options at the money changes little with the forward)


def expiry_time(day: dt.date) -> dt.datetime:
    """16:00 New York time on the expiry date, in UTC: when the options stop trading and are settled."""
    return dt.datetime(day.year, day.month, day.day, 16, 0, tzinfo=NY).astimezone(UTC)


def years(a: dt.datetime, b: dt.datetime) -> float:
    return (b - a).total_seconds() / YEAR_SECONDS


def parse_occ(symbol: str):
    """(root, expiry date, call, strike) of an OCC symbol: AAPL261023C00250000."""
    s = symbol.strip().upper()
    body = s[-15:]
    if len(s) < 16 or body[6] not in "CP" or not body[:6].isdigit() or not body[7:].isdigit():
        raise ValueError(f"{symbol} is not an OCC option symbol")
    return s[:-15], dt.datetime.strptime(body[:6], "%y%m%d").date(), body[6] == "C", int(body[7:]) / 1000.0


# ----------------------------------------------------------------------------------------------------
# the chain
# ----------------------------------------------------------------------------------------------------
@dataclass
class EqQuote:
    symbol: str                 # OCC
    expiry: dt.datetime         # 16:00 New York, as UTC
    strike: float
    call: bool
    bid: Optional[float]        # USD per share (a contract is 100 shares); None: no bid
    ask: Optional[float]
    bid_size: float = 0.0
    ask_size: float = 0.0
    open_interest: float = 0.0
    volume: float = 0.0
    iv: float = 0.0             # the venue's own implied vol (not used here)
    last: Optional[float] = None
    last_time: Optional[dt.datetime] = None     # when that last trade was, as UTC


@dataclass
class EqChain:
    underlying: str
    spot: float                 # the stock's last price
    now: dt.datetime            # when the quotes were taken (UTC)
    quotes: List[EqQuote]
    source: str = ""
    stock_bid: Optional[float] = None
    stock_ask: Optional[float] = None

    def expiries(self) -> List[dt.datetime]:
        return sorted({q.expiry for q in self.quotes})

    def of(self, expiry: dt.datetime) -> List[EqQuote]:
        return [q for q in self.quotes if q.expiry == expiry]


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def cboe_time(js: dict) -> dt.datetime:
    """The moment Cboe's delayed-quotes JSON shows: the stock's last trade (New York time in the file) if it is
    earlier than the file's own stamp less Cboe's delay (after the close: the close), else the stamp less the delay."""
    now = dt.datetime.strptime(js["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC) - CBOE_DELAY
    lt = (js.get("data") or {}).get("last_trade_time")
    if lt:
        try:
            t = dt.datetime.strptime(lt[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=NY).astimezone(UTC)
            now = min(now, t)
        except ValueError:
            pass
    return now


def _ny_time(s) -> Optional[dt.datetime]:
    """Cboe's New York time stamp (2026-10-20T10:13:33) as UTC; None without one."""
    try:
        return dt.datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=NY).astimezone(UTC)
    except ValueError:
        return None


def parse_cboe(js: dict) -> EqChain:
    """Cboe's delayed-quotes JSON (cdn-api.cboe.com/api/global/delayed_quotes/options/<SYM>.json) -> EqChain, at
    the moment it shows (cboe_time)."""
    if not isinstance(js, dict) or not isinstance(js.get("data"), dict):
        raise ValueError("Cboe: not a delayed-quotes response")
    d = js["data"]
    opts = d.get("options") or []
    if not opts:
        raise ValueError("Cboe: the response lists no options")
    now = cboe_time(js)
    qs = []
    for o in opts:
        try:
            _, day, call, K = parse_occ(o["option"])
        except (KeyError, ValueError):
            continue
        bid, ask = _f(o.get("bid")), _f(o.get("ask"))
        qs.append(EqQuote(o["option"], expiry_time(day), K, call, bid if bid and bid > 0 else None,
                          ask if ask and ask > 0 else None, _f(o.get("bid_size")) or 0.0,
                          _f(o.get("ask_size")) or 0.0, _f(o.get("open_interest")) or 0.0,
                          _f(o.get("volume")) or 0.0, _f(o.get("iv")) or 0.0, _f(o.get("last_trade_price")),
                          _ny_time(o.get("last_trade_time"))))
    sym = str(d.get("symbol") or js.get("symbol") or "").lstrip("_")
    return EqChain(sym, float(d.get("current_price") or d.get("close")), now, qs, "cboe delayed",
                   _f(d.get("bid")), _f(d.get("ask")))


def fetch_cboe(symbol: str, timeout: float = 30.0, url: Optional[str] = None) -> EqChain:
    """The whole chain of a US stock or ETF from Cboe's free delayed quotes (no account; 15 minutes old during
    the session).  Raises OSError on network and HTTP errors, ValueError on a response that is not a chain."""
    req = urllib.request.Request(url or CBOE.format(sym=symbol.upper()),
                                 headers={"User-Agent": "Mozilla/5.0 (heston-fpga)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        try:
            js = json.load(f)
        except ValueError:
            raise ValueError(f"Cboe: the response for {symbol} is not JSON") from None
    return parse_cboe(js)


ALPACA_DAYS = 400                          # Alpaca's chain: expiries out to this (select_expiries' last) ...
ALPACA_ABS_K = 1.2                         # ... and strikes within this of the stock, ln K/S (european_rows: 1.0)
ALPACA_STALE = dt.timedelta(hours=12)      # a quote this much older than the chain's newest is not of its session


def _trade_time(trade: dict) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(str(trade["t"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None


def chain_from_alpaca(api, symbol: str, expiries: Optional[Sequence[str]] = None,
                      now: Optional[dt.datetime] = None) -> EqChain:
    """The chain from Alpaca's market data (lsvfpga.alpaca.Alpaca): its options' snapshots out to ALPACA_DAYS
    within ALPACA_ABS_K of the stock (or every expiry of `expiries`, 'YYYY-MM-DD'), the stock from IEX.  Alpaca's
    feed without a subscription is its free indicative one (real-time, the quotes modified), with Algo Trader Plus
    OPRA's.  The quotes' time: the newest's (after the close, the close's); a quote more than ALPACA_STALE older
    is left out.  now: the time to give the chain instead."""
    st = api.stock(symbol)
    S = float((st.get("latestTrade") or {}).get("p") or (st.get("dailyBar") or {}).get("c"))
    near = dict(strike_price_gte=round(S * math.exp(-ALPACA_ABS_K), 2),
                strike_price_lte=round(S * math.exp(ALPACA_ABS_K), 2))
    if expiries is None:
        last = (now or dt.datetime.now(UTC)).astimezone(NY).date() + dt.timedelta(days=ALPACA_DAYS)
        snaps = api.snapshots(symbol, expiration_date_lte=last.isoformat(), **near)
    else:
        snaps = {}
        for e in expiries:
            snaps.update(api.snapshots(symbol, expiration_date=e, **near))
    stamped = []
    for sym, sn in snaps.items():
        q = sn.get("latestQuote") or {}
        try:
            t = dt.datetime.fromisoformat(str(q["t"]).replace("Z", "+00:00"))
            _, day, call, K = parse_occ(sym)
        except (KeyError, ValueError):
            continue
        stamped.append((t, sym, day, call, K, q, sn))
    if not stamped:
        raise ValueError(f"Alpaca: no option quotes for {symbol}")
    newest = max(x[0] for x in stamped)
    qs = []
    for t, sym, day, call, K, q, sn in stamped:
        if newest - t > ALPACA_STALE:
            continue
        bid, ask = _f(q.get("bp")), _f(q.get("ap"))
        qs.append(EqQuote(sym, expiry_time(day), K, call, bid if bid and bid > 0 else None,
                          ask if ask and ask > 0 else None, _f(q.get("bs")) or 0.0, _f(q.get("as")) or 0.0,
                          0.0, 0.0, _f(sn.get("impliedVolatility")) or 0.0,
                          _f((sn.get("latestTrade") or {}).get("p")), _trade_time(sn.get("latestTrade") or {})))
    sq = st.get("latestQuote") or {}
    return EqChain(symbol.upper(), S, now or newest, qs, "alpaca", _f(sq.get("bp")) or None, _f(sq.get("ap")) or None)


CHAIN_FIELDS = ("option", "bid", "bid_size", "ask", "ask_size", "open_interest")


def save_chain(path: str, ch: EqChain, max_days: float = 800.0, max_abs_k: float = 0.7,
               expiries: Optional[Sequence[dt.datetime]] = None):
    """A chain as a CSV fixture: a header line with the stock and the time, then one option a line (the expiries
    given, or those up to max_days; strikes within max_abs_k of the spot in ln K/S; quotes with an ask)."""
    keep = None if expiries is None else set(expiries)
    with open(path, "w", newline="") as f:
        f.write(f"# equity chain {ch.underlying}; now {ch.now.strftime('%Y-%m-%dT%H:%M:%SZ')}; spot {ch.spot:.10g}; "
                f"bid {ch.stock_bid or ''}; ask {ch.stock_ask or ''}; source {ch.source}\n")
        w = csv.writer(f)
        w.writerow(CHAIN_FIELDS)
        for q in ch.quotes:
            if q.ask is None or abs(math.log(q.strike / ch.spot)) > max_abs_k:
                continue
            if (keep is not None and q.expiry not in keep) or (keep is None and years(ch.now, q.expiry) * 365.0 > max_days):
                continue
            w.writerow([q.symbol, "" if q.bid is None else f"{q.bid:.10g}", f"{q.bid_size:g}", f"{q.ask:.10g}",
                        f"{q.ask_size:g}", f"{q.open_interest:g}"])


def read_chain(path: str) -> EqChain:
    with open(path) as f:
        head = f.readline()
        if not head.startswith("# equity chain "):
            raise ValueError(f"{path}: not an equity chain file")
        meta = dict(part.strip().split(" ", 1) for part in head[len("# equity chain "):].split(";")[1:])
        sym = head[len("# equity chain "):].split(";")[0].strip()
        qs = []
        for r in csv.DictReader(f):
            _, day, call, K = parse_occ(r["option"])
            qs.append(EqQuote(r["option"], expiry_time(day), K, call, _f(r.get("bid")), _f(r.get("ask")),
                              _f(r.get("bid_size")) or 0.0, _f(r.get("ask_size")) or 0.0,
                              _f(r.get("open_interest")) or 0.0))
    now = dt.datetime.strptime(meta["now"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return EqChain(sym, float(meta["spot"]), now, qs, meta.get("source", ""), _f(meta.get("bid")), _f(meta.get("ask")))


# ----------------------------------------------------------------------------------------------------
# rates
# ----------------------------------------------------------------------------------------------------
TENORS = {"1 Mo": 1 / 12, "1.5 Month": 1.5 / 12, "2 Mo": 2 / 12, "3 Mo": 0.25, "4 Mo": 4 / 12, "6 Mo": 0.5,
          "1 Yr": 1.0, "2 Yr": 2.0, "3 Yr": 3.0, "5 Yr": 5.0, "7 Yr": 7.0, "10 Yr": 10.0, "20 Yr": 20.0,
          "30 Yr": 30.0}


@dataclass
class RateCurve:
    """Continuously compounded zero rates r(T), linear in T between the nodes, flat beyond them."""
    T: np.ndarray
    r: np.ndarray
    source: str = ""

    def rate(self, t: float) -> float:
        return float(np.interp(t, self.T, self.r))

    def D(self, t) -> np.ndarray:
        t = np.asarray(t, dtype=float)
        return np.exp(-np.interp(t, self.T, self.r) * t)

    @staticmethod
    def flat(r: float) -> "RateCurve":
        return RateCurve(np.array([0.0, 100.0]), np.array([r, r]), f"flat {r:.4%}")

    @staticmethod
    def from_treasury_row(row: Dict[str, str], date: str = "") -> "RateCurve":
        """One day of the Treasury's par yield curve (per cent, bond-equivalent): up to a year a bill's yield,
        r = ln(1 + y T) / T; beyond, semi-annual par yields taken as zero yields, r = 2 ln(1 + y/2)."""
        T, r = [], []
        for name, tau in TENORS.items():
            v = _f(row.get(name))
            if v is None:
                continue
            y = v / 100.0
            T.append(tau)
            r.append(math.log1p(y * tau) / tau if tau <= 1.0 else 2.0 * math.log1p(y / 2.0))
        if not T:
            raise ValueError("no yields in the Treasury row")
        T, r = np.array(T), np.array(r)
        return RateCurve(np.concatenate([[0.0], T]), np.concatenate([[r[0]], r]), f"US Treasury {date}".strip())

    @staticmethod
    def parse_treasury_csv(text: str, on_or_before: Optional[dt.date] = None) -> "RateCurve":
        rows = list(csv.DictReader(io.StringIO(text)))
        best = None
        for row in rows:
            d = dt.datetime.strptime(row["Date"], "%m/%d/%Y").date()
            if on_or_before is not None and d > on_or_before:
                continue
            if best is None or d > best[0]:
                best = (d, row)
        if best is None:
            raise ValueError("no Treasury curve on or before that date")
        return RateCurve.from_treasury_row(best[1], best[0].isoformat())

    @staticmethod
    def fetch(when: dt.datetime, timeout: float = 30.0) -> "RateCurve":
        """The Treasury's par yield curve of the last business day up to `when` (free CSV, no account)."""
        day = when.astimezone(NY).date()
        for year in (day.year, day.year - 1):
            req = urllib.request.Request(TREASURY.format(year=year), headers={"User-Agent": "Mozilla/5.0 (heston-fpga)"})
            with urllib.request.urlopen(req, timeout=timeout) as f:
                text = f.read().decode("utf-8", "replace")
            try:
                return RateCurve.parse_treasury_csv(text, day)
            except ValueError:
                continue
        raise ValueError(f"no Treasury curve up to {day}")


# ----------------------------------------------------------------------------------------------------
# dividends and the forward curve
# ----------------------------------------------------------------------------------------------------
@dataclass
class Dividend:
    ex: dt.datetime             # 09:30 New York on the ex-date (the stock opens without it), as UTC
    amount: float               # USD per share
    projected: bool = False


def ex_time(day: dt.date) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY).astimezone(UTC)


def project_dividends(history: Sequence[Tuple[dt.date, float]], now: dt.datetime, years_ahead: float = 3.0
                      ) -> List[Dividend]:
    """The dividends to expect: those already declared (ex-date after now), then the last ones' rhythm carried
    on (the median gap between ex-dates, the mean of the last four amounts)."""
    h = sorted((d, a) for d, a in history if a > 0)
    out = [Dividend(ex_time(d), a) for d, a in h if ex_time(d) > now]
    if len(h) < 2:
        return out
    gaps = np.diff([d.toordinal() for d, _ in h[-9:]])
    gap = int(np.median(gaps))
    if gap < 20:
        return out
    amount = float(np.mean([a for _, a in h[-4:]]))
    last = h[-1][0]
    end = now + dt.timedelta(days=365.0 * years_ahead)
    d = last + dt.timedelta(days=gap)
    while ex_time(d) <= end:
        if ex_time(d) > now and all(abs((ex_time(d) - x.ex).days) > gap // 2 for x in out):
            day = d
            while day.weekday() >= 5:                       # an ex-date is a business day
                day += dt.timedelta(days=1)
            out.append(Dividend(ex_time(day), amount, projected=True))
        d += dt.timedelta(days=gap)
    return sorted(out, key=lambda x: x.ex)


def alpaca_dividend_history(api, symbol: str, now: dt.datetime, back_days: int = 800) -> List[Tuple[dt.date, float]]:
    """Cash dividends of the last back_days (and any declared) from Alpaca's corporate actions."""
    start = (now - dt.timedelta(days=back_days)).date().isoformat()
    end = (now + dt.timedelta(days=200)).date().isoformat()
    js = api._req("GET", api.data + "/v1/corporate-actions",
                  dict(symbols=symbol.upper(), types="cash_dividend", start=start, end=end, limit=1000))
    out = []
    for e in (js.get("corporate_actions") or {}).get("cash_dividends") or []:
        if e.get("special") or e.get("foreign"):
            continue
        try:
            out.append((dt.date.fromisoformat(e["ex_date"]), float(e["rate"])))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def alpaca_open_interest(api, symbol: str, last: dt.date, lo: float, hi: float) -> Dict[str, int]:
    """Each option's open interest (OCC's, of the session before) from Alpaca's option contracts, the expiries up to
    last and the strikes lo to hi (rounded to the cent): OCC symbol -> contracts, those without any left out.
    Alpaca's snapshots (chain_from_alpaca) carry none; the ESP-01S reads these for the board (esp01s/main/fetch.c,
    the records' REC_OI)."""
    out, token = {}, None
    while True:
        js = api._req("GET", api.trading + "/v2/options/contracts",
                      dict(underlying_symbols=symbol.upper(), expiration_date_lte=last.isoformat(),
                           strike_price_gte=f"{lo:.2f}", strike_price_lte=f"{hi:.2f}", limit=10000, page_token=token))
        for c in js.get("option_contracts") or []:
            v = c.get("open_interest")
            if v is None:
                continue
            try:
                parse_occ(str(c.get("symbol")))
                n = int(round(float(v)))
            except (TypeError, ValueError):
                continue
            if n > 0:
                out[c["symbol"]] = n
        token = js.get("next_page_token")
        if not token:
            return out


@dataclass
class Carry:
    """The forward and discount curves of one underlying from `now` on.  F(t) runs from the spot through the
    forwards fitted at the knots, at a constant growth rate between two knots, and drops at each ex-date by the
    dividend's share of the forward then."""
    now: dt.datetime
    spot: float
    curve: RateCurve
    divs: List[Dividend]
    knots: np.ndarray = field(default_factory=lambda: np.zeros(0))     # years, ascending
    c: np.ndarray = field(default_factory=lambda: np.zeros(0))         # growth rate in each interval (the last on)
    implied: Dict[dt.datetime, float] = field(default_factory=dict)    # the forwards the options imply, per expiry
    quoted_spot: Optional[float] = None                                # the stock's last price (spot: the implied one)

    def _drops(self):
        """(t, ln(1 - delta)) of every dividend, delta its amount over a rough forward S e^(r t) before it."""
        out, lnf = [], 0.0
        for d in self.divs:
            t = years(self.now, d.ex)
            if t <= 0:
                continue
            F = self.spot * math.exp(self.curve.rate(t) * t + lnf)
            delta = min(d.amount / F, 0.5)
            out.append((t, math.log1p(-delta)))
            lnf += math.log1p(-delta)
        return out

    def lnF(self, t) -> np.ndarray:
        t = np.atleast_1d(np.asarray(t, dtype=float))
        drops = self._drops()
        out = np.full(t.shape, math.log(self.spot))
        edges = np.concatenate([[0.0], self.knots])
        cs = self.c if len(self.c) else np.array([self.curve.rate(1.0)])
        for i in range(len(cs)):                          # interval i: (T_(i-1), T_i]; the last one on for ever
            lo = edges[i]
            hi = edges[i + 1] if i + 1 < len(cs) else np.inf
            out += cs[i] * np.clip(np.minimum(t, hi) - lo, 0.0, None)
        for td, lj in drops:
            out += np.where(t >= td, lj, 0.0)
        return out

    def F(self, t):
        """The forward to t (years): a float for a number, an array for an array."""
        v = np.exp(self.lnF(t))
        return float(v[0]) if np.ndim(t) == 0 else v

    def D(self, t) -> np.ndarray:
        return self.curve.D(t)

    def yield_to(self, T: float) -> float:
        """The net yield q_T over the curve's rate that takes the spot to F(T) with the dividends between."""
        if T <= 0:
            return 0.0
        drops = sum(lj for td, lj in self._drops() if td <= T)
        return (math.log(self.spot / self.F(T)) - math.log(float(self.D(T))) + drops) / T

    def factors(self, T: float, t) -> Tuple[np.ndarray, np.ndarray]:
        """a(t) = D(t)/D(T), b(t) = D(t)F(t)/(D(T)F(T)) at the times t (an exercise at t in units of D(T)F(T)),
        the forward from the spot to F(T) at the curve's rate less the option's own constant yield q_T, dropping
        at the ex-dates: b(t) = e^(q_T (T - t)) / prod over t < ex <= T of (1 - delta); b(0) = S / (D(T) F(T)).
        Not F(t) through the forwards fitted between: their scatter, a few basis points over a few days (AAPL's 10
        and 12 days on 16 Oct: 14 bp below their neighbours), is a yield of percents for those days, a premium for
        calls no dividend gives them."""
        t = np.asarray(t, dtype=float)
        a = self.D(t) / self.D(T)
        lb = self.yield_to(T) * (T - t)
        for td, lj in self._drops():
            if td <= T:
                lb = lb - np.where(t < td, lj, 0.0)
        return a, np.exp(lb)

    @staticmethod
    def fit(ch: EqChain, curve: RateCurve, divs: Sequence[Dividend], expiries: Optional[Sequence[dt.datetime]] = None,
            rounds: int = FORWARD_ROUNDS, implied_spot_days: float = 10.0) -> "Carry":
        """The forward at each expiry from the calls and puts around the money (put-call parity on their European
        equivalents), one expiry after the other; an expiry without enough pairs carries the growth rate on.
        The spot itself is the one the first expiry within implied_spot_days implies that has enough pairs: the
        forward grows at the rate to it, less its dividends (a stock's last price can be minutes older than its
        options': SPY's options trade until 16:15, and a stale spot would make the carry to the first expiry
        anything).  An expiry the same day has few strikes within its reach (two or three on a stock whose
        strikes are $2.50 apart, two hours before the close): then the next one."""
        exps = sorted(expiries or ch.expiries())
        exps = [e for e in exps if years(ch.now, e) > 1.0 / 365.0 / 24.0]
        knots = np.array([years(ch.now, e) for e in exps])
        cr = Carry(ch.now, ch.spot, curve, list(divs), knots, np.full(len(knots), curve.rate(1.0)))
        cr.quoted_spot = ch.spot
        start = 0
        if len(exps):
            cr.c[0] = curve.rate(knots[0])
        for j, (e, T) in enumerate(zip(exps, knots)):
            if not implied_spot_days or T * 365.0 > implied_spot_days:
                break
            trial = Carry(ch.now, cr.spot, curve, list(divs), np.array([T]), np.array([curve.rate(T)]))
            for _ in range(rounds):
                F = float(trial.F(T))
                pairs = _atm_pairs(ch.of(e), F)
                if len(pairs) < ATM_MIN:
                    break
                Fk = _parity_forwards(pairs, trial, T, F)
                if len(Fk) < ATM_MIN:
                    break
                Fnew = float(_weighted_median(np.array([v for v, _ in Fk]),
                                              np.array([1.0 / max(s, 1e-6) ** 2 for _, s in Fk])))
                trial.spot *= Fnew / F
            else:
                cr.spot = trial.spot
                if j == 0:                                   # the first expiry's forward is the spot's own
                    cr.implied[e] = float(cr.F(T))
                    start = 1
                break
        for i, (e, T) in enumerate(zip(exps, knots)):
            if i < start:
                continue
            if i > 0:
                cr.c[i] = cr.c[i - 1]
            base = float(cr.lnF(T)[0])
            pairs = _atm_pairs(ch.of(e), math.exp(base))
            if len(pairs) < ATM_MIN:
                continue
            for _ in range(rounds):
                F = float(cr.F(T))
                Fk = _parity_forwards(pairs, cr, T, F)
                if len(Fk) < ATM_MIN:
                    break
                w = np.array([1.0 / max(s, 1e-6) ** 2 for _, s in Fk])
                f = np.array([v for v, _ in Fk])
                Fnew = float(_weighted_median(f, w))
                lo = knots[i - 1] if i > 0 else 0.0
                cr.c[i] += (math.log(Fnew) - math.log(F)) / max(T - lo, 1e-9)
                if abs(Fnew / F - 1.0) < 1e-7:
                    break
            cr.implied[e] = float(cr.F(T))
        return cr


def _weighted_median(x, w):
    o = np.argsort(x)
    c = np.cumsum(w[o])
    return x[o][int(np.searchsorted(c, 0.5 * c[-1]))]


def _atm_pairs(qs: Sequence[EqQuote], F: float):
    """(K, call quote, put quote) with two-sided quotes on both, strikes within ATM_BAND of F; within twice and
    three times that while they are fewer than ATM_MIN."""
    calls = {q.strike: q for q in qs if q.call and q.bid and q.ask}
    puts = {q.strike: q for q in qs if not q.call and q.bid and q.ask}
    both = sorted(set(calls) & set(puts))
    for band in (ATM_BAND, 2.0 * ATM_BAND, 3.0 * ATM_BAND):
        out = [(K, calls[K], puts[K]) for K in both if abs(math.log(K / F)) <= band]
        if len(out) >= ATM_MIN:
            break
    return out


def _parity_forwards(pairs, cr: Carry, T: float, F: float):
    """Per pair: the forward put-call parity gives for the European equivalents, F_K = K + (C_E - P_E) / D(T),
    and its uncertainty (the two half-spreads over D(T)).  The pairs whose premiums were found; if fewer than
    ATM_MIN, every pair, those without a premium at none: hours from expiry an option in the money can look below
    its European bound at a forward a few cents off (the stock's last price, minutes old), and its premium is
    next to nothing there; the next round, at the forward they give, finds them."""
    K = np.array([p[0] for p in pairs])
    mc = np.array([0.5 * (p[1].bid + p[1].ask) for p in pairs])
    mp = np.array([0.5 * (p[2].bid + p[2].ask) for p in pairs])
    sp = np.array([0.5 * (p[1].ask - p[1].bid + p[2].ask - p[2].bid) for p in pairs])
    DT = float(cr.D(T))
    unit = DT * F
    k = K / F
    call = np.concatenate([np.ones(len(K), dtype=bool), np.zeros(len(K), dtype=bool)])
    am = np.concatenate([mc, mp]) / unit
    eep, ok = premium(np.concatenate([k, k]), call, am, T, cr, rounds=1, N=FORWARD_TREE_STEPS)
    ce = (mc - eep[:len(K)] * unit)
    pe = (mp - eep[len(K):] * unit)
    good = ok[:len(K)] & ok[len(K):]
    if int(good.sum()) < ATM_MIN:
        good = np.ones(len(K), dtype=bool)
    return [(float(Kk + (c - p) / DT), float(s / DT)) for Kk, c, p, s, g in zip(K, ce, pe, sp, good) if g]


# ----------------------------------------------------------------------------------------------------
# Black-Scholes, American, in the forward frame
# ----------------------------------------------------------------------------------------------------
def black(k, w, call):
    """Undiscounted Black price in units of the forward, k = K/F (a ratio), total variance w."""
    from scipy.special import ndtr
    k, w, call = np.broadcast_arrays(np.asarray(k, float), np.asarray(w, float), np.asarray(call, bool))
    s = np.sqrt(np.maximum(w, 1e-300))
    lk = np.log(k)
    d1 = -lk / s + 0.5 * s
    c = ndtr(d1) - k * ndtr(d1 - s)
    return np.where(call, c, c - 1.0 + k)


def implied_w(p, k, call, iters: int = 80):
    """Total variance of undiscounted European prices p (units of the forward) by bisection; nan outside the
    no-arbitrage range."""
    p, k, call = np.broadcast_arrays(np.asarray(p, float), np.asarray(k, float), np.asarray(call, bool))
    lo_p = np.where(call, np.maximum(1.0 - k, 0.0), np.maximum(k - 1.0, 0.0))
    hi_p = np.where(call, 1.0, k)
    ok = (p > lo_p + 1e-15) & (p < hi_p)
    lo = np.zeros(p.shape)
    hi = np.full(p.shape, 9.0)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        below = black(k, mid, call) < p
        lo = np.where(below, mid, lo)
        hi = np.where(below, hi, mid)
    return np.where(ok, 0.5 * (lo + hi), np.nan)


def tree(k, sig, call, T: float, cr: Carry, N: int = TREE_STEPS):
    """American and European prices (units of D(T) F(T)) of options of one expiry T on a binomial tree in
    x = ln(S/F(t)) with N steps: up and down by h = sig sqrt(dt) with E[e^x] kept, exercise at every node at
    (k a - b e^x)^+ (puts) or (b e^x - k a)^+ (calls).  Vectorised over the options."""
    k, sig, call = (np.atleast_1d(np.asarray(v)) for v in (k, sig, call))
    k = k.astype(float)
    sig = np.maximum(sig.astype(float), 1e-4)
    call = call.astype(bool)
    dt_ = T / N
    h = sig * math.sqrt(dt_)
    pu = (1.0 - np.exp(-h)) / (np.exp(h) - np.exp(-h))
    pd = 1.0 - pu
    a, b = cr.factors(T, np.arange(N + 1) * dt_)
    a, b = np.atleast_1d(a), np.atleast_1d(b)
    j = np.arange(N + 1)
    ex = np.exp((2 * j - N)[None, :] * h[:, None])
    kk = k[:, None]
    V = np.where(call[:, None], np.maximum(ex - kk, 0.0), np.maximum(kk - ex, 0.0))
    E = V.copy()
    for n in range(N - 1, -1, -1):
        V = pu[:, None] * V[:, 1:] + pd[:, None] * V[:, :-1]
        E = pu[:, None] * E[:, 1:] + pd[:, None] * E[:, :-1]
        ex = np.exp((2 * np.arange(n + 1) - n)[None, :] * h[:, None])
        exv = np.where(call[:, None], b[n] * ex - a[n] * kk, a[n] * kk - b[n] * ex)
        V = np.maximum(V, exv)
    return V[:, 0], E[:, 0]


def premium(k, call, am, T: float, cr: Carry, rounds: int = 2, N: int = TREE_STEPS):
    """The early-exercise premium (units of D(T) F(T)) of American prices `am` at k = K/F(T), in Black-Scholes at
    the implied vol of their European equivalents (two rounds: the vol of am, then of am less the premium);
    and which prices had one (below the European range they have none: premium 0, flag False)."""
    k, call, am = (np.atleast_1d(np.asarray(v)) for v in (k, call, am))
    eep = np.zeros(len(k))
    ok = np.ones(len(k), dtype=bool)
    for _ in range(rounds):
        w = implied_w(am - eep, k, call)
        ok = np.isfinite(w)
        if not ok.any():
            break
        sig = np.sqrt(np.where(ok, w, 0.04 * T) / T)
        A, E = tree(k, sig, call, T, cr, N)
        eep = np.where(ok, np.maximum(A - E, 0.0), 0.0)
    return eep, ok


def american_price(K: float, T: float, call: bool, sigma: float, cr: Carry, N: int = 800) -> float:
    """One option's Black-Scholes American price in USD at a flat vol (the tree with N steps)."""
    unit = float(cr.D(T) * cr.F(T))
    A, _ = tree(np.array([K / float(cr.F(T))]), np.array([sigma]), np.array([call]), T, cr, N)
    return float(A[0]) * unit


# ----------------------------------------------------------------------------------------------------
# the European-equivalent quotes
# ----------------------------------------------------------------------------------------------------
@dataclass
class AmQuote:
    """An American quote and its European equivalent (USD per share), with the premium taken off."""
    q: EqQuote
    T: float
    forward: float
    unit: float                 # D(T) F(T)
    eep: float                  # the early-exercise premium at the mid's vol (USD)
    bid_e: Optional[float]
    ask_e: float
    iv_mid: float               # the European equivalent's implied vol at the mid (nan without a bid)


def select_expiries(ch: EqChain, max_n: int = 16, min_days: float = 15.0 / 1440.0, max_days: float = 400.0,
                    first: int = 5, min_quotes: int = 6, include: Sequence[dt.datetime] = ()) -> List[dt.datetime]:
    """At most max_n expiries for the surface (the LSV engine holds 16 smiles a march): the first `first` of them,
    then the rest spread evenly in log time; each with at least min_quotes two-sided quotes.  include: expiries
    that must be among them (a book's, the one looked at), the nearest others making room."""
    good = []
    for e in ch.expiries():
        d = years(ch.now, e) * 365.0
        if not min_days <= d <= max_days:
            continue
        if sum(1 for q in ch.of(e) if q.bid and q.ask) >= min_quotes:
            good.append(e)
    if len(good) <= max_n:
        sel = list(good)
    else:
        head, tail = good[:first], good[first:]
        m = max_n - len(head)
        lt = np.log([years(ch.now, e) for e in tail])
        want = np.linspace(lt[0], lt[-1], m)
        pick = sorted({int(np.argmin(np.abs(lt - w))) for w in want})
        while len(pick) < m:                                 # duplicates: fill with the nearest unused
            rest = [i for i in range(len(tail)) if i not in pick]
            pick = sorted(pick + [rest[len(rest) // 2]])
        sel = head + [tail[i] for i in pick]
    must = sorted({e for e in include if e in good})
    for e in must:                                           # each in place of the nearest other (log time)
        if e in sel:
            continue
        others = [x for x in sel if x not in must]
        if len(sel) >= max_n:
            if not others:
                break
            le = math.log(years(ch.now, e))
            sel.remove(min(others, key=lambda x: abs(math.log(years(ch.now, x)) - le)))
        sel.append(e)
    return sorted(sel)


def thin(qs: Sequence[EqQuote], F: float, max_two: int, wing_asks: int) -> List[EqQuote]:
    """At most max_two two-sided quotes, evenly over the strikes, and on each side the wing_asks quotes with an ask
    alone nearest the money (they bound the wings)."""
    two = sorted((q for q in qs if q.bid), key=lambda q: q.strike)
    if len(two) > max_two:
        two = [two[i] for i in np.unique(np.round(np.linspace(0, len(two) - 1, max_two)).astype(int))]
    lo = sorted((q for q in qs if not q.bid and q.strike < F), key=lambda q: -q.strike)[:wing_asks]
    hi = sorted((q for q in qs if not q.bid and q.strike >= F), key=lambda q: q.strike)[:wing_asks]
    return sorted(two + lo + hi, key=lambda q: q.strike)


def european_rows(ch: EqChain, cr: Carry, expiries: Optional[Sequence[dt.datetime]] = None, max_abs_k: float = 1.0,
                  otm_only: bool = True, max_two: int = 45, wing_asks: int = 3,
                  keep: Sequence[str] = ()) -> Tuple[List[OptionRow], Dict[str, AmQuote]]:
    """market.OptionRow per out-of-the-money quote with an ask (each expiry thinned: thin()): its European
    equivalent, in units of the expiry's forward (the unit surface.fit works in: Deribit's), with the premium at
    the mid's vol off its bid and ask; and every such quote's AmQuote by OCC symbol.  keep: symbols kept
    whatever the thinning (the options a book holds)."""
    rows: List[OptionRow] = []
    info: Dict[str, AmQuote] = {}
    keep = set(keep)
    for e in (expiries or ch.expiries()):
        T = years(ch.now, e)
        if T <= 0:
            continue
        F = float(cr.F(T))
        unit = float(cr.D(T)) * F
        qs = [q for q in ch.of(e) if q.ask and abs(math.log(q.strike / F)) <= max_abs_k
              and (not otm_only or (q.strike >= F) == q.call)]
        if max_two:
            kept = {q.symbol for q in thin(qs, F, max_two, wing_asks)} | keep
            qs = [q for q in qs if q.symbol in kept]
        if not qs:
            continue
        k = np.array([q.strike / F for q in qs])
        call = np.array([q.call for q in qs])
        mid = np.array([0.5 * (q.bid + q.ask) if q.bid else q.ask for q in qs]) / unit
        eep, ok = premium(k, call, mid, T, cr)
        for q, kk, c, m, p in zip(qs, k, call, mid, eep):
            pe = p * unit
            bid_e = None if q.bid is None else max(q.bid - pe, 0.0)
            ask_e = max(q.ask - pe, 1e-12)
            mid_e = (0.5 * (bid_e + ask_e) if bid_e else ask_e) / unit
            w = implied_w(np.array([mid_e]), np.array([kk]), np.array([c]))[0]
            iv = math.sqrt(w / T) if np.isfinite(w) and q.bid else float("nan")
            info[q.symbol] = AmQuote(q, T, F, unit, pe, bid_e, ask_e, iv)
            rows.append(OptionRow(q.symbol, e, q.strike, bool(c), F, mid_e,
                                  None if bid_e is None or bid_e <= 0 else bid_e / unit, ask_e / unit,
                                  iv if math.isfinite(iv) else 0.0, q.open_interest))
    return rows, info
