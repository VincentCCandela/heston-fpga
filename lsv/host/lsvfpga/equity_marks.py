"""Marks of US stock and ETF options (American, settled in shares, 16:00 New York) for the paper account and the
service: the chain, the carry, the desk surface fitted to the options' European equivalents, and the American
prices on the LSV engine (lsv/docs/design.md 13).

    em = EquityMarks.build("SPY")                     # Cboe's delayed chain, the Treasury's curve, Alpaca's dividends
    em.fit(client)                                    # the stochastic part on the engine (the variance scaled)
    em.desk(T, K, call)                               # the desk's mark: Black-Scholes American at the surface's vol
    em.lsv([(T, K, call), ...])                       # the LSV engine's: lsvfpga.american.AmericanResult each
    em.consistent(client)                             # the European equivalents again, with the LSV's own premium
    book_marks(["SPY261218P00700000", ...], client)   # a book's options: per underlying the above, desk and LSV
                                                      # (on Alpaca's quotes now; quotes="cboe": Cboe's chain)

The European equivalents: each quote less its early-exercise premium (host/hestonfpga/equity.py: Black-Scholes at
the quote's own implied vol).  The LSV model's premium differs at a skew: smaller for SPY's puts (the local vol is
higher where a put is exercised), larger for calls with a dividend before their expiry.  So the LSV's American
prices of the surface fitted that way come out below the market's for SPY's puts.  consistent() takes the LSV's
premium instead, measured on the engine at a few strikes per expiry and carried over the others as its ratio to
Black-Scholes's, and fits the surface again: the out-of-the-money puts come back inside their spreads, but the calls
in the money, their parity partners, move up as much.  The market's prices agree with each other under
Black-Scholes's premium, its convention: the desk's marks (desk()) are the ones that match it; the LSV's are the
model's own (lsv/docs/design.md 13: on SPY's 192 test options of 16 Oct, 187, 167 and 178 inside the spread).
"""
from __future__ import annotations

import csv
import datetime as dt
import math
import os
import sys
import time
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from .american import AmericanPricer, AmericanResult, exdates_of
from .client import LsvClient
from . import calib

from hestonfpga import equity as eq

import lsv_float as lf
import smiles

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import export_surface  # noqa: E402

CUT_DAYS = 1000.0                             # a stock's expiries all on one fine march: its smiles are steep and narrow
FINE_STEPS = 300                              # (SPY's 42 to 91 days were 0.08 to 0.10 vol points off on the coarse grid,
                                              # 0.009 to 0.014 on the fine one), and SPY's coarse march of 16 Oct went
                                              # negative (-8e-4 by 349 days, saturated on the board) at the fitted
                                              # stochastic part that the fine march takes cleanly (0.004 to 0.013 there)
LSV_CHECK_VOL = 0.003                         # the LSV's European within this of the desk's (vol), else no LSV mark
MAX_FINE_STEPS = 1200                         # the fine march's steps doubled up to this while the engine saturates
GRID_CELLS = 4.0                              # an expiry's ATM standard deviation under this many cells of the fine
                                              # grid at the money (0.09 % each: an expiry's last (34 % / vol)^2
                                              # hours, SPY's last 9 at its 11 % of 16 Oct, a 34 % stock's last one)
                                              # is more than its march resolves: the desk's mark (the LSV's dynamics
                                              # and premium are next to nothing that close to the expiry)
RATIO_Z = (-2.5, -1.6, -0.9, -0.4, 0.0)       # where the premium's ratio is measured (put strikes, ATM sd)
RATIO_Z_CALL = (0.0, 0.4, 0.9, 1.6)           # (call strikes, at expiries with an ex-date before them)
RATIO_CLIP = (0.2, 1.5)
RATIO_MIN_PREMIUM = 2e-5                      # (units of D(T) F(T)) a smaller premium is left as Black-Scholes's


