"""Products beyond the chain's vanillas, from the engine's second density (lsv_fixed.SecondProg): the model's
spot greeks and barrier options.  The engine marches the second density with the leverage it fits to the first
(the model with its leverage frozen) and prices it; the host chooses where it starts and which rows absorb it.

    gk = greeks(cl, surf, sv)                         # the chain's quotes: price, delta, gamma
    opt = BarrierOption(T=28 / 365, lo=0.90, strikes=[1.0], calls=[False])     # levels and strikes / spot
    br = price_barrier(cl, surf, sv, opt)             # knock-outs, knock-ins, survival (no touch), touch

Coordinates.  The march's x is ln(S_t / F_0(t)); prices are in units of the expiry's forward F_0(T), undiscounted,
as the chain's.  The spot S_0 and the forward curve F_0(t) come from the smiles' forwards (log-linear in t, back
to t = 0 for S_0).

Greeks.  The second density starts at x = ln(1 + h) and ln(1 - h): every forward bumped by the factor 1 +- h with
the leverage a function of the level (x) as fitted: delta = dV/dF (the forward delta; the spot delta is
F_0(T) / S_0 times it) and gamma = F d2V/dF2 by central differences, from three marches on one schedule (its
damping steps capped for all three starts).

Barriers.  A barrier on the spot at level H is the moving level x_B(t) = ln(H / S_0) - carry t in the march's
coordinates (carry: the forward curve's to T); one on the expiry's forward F_t(T) stays at ln(H / F_0(T)).  The
second density starts at 0 and the rows at or beyond the barrier are absorbed after every step; each segment of
the march has its own rows, at the level at its midpoint.  Grid rows only approximate the level, so two marches
(four for a double barrier) bracket it, one row apart, and the prices are interpolated in the level.  The absorbing
march monitors at its step ends; for continuous (or daily) monitoring a Black-Scholes control variate runs on the
engine with the same schedule and rows (the leverage off, the variance on a v node near the barrier's implied
variance), and the difference between its exact price (products.bs_barrier) and its marched price corrects the
LSV's.  Daily fixings: the march's steps end on the fixings and only those absorb (fixing_schedule, the segments'
absorbing steps); the control variate then corrects the time steps only, against the exactly discretely
monitored price (products.bs_barrier_discrete).  monitor="steps" leaves the march's own monitoring.  Not covered: rebates, payment at the hit, windows.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from . import program as pg
from .chain import quotes_of
from .client import LsvClient, MarchResult

import adi_float as af  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import products as pm  # noqa: E402
import smiles  # noqa: E402

BUMP = 0.01                     # the greeks' relative bump of the forward ...
SHORT_BUMP_SD = 0.5             # ... for expiries under lsv_float.SHORT_DAYS: half a standard deviation (the ATM
SHORT_BUMP_CELLS = 3            # total one), at least three grid cells at the money, at most BUMP
BARRIER_STEPS = 400             # time steps of a barrier option's marches (damping steps included)
DAY = 1.0 / 365.0
DYNAMICS = ("model", "sticky_strike", "sticky_moneyness")   # how the smile moves with the spot (greeks)
VEGA_BUMP = 0.01                # the vega's bump of an expiry's implied vol: one vol point
BARRIER_BUMP_SHARE = 0.1        # a barrier option's spot bump: at most this share of the way to the nearest barrier
STRIKE_BUMP_COARSE = 0.02       # ... and, sticky strike on the coarse grid, at least this (validate_greeks.py: the
                                # moved surface's march differs from the base's by the repricing error, which the
                                # second difference would turn into gamma noise at smaller bumps)


class ProductError(ValueError):
    pass


def _q(v) -> float:
    return float(v) / 2.0 ** fx.RESF


def _checked(res: MarchResult, what: str) -> MarchResult:
    """A product march whose datapath saturated is no price."""
    if res.status & (pg.ST_SAT | pg.ST_PSAT):
        raise ProductError(f"{what}: the engine reports {res.flags}")
    return res


def forward_curve(surf):
    """(S_0, F(t)): the spot, the forwards' log-linear trend back to t = 0, and the forward at t (log-linear in t
    between the expiries, the last carry beyond)."""
    T = surf.T
    F = np.array([s.forward for s in surf.smiles], dtype=float)
    if len(T) > 1:
        S0 = float(F[0] * (F[0] / F[1]) ** (T[0] / (T[1] - T[0])))
    else:
        S0 = float(F[0])
    tt = np.concatenate([[0.0], T])
    lf_ = np.log(np.concatenate([[S0], F]))

    def fwd(t: float) -> float:
        if t <= tt[-1]:
            return float(np.exp(np.interp(t, tt, lf_)))
        slope = (lf_[-1] - lf_[-2]) / (tt[-1] - tt[-2])
        return float(np.exp(lf_[-1] + slope * (t - tt[-1])))
    return S0, fwd


def implied_vol_at(surf, T: float, k: float) -> float:
    """The desk surface's implied vol at log-moneyness k for maturity T (total variance linear in T between the
    expiries)."""
    Ts = surf.T
    n = int(np.searchsorted(Ts, T - 1e-12))
    n = min(n, len(Ts) - 1)
    w1 = float(surf.w(n, np.array([k]))[0])
    if n == 0 or T >= Ts[n] - 1e-12:
        w = w1 * T / Ts[n]
    else:
        w0 = float(surf.w(n - 1, np.array([k]))[0])
        w = w0 + (T - Ts[n - 1]) / (Ts[n] - Ts[n - 1]) * (w1 - w0)
    return math.sqrt(max(w, 1e-12) / T)


# ---- greeks ---------------------------------------------------------------------------------------------------
@dataclass
class GreeksResult:
    T: np.ndarray
    k: List[np.ndarray]                  # per expiry: the quotes' log-moneyness ln(K / F)
    call: List[np.ndarray]
    price: List[np.ndarray]              # the model's prices / F (the unbumped march)
    delta: List[np.ndarray]              # dV/dF under the first of `dynamics`
    gamma: List[np.ndarray]              # F d2V/dF2
    bs_delta: List[np.ndarray]           # Black at the desk's marks: sticky strike
    bs_gamma: List[np.ndarray]
    h: float
    runs: List[MarchResult] = field(default_factory=list)
    h_used: List[float] = field(default_factory=list)    # per expiry: the bump its march used
    dynamics: List[str] = field(default_factory=lambda: ["model"])
    by_dynamics: Dict[str, Tuple[list, list]] = field(default_factory=dict)   # dynamics -> (delta, gamma)
    desk: Dict[str, Tuple[list, list]] = field(default_factory=dict)          # the desk surface's own, the same way


def _black_greeks(k, w, call):
    sw = np.sqrt(np.maximum(w, 1e-300))
    d1 = (-k + 0.5 * w) / sw
    nd1 = 0.5 * np.vectorize(math.erfc)(-d1 / math.sqrt(2.0))
    delta = np.where(call, nd1, nd1 - 1.0)
    gamma = np.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi) / sw
    return delta, gamma


def bumps(h: float):
    """A march's starts for bumps of the forward by +-h (relative): the march's own and its second density's."""
    return (0.0, math.log1p(h), math.log1p(-h))


