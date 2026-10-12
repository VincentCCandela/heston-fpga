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
from typing import List, Optional, Sequence

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from . import program as pg
from .chain import quotes_of
from .client import LsvClient, MarchResult

import adi_float as af  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import products as pm  # noqa: E402

BUMP = 0.01                     # the greeks' relative bump of the forward ...
SHORT_BUMP_SD = 0.5             # ... for expiries under lsv_float.SHORT_DAYS: half a standard deviation (the ATM
SHORT_BUMP_CELLS = 3            # total one), at least three grid cells at the money, at most BUMP
BARRIER_STEPS = 400             # time steps of a barrier option's marches (damping steps included)
DAY = 1.0 / 365.0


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
    delta: List[np.ndarray]              # dV/dF, the leverage frozen as a function of the level
    gamma: List[np.ndarray]              # F d2V/dF2
    bs_delta: List[np.ndarray]           # Black at the desk's marks: sticky strike
    bs_gamma: List[np.ndarray]
    h: float
    runs: List[MarchResult] = field(default_factory=list)
    h_used: List[float] = field(default_factory=list)    # per expiry: the bump its march used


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


def greeks(cl: LsvClient, surf, sv: lf.SvParams, h: float = BUMP, leverage: bool = True,
           fine_steps: int = lf.FINE_STEPS, coarse_steps: int = lf.COARSE_STEPS, ks=None, cs=None) -> GreeksResult:
    """Every quote's model delta and gamma: per march of the chain's plan, the march itself and its second
    density started at the forward times 1 + h and 1 - h, on one schedule.  ks, cs: per expiry, other strikes
    (ln(K / F)) and call flags than the surface's quotes."""
    T = surf.T
    if ks is None:
        ks, cs, _, _ = quotes_of(surf)
    hsh = short_bump(surf, h)
    base: List[np.ndarray] = [np.full(len(k), np.nan) for k in ks]     # nan: an expiry no march prices
    up: List[np.ndarray] = [np.full(len(k), np.nan) for k in ks]
    dn: List[np.ndarray] = [np.full(len(k), np.nan) for k in ks]
    hs = [h] * len(T)
    runs = []
    for mr in lf.plan(T, fine_steps=fine_steps, coarse_steps=coarse_steps, p=sv, surf=surf if leverage else None,
                      x0s=bumps(h), short_x0s=bumps(hsh)):
        g = lf.make_grid(mr.profile)
        hm = hsh if mr.name == "short" else h
        quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in mr.expiries]
        for x0, out in ((None, base), (math.log1p(hm), up), (math.log1p(-hm), dn)):
            prog = fx.march_program(mr, sv, surf, quotes, leverage=leverage, second_x0=x0)
            res = _checked(cl.run(prog, rows=False, reuse=bool(runs)), f"greeks march ({mr.name or mr.profile})")
            runs.append(res)
            for r, n in enumerate(mr.expiries):
                out[n] = np.array([_q(v) for v in res.prices[r]])
                hs[n] = hm
    delta = [(u - d) / (2.0 * hh) for u, d, hh in zip(up, dn, hs)]
    gamma = [(u - 2.0 * b + d) / (hh * hh) for u, b, d, hh in zip(up, base, dn, hs)]
    bsd, bsg = [], []
    for n in range(len(T)):
        dd, gg = _black_greeks(ks[n], surf.w(n, ks[n]), cs[n])
        bsd.append(dd)
        bsg.append(gg)
    return GreeksResult(T=np.asarray(T), k=ks, call=cs, price=base, delta=delta, gamma=gamma, bs_delta=bsd,
                        bs_gamma=bsg, h=h, runs=runs, h_used=hs)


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


