"""A chain priced by the LSV engine: its marches (lsv_float.plan) on a device, the implied vol of every quote,
and the comparison with the desk surface's marks and the quotes' bid and ask.

    res = price_surface(client, surf, sv)          # surf: smiles.Surface, sv: lsv_float.SvParams
    res.iv[n], res.desk[n]                          # per expiry n, per quote: the model's and the desk's vol
    res.summary()
    res.reference_free()                            # what needs no reference: static arbitrage of the prices,
                                                    # each march's final marginal (mass, martingale, sign)

The host's part is the words of each march (lsv_fixed.make_program: the schedule, the slices of the desk
surface at the grid's nodes, the quotes' interpolation weights) and the implied vols of the prices that come
back; the engine does the march, the leverage and the prices.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from . import program as pg
from .client import LsvClient, MarchResult

import lsv_fixed as fx
import lsv_float as lf
import smiles
from hestonfpga import reference_free as rfree

ARB_TOL = 1e-6                      # static arbitrage counted beyond this, in units of the forward (the prices
                                    # are exact to 2e-7 against float64: lsv/README.md)
FWD_TOL = 1e-5                      # |E[e^x] - 1| of a final marginal beyond this is worth a warning (a year's
                                    # march: 8e-7 on the saved chains)
NEG_TOL = 1e-9                      # negative mass beyond this in a final marginal (none on the saved chains)


@dataclass
class ChainResult:
    T: np.ndarray
    k: List[np.ndarray]                  # per expiry: the quotes' log-moneyness
    call: List[np.ndarray]
    price: List[np.ndarray]              # normalised by the forward
    iv: List[np.ndarray]                 # the model's implied vols
    desk: List[np.ndarray]               # the desk surface's marks
    bid: List[np.ndarray]
    ask: List[np.ndarray]
    runs: List[MarchResult] = field(default_factory=list)
    unpriced: List[int] = field(default_factory=list)    # expiries no march priced (lsv_float.unpriced): nan
    marginals: List[Tuple[str, float, np.ndarray]] = field(default_factory=list)
    # per march: its grid, its last expiry, its final marginal as the engine read it back (S0, DF fraction bits)

    def reference_free(self, tol: float = ARB_TOL) -> dict:
        """Checks that need no reference (hestonfpga/reference_free.py): static arbitrage of the prices (bounds,
        call spreads, butterflies, calendar spreads) and, per march, its final marginal: the total mass, exact
        in the engine's fixed point (the scheme conserves it to the last bit: 0 unless a word was lost or the
        device misbehaves), the mean forward E[e^x] - 1 (the martingale) and the negative mass."""
        arb = rfree.chain(self.T, self.k, self.price, self.call, tol=tol, skip=self.unpriced)
        dens = []
        for profile, T_end, S0 in self.marginals:
            d = rfree.density(lf.make_grid(profile).x, S0.astype(np.float64) / float(1 << fx.DF))
            d.update(profile=profile, T_days=T_end * 365.0, mass_bits=int(S0.sum()) - (1 << fx.DF))
            dens.append(d)
        return dict(arbitrage=arb, marginals=dens)

    def reference_free_brief(self, tol: float = ARB_TOL) -> str:
        r = self.reference_free(tol)
        arb, marg = r["arbitrage"], r["marginals"]
        n = sum(w.count for w in (arb.bounds, arb.monotone, arb.convex, arb.parity, arb.calendar))
        s = "no static arbitrage" if n == 0 else f"{n} static-arbitrage violations"
        if marg:
            s += ", mass exact" if all(d["mass_bits"] == 0 for d in marg) else ", MASS NOT CONSERVED"
            s += f", |E[e^x] - 1| <= {max(abs(d['forward']) for d in marg):.0e}"
        return s

    def reference_free_summary(self, tol: float = ARB_TOL) -> str:
        r = self.reference_free(tol)
        lines = [r["arbitrage"].summary()]
        for d in r["marginals"]:
            lines.append(f"march to {d['T_days']:.2f} d ({d['profile']} grid): mass "
                         + ("exact" if d["mass_bits"] == 0 else f"off by {d['mass_bits']} of 2^{fx.DF}")
                         + f", E[e^x] - 1 = {d['forward']:+.1e}, negative mass {d['negative']:.1e}")
        return "\n".join(lines)

    def stats(self, two_sided: bool = False):
        """|model - desk| in vol points (median, rms, max), and the quotes inside bid..ask: the model's, the
        desk's, all; over the priced expiries.  two_sided: only the quotes with a bid as well as an ask (an expiry
        within hours has mostly asks alone, far out in the wings: tiny prices where the grid's resolution, not the
        model, shows)."""
        sel = [(np.isfinite(b) if two_sided else np.ones(len(b), dtype=bool)) & (n not in self.unpriced)
               for n, b in enumerate(self.bid)]
        e = np.concatenate([((a - b) * 100)[m] for a, b, m in zip(self.iv, self.desk, sel)])
        ins = sum(int(((v >= b - 1e-12) & (v <= a + 1e-12))[m].sum()) for v, b, a, m in zip(self.iv, self.bid, self.ask, sel))
        dins = sum(int(((v >= b - 1e-12) & (v <= a + 1e-12))[m].sum()) for v, b, a, m in zip(self.desk, self.bid, self.ask, sel))
        return (float(np.nanmedian(np.abs(e))), float(np.sqrt(np.nanmean(e * e))), float(np.nanmax(np.abs(e))),
                ins, dins, len(e))

    def summary(self) -> str:
        med, rms, mx, ins, dins, n = self.stats()
        m2, r2, x2, i2, d2, n2 = self.stats(two_sided=True)
        cyc = sum(r.cycles for r in self.runs)
        sec = sum(r.seconds for r in self.runs)
        return (f"{n} quotes, {len(self.T)} expiries: model - desk median {med:.3f}, rms {rms:.3f}, max {mx:.2f} "
                f"vol pts (the {n2} two-sided: rms {r2:.3f}, max {x2:.2f}); inside bid..ask {ins}/{n} (desk {dins}); "
                f"{len(self.runs)} marches, {sum(r.steps for r in self.runs)} steps, {cyc} clocks, {sec:.2f} s on the "
                "link")


def quotes_of(surf):
    ks, cs, bid, ask = [], [], [], []
    for n in range(len(surf.T)):
        qs = [q for q in surf.quotes if q.n == n]
        ks.append(np.array([q.k for q in qs]))
        cs.append(np.array([q.call for q in qs]))
        bid.append(np.array([q.bid_iv for q in qs]))
        ask.append(np.array([q.ask_iv for q in qs]))
    return ks, cs, bid, ask


def programs(surf, sv: lf.SvParams, leverage: bool = True, fine_steps: Optional[int] = None,
             coarse_steps: Optional[int] = None, cut_days: Optional[float] = None):
    """[(march, program)]: the chain's marches (lsv_float.plan) as the engine runs them (none for an expiry
    the plan leaves unpriced).  cut_days: the fine march's last expiry (a stock's: equity_marks.CUT_DAYS)."""
    ks, cs, _, _ = quotes_of(surf)
    out = []
    kw = {}
    if fine_steps:
        kw["fine_steps"] = fine_steps
    if coarse_steps:
        kw["coarse_steps"] = coarse_steps
    if cut_days:
        kw["cut_days"] = cut_days
    for mr in lf.plan(surf.T, p=sv, surf=surf if leverage else None, **kw):
        g = lf.make_grid(mr.profile)
        quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in mr.expiries]
        out.append((mr, fx.march_program(mr, sv, surf, quotes, leverage=leverage)))
    return out


def quote_parts(prog, max_quotes: int = pg.MAX_QUOTES):
    """[(program, indices per expiry)]: a march's quotes in parts the engine holds, every quote of an expiry in
    one of them (in turn: each part across the strikes); one march per part, the same march (the prices are those
    of one march with every quote)."""
    nq = sum(len(q) for q in prog.quotes)
    parts = -(-nq // max_quotes)
    if parts <= 1:
        return [(prog, [np.arange(len(q)) for q in prog.quotes])]
    out = []
    for p in range(parts):
        idx = [np.arange(len(q))[p::parts] for q in prog.quotes]
        out.append((dataclasses.replace(prog, quotes=[[q[i] for i in ix] for q, ix in zip(prog.quotes, idx)]), idx))
    return out


def price_surface(cl: LsvClient, surf, sv: lf.SvParams, leverage: bool = True, fine_steps: Optional[int] = None,
                  coarse_steps: Optional[int] = None, cut_days: Optional[float] = None) -> ChainResult:
    """Every quote of the surface priced by its march (a march with more quotes than the engine holds: run once
    per part of them, quote_parts)."""
    T = surf.T
    ks, cs, bid, ask = quotes_of(surf)
    prices: List[np.ndarray] = [np.full(len(k), np.nan) for k in ks]
    runs, marginals = [], []
    progs = programs(surf, sv, leverage, fine_steps, coarse_steps, cut_days)
    for mr, prog in progs:
        for j, (part, idx) in enumerate(quote_parts(prog)):
            res = cl.run(part, rows=(j == 0), reuse=bool(runs))     # the marginal once a march (2 KB)
            runs.append(res)
            if res.S0 is not None:
                marginals.append((mr.profile, float(T[mr.expiries[-1]]), res.S0))
            for r, n in enumerate(mr.expiries):
                prices[n][idx[r]] = np.array(res.prices[r], dtype=np.float64) / 2.0 ** fx.RESF
    iv = [smiles.implied_vol(prices[n], ks[n], T[n], cs[n]) for n in range(len(T))]
    desk = [surf.iv(n, ks[n]) for n in range(len(T))]
    return ChainResult(T=np.asarray(T), k=ks, call=cs, price=prices, iv=iv, desk=desk, bid=bid, ask=ask, runs=runs,
                       unpriced=lf.unpriced([mr for mr, _ in progs], len(T)), marginals=marginals)