def dividend_history(symbol: str, now: dt.datetime) -> List[Tuple[dt.date, float]]:
    """The cash dividends of the last two years from Alpaca's corporate actions (its keys), else none."""
    try:
        from .alpaca import Alpaca, ready
        if ready() is not None:
            return []
        return eq.alpaca_dividend_history(Alpaca(), symbol, now)
    except Exception:                                   # no keys, no network: the forwards carry them anyway
        return []


@dataclass
class EquityMarks:
    symbol: str
    chain: eq.EqChain
    carry: eq.Carry
    expiries: List[dt.datetime]
    rows: list
    info: Dict[str, eq.AmQuote]
    surf: smiles.Surface                                # the LSV's surface (consistent(): with the LSV's premiums)
    desk_surf: smiles.Surface                           # the desk's (Black-Scholes premiums): desk(), iv()
    scale: float = 1.0                                  # the variance scale c of the stochastic part
    fine_steps: int = FINE_STEPS                        # the fine march's (european(): doubled while it saturates)
    attempts: list = field(default_factory=list)        # european()'s: (steps, saturated), 'narrow'
    sv: Optional[lf.SvParams] = None
    fit_info: dict = field(default_factory=dict)
    ratio: Dict[Tuple[int, bool], Tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    #                                                   (expiry, call) -> (z, LSV / BS premium)
    seconds: dict = field(default_factory=dict)

    # ---- the computer's part ----------------------------------------------------------------------------------
    @staticmethod
    def build(symbol: str, chain: Optional[eq.EqChain] = None, curve: Optional[eq.RateCurve] = None,
              divs: Optional[Sequence[eq.Dividend]] = None, expiries: Optional[Sequence[dt.datetime]] = None,
              keep: Sequence[str] = ()) -> "EquityMarks":
        """The chain (default: Cboe's now), the carry, the European equivalents and the desk surface on them;
        keep: option symbols kept whatever the thinning (a book's)."""
        t0 = time.time()
        ch = chain or eq.fetch_cboe(symbol)
        t1 = time.time()
        if curve is None:
            try:
                curve = eq.RateCurve.fetch(ch.now)
            except (OSError, ValueError):
                curve = eq.RateCurve.flat(0.04)
        if divs is None:
            divs = eq.project_dividends(dividend_history(symbol, ch.now), ch.now)
        cr = eq.Carry.fit(ch, curve, divs)
        t2 = time.time()
        exps = list(expiries or eq.select_expiries(ch))
        rows, info = eq.european_rows(ch, cr, exps, keep=keep)
        t3 = time.time()
        surf = export_surface.from_rows(rows, ch.now, f"{ch.source} {ch.underlying} {ch.now:%Y-%m-%d %H:%M}",
                                        verbose=False)
        t4 = time.time()
        em = EquityMarks(symbol.upper(), ch, cr, exps, rows, info, surf, surf, scale=calib.variance_scale(surf))
        em.seconds = dict(chain=t1 - t0, carry=t2 - t1, equivalents=t3 - t2, surface=t4 - t3)
        return em

    def expiry_T(self, expiry: dt.datetime) -> float:
        return eq.years(self.chain.now, expiry)

    def iv(self, T: float, K: float, surf: Optional[smiles.Surface] = None) -> float:
        """The desk surface's implied vol of the European equivalent at T, K (interpolated in T between its
        expiries, at a fixed ln(K / F_T)); surf: another surface (the LSV's)."""
        sf = surf or self.desk_surf
        k = math.log(K / self.carry.F(T))
        Ts = sf.T
        if T <= Ts[0]:
            w = float(sf.w(0, np.array([k]))[0]) * T / Ts[0]
        elif T >= Ts[-1]:
            w = float(sf.w(len(Ts) - 1, np.array([k]))[0]) * T / Ts[-1]
        else:
            i = int(np.searchsorted(Ts, T)) - 1
            a = (T - Ts[i]) / (Ts[i + 1] - Ts[i])
            w = (1 - a) * float(sf.w(i, np.array([k]))[0]) + a * float(sf.w(i + 1, np.array([k]))[0])
        return math.sqrt(max(w, 0.0) / T)

    def desk(self, T: float, K: float, call: bool) -> Tuple[float, float]:
        """The desk's mark of the American option (USD per share) and its vol: Black-Scholes American at the
        surface's vol of the European equivalent (the binomial tree on the carry)."""
        sig = self.iv(T, K)
        return eq.american_price(K, T, call, sig, self.carry, N=600), sig

    def moved(self, S1: float) -> "EquityMarks":
        """These marks with the stock at S1 instead of the chain's price, each strike keeping its vol (sticky strike:
        both surfaces shifted by ln(S1 / S0) in k, every forward scaled by S1 / S0), at the chain's moment: a delayed
        chain's marks moved to the stock's price now (validate_delay.py's sticky-K, the minutes between left out).
        The stochastic part and the march's steps stay; desk(), check(), pricer() then work on the moved ones."""
        x = S1 / self.chain.spot
        cr = replace(self.carry, spot=self.carry.spot * x,
                     quoted_spot=None if self.carry.quoted_spot is None else self.carry.quoted_spot * x,
                     implied={e: v * x for e, v in self.carry.implied.items()})
        d = math.log(x)
        return replace(self, carry=cr, surf=self.surf.shifted(d), desk_surf=self.desk_surf.shifted(d))

    # ---- the engine's part --------------------------------------------------------------------------------------
    def fit(self, cl: LsvClient, start: Optional[lf.SvParams] = None, box: Optional[dict] = None, **kw
            ) -> lf.SvParams:
        """The stochastic part on the engine, in the variance scaled by self.scale, within box (default
        calib.EQUITY_BOX)."""
        sv, fi = calib.fit_heston(cl, self.surf, start=start, scale=self.scale, box=box or calib.EQUITY_BOX,
                                  start_box=calib.EQUITY_START, **kw)
        self.sv, self.fit_info = sv, fi
        return sv

    def pricer(self, cl: LsvClient, steps: Optional[int] = None) -> AmericanPricer:
        if self.sv is None:
            raise ValueError("fit the stochastic part first (EquityMarks.fit)")
        kw = {} if steps is None else dict(steps=steps)
        return AmericanPricer(cl, self.surf, self.sv, self.carry, fine_steps=self.fine_steps, cut_days=CUT_DAYS,
                              **kw)

    def european(self, cl: LsvClient):
        """The surface's quotes (the European equivalents) priced by the LSV marches: chain.ChainResult.  A march
        the engine reports saturated (unstable at its steps: AMC's of 16 Oct at 300, its fit on the box's corner)
        runs again with twice the steps, up to MAX_FINE_STEPS; past that the stochastic part is fitted again within
        calib.EQUITY_BOX_NARROW and the steps start over.  The American prices take the steps and the stochastic
        part it ends with; self.attempts records them ((steps, saturated) each, 'narrow' for the refit)."""
        from . import program as pg
        from .chain import price_surface
        self.attempts = []
        narrowed = False
        while True:
            res = price_surface(cl, self.surf, self.sv, fine_steps=self.fine_steps, cut_days=CUT_DAYS)
            sat = any(r.status & pg.ST_SAT for r in res.runs)
            self.attempts.append((self.fine_steps, sat))
            if not sat:
                return res
            if 2 * self.fine_steps <= MAX_FINE_STEPS:
                self.fine_steps *= 2
            elif not narrowed:
                narrowed = True
                self.attempts.append("narrow")
                self.fit(cl, box=calib.EQUITY_BOX_NARROW)
                self.fine_steps = FINE_STEPS
            else:
                return res

    def lsv(self, cl: LsvClient, options: Sequence[Tuple[float, float, bool]], steps: Optional[int] = None
            ) -> List[AmericanResult]:
        return self.pricer(cl, steps).price_many(options)

    def _unpriced_T(self) -> List[float]:
        """The expiries no march of the plan prices (a short one left out: lsv_float.plan)."""
        key = (id(self.surf), self.sv, self.fine_steps)
        if getattr(self, "_unpriced_key", None) != key:
            plan = lf.plan(self.surf.T, p=self.sv, surf=self.surf, fine_steps=self.fine_steps, cut_days=CUT_DAYS)
            self._unpriced = [float(self.surf.T[n]) for n in lf.unpriced(plan, len(self.surf.T))]
            self._unpriced_key = key
        return self._unpriced

    def check(self, r: AmericanResult) -> str:
        """Why the LSV's American price r is no mark ('' when it is one): the engine's flags (a datum, a table
        word or a price saturated), the price outside intrinsic .. K (puts) or S (calls), or the march's European
        price more than LSV_CHECK_VOL (in vol) from the desk surface's."""
        why = []
        if r.status & (4 | 8 | 32):
            why.append(f"the engine's flags {r.status:#04x}")
        if any(abs(r.T - t) < 1e-9 for t in self._unpriced_T()):
            why.append("the expiry's own march was left out (its first steps would be under the engine's 2 minutes)")
        sd = math.sqrt(max(r.T * self.iv(r.T, float(self.carry.F(r.T)), self.surf) ** 2, 0.0))
        cell = fine_cell()
        if sd < GRID_CELLS * cell:
            why.append(f"the expiry's ATM standard deviation {sd * 100:.3f} % is under {GRID_CELLS:g} cells of the "
                       f"grid ({cell * 100:.3f} %)")
        S = self.carry.spot
        intrinsic = max(r.K - S, 0.0) if not r.call else max(S - r.K, 0.0)
        hi = r.K if not r.call else S
        if not intrinsic - 1e-6 * S <= r.mark_usd <= hi + 1e-6 * S:
            why.append(f"{r.mark_usd:.4f} outside {intrinsic:.4f} .. {hi:.4f}")
        e = r.european_forward if r.european_forward is not None else r.european_backward
        sig = self.iv(r.T, r.K, self.surf)
        kk = r.K / float(self.carry.F(r.T))
        lo, hi_ = (float(eq.black(kk, max(sig + d, 1e-4) ** 2 * r.T, r.call)) for d in (-LSV_CHECK_VOL, LSV_CHECK_VOL))
        tick = 0.005 / r.unit                                # half a cent
        if not lo - tick <= e <= hi_ + tick:
            why.append(f"the march's European {e * r.unit:.4f} outside {lo * r.unit:.4f} .. {hi_ * r.unit:.4f} (the "
                       f"surface's vol {sig * 100:.2f} +- {LSV_CHECK_VOL * 100:g} points)")
        return "; ".join(why)

    def consistent(self, cl: LsvClient, rounds: int = 1, z: Sequence[float] = RATIO_Z,
                   z_call: Sequence[float] = RATIO_Z_CALL, refit_sv: bool = False, verbose: bool = False) -> dict:
        """The European equivalents with the LSV's own premium: per expiry of the surface, the LSV's premium of
        puts at the strikes z (ATM standard deviations below the forward and at it) on the engine, its ratio to the
        Black-Scholes premium the equivalents took off, carried (linearly in z, flat beyond) to every quote of the
        expiry; so for calls at z_call where an ex-date comes before the expiry (the call's premium is the
        dividend's: larger in the LSV, which puts more weight above the strike at the ex-date than Black-Scholes at
        the strike's vol); the surface fitted again (rounds times).  The other calls keep Black-Scholes's premium
        (no dividend: next to none)."""
        out = dict(rounds=[], marches=0, seconds=0.0)
        for rd in range(rounds):
            t0 = time.time()
            pr = self.pricer(cl)
            opts, where = [], []
            for n, e in enumerate(self.surf.smiles):
                T = e.T
                sd = math.sqrt(max(float(self.desk_surf.w(n, np.array([0.0]))[0]), 1e-12))
                F = float(self.carry.F(T))
                zs = [(zz, False) for zz in z]
                if exdates_of(self.carry, T):
                    zs += [(zz, True) for zz in z_call]
                for zz, call in zs:
                    opts.append((T, F * math.exp(zz * sd), call))
                    where.append((n, zz, call))
            res = pr.price_many(opts)
            ratios: Dict[Tuple[int, bool], List[Tuple[float, float]]] = {}
            for (n, zz, call), r in zip(where, res):
                sig = self.iv(r.T, r.K)                          # the desk's: the premium the equivalents took off
                A, E = eq.tree(np.array([r.K / float(self.carry.F(r.T))]), np.array([sig]), np.array([call]), r.T,
                               self.carry, eq.TREE_STEPS)
                pbs = float(A[0] - E[0])
                if pbs > RATIO_MIN_PREMIUM:
                    ratios.setdefault((n, call), []).append((zz, float(np.clip(r.premium / pbs, *RATIO_CLIP))))
            self.ratio = {key: (np.array([a for a, _ in v]), np.array([b for _, b in v])) for key, v in ratios.items()}
            self._refit()
            if refit_sv:
                self.fit(cl, start=self.sv)
            stats = dict(round=rd + 1, options=len(opts), marches=sum(r.marches for r in res) + len(pr._fwd),
                         seconds=time.time() - t0,
                         ratios={f"{n} {'call' if c else 'put'}": dict(zip(map(float, a), map(float, b)))
                                 for (n, c), (a, b) in self.ratio.items()})
            out["rounds"].append(stats)
            out["marches"] += stats["marches"]
            out["seconds"] += stats["seconds"]
            if verbose:
                nc = sum(1 for w in where if w[2])
                print(f"  consistent premiums, round {rd + 1}: {len(opts) - nc} puts and {nc} calls, "
                      f"{stats['marches']} marches, {stats['seconds']:.1f} s", flush=True)
        return out

    def _refit(self):
        """The European equivalents again, each quote's premium times the ratio of its expiry and side at its z."""
        sm_T = {round(s.T, 9): n for n, s in enumerate(self.surf.smiles)}
        rows = []
        for r in self.rows:
            a = self.info.get(r.name)
            if a is None:
                rows.append(r)
                continue
            n = sm_T.get(round(a.T, 9))
            ratio = 1.0
            if n is not None and (n, a.q.call) in self.ratio:
                zs, rs = self.ratio[(n, a.q.call)]
                sd = math.sqrt(max(float(self.desk_surf.w(n, np.array([0.0]))[0]), 1e-12))
                zq = math.log(a.q.strike / a.forward) / sd
                ratio = float(np.interp(zq, zs, rs)) if len(zs) > 1 else float(rs[0])
            pe = a.eep * ratio
            bid_e = None if a.q.bid is None else max(a.q.bid - pe, 0.0)
            ask_e = max(a.q.ask - pe, 1e-12)
            mid_e = (0.5 * (bid_e + ask_e) if bid_e else ask_e) / a.unit
            rows.append(eq.OptionRow(r.name, r.expiry, r.strike, r.is_call, r.forward, mid_e,
                                     None if not bid_e else bid_e / a.unit, ask_e / a.unit, r.mark_iv,
                                     r.open_interest))
        self.surf = export_surface.from_rows(rows, self.chain.now, self.desk_surf.source + " (LSV premiums)",
                                             verbose=False)


def fine_cell() -> float:
    """The fine grid's cell at the money (x = 0)."""
    g = lf.make_grid("fine")
    i = int(np.searchsorted(g.x, 0.0))
    return float(g.x[i] - g.x[i - 1])


QUOTES = ("alpaca", "cboe")


def fetch_chain(symbol: str, quotes: str = "alpaca") -> eq.EqChain:
    """An underlying's chain now: "alpaca", Alpaca's quotes (the paper account's keys; without a subscription its
    free indicative feed, real-time, with Algo Trader Plus OPRA's), or "cboe", Cboe's delayed chain (no account;
    the real quotes, 15 minutes old during the session)."""
    if quotes == "cboe":
        return eq.fetch_cboe(symbol)
    if quotes != "alpaca":
        raise ValueError(f"quotes {quotes!r}: one of {', '.join(QUOTES)}")
    from .alpaca import Alpaca
    return eq.chain_from_alpaca(Alpaca(), symbol)


def book_marks(symbols: Sequence[str], cl: Optional[LsvClient] = None, consistent: bool = False,
               chains: Optional[Dict[str, eq.EqChain]] = None, log=None, quotes: str = "alpaca") -> Dict[str, dict]:
    """The marks of stock options (OCC symbols: a book's), per underlying one EquityMarks on its chain now
    (fetch_chain(quotes); chains: given instead), the book's expiries among the surface's and its options kept in
    it.  Per option "desk" (USD per share) and "vol"; with a client also the LSV engine's American price ("lsv",
    "premium", "delta", "gamma", "status": the stochastic part fitted there, and with consistent the equivalents
    fitted again with the LSV's premiums first).  An underlying whose chain or marks fail gets "error" on its
    options."""
    from .alpaca import AlpacaError, parse_occ
    say = log or (lambda m: None)
    by: Dict[str, list] = {}
    for sym in symbols:
        root, day, call, K = parse_occ(sym)
        by.setdefault(root, []).append((sym, eq.expiry_time(day), call, K))
    out: Dict[str, dict] = {}
    for root, opts in by.items():
        try:
            ch = (chains or {}).get(root) or fetch_chain(root, quotes)
            want = {e for _, e, _, _ in opts}
            exps = eq.select_expiries(ch, include=[e for e in ch.expiries() if e in want])
            em = EquityMarks.build(root, chain=ch, expiries=exps, keep=[s for s, _, _, _ in opts])
            say(f"{root}: the desk surface of the {ch.source} chain at {ch.now:%Y-%m-%d %H:%M} UTC "
                f"({len(em.surf.smiles)} expiries; the stock implied at {em.carry.spot:,.2f})")
            todo = []
            for sym, e, call, K in opts:
                T = em.expiry_T(e)
                if T <= 0:
                    out[sym] = dict(error="expired")
                    continue
                mk, vol = em.desk(T, K, call)
                out[sym] = dict(desk=mk, vol=vol, chain=ch.now, spot=em.carry.spot)
                if T <= em.surf.T[-1] + 1e-12:
                    todo.append((sym, (T, K, call)))
                else:
                    out[sym]["error"] = "beyond the surface's last expiry: no LSV mark"
            if cl is not None and todo:
                t0 = time.time()
                sv = em.fit(cl)
                em.european(cl)                             # the march's steps (doubled while it saturates)
                if consistent:
                    em.consistent(cl)
                res = em.lsv(cl, [o for _, o in todo])
                for (sym, _), r in zip(todo, res):
                    note = em.check(r)
                    out[sym].update(lsv=r.mark_usd, premium=r.premium_usd, delta=r.delta, gamma=r.gamma,
                                    status=r.status, lsv_ok=not note, lsv_note=note or None)
                say(f"{root}: the LSV engine's American prices of {len(todo)} option{'s' if len(todo) > 1 else ''} "
                    f"(variance x{em.scale:g}: kappa {sv.kappa:.3g} theta {sv.theta:.3g} xi {sv.xi:.3g} rho "
                    f"{sv.rho:+.2f} v0 {sv.v0:.3g}{'; the LSV premiums' if consistent else ''}) in "
                    f"{time.time() - t0:.0f} s")
        except (OSError, ValueError, ArithmeticError, AlpacaError) as e:
            for sym, _, _, _ in opts:
                out.setdefault(sym, {})["error"] = str(e)
            say(f"{root}: no marks: {e}")
    return out
