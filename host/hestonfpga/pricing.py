"""Price every option of a chain with the PDE engine and set the result
against the market.

    table = price_rows(pde_client, rows, now, params, expiries)

`params` is a calibrated parameter set (calib.CalibResult.params), `expiries`
the expiries the engine marches through (CalibSet.expiries).  Calls and puts
of one strike are the same point of the solution - the engine returns the
normalised put p = E[(K - F_T)^+]/K at x = ln(F/K), the call follows from
parity - so a chain of N rows needs N/2 sampling points, and a solve takes
256 of them: a full Deribit chain is two or three solves.

Units.  `model`, like the market columns, is in the chain's quote unit
(Deribit: the underlying, e.g. BTC).  `model_usd` is the same price times the
forward of its expiry, i.e. the undiscounted Black-76 value.

    add_desk(table, surf)

puts the desk surface's mark (hestonfpga/surface.py, fitted on the computer to
the bid-ask spreads) next to the engine's price: the `desk` columns.

Greeks, all per one unit of the underlying (one BTC), in USD, Black-76 on the
forward (Deribit's options are on the forward of their expiry):

    model_delta, model_gamma    the FPGA model's own, from the engine's grid: every strike is
                                also sampled at x - h and x + h in the same solve (GREEK_H)
    desk_delta ... desk_theta   Black's with the desk surface's vol (sticky strike); vega per
                                vol point, theta per calendar day
    desk_delta_smile            the desk's delta with the model's smile dynamics: Black's delta
                                plus vega times d sigma / dF, where d sigma / dF is what makes
                                Black's delta at the model's vol equal the model's delta - the
                                levels from the marks, the way they move from the FPGA's model
"""
from __future__ import annotations

import csv
import datetime as dt
import math
import os
from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np
from scipy.special import ndtr

from . import link  # noqa: F401  (model/ on the path)
from . import surface
from .market import YEAR_SECONDS, OptionRow, black_btc

import engine_model as em

BATCH = em.NQ_MAX
GREEK_H = 0.1               # the model's delta and gamma: x +- h, h this many market standard deviations (vol sqrt(T))
# Options with less time value than this (quote units: 3 ticks of Deribit's 0.0001) are left out of
# the statistics and the list on the terminal - a price at the exchange's minimum tick says next to
# nothing about volatility, and their implied volatilities are noise.  They stay in the CSV.
MIN_TIME_VALUE = 3e-4


@dataclass
class PricedOption:
    name: str
    is_call: bool
    expiry: dt.datetime
    days: float                 # to expiry, from the common time of the chain
    strike: float
    forward: float
    x: float                    # ln(F/K)
    bid: Optional[float]
    ask: Optional[float]
    mark: float                 # market mark price, quote units, at the common time
    mark_iv: float              # as a fraction
    model: float                # the engine's price, quote units
    model_iv: float             # implied volatility of the engine's price (nan if it has none)
    model_usd: float
    dmodel_dv0: float           # d model / d v0, quote units per unit of variance
    in_fit: bool                # this quote was part of the calibration set
    desk: float = math.nan      # the desk surface's price, quote units (add_desk)
    desk_iv: float = math.nan   # and its implied volatility
    model_delta: float = math.nan       # the engine's: dV/dF (dimensionless)
    model_gamma: float = math.nan       # d2V/dF2, per USD
    desk_delta: float = math.nan        # Black at the desk's vol (sticky strike)
    desk_gamma: float = math.nan
    desk_vega: float = math.nan         # USD per vol point
    desk_theta: float = math.nan        # USD per calendar day
    desk_delta_smile: float = math.nan  # with the model's smile dynamics (module docstring)
    desk_source: str = ""               # quoted, between quotes, beyond the quotes (add_desk)
    desk_uncertainty: float = math.nan  # vol points: the half-spread if quoted, else what such marks have missed by

    @property
    def diff_vol(self) -> float:
        """Model minus market, implied-vol points."""
        return (self.model_iv - self.mark_iv) * 100.0

    @property
    def time_value(self) -> float:
        """The market's price beyond what exercising now would give, quote units."""
        intrinsic = max(0.0, 1.0 - self.strike / self.forward) if self.is_call else max(0.0, self.strike / self.forward - 1.0)
        return self.mark - intrinsic

    def telling(self, min_tv: float = MIN_TIME_VALUE) -> bool:
        """Enough time value for the comparison of implied volatilities to mean something."""
        return self.time_value >= min_tv and math.isfinite(self.diff_vol)

    def _versus(self, price: float) -> str:
        if self.bid is None or self.ask is None or not self.ask > self.bid >= 0.0 or not math.isfinite(price):
            return ""
        return "below bid" if price < self.bid else "above ask" if price > self.ask else "inside"

    @property
    def versus_quotes(self) -> str:
        return self._versus(self.model)

    @property
    def desk_vs_quotes(self) -> str:
        return self._versus(self.desk)

    @property
    def model_minus_desk(self) -> float:
        """Model minus desk mark, implied-vol points."""
        return (self.model_iv - self.desk_iv) * 100.0