def short_bump(surf, h: float = BUMP) -> float:
    """The greeks' bump of the expiries under lsv_float.SHORT_DAYS (their own march): half the first one's ATM
    standard deviation, at least SHORT_BUMP_CELLS cells of the fine grid at the money, at most h; h without one."""
    if not len(surf.T) or surf.T[0] * 365.0 >= lf.SHORT_DAYS:
        return h
    g = lf.make_grid("fine")
    sd = math.sqrt(max(float(surf.w(0, np.array([0.0]))[0]), 1e-12))
    i0 = lf.bracket_lo(g.x, 0.0)
    return min(h, max(SHORT_BUMP_SD * sd, SHORT_BUMP_CELLS * float(g.x[i0 + 1] - g.x[i0])))


def dynamics_name(name: str) -> str:
    """One of DYNAMICS, also from its short form (model, strike, moneyness)."""
    full = {"strike": "sticky_strike", "moneyness": "sticky_moneyness"}.get(name, name)
    if full not in DYNAMICS:
        raise ValueError(f"dynamics {name!r}: one of {', '.join(DYNAMICS)} (or strike, moneyness)")
    return full


def common_plan(T, cases, fine_steps: int = lf.FINE_STEPS, coarse_steps: int = lf.COARSE_STEPS) -> List[lf.March]:
    """One plan (lsv_float.plan) for pricings that are differenced (greeks, vega): cases [(sv, surf, x0s,
    short_x0s)], each march taking the schedule of the most cautious of them (its shortest damping steps; the
    rest of a schedule depends on the expiries alone), so that every pricing runs on the same steps.  A march that
    some case cannot build (lsv_float.plan leaves it out) is left out of all."""
    plans = [lf.plan(T, fine_steps=fine_steps, coarse_steps=coarse_steps, p=sv, surf=sf, x0s=x0s, short_x0s=sx0s)
             for sv, sf, x0s, sx0s in cases]
    out = []
    for mr in plans[0]:
        alts = [next((m for m in pl if m.name == mr.name), None) for pl in plans]
        if all(m is not None for m in alts):
            out.append(min(alts, key=lambda m: m.sched[0].dt))
    return out


def desk_greeks(surf, ks, cs, hs, dynamics: str):
    """The desk surface's own delta and gamma by greeks()'s recipe for a sticky dynamics: Black at the surface's
    vols with the forward times 1 +- h (hs: per expiry), each strike keeping its vol (sticky_strike) or the surface
    the same in ln(K / F) (sticky_moneyness); prices / F, as the engine's.  The LSV model with its leverage refitted
    reprices the surface, so these are what its greeks come to for the vanillas, but for its repricing error."""
    dl_, gm_ = [], []
    for n in range(len(surf.T)):
        k, c, hh = np.asarray(ks[n], dtype=float), np.asarray(cs[n], dtype=bool), hs[n]
        w0 = surf.w(n, k)
        v0 = smiles.black(k, w0, c)
        v = {}
        for sgn in (1, -1):
            d = math.log1p(sgn * hh)
            v[sgn] = (1.0 + sgn * hh) * smiles.black(k - d, w0 if dynamics == "sticky_strike" else surf.w(n, k - d), c)
        dl_.append((v[1] - v[-1]) / (2.0 * hh))
        gm_.append((v[1] - 2.0 * v0 + v[-1]) / (hh * hh))
    return dl_, gm_


