"""American options on the LSV engine (lsv/docs/design.md 13).

The forward march of the option's expiry (the chain's own, lsv_float.plan) runs once with its snapshots
(Program.snap: the leverage's E[v|x] at 32 of its steps, kept in the engine's second-density array).  Then each
option takes two backward marches on them (lsv_fixed.BackwardProg: the value from the payoff back to now, the
leverage at each step from Dupire over the snapshots' E), with the exercise and without.  Their difference is the
early-exercise premium; added to the forward march's European price (the chain's mark) it cancels what the
snapshots and the backward march's own time grid get wrong in both (1e-5 and more on their own, 1e-6 in the
difference).  The value read back around the start gives the delta and gamma, the leverage held as a function of
the level (the model's own dynamics).

    pr = AmericanPricer(client, surf, sv, carry)    # surf: smiles.Surface (the European equivalents), sv: its
                                                    # stochastic part; carry: factors(T, t), F(t), D(t), exdates
    r = pr.price(T, K, call)                        # AmericanResult: in units of D(T) F(T) and in USD
    rs = pr.price_many([(T, K, call), ...])         # one forward march per march of the plan
    rs, eu = pr.price_with(options, europeans)      # and European prices from the same forward marches

carry: host/hestonfpga/equity.Carry (US stocks: rates, dividends, the forwards the options imply) or FlatCarry.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from .client import LsvClient

import american as am
import lsv_fixed as fx
import lsv_float as lf

STEPS = am.STEPS_B                   # the backward marches' steps


class AmericanError(ValueError):
    pass


@dataclass
class FlatCarry:
    """A flat rate r and dividend yield q from a spot (a crypto coin, a test)."""
    spot: float
    r: float
    q: float = 0.0

    def D(self, t):
        return np.exp(-self.r * np.asarray(t, dtype=float))

    def F(self, t):
        return self.spot * np.exp((self.r - self.q) * np.asarray(t, dtype=float))

    def factors(self, T: float, t):
        t = np.asarray(t, dtype=float)
        return np.exp(self.r * (T - t)), np.exp(self.q * (T - t))

    def exdates(self, T: float) -> List[float]:
        return []


def exdates_of(carry, T: float) -> List[float]:
    """The ex-dividend times within (0, T) in years (equity.Carry's dividends, or carry.exdates)."""
    if hasattr(carry, "exdates") and callable(carry.exdates):
        return [t for t in carry.exdates(T) if 0.0 < t < T]
    out = []
    for d in getattr(carry, "divs", []):
        t = (d.ex - carry.now).total_seconds() / (365.0 * 86400.0)
        if 0.0 < t < T:
            out.append(t)
    return out


@dataclass
class AmericanResult:
    T: float
    K: float
    call: bool
    k: float                         # ln(K / F(T))
    unit: float                      # D(T) F(T), USD
    american: float                  # the backward march's American price (units of D(T) F(T))
    european_backward: float         # the same without the exercise
    european_forward: Optional[float]   # the forward march's European price at k (None: T is not one of its expiries)
    premium: float                   # american - european_backward
    mark: float                      # european_forward (or the backward one) + premium
    delta: float                     # dV/dS (per share), the leverage held as a function of the level
    gamma: float                     # d2V/dS2
    march: str = ""
    marches: int = 0
    cycles: int = 0
    seconds: float = 0.0
    status: int = 0                  # the engine's flags: the forward march's and the backward ones' (program.ST_*)

    @property
    def mark_usd(self) -> float:
        return self.mark * self.unit

    @property
    def american_usd(self) -> float:
        return self.american * self.unit

    @property
    def premium_usd(self) -> float:
        return self.premium * self.unit


class AmericanPricer:
    def __init__(self, cl: LsvClient, surf, sv: lf.SvParams, carry, steps: int = STEPS,
                 fine_steps: int = lf.FINE_STEPS, coarse_steps: int = lf.COARSE_STEPS, cut_days: float = lf.CUT_DAYS):
        self.cl, self.surf, self.sv, self.carry, self.steps = cl, surf, sv, carry, steps
        self.marches = lf.plan(surf.T, p=sv, surf=surf, fine_steps=fine_steps, coarse_steps=coarse_steps,
                               cut_days=cut_days)
        self._on_device: Optional[Tuple[int, tuple]] = None     # the march whose snapshots M2 holds, its quotes
        self._fwd: Dict[int, dict] = {}

    # ---- which march --------------------------------------------------------------------------------------------
    def march_for(self, T: float) -> lf.March:
        T_all = self.surf.T
        for mr in self.marches:
            lo = T_all[mr.first - 1] if mr.first > 0 else 0.0
            if lo - 1e-12 <= T <= T_all[mr.expiries[-1]] + 1e-12 or (mr.first == 0 and T <= T_all[mr.expiries[-1]]):
                return mr
        raise AmericanError(f"a maturity {T * 365:.2f} days out: the surface's marches reach "
                            f"{T_all[self.marches[-1].expiries[-1]] * 365:.2f} days")

    def _forward(self, mr: lf.March, quotes_k: Dict[int, List[Tuple[float, bool]]]):
        """The march with its snapshots, pricing the European quotes asked for at its expiries (n -> [(k, call)])."""
        g = lf.make_grid(mr.profile)
        key = (id(mr), tuple(sorted((n, tuple(v)) for n, v in quotes_k.items())))
        if self._on_device is not None and self._on_device == key:
            return self._fwd[id(mr)]
        quotes = [[fx.make_quote(g, k, c) for k, c in quotes_k.get(n, [])] or [fx.make_quote(g, 0.0, False)]
                  for n in mr.expiries]
        prog = fx.march_program(mr, self.sv, self.surf, quotes, snap=True)
        res = self.cl.run(prog, rows=False, reuse=False)
        if res.nsnap is not None and res.nsnap != len(am.snapshot_plan(mr.sched).steps):
            raise AmericanError(f"the engine kept {res.nsnap} snapshots of the march, the plan {len(am.snapshot_plan(mr.sched).steps)}")
        prices = {}
        for r, n in enumerate(mr.expiries):
            for (k, c), v in zip(quotes_k.get(n, []), res.prices[r]):
                prices[(n, round(k, 12), c)] = v / float(1 << fx.RESF)
        out = dict(res=res, prices=prices, times=am.snapshot_plan(mr.sched).times)
        self._fwd[id(mr)] = out
        self._on_device = key
        return out

    # ---- one option -----------------------------------------------------------------------------------------------
    def _backward(self, mr: lf.March, fw: dict, T: float, K: float, call: bool, euro_fwd: Optional[float]):
        sub = self.surf.after(mr.first)
        F = float(self.carry.F(T))
        unit = float(self.carry.D(T)) * F
        k = math.log(K / F)
        kk = K / F
        bs = am.backward_schedule(T, sub.T, fw["times"], exdates_of(self.carry, T), self.steps)
        am.set_exercise(bs, kk, call, (lambda t: tuple(float(v) for v in self.carry.factors(T, t))), scale=am.SCALE)
        out, stats = {}, dict(marches=0, cycles=0, seconds=0.0, status=int(fw["res"].status) & ~1)
        for ex in (True, False):
            bp = fx.make_backward_program(mr.profile, self.sv, bs, sub, k, call, exercise=ex, scale=am.SCALE)
            br = self.cl.run_backward(bp)
            stats["marches"] += 1
            stats["cycles"] += br.cycles
            stats["seconds"] += br.seconds
            stats["status"] |= br.status
            out[ex] = (br.price / am.SCALE, br, bp)
        A, br_a, bp_a = out[True]
        E = out[False][0]
        delta, gamma = self._greeks(mr, br_a, bp_a, unit)
        eu_ref = euro_fwd if euro_fwd is not None else E
        # the mark is at least the exercise now (the start's four nodes weigh it a few 1e-6 low)
        a0, b0 = (float(v) for v in self.carry.factors(T, 0.0))
        now = (b0 - kk * a0) if call else (kk * a0 - b0)
        return AmericanResult(T=T, K=K, call=call, k=k, unit=unit, american=A, european_backward=E,
                              european_forward=euro_fwd, premium=A - E, mark=max(eu_ref + A - E, now), delta=delta,
                              gamma=gamma, march=mr.name, **stats)

    def _greeks(self, mr: lf.March, br, bp, unit: float) -> Tuple[float, float]:
        """dV/dS and d2V/dS2 at the spot from the value on the start's v (between its two lines, with the start's
        weights) at the four rows around it, by the cubic through them in S."""
        g = lf.make_grid(mr.profile)
        m = [int(v) for v in bp.m4]
        wv = m[1] / float(m[0] + m[1])
        i0 = br.i0
        rows = [i0 - 1, i0, i0 + 1, i0 + 2]
        S0 = float(self.carry.F(0.0))
        S = S0 * np.exp(g.x[rows])
        V = np.array([((1.0 - wv) * br.rows[i][0] + wv * br.rows[i][1]) for i in rows]) / float(1 << fx.DF) / am.SCALE * unit
        c = np.polyfit(S - S0, V, 3)
        return float(c[2]), float(2.0 * c[1])

    def price(self, T: float, K: float, call: bool) -> AmericanResult:
        return self.price_many([(T, K, call)])[0]

    def price_many(self, options: Sequence[Tuple[float, float, bool]]) -> List[AmericanResult]:
        """[(T years, K, call)] -> AmericanResult each, the options grouped by march (one forward march each)."""
        return self.price_with(options)[0]

    def price_with(self, options: Sequence[Tuple[float, float, bool]],
                   europeans: Sequence[Tuple[float, float, bool]] = ()
                   ) -> Tuple[List[AmericanResult], List[Optional[float]]]:
        """price_many's AmericanResults, and the European prices of `europeans` [(T, K, call)] (units of D(T) F(T))
        from the same forward marches: each T one of the surface's expiries (else None), no backward march."""
        T_all = self.surf.T
        groups: Dict[int, Tuple[List[int], List[int]]] = {}
        mrs = {}
        for side, items in enumerate((options, europeans)):
            for q, (T, K, call) in enumerate(items):
                mr = self.march_for(T)
                groups.setdefault(id(mr), ([], []))[side].append(q)
                mrs[id(mr)] = mr
        out: List[Optional[AmericanResult]] = [None] * len(options)
        eu: List[Optional[float]] = [None] * len(europeans)
        for key, (qs, es) in groups.items():
            mr = mrs[key]
            # the European quotes at the march's expiries (an option between two expiries has none)
            qk: Dict[int, List[Tuple[float, bool]]] = {}
            where = {}
            for side, items, idx in ((0, options, qs), (1, europeans, es)):
                for q in idx:
                    T, K, call = items[q]
                    n = [n for n in mr.expiries if abs(T_all[n] - T) < 1e-9]
                    if n:
                        k = math.log(K / float(self.carry.F(T)))
                        # a put above the forward from the call at its strike, P = C + K/F - 1 (forward units):
                        # it can be worth more than the forward, which the pricer's Q0.32 does not hold
                        qc = bool(call) or k > 0.0
                        if (k, qc) not in qk.get(n[0], []):
                            qk.setdefault(n[0], []).append((k, qc))
                        where[(side, q)] = (n[0], round(k, 12), qc)
            fw = self._forward(mr, qk)

            def european(side, q, T, K, call):
                ef = fw["prices"].get(where[(side, q)]) if (side, q) in where else None
                if ef is not None and not call and where[(side, q)][2]:
                    ef += K / float(self.carry.F(T)) - 1.0
                return ef
            for q in es:
                eu[q] = european(1, q, *europeans[q])
            for q in qs:
                T, K, call = options[q]
                out[q] = self._backward(mr, fw, T, K, call, european(0, q, T, K, call))
        return out, eu