@dataclass
class PriceTable:
    now: dt.datetime
    options: List[PricedOption]
    solves: int
    cycles: int                 # engine clock cycles, all solves
    clamped: int                # solves in which the engine reported a fixed-point limit
    skipped: int                # rows outside the expiries or the moneyness range

    def rms_vol(self, only_fit: bool = False, min_tv: float = MIN_TIME_VALUE) -> float:
        """Model minus market in implied-vol points, rms over the options with
        at least min_tv of time value (and only the calibration quotes if only_fit)."""
        d = np.array([o.diff_vol for o in self.options if (o.in_fit or not only_fit) and o.telling(min_tv)])
        return float(np.sqrt(np.mean(d * d))) if d.size else float("nan")

    def telling(self, min_tv: float = MIN_TIME_VALUE) -> int:
        return sum(1 for o in self.options if o.telling(min_tv))


def implied_vols(p, x, tau) -> np.ndarray:
    """Black implied volatility of normalised puts p at x = ln(F/K), by
    bisection on the total variance; nan where the price has none (at or
    below intrinsic value, or above the strike)."""
    p, x, tau = (np.asarray(a, dtype=float) for a in (p, x, tau))
    lo = np.full(p.shape, 1e-12)
    hi = np.full(p.shape, 36.0)
    for _ in range(70):
        w = 0.5 * (lo + hi)
        s = np.sqrt(w)
        d1 = x / s + 0.5 * s
        below = ndtr(s - d1) - np.exp(x) * ndtr(-d1) < p
        lo = np.where(below, w, lo)
        hi = np.where(below, hi, w)
    w = 0.5 * (lo + hi)
    ok = (p > np.maximum(1.0 - np.exp(x), 0.0) + 1e-12) & (p < 1.0) & (w > 1e-11) & (w < 35.9)
    return np.where(ok, np.sqrt(w / tau), np.nan)