def greeks(cl: LsvClient, surf, sv: lf.SvParams, h: float = BUMP, leverage: bool = True,
           fine_steps: int = lf.FINE_STEPS, coarse_steps: int = lf.COARSE_STEPS, ks=None, cs=None,
           dynamics: Sequence[str] = ("model",)) -> GreeksResult:
    """Every quote's delta and gamma with the forward bumped by 1 +- h, under one or more dynamics:
      model             the model's own: the leverage frozen as a function of the level x, the second density of
                        each march started at the forward times 1 +- h (two marches more per march)
      sticky_strike     each strike keeps its implied vol: the surface moved by ln(1 +- h) in k (Surface.shifted),
                        the leverage refitted to it on the engine (a march of its own each way)
      sticky_moneyness  the surface the same in ln(K / F): the base march again, the quotes at k - ln(1 +- h)
    All of them run on one schedule (common_plan) and share the base march; prices of the bumped worlds are taken
    back to units of today's forward.  delta and gamma are the first dynamics'; by_dynamics has them all, desk the
    desk surface's own for the sticky ones (desk_greeks).  ks, cs: per expiry, other strikes (ln(K / F)) and call
    flags than the surface's quotes."""
    T = surf.T
    if ks is None:
        ks, cs, _, _ = quotes_of(surf)
    dyn = [dynamics_name(d) for d in ([dynamics] if isinstance(dynamics, str) else dynamics)]
    if not leverage and any(d != "model" for d in dyn):
        raise ValueError("the sticky dynamics refit the leverage: they need leverage=True")
    hsh = short_bump(surf, h)
    sf = surf if leverage else None
    cases = [(sv, sf, (0.0,), (0.0,))]
    if "model" in dyn:
        cases.append((sv, sf, bumps(h), bumps(hsh)))
    shifted = {}
    if "sticky_strike" in dyn:
        for hh in sorted({h, hsh}):
            for sgn in (1, -1):
                d = math.log1p(sgn * hh)
                shifted[d] = surf.shifted(d)
                cases.append((sv, shifted[d], (0.0,), (0.0,)))
    plan = common_plan(T, cases, fine_steps, coarse_steps)
    base: List[np.ndarray] = [np.full(len(k), np.nan) for k in ks]     # nan: an expiry no march prices
    bumped = {d: {sgn: [np.full(len(k), np.nan) for k in ks] for sgn in (1, -1)} for d in dyn}
    hs = [h] * len(T)
    runs: List[MarchResult] = []

    def run(prog, what):
        res = _checked(cl.run(prog, rows=False, reuse=bool(runs)), f"greeks march ({what})")
        runs.append(res)
        return [np.array([_q(v) for v in pr]) for pr in res.prices]

    for mr in plan:
        g = lf.make_grid(mr.profile)
        hm = hsh if mr.name == "short" else h

        def quotes_at(d):
            return [[fx.make_quote(g, k - d, c) for k, c in zip(ks[n], cs[n])] for n in mr.expiries]
        q0 = quotes_at(0.0)
        pr = run(fx.march_program(mr, sv, surf, q0, leverage=leverage), mr.name)
        for r, n in enumerate(mr.expiries):
            base[n] = pr[r]
            hs[n] = hm
        for dy in dyn:
            for sgn in (1, -1):
                d = math.log1p(sgn * hm)
                if dy == "model":            # the second density from the bumped forward, today's leverage
                    pr = run(fx.march_program(mr, sv, surf, q0, leverage=leverage, second_x0=d), f"{mr.name}, model")
                    scale = 1.0
                elif dy == "sticky_moneyness":
                    pr = run(fx.march_program(mr, sv, surf, quotes_at(d), leverage=leverage), f"{mr.name}, moneyness")
                    scale = 1.0 + sgn * hm
                else:
                    pr = run(fx.march_program(mr, sv, shifted[d], quotes_at(d), leverage=leverage),
                             f"{mr.name}, strike")
                    scale = 1.0 + sgn * hm
                for r, n in enumerate(mr.expiries):
                    bumped[dy][sgn][n] = pr[r] * scale
    by = {}
    for dy in dyn:
        up, dn = bumped[dy][1], bumped[dy][-1]
        by[dy] = ([(u - v) / (2.0 * hh) for u, v, hh in zip(up, dn, hs)],
                  [(u - 2.0 * b + v) / (hh * hh) for u, b, v, hh in zip(up, base, dn, hs)])
    bsd, bsg = [], []
    for n in range(len(T)):
        dd, gg = _black_greeks(ks[n], surf.w(n, ks[n]), cs[n])
        bsd.append(dd)
        bsg.append(gg)
    desk = {dy: desk_greeks(surf, ks, cs, hs, dy) for dy in dyn if dy != "model"}
    return GreeksResult(T=np.asarray(T), k=ks, call=cs, price=base, delta=by[dyn[0]][0], gamma=by[dyn[0]][1],
                        bs_delta=bsd, bs_gamma=bsg, h=h, runs=runs, h_used=hs, dynamics=dyn, by_dynamics=by, desk=desk)


# ---- barrier options ------------------------------------------------------------------------------------------
@dataclass
class BarrierOption:
    T: float                             # maturity, years, within the surface's expiries
    lo: Optional[float] = None           # the lower barrier / spot: out at or below it (None: none)
    hi: Optional[float] = None           # the upper barrier / spot: out at or above it
    strikes: Sequence[float] = ()        # strikes / spot
    calls: Sequence[bool] = ()
    on: str = "spot"                     # "spot": S_t;  "forward": the expiry's forward F_t(T)
    monitor: str = "continuous"          # "continuous", "daily", or "steps" (the march's own step ends)
    first_look: Optional[float] = None   # daily: years to the first fixing (default: the next 08:00 UTC, Deribit's
                                         # settlement time), then every day; the last fixing is at T


@dataclass
class BarrierResult:
    option: BarrierOption
    S0: float                            # the spot the levels are relative to
    F: float                             # F_0(T): the price unit
    carry: float                         # ln(F_0(T) / S_0) / T
    vanilla: np.ndarray                  # per strike: the vanilla, / F
    ko: np.ndarray                       # the knock-out
    ki: np.ndarray                       # the knock-in (vanilla - knock-out)
    survival: float                      # P(no touch by T): the no-touch paid at T
    touch: float                         # 1 - survival: the one-touch paid at T
    raw_ko: np.ndarray                   # the LSV march before the control variate (monitored at its steps)
    raw_survival: float
    cv_vol: Optional[float]              # the control variate's vol (None: none)
    cv_ko: Optional[np.ndarray] = None   # its exact (cv_exact) and marched (cv_march) prices
    cv_exact_survival: Optional[float] = None
    cv_march_ko: Optional[np.ndarray] = None
    cv_march_survival: Optional[float] = None
    profile: str = ""
    steps: int = 0
    rows: dict = field(default_factory=dict)     # per side: the bracketing rows of each segment and the weight
    runs: List[MarchResult] = field(default_factory=list)


def first_fixing(surf) -> float:
    """Years from the surface's time to the next 08:00 UTC (Deribit's daily settlement)."""
    import datetime as dt
    now = dt.datetime.fromisoformat(surf.now.replace("Z", "+00:00"))
    nxt = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += dt.timedelta(days=1)
    return (nxt - now).total_seconds() / (365.0 * 86400.0)