def barrier_plan(surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS):
    """Everything about an option's marches but the marches: the schedule, the levels, the rows."""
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
    jv = int(np.argmin(np.abs(g.v - sig * sig)))
    pbs = lf.SvParams(kappa=1.0, theta=float(g.v[jv]), xi=1e-4, rho=0.0, v0=float(g.v[jv]))
    sl = surf.slices(g.x)
    cap = min(lf.damping_cap(g, sv, sl), lf.damping_cap(g, pbs, None))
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
    rows = {}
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
        xs = [b - drift * tm for tm in mids]
        lo_r = [int(np.searchsorted(g.x, x, side="right")) - 1 for x in xs]
        if min(lo_r) < 0 or max(lo_r) + 1 >= g.NX:
            raise ProductError(f"the {side} barrier leaves the grid (x in [{g.x[0]:.2f}, {g.x[-1]:.2f}])")
        w = np.array([(x - g.x[r]) / (g.x[r + 1] - g.x[r]) for x, r in zip(xs, lo_r)])
        rows[side] = (lo_r, float((w * dur).sum() / dur.sum()))
    # the start (rows i0, i0 + 1) must lie strictly inside every bracketing barrier
    if "lo" in rows and max(rows["lo"][0]) + 1 >= rom.i0:
        raise ProductError("the lower barrier is too close to the spot for the grid")
    if "hi" in rows and min(rows["hi"][0]) <= rom.i0 + 1:
        raise ProductError("the upper barrier is too close to the spot for the grid")
    kap = np.array([K * S0 / FT for K in opt.strikes], dtype=float)
    return dict(S0=S0, FT=FT, carry=carry, ends=ends, profile=profile, g=g, sched=sched, rows=rows, lv=lv,
                drift=drift, sig=sig, pbs=pbs, kap=kap, absorb=absorb, surf=surf)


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


def barrier_programs(surf, sv: lf.SvParams, opt: BarrierOption, steps: int = BARRIER_STEPS, control: bool = True):
    """(plan, [(kind, weight, program)]): the option's marches.  kind "vanilla": without the second density;
    "ko": a corner of the bracketing rows (weight: its interpolation weight); "cv": a corner of the Black-Scholes
    control variate (control and monitor not "steps").  Every program prices the strikes at the maturity, the
    second density's also its mass (the last quote)."""
    pl = barrier_plan(surf, sv, opt, steps)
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
                  control: bool = True) -> BarrierResult:
    """The option's vanillas, knock-outs and survival: the march without the second density (the vanillas),
    the bracketing knock-out marches, and (control, monitor not "steps") the Black-Scholes control variate's."""
    pl, progs = barrier_programs(surf, sv, opt, steps, control)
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
    up: BarrierResult                    # the spot times 1 + h, the smile moved with it
    down: BarrierResult
    h: float
    ko_delta: np.ndarray                 # dV/dF of the knock-outs (V / F_0(T) per unit of F / F_0)
    ko_gamma: np.ndarray                 # F d2V/dF2
    ki_delta: np.ndarray
    ki_gamma: np.ndarray
    vanilla_delta: np.ndarray
    vanilla_gamma: np.ndarray
    nt_delta: float                      # the no-touch's change per unit relative move of the forward
    nt_gamma: float                      # and its second derivative


def barrier_greeks(cl: LsvClient, surf, sv: lf.SvParams, opt: BarrierOption, h: float = BUMP,
                   steps: int = BARRIER_STEPS, control: bool = True) -> BarrierGreeks:
    """Spot delta and gamma with the smile moving with the spot (sticky moneyness, the surface the same in
    ln(K / F)): the option priced at the spot times 1 + h and 1 - h is the same model with every level and strike,
    relative to the new spot, divided by 1 +- h; its prices, in units of the new forward, times 1 +- h are in the
    old one's.  Three pricings (price_barrier), each with its own rows."""
    from dataclasses import replace
    base = price_barrier(cl, surf, sv, opt, steps, control)
    res = {}
    for sgn in (1, -1):
        f = 1.0 + sgn * h
        o2 = replace(opt, lo=None if opt.lo is None else opt.lo / f, hi=None if opt.hi is None else opt.hi / f,
                     strikes=[K / f for K in opt.strikes])
        res[sgn] = price_barrier(cl, surf, sv, o2, steps, control)

    def dg(get, scale=True):
        u = get(res[1]) * ((1.0 + h) if scale else 1.0)
        d = get(res[-1]) * ((1.0 - h) if scale else 1.0)
        b = get(base)
        return (u - d) / (2.0 * h), (u - 2.0 * b + d) / (h * h)
    kd, kg = dg(lambda r: r.ko)
    idl, ig = dg(lambda r: r.ki)
    vd, vg = dg(lambda r: r.vanilla)
    nd, ng = dg(lambda r: np.float64(r.survival), scale=False)
    return BarrierGreeks(base=base, up=res[1], down=res[-1], h=h, ko_delta=kd, ko_gamma=kg, ki_delta=idl,
                         ki_gamma=ig, vanilla_delta=vd, vanilla_gamma=vg, nt_delta=float(nd), nt_gamma=float(ng))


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