def price_rows(cl, rows: Sequence[OptionRow], now: dt.datetime, params: dict, expiries: Sequence[float],
               max_abs_x: float = 1.0, fit_names: Sequence[str] = (), lam_max: float = 0.0,
               clock=None, greeks: bool = True) -> PriceTable:
    """cl: pde.PdeClient (or calib.ClosedFormPricer).  rows whose expiry is
    not one of `expiries` (years from `now`) or whose |ln(F/K)| exceeds
    max_abs_x are left out.  lam_max: as for PdeClient.load_chain; give the
    calibration's value so the time steps are the ones the fit was made with.
    clock: the fit's business time of every expiry (CalibResult.clock), or None.
    greeks: also the model's delta and gamma (three times the sampling points, in the same kind of solve)."""
    T = np.asarray(expiries, dtype=float)
    keys = [round(float(t), 9) for t in T]
    fit = set(fit_names)
    sel = []
    for r in rows:
        tau = (r.expiry - now).total_seconds() / YEAR_SECONDS
        k9 = round(tau, 9)
        if k9 not in keys or r.forward <= 0.0 or r.strike <= 0.0 or not r.mark_iv > 0.0:
            continue
        x = math.log(r.forward / r.strike)
        if abs(x) > max_abs_x:
            continue
        sel.append((keys.index(k9), x, tau, r))
    sel.sort(key=lambda s: (s[0], -s[1], s[3].is_call))            # by expiry, then by strike, puts first
    # one sampling point per distinct (expiry, x), and with greeks one on either side of it
    hx = {}
    pts = set()
    for k, x, tau, r in sel:
        pts.add((k, x))
        if greeks:
            h = min(max(GREEK_H * max(r.mark_iv, 0.05) * math.sqrt(tau), 1e-3), 0.05)
            hx[(k, x)] = h
            pts |= {(k, x - h), (k, x + h)}
    points = sorted(pts)
    index = {pt: n for n, pt in enumerate(points)}
    p = np.zeros(len(points))
    dp = np.zeros(len(points))
    solves = cycles = clamped = 0
    for s in range(0, len(points), BATCH):
        part = points[s:s + BATCH]
        cl.load_chain(T, [x for _, x in part], [k for k, _ in part], lam_max=lam_max, clock=clock is not None)
        pp, dd = cl.solve(**params, clock=clock)
        p[s:s + len(part)] = pp
        dp[s:s + len(part)] = dd
        solves += 1
        cycles += int(getattr(cl, "last_cycles", 0))
        clamped += int(bool(getattr(cl, "clamped", False)))
    out: List[PricedOption] = []
    ivs = implied_vols(p, [x for _, x in points], [T[k] for k, _ in points]) if points else np.zeros(0)
    for k, x, tau, r in sel:
        n = index[(k, x)]
        unit = r.strike / r.forward                                 # normalised price -> quote units
        parity = math.exp(x) - 1.0 if r.is_call else 0.0
        mark = r.mark
        if r.time is not None and abs((r.time - now).total_seconds()) > 1.0:
            mark = black_btc(r.forward, r.strike, tau, r.mark_iv, r.is_call)      # moved to the common time
        model = (p[n] + parity) * unit
        o = PricedOption(name=r.name, is_call=r.is_call, expiry=r.expiry, days=tau * 365.0, strike=r.strike,
                         forward=r.forward, x=x, bid=r.bid, ask=r.ask, mark=mark, mark_iv=r.mark_iv,
                         model=model, model_iv=float(ivs[n]), model_usd=model * r.forward,
                         dmodel_dv0=dp[n] * unit, in_fit=r.name in fit)
        if greeks:
            # V = K p(x), x = ln(F/K): dV/dF = (K/F) p'(x), d2V/dF2 = K/F^2 (p''(x) - p'(x)); a call is the put + F - K
            h = hx[(k, x)]
            pm, p0, pp = p[index[(k, x - h)]], p[n], p[index[(k, x + h)]]
            d1, d2 = (pp - pm) / (2.0 * h), (pp - 2.0 * p0 + pm) / (h * h)
            o.model_delta = unit * d1 + (1.0 if r.is_call else 0.0)
            o.model_gamma = unit / r.forward * (d2 - d1)
        out.append(o)
    return PriceTable(now=now, options=out, solves=solves, cycles=cycles, clamped=clamped, skipped=len(rows) - len(sel))


def reference_free(table: PriceTable, tol: float = 1e-6):
    """The engine's prices checked against nothing but themselves (hestonfpga/reference_free.py): static arbitrage
    expiry by expiry (price bounds, call spreads, butterflies, put-call parity) and across expiries (calendar
    spreads), in units of the forward, beyond tol.  A ChainChecks: .clean(), .summary(), .problems()."""
    from . import reference_free as rfree
    by: dict = {}
    for o in table.options:
        if math.isfinite(o.model):
            by.setdefault(round(o.days, 9), []).append(o)
    days = sorted(by)
    return rfree.chain([d / 365.0 for d in days], [np.array([-o.x for o in by[d]]) for d in days],
                       [np.array([o.model for o in by[d]]) for d in days],
                       [np.array([o.is_call for o in by[d]]) for d in days], tol=tol)


def black_greeks(F: float, K: float, T: float, sigma: float, is_call: bool):
    """Black-76 on the forward, per one unit of the underlying, in USD: delta, gamma (per USD), vega (per unit of
    vol) and theta (per year of calendar time, the vol held)."""
    s = sigma * math.sqrt(T)
    if not (s > 0.0 and F > 0.0 and K > 0.0):
        return (math.nan,) * 4
    d1 = (math.log(F / K) + 0.5 * s * s) / s
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    delta = float(ndtr(d1)) - (0.0 if is_call else 1.0)
    return delta, pdf / (F * s), F * pdf * math.sqrt(T), -F * pdf * sigma / (2.0 * math.sqrt(T))