def fixing_schedule(bounds: Sequence[float], first: float, period: float, steps: int,
                    damping_steps: int = lf.DAMPING, first_min: int = 0, damp_dt_max: Optional[float] = None,
                    theta: float = lf.THETA_HV):
    """A march whose step ends fall on the fixings first, first + period, ... before the maturity T = bounds[-1],
    and on T: (segments, their ends, per segment (first, every) of its absorbing steps or None).  bounds: the
    surface's expiries before the maturity, and the maturity.  Each interval between bounds is cut at its first and
    its last fixing: up to the first one (absorbing at its last step), fixing to fixing (P steps a period, absorbing
    every P), after the last one (no absorbing; up to T: absorbing at T).  Steps are about uniform in t^0.5 as in
    lsv_float.schedule, with its damping half steps at the start, and none shorter than the engine's
    (lsv_float.DT_MIN).  A fixing less than lsv_float.MIN_EXPIRY_DAYS away is taken as observed now (the spot is
    inside the barriers, or the option would be gone)."""
    T = float(bounds[-1])
    tol = 3.0 / (365.0 * 1440.0)                 # a fixing within three minutes of an expiry is on it
    if first < lf.MIN_EXPIRY_DAYS / 365.0:
        first += period
    grid = [float(t) for t in np.arange(first, T - tol, period)]
    grid = [min(bounds, key=lambda b: abs(b - f)) if min(abs(b - f) for b in bounds) < tol else f for f in grid]
    on_grid = (abs(T - (grid[-1] + period)) < tol) if grid else (abs(T - first) < tol)
    if on_grid:
        grid.append(T)                           # the maturity is the next regular fixing
    parts = []                                   # (a, b, kind, periods)
    a = 0.0
    for b in bounds:
        fs = [f for f in grid if a + tol < f <= b + tol]
        extra = (not on_grid) and abs(b - T) < tol       # the maturity: a fixing off the regular ones
        if not fs:
            parts.append((a, b, "to_fix" if extra else "plain", 0))
        else:
            parts.append((a, fs[0], "to_fix", 0))
            if len(fs) > 1:
                parts.append((fs[0], fs[-1], "aligned", len(fs) - 1))
            if b > fs[-1] + tol:
                parts.append((fs[-1], b, "to_fix" if extra else "plain", 0))
        a = b
    want = [steps * (math.sqrt(b) - math.sqrt(a)) / math.sqrt(T) for a, b, _, _ in parts]
    ns, cap = [], []
    for i, ((a, b, kind, nper), w) in enumerate(zip(parts, want)):
        # the most steps the engine takes there: none under DT_MIN (the first part: its damping half steps)
        top = int((b - a) / (2.0 * lf.DT_MIN) - damping_steps / 2.0) if i == 0 else int((b - a) / lf.DT_MIN)
        if kind == "aligned":
            pmax = max(1, int(period / lf.DT_MIN))
            P = min(pmax, max(1, int(round(w / nper))))
            ns.append(P * nper)
            cap.append(pmax * nper)
        else:
            ns.append(min(max(1, top), max(1, int(round(w)))))
            cap.append(max(1, top))
    # at least first_min steps before the first bound
    k0 = [i for i, (a, b, _, _) in enumerate(parts) if b <= bounds[0] + 1e-12]
    while first_min and sum(ns[i] for i in k0) < first_min:
        room = [j for j in k0 if ns[j] + (parts[j][3] if parts[j][2] == "aligned" else 1) <= cap[j]]
        if not room:
            break
        i = max(room, key=lambda j: (parts[j][1] - parts[j][0]) / ns[j])
        ns[i] += parts[i][3] if parts[i][2] == "aligned" else 1
    if len(parts) + 1 > MAX_SEGMENTS:
        raise ProductError(f"{len(parts) + 1} segments for the fixings: the engine holds {MAX_SEGMENTS}")
    # the first part starts after the damping half steps (lsv_float.schedule's way)
    a0, b0, _, _ = parts[0]
    first_dt = (b0 - a0) / (ns[0] + damping_steps / 2.0)
    nd = damping_steps
    if damp_dt_max is not None and first_dt / 2.0 > damp_dt_max:
        nd = int(math.ceil(damping_steps * first_dt / 2.0 / damp_dt_max - 1e-9))
    sched = [af.Segment(dt=damping_steps * first_dt / 2.0 / nd, nsteps=nd, mode="douglas", theta=1.0)]
    absorb = [None]
    for i, ((a, b, kind, nper), n) in enumerate(zip(parts, ns)):
        dt = first_dt if i == 0 else (b - a) / n
        sched.append(af.Segment(dt=dt, nsteps=n, mode="hv", theta=theta))
        absorb.append(None if kind == "plain" else (n, n) if kind == "to_fix" else (n // nper, n // nper))
    return sched, [b for _, b, _, _ in parts], absorb


MAX_SEGMENTS = 64


def barrier_plan(surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS,
                 damp_cap: Optional[float] = None, cv_var: Optional[float] = None, rows: Optional[dict] = None):
    """Everything about an option's marches but the marches: the schedule, the levels, the rows.  damp_cap and
    cv_var pin the damping steps' cap and the control variate's variance (pinned(): pricings that are differenced
    share them); rows ({side: (per-segment lower rows, weight)}) the bracketing rows (barrier_greeks: a bumped
    spot's, the base's moved by whole rows)."""
    if opt.lo is None and opt.hi is None:
        raise ProductError("a barrier option needs a lower or an upper barrier")
    if (opt.lo is not None and opt.lo >= 1.0) or (opt.hi is not None and opt.hi <= 1.0):
        raise ProductError("the barriers must lie below (lo) and above (hi) the spot")
    if opt.on not in ("spot", "forward") or opt.monitor not in ("continuous", "daily", "steps"):
        raise ProductError(f"on {opt.on!r}, monitor {opt.monitor!r}")
    T = float(opt.T)
    if not 0.0 < T <= surf.T[-1] + 1e-9:
        raise ProductError(f"the maturity {T * 365:.2f} d is beyond the surface's last expiry "
                           f"({surf.T[-1] * 365:.2f} d)")
    if T < lf.MIN_EXPIRY_DAYS / 365.0:
        raise ProductError(f"the maturity {T * 1440:.1f} min away: products from {lf.MIN_EXPIRY_DAYS * 1440:.0f} "
                           "min on")
    S0, fwd = forward_curve(surf)                    # (the full surface: its shortest forward pins the spot)
    # past half a day the march leaves the short expiries' smiles out, as the chain's marches do
    first = 0 if T * 365.0 < lf.SHORT_DAYS else int(np.sum(surf.T * 365.0 < lf.SHORT_DAYS))
    surf = surf.after(first)
    Ts = surf.T
    FT = fwd(T)
    carry = math.log(FT / S0) / T
    ends = [float(t) for t in Ts if t < T - 1e-9] + [T]
    profile = "fine" if T * 365.0 <= lf.CUT_DAYS else "coarse"
    g = lf.make_grid(profile)
    # x levels at t = 0 and their drift (spot barriers move with the carry; forward barriers stay)
    if opt.on == "spot":
        lv = {s: (None if H is None else math.log(H)) for s, H in (("lo", opt.lo), ("hi", opt.hi))}
        drift = carry
    else:
        lv = {s: (None if H is None else math.log(H * S0 / FT)) for s, H in (("lo", opt.lo), ("hi", opt.hi))}
        drift = 0.0
    # the control variate's vol: the desk's implied vol at the barriers at T, on a v node of the grid
    kb = [b - drift * T for b in lv.values() if b is not None]
    sig = float(np.mean([implied_vol_at(surf, T, k) for k in kb]))
    vcv = float(g.v[int(np.argmin(np.abs(g.v - sig * sig)))]) if cv_var is None else float(cv_var)
    pbs = lf.SvParams(kappa=1.0, theta=vcv, xi=1e-4, rho=0.0, v0=vcv)
    sl = surf.slices(g.x)
    cap = min(lf.damping_cap(g, sv, sl), lf.damping_cap(g, pbs, None)) if damp_cap is None else float(damp_cap)
    fmin = lf.FIRST_MIN if profile == "fine" else 0
    absorb = None
    if opt.monitor == "daily":
        t1 = first_fixing(surf) if opt.first_look is None else float(opt.first_look)
        sched, ends, absorb = fixing_schedule(ends, t1, DAY, steps, first_min=fmin, damp_dt_max=cap)
    else:
        if T * 365.0 < lf.SHORT_DAYS:               # (as the chain's short march: damping half steps >= DT_MIN)
            steps = min(steps, max(lf.DAMPING + 1, int(ends[0] / (2.0 * lf.DT_MIN)) + lf.DAMPING // 2))
            fmin = min(fmin, steps - lf.DAMPING)
        sched = lf.schedule(ends, steps, min_steps=1, first_min=fmin, damp_dt_max=cap)
    # every segment's level (at its midpoint) and the rows around it
    pinned_rows, rows = rows, {}
    rom = fx.Rom.build(profile)
    t = 0.0
    mids = []
    for seg in sched:
        mids.append(t + 0.5 * seg.dt * seg.nsteps)
        t += seg.dt * seg.nsteps
    dur = np.array([seg.dt * seg.nsteps for seg in sched])
    for side, b in lv.items():
        if b is None:
            continue
        if pinned_rows is not None:
            lo_r, wt = pinned_rows[side]
            lo_r = [int(r) for r in lo_r]
            if len(lo_r) != len(sched):
                raise ProductError("pinned rows for another schedule")
        else:
            xs = [b - drift * tm for tm in mids]
            lo_r = [int(np.searchsorted(g.x, x, side="right")) - 1 for x in xs]
            w = np.array([(x - g.x[r]) / (g.x[r + 1] - g.x[r]) for x, r in zip(xs, lo_r)]) if min(lo_r) >= 0 \
                and max(lo_r) + 1 < g.NX else None
            wt = None if w is None else float((w * dur).sum() / dur.sum())
        if min(lo_r) < 0 or max(lo_r) + 1 >= g.NX:
            raise ProductError(f"the {side} barrier leaves the grid (x in [{g.x[0]:.2f}, {g.x[-1]:.2f}])")
        rows[side] = (lo_r, wt)
    # the start (rows i0, i0 + 1) must lie strictly inside every bracketing barrier
    if "lo" in rows and max(rows["lo"][0]) + 1 >= rom.i0:
        raise ProductError("the lower barrier is too close to the spot for the grid")
    if "hi" in rows and min(rows["hi"][0]) <= rom.i0 + 1:
        raise ProductError("the upper barrier is too close to the spot for the grid")
    kap = np.array([K * S0 / FT for K in opt.strikes], dtype=float)
    return dict(S0=S0, FT=FT, carry=carry, ends=ends, profile=profile, g=g, sched=sched, rows=rows, lv=lv,
                drift=drift, sig=sig, pbs=pbs, kap=kap, absorb=absorb, surf=surf, cap=cap, dur=dur)


def moved_rows(pl: dict, k: int):
    """The plan's bracketing rows moved by k whole rows (k < 0: towards lower x), the weight kept, and how far that
    moves the barriers: the duration-weighted mean, over the segments, of the distance between the levels the
    rows stand for (the lower row plus the weight of the next interval).  Returns (rows, {side: distance})."""
    g, dur = pl["g"], pl["dur"]
    out, dist = {}, {}
    for side, (lo_r, w) in pl["rows"].items():
        r0 = np.array(lo_r)
        r1 = r0 + k
        if r1.min() < 0 or r1.max() + 1 >= g.NX:
            raise ProductError(f"the {side} barrier moved by {k} rows leaves the grid")
        at = (lambda r: g.x[r] + w * (g.x[r + 1] - g.x[r]))
        dist[side] = float(((at(r1) - at(r0)) * dur).sum() / dur.sum())
        out[side] = ([int(r) for r in r1], w)
    return out, dist


def pinned(scenarios, sv: lf.SvParams, steps: int = BARRIER_STEPS) -> dict:
    """What every pricing of a difference (greeks, vega) shares, so that they differ by what is bumped and not by
    their steps or their control variate: the most cautious damping cap of their plans and the first one's control
    variate variance.  scenarios: [(surf, option)], the unbumped first."""
    pls = [barrier_plan(sf, sv, o, steps) for sf, o in scenarios]
    return dict(damp_cap=min(pl["cap"] for pl in pls), cv_var=pls[0]["pbs"].theta)


def _corners(rows: dict):
    """The marches bracketing the levels: [(weight, {side: per-segment rows})]."""
    sides = []
    for side in ("lo", "hi"):
        if side in rows:
            lo_r, w = rows[side]
            sides.append([(1.0 - w, side, lo_r), (w, side, [r + 1 for r in lo_r])])
    out = []
    for combo in itertools.product(*sides):
        wt = 1.0
        rr = {}
        for w, side, r in combo:
            wt *= w
            rr[side] = r
        out.append((wt, rr))
    return out


def corner_rows(pl: dict, rr: dict, si: int):
    """Segment si's (down, up, (first, every)) for the corner rr of a plan: no rows where it does not absorb."""
    ab = (1, 1) if pl["absorb"] is None else pl["absorb"][si]
    if ab is None:
        return None, None, (1, 1)
    return (rr["lo"][si] if "lo" in rr else None), (rr["hi"][si] if "hi" in rr else None), ab


def float_second(pl: dict, rr: dict, v0: float):
    """The corner as lsv/model/products.py's float64 second density (the engine's march's twin)."""
    rows = [corner_rows(pl, rr, si) for si in range(len(pl["sched"]))]
    return pm.Second(start=lf.initial_masses(pl["g"], v0), down=[r[0] for r in rows], up=[r[1] for r in rows],
                     first=[r[2][0] for r in rows], every=[r[2][1] for r in rows])


def barrier_programs(surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS, control: bool = True,
                     pin: Optional[dict] = None):
    """(plan, [(kind, weight, program)]): the option's marches.  kind "vanilla": without the second density;
    "ko": a corner of the bracketing rows (weight: its interpolation weight); "cv": a corner of the Black-Scholes
    control variate (control and monitor not "steps").  Every program prices the strikes at the maturity, the
    second density's also its mass (the last quote).  pin: barrier_plan's damp_cap and cv_var (pinned())."""
    pl = barrier_plan(surf, sv, opt, steps, **(pin or {}))
    g, sched, ends, profile, kap = pl["g"], pl["sched"], pl["ends"], pl["profile"], pl["kap"]
    surf = pl["surf"]                                # the march's surface (without the short expiries past them)
    calls = [bool(c) for c in opt.calls]
    if len(calls) != len(kap):
        raise ProductError("one call flag per strike")
    last = len(ends) - 1
    quotes = [fx.make_quote(g, math.log(k), c) for k, c in zip(kap, calls)]
    out = [("vanilla", 1.0, fx.make_program(profile, sv, sched, surf.T, surf=surf, quotes=[quotes], price_at=[last],
                                            ends=ends))]
    kinds = [("ko", sv, surf)]
    if control and opt.monitor != "steps":
        kinds.append(("cv", pl["pbs"], None))
    for kind, p, surf_ in kinds:
        for wt, rr in _corners(pl["rows"]):
            prog = fx.make_program(profile, p, sched, surf.T, surf=surf_, quotes=[quotes + [fx.make_mass_quote()]],
                                   price_at=[last], second_x0=0.0, ends=ends)
            for si, sp in enumerate(prog.segs):
                sp.down, sp.up, (sp.absorb_first, sp.absorb_every) = corner_rows(pl, rr, si)
            out.append((kind, wt, prog))
    return pl, out


def price_barrier(cl: LsvClient, surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS,
                  control: bool = True, pin: Optional[dict] = None) -> BarrierResult:
    """The option's vanillas, knock-outs and survival: the march without the second density (the vanillas),
    the bracketing knock-out marches, and (control, monitor not "steps") the Black-Scholes control variate's.
    pin: what a difference's pricings share (pinned())."""
    pl, progs = barrier_programs(surf, sv, opt, steps, control, pin)
    kap = pl["kap"]
    calls = [bool(c) for c in opt.calls]
    runs: List[MarchResult] = []
    acc = {"ko": [np.zeros(len(kap)), 0.0], "cv": [np.zeros(len(kap)), 0.0]}
    van = None
    for kind, wt, prog in progs:
        res = _checked(cl.run(prog, rows=False, reuse=bool(runs)), f"{kind} march")
        runs.append(res)
        pr_ = [_q(v) for v in res.prices[0]]
        if kind == "vanilla":
            van = np.array(pr_)
        else:
            acc[kind][0] = acc[kind][0] + wt * np.array(pr_[:-1])
            acc[kind][1] += wt * pr_[-1]
    raw, sraw = acc["ko"]
    ko, surv = raw.copy(), sraw
    cv = dict(cv_vol=None)
    if any(k == "cv" for k, _, _ in progs):
        scv = math.sqrt(pl["pbs"].theta)
        bm, sbm = acc["cv"]
        if opt.monitor == "daily":
            t1 = first_fixing(surf) if opt.first_look is None else float(opt.first_look)
            ex, sex = pm.bs_barrier_discrete(kap, calls, pl["ends"][-1], scv, pl["lv"].get("lo"), pl["lv"].get("hi"),
                                             pl["drift"], every=DAY, first=t1)
        else:
            ex, sex = pm.bs_barrier(kap, calls, pl["ends"][-1], scv, pl["lv"].get("lo"), pl["lv"].get("hi"),
                                    pl["drift"])
        ko = raw + (ex - bm)
        surv = sraw + (sex - sbm)
        cv = dict(cv_vol=scv, cv_ko=ex, cv_exact_survival=sex, cv_march_ko=bm, cv_march_survival=sbm)
    ko = np.minimum(np.maximum(ko, 0.0), van)
    surv = min(max(surv, 0.0), 1.0)
    return BarrierResult(option=opt, S0=pl["S0"], F=pl["FT"], carry=pl["carry"], vanilla=van, ko=ko, ki=van - ko,
                         survival=surv, touch=1.0 - surv, raw_ko=raw, raw_survival=sraw, profile=pl["profile"],
                         steps=sum(sg.nsteps for sg in pl["sched"]), rows=dict(pl["rows"]), runs=runs, **cv)


@dataclass
class BarrierGreeks:
    base: BarrierResult
    up: BarrierResult                    # the spot moved up by h_up (the smile moved as `dynamics` says)
    down: BarrierResult                  # and down by h_down
    h: float                             # the bump asked for
    ko_delta: np.ndarray                 # dV/dF of the knock-outs (V / F_0(T) per unit of F / F_0)
    ko_gamma: np.ndarray                 # F d2V/dF2
    ki_delta: np.ndarray
    ki_gamma: np.ndarray
    vanilla_delta: np.ndarray
    vanilla_gamma: np.ndarray
    nt_delta: float                      # the no-touch's change per unit relative move of the forward
    nt_gamma: float                      # and its second derivative
    dynamics: str = "sticky_moneyness"
    h_up: float = 0.0                    # the relative moves of the spot used: the barriers move by `rows` grid
    h_down: float = 0.0                  # rows each way (barrier_greeks)
    rows: int = 0


def bumped_option(opt: BarrierOption, f: float) -> BarrierOption:
    """The option seen from the spot times f: every level and strike, relative to the spot, divided by f."""
    from dataclasses import replace
    return replace(opt, lo=None if opt.lo is None else opt.lo / f, hi=None if opt.hi is None else opt.hi / f,
                   strikes=[K / f for K in opt.strikes])


def uneven_derivatives(u1: float, u2: float, v1, v0, v2):
    """The first and second derivatives at 0 of the parabola through (u1, v1), (0, v0), (u2, v2), u1 < 0 < u2."""
    a = (u1 * u1 * (v2 - v0) - u2 * u2 * (v1 - v0)) / (u1 * u2 * (u1 - u2))
    b = (u1 * (v2 - v0) - u2 * (v1 - v0)) / (u1 * u2 * (u2 - u1))
    return a, 2.0 * b


def barrier_bump(pl: dict, dynamics: str, h: Optional[float] = None) -> float:
    """The spot bump barrier_greeks aims at: h if given, else BUMP, at most BARRIER_BUMP_SHARE of the log distance
    to the nearest barrier (the price curves steeply there), and for sticky strike on the coarse grid at least
    STRIKE_BUMP_COARSE."""
    if h is not None:
        return float(h)
    dist = min(abs(b) for b in pl["lv"].values() if b is not None)
    hh = min(BUMP, BARRIER_BUMP_SHARE * dist)
    if dynamics == "sticky_strike" and pl["profile"] == "coarse":
        hh = max(hh, STRIKE_BUMP_COARSE)
    return hh


def barrier_greeks(cl: LsvClient, surf, sv: lf.SvParams, opt: BarrierOption, h: Optional[float] = None,
                   steps: int = BARRIER_STEPS, control: bool = True,
                   dynamics: str = "sticky_moneyness") -> BarrierGreeks:
    """Spot delta and gamma, the option priced with the spot moved up and down and the leverage refitted: every
    level and strike, relative to the new spot, divided by the move (bumped_option); its prices, in units of the
    new forward, times the move are in the old one's.  dynamics: sticky_moneyness (the surface the same in
    ln(K / F)) or sticky_strike (each strike keeps its implied vol: the surface moved in k, Surface.shifted).
    A barrier lies between two grid rows, which the pricing brackets and interpolates (barrier_plan): moving it by a
    fraction of a row would change that discretization between the pricings, which the second difference turns
    into noise far larger than the gamma (a no-touch's gamma came out +71, +4 and -8 for bumps of 0.5, 1 and 2 %).
    So the spot moves by what moves the barriers by k whole rows each way, k the number nearest to h, and the
    bumped pricings take the base's rows moved by k with its weight (moved_rows; for two barriers the moves
    differ a little, and the control variate, at the true levels, takes up the rest); the derivatives come from
    the three uneven points (uneven_derivatives).  Three pricings on the same steps and control variate
    (pinned()).  h: the bump aimed at (default barrier_bump()); should a sticky-strike move of the surface be
    more than the engine can march (a smile within a day moved by about two of its widths saturates it), k comes
    down by one row at a time."""
    dy = dynamics_name(dynamics)
    if dy == "model":
        raise ProductError("barrier greeks refit the leverage: sticky_strike or sticky_moneyness")
    pl = barrier_plan(surf, sv, opt, steps)
    hh = barrier_bump(pl, dy, h)
    _, one = moved_rows(pl, 1)
    span = float(np.mean([abs(d) for d in one.values()]))
    k = max(1, int(round(math.log1p(hh) / span)))
    while True:
        rows_up, d_up = moved_rows(pl, -k)          # the spot up: the barriers come down towards lower x
        rows_dn, d_dn = moved_rows(pl, k)
        f_up = math.exp(float(np.mean([-d for d in d_up.values()])))
        f_dn = math.exp(-float(np.mean(list(d_dn.values()))))
        scen = [(surf, opt, pl["rows"])]
        for f, rr in ((f_up, rows_up), (f_dn, rows_dn)):
            scen.append((surf if dy == "sticky_moneyness" else surf.shifted(math.log(f)), bumped_option(opt, f), rr))
        pin = pinned([(sf, o) for sf, o, _ in scen], sv, steps)
        try:
            base, up, down = (price_barrier(cl, sf, sv, o, steps, control, dict(pin, rows=rr)) for sf, o, rr in scen)
            break
        except ProductError:
            if k == 1 or dy != "sticky_strike":
                raise
            k -= 1
    u1, u2 = f_dn - 1.0, f_up - 1.0

    def dg(get, scale=True):
        return uneven_derivatives(u1, u2, get(down) * (f_dn if scale else 1.0), get(base),
                                  get(up) * (f_up if scale else 1.0))
    kd, kg = dg(lambda r: r.ko)
    idl, ig = dg(lambda r: r.ki)
    vd, vg = dg(lambda r: r.vanilla)
    nd, ng = dg(lambda r: np.float64(r.survival), scale=False)
    return BarrierGreeks(base=base, up=up, down=down, h=h, ko_delta=kd, ko_gamma=kg, ki_delta=idl, ki_gamma=ig,
                         vanilla_delta=vd, vanilla_gamma=vg, nt_delta=float(nd), nt_gamma=float(ng), dynamics=dy,
                         h_up=u2, h_down=-u1, rows=k)


@dataclass
class BarrierVega:
    base: BarrierResult
    eps: float                           # the bump of the implied vols
    expiries: List[int]                  # the surface's expiries bumped one at a time (all the option's marches see)
    T: np.ndarray                        # their times
    bumped: List[BarrierResult]          # the option with each one's vols up eps
    parallel: BarrierResult              # with all of them up eps
    # per vol point, [expiry, strike] (no-touch: [expiry]); the parallel bump's as the last row
    vanilla: np.ndarray
    ko: np.ndarray
    ki: np.ndarray
    no_touch: np.ndarray
    desk_vanilla: np.ndarray             # the desk surface's own vanilla vega, the same bumps (desk_vanilla_price)


def vega_expiries(surf, T: float) -> List[int]:
    """The expiries a maturity T's marches see: those before it (not the ones under half a day once T is past
    half a day, as barrier_plan) and the first one at or after it."""
    Ts = surf.T
    first = 0 if T * 365.0 < lf.SHORT_DAYS else int(np.sum(Ts * 365.0 < lf.SHORT_DAYS))
    out = [n for n in range(first, len(Ts)) if Ts[n] < T - 1e-9]
    nxt = [n for n in range(first, len(Ts)) if Ts[n] >= T - 1e-9]
    return out + nxt[:1]


def desk_vanilla_price(surf, opt: BarrierOption) -> np.ndarray:
    """The option's vanillas from the desk surface itself (Black at its vols, total variance linear in T between
    the expiries), in units of the forward to the maturity: what the vanilla march reprices."""
    S0, fwd = forward_curve(surf)
    T = float(opt.T)
    k = np.log(np.array([K * S0 / fwd(T) for K in opt.strikes], dtype=float))
    w = np.array([implied_vol_at(surf, T, kk) ** 2 * T for kk in k])
    return smiles.black(k, w, np.array([bool(c) for c in opt.calls]))


def barrier_vega(cl: LsvClient, surf, sv: lf.SvParams, opt: BarrierOption, eps: float = VEGA_BUMP,
                 steps: int = BARRIER_STEPS, control: bool = True, which: Optional[Sequence[int]] = None) -> BarrierVega:
    """Vega per expiry: the option priced with each expiry's implied vols up eps (Surface.vol_bumped; which: the
    expiries, default vega_expiries) and with all of them up at once, the leverage refitted to each, the Heston part
    held; every pricing on the same steps and control variate (pinned()).  Per vol point (eps = 0.01: the
    differences themselves)."""
    T = float(opt.T)
    which = vega_expiries(surf, T) if which is None else [int(n) for n in which]
    if not which:
        raise ProductError("no expiry to bump")
    surfs = [surf] + [surf.vol_bumped(eps, [n]) for n in which] + [surf.vol_bumped(eps, which)]
    pin = pinned([(sf, opt) for sf in surfs], sv, steps)
    res = [price_barrier(cl, sf, sv, opt, steps, control, pin) for sf in surfs]
    base, bumped, par = res[0], res[1:-1], res[-1]
    per = 0.01 / eps

    def rows(get):
        return np.array([(get(r) - get(base)) * per for r in bumped + [par]])
    dv0 = desk_vanilla_price(surf, opt)
    desk = np.array([(desk_vanilla_price(sf, opt) - dv0) * per for sf in surfs[1:]])
    return BarrierVega(base=base, eps=eps, expiries=which, T=surf.T[which], bumped=bumped, parallel=par,
                       vanilla=rows(lambda r: r.vanilla), ko=rows(lambda r: r.ko), ki=rows(lambda r: r.ki),
                       no_touch=rows(lambda r: np.float64(r.survival)), desk_vanilla=desk)


# ---- how much an option depends on the stochastic part ---------------------------------------------------------
PARAM_BUMPS = (("xi", 0.10, "rel"), ("rho", 0.10, "abs"), ("kappa", 0.25, "rel"))


def parameter_risk(cl: LsvClient, surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS,
                   bumps=PARAM_BUMPS, base: Optional[BarrierResult] = None):
    """The option repriced with each parameter of the stochastic part moved both ways (relative or absolute), the
    leverage refitted to the same marks: the vanillas do not move, the exotics show what the dynamics are worth.
    Returns (base result, [(name, size, kind, result down, result up)])."""
    from dataclasses import replace
    if base is None:
        base = price_barrier(cl, surf, sv, opt, steps)
    out = []
    lo = dict(kappa=0.2, theta=0.01, xi=0.1, rho=-0.95, v0=0.01)
    hi = dict(kappa=20.0, theta=1.5, xi=5.5, rho=0.95, v0=1.5)
    for name, size, kind in bumps:
        res = []
        for sgn in (-1, 1):
            v = getattr(sv, name)
            nv = v * (1.0 + sgn * size) if kind == "rel" else v + sgn * size
            nv = min(max(nv, lo[name]), hi[name])
            res.append(price_barrier(cl, surf, replace(sv, **{name: nv}), opt, steps))
        out.append((name, size, kind, res[0], res[1]))
    return base, out