def add_desk(table: PriceTable, surf) -> int:
    """The desk surface's price and implied volatility for every option of the table whose expiry it has
    (surface.Surface, fitted to the same chain).  Returns how many it priced."""
    n = 0
    for o in table.options:
        s = surf.smile(o.expiry)
        if s is None:
            continue
        k = math.log(o.strike / o.forward)
        w = float(s.w(k))
        tau = o.days / 365.0
        c = float(surface.call_price(w, k))
        o.desk = c if o.is_call else c - 1.0 + math.exp(k)
        o.desk_iv = math.sqrt(max(w, 0.0) / tau) if tau > 0 else math.nan
        if o.bid is not None and o.ask is not None and o.ask > o.bid > 0.0:
            o.desk_source = "quoted"
            vega_q = black_greeks(o.forward, o.strike, tau, o.desk_iv, o.is_call)[2] / o.forward     # per unit vol, quote units
            o.desk_uncertainty = 0.5 * (o.ask - o.bid) / vega_q * 100.0 if vega_q > 0 else math.nan
        else:
            o.desk_source = "between quotes" if s.k_quoted[0] <= k <= s.k_quoted[1] else "beyond the quotes"
            o.desk_uncertainty = surface.UNCERTAINTY[o.desk_source]
        dl, gm, vg, th = black_greeks(o.forward, o.strike, tau, o.desk_iv, o.is_call)
        o.desk_delta, o.desk_gamma, o.desk_vega, o.desk_theta = dl, gm, vg / 100.0, th / 365.0
        if math.isfinite(o.model_delta) and math.isfinite(o.model_iv):
            # the model's smile dynamics: the d sigma / dF that turns Black's delta at the model's vol into the model's
            dm, _, vm, _ = black_greeks(o.forward, o.strike, tau, o.model_iv, o.is_call)
            if vm > 0:
                o.desk_delta_smile = dl + vg * (o.model_delta - dm) / vm
        n += 1
    return n


FIELDS = ("snapshot_utc", "instrument", "type", "expiry_utc", "days", "strike", "forward", "ln_F_over_K",
          "bid", "ask", "mark", "mark_iv_pct", "model", "model_iv_pct", "model_minus_market_vol_pts",
          "model_usd", "mark_usd", "dmodel_dv0", "model_vs_quotes", "used_in_fit", "market_time_value",
          "desk", "desk_iv_pct", "desk_vs_quotes", "model_minus_desk_vol_pts",
          "model_delta", "model_gamma", "desk_delta", "desk_gamma", "desk_vega_usd_per_vol_pt",
          "desk_theta_usd_per_day", "desk_delta_smile", "desk_mark_source", "desk_uncertainty_vol_pts")


def write_csv(path: str, table: PriceTable, header: Sequence[str] = ()):
    """The whole table; `header` lines go in front as '#' comments.  The
    file is replaced in one step, so a reader never sees half of it."""
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        for line in header:
            f.write("# " + line + "\n")
        w = csv.writer(f)
        w.writerow(FIELDS)
        stamp = table.now.strftime("%Y-%m-%dT%H:%M:%SZ")

        def num(v, fmt):
            return "" if v is None or not math.isfinite(v) else format(v, fmt)
        for o in table.options:
            w.writerow([stamp, o.name, "call" if o.is_call else "put", o.expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        f"{o.days:.4f}", f"{o.strike:.10g}", f"{o.forward:.10g}", f"{o.x:.6f}",
                        num(o.bid, ".6g"), num(o.ask, ".6g"), num(o.mark, ".6g"), num(o.mark_iv * 100.0, ".3f"),
                        num(o.model, ".6g"), num(o.model_iv * 100.0, ".3f"), num(o.diff_vol, ".3f"),
                        num(o.model_usd, ".4f"), num(o.mark * o.forward, ".4f"), num(o.dmodel_dv0, ".6g"),
                        o.versus_quotes, int(o.in_fit), num(o.time_value, ".6g"),
                        num(o.desk, ".6g"), num(o.desk_iv * 100.0, ".3f"), o.desk_vs_quotes, num(o.model_minus_desk, ".3f"),
                        num(o.model_delta, ".6g"), num(o.model_gamma, ".6g"), num(o.desk_delta, ".6g"),
                        num(o.desk_gamma, ".6g"), num(o.desk_vega, ".6g"), num(o.desk_theta, ".6g"),
                        num(o.desk_delta_smile, ".6g"), o.desk_source, num(o.desk_uncertainty, ".3f")])
    os.replace(tmp, path)


def fmt_param(v) -> str:
    """A fitted parameter: a number, or with a jump term structure the intervals' values ';'-separated."""
    return ";".join(f"{a:.6g}" for a in np.atleast_1d(v)) if np.ndim(v) else f"{v:.6g}"


HISTORY_HEADER = ("snapshot_utc,model,quotes,options,rms_fit_vol_pts,rms_all_vol_pts,solves,"
                  "kappa,theta,sigma,rho,v0,lam,mu_j,delta\n")


def history_line(now: dt.datetime, fit, n_quotes: int, table: Optional[PriceTable] = None) -> str:
    """One CSV line per calibration (fit: calib.CalibResult): when, what was
    fitted to how many quotes, how well, and the parameters (the three jump
    columns stay empty for Heston)."""
    names = ("kappa", "theta", "sigma", "rho", "v0", "lam", "mu_j", "delta")
    n_opt = len(table.options) if table is not None else 0
    rms_all = f"{table.rms_vol():.4f}" if table is not None else ""
    solves = fit.solves + (table.solves if table is not None else 0)
    return (f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')},{fit.model},{n_quotes},{n_opt},{fit.rmse_vol * 100:.4f},{rms_all},"
            f"{solves}," + ",".join(fmt_param(fit.params[n]) if n in fit.params else "" for n in names) + "\n")


def report(table: PriceTable, top: int = 12, min_tv: float = MIN_TIME_VALUE) -> str:
    """Text for the terminal: one line per expiry and the options where the
    model is furthest from the market - both over the options with at least
    min_tv of time value."""
    opts = table.options
    left_out = len(opts) - table.telling(min_tv)
    desk = any(math.isfinite(o.desk) for o in opts)
    lines = ["   expiry    days   options   forward      market IV       model - market, vol points      model outside"
             + ("     desk outside" if desk else "") +
             "\n                    (counted)                                rms     worst                    bid..ask"
             + ("         bid..ask" if desk else "")]
    for exp in sorted({o.expiry for o in opts}):
        g_all = [o for o in opts if o.expiry == exp]
        g = [o for o in g_all if o.telling(min_tv)]
        head = (f"  {exp.strftime('%d%b%y').upper():8s} {g_all[0].days:6.2f}   {len(g_all):3d} ({len(g):3d})"
                f"  {np.median([o.forward for o in g_all]):9.1f}")
        if not g:
            lines.append(head + "   (no option with enough time value)")
            continue
        d = np.array([o.diff_vol for o in g])
        quoted = [o for o in g if o.versus_quotes]
        outside = sum(1 for o in quoted if o.versus_quotes != "inside")
        iv = [o.mark_iv * 100.0 for o in g]
        worst = d[np.abs(d).argmax()]
        rms = float(np.sqrt(np.mean(d ** 2)))
        line = head + f"   {min(iv):5.1f} .. {max(iv):5.1f}   {rms:7.2f}   {worst:+7.2f}" \
                      f"                 {outside:3d} of {len(quoted):3d}"
        if desk:
            dq = [o for o in g if o.desk_vs_quotes]
            line += f"        {sum(1 for o in dq if o.desk_vs_quotes != 'inside'):3d} of {len(dq):3d}"
        lines.append(line)
    if left_out:
        lines.append(f"  (left out of these numbers and of the list below: {left_out} options with less than "
                     f"{min_tv:g} of time value - priced at or near the exchange's minimum tick, where implied "
                     f"volatility says little.  They are in the CSV.)")
    # a call and a put of one strike are one point of the model and share their implied volatilities:
    # list each strike once, by its out-of-the-money option
    best = {}
    for o in opts:
        if not o.telling(min_tv):
            continue
        key = (o.expiry, o.strike)
        otm = (o.strike >= o.forward) == o.is_call
        if key not in best or (otm and not best[key][0]):
            best[key] = (otm, o)
    ranked = sorted((o for _, o in best.values()), key=lambda o: -abs(o.diff_vol))[:top]
    if ranked:
        lines.append("")
        lines.append(f"  the {len(ranked)} strikes where the model is furthest from the mark (the out-of-the-money option of each):")
        lines.append("    instrument                 bid        ask       mark      model   market IV  model IV   diff")
        for o in ranked:
            bid = f"{o.bid:9.5f}" if o.bid is not None else "        -"
            ask = f"{o.ask:9.5f}" if o.ask is not None else "        -"
            lines.append(f"    {o.name:24s} {bid}  {ask}  {o.mark:9.5f}  {o.model:9.5f}   {o.mark_iv * 100:7.2f}   "
                         f"{o.model_iv * 100:7.2f}  {o.diff_vol:+6.2f}  {o.versus_quotes}")
    return "\n".join(lines)
