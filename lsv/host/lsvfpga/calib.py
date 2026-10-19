"""The stochastic part of the LSV model: Heston fitted to the desk surface's marks at the expiries of 30 days and
more (lsv/model/lsv_float.py: fitting every expiry makes kappa and xi so large that the leverage's feedback is
unstable).  The engine prices: a coarse march with the leverage off is Heston's, so each evaluation of the fit
is one march on the device; the host runs the least squares (scipy: python3 -s).

    sv, info = fit_heston(client, surf)            # lsv_float.SvParams, and the fit's numbers
    state, info = update_heston(client, surf, state, policy="hold")     # the held stochastic part (below)

Held or refitted.  Refitting the stochastic part at every snapshot moves the exotics (barriers, touches, the
greeks) with every move of the optimum, while the vanillas stay on the marks whatever it is: the leverage takes
up the difference.  update_heston's policy "hold" keeps the parameters while they still fit: it refits (warm, from
them) and takes the refit only when it fits the marks better by more than a threshold (vol points rms over the
fit's quotes), or at the first snapshot after the day's refit time (UTC); "refit" takes every refit.  The state
(parameters, their rms, when and why they were fitted) is kept in a JSON file between runs (HestonState).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from dataclasses import asdict, dataclass
from typing import Optional, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from .chain import quotes_of
from .client import LsvClient

import lsv_fixed as fx
import lsv_float as lf
import smiles

FIT_DAYS = 30.0
FIT_STEPS = 100            # the fit's marches: half the coarse march's steps ...
FIT_TOL = 1e-4             # ... and a loose tolerance: the leverage absorbs what Heston misses, and on the live
                           # BTC chain of 12 Oct the marks came out the same as with 200 steps and 1e-8
                           # (48 marches, 6 s, instead of 83, 16 s)
NAMES = ("kappa", "theta", "xi", "rho", "v0")
# the box: the builder's words hold kappa, kappa theta and xi^2 below 32 (Q5.21)
BOX = dict(kappa=(0.2, 20.0), theta=(0.01, 1.5), xi=(0.1, 5.5), rho=(-0.95, 0.95), v0=(0.01, 1.5))
START = dict(kappa=3.0, theta=0.25, xi=1.5, rho=-0.1, v0=0.2)
# a stock's or an ETF's, in the variance scaled into the v grid (variance_scale): its skew is steep and its
# correlation strong, and the leverage's march stays stable only within this box (lsv/docs/design.md 13, a scan of
# SPY's surface: slow mean reversion with a large vol of vol (kappa 1.3, xi 2.5 and more) and a small one with a
# strong correlation (xi 1, rho -0.4) make negative masses; kappa 2 .. 8, xi 1 .. 2.5, |rho| <= 0.3 march cleanly).
# The leverage takes up what Heston misses: the fit lands on the box's edges, and the marks do not care.
EQUITY_BOX = dict(kappa=(2.0, 8.0), theta=(0.01, 1.5), xi=(1.0, 2.5), rho=(-0.3, 0.3), v0=(0.01, 1.5))
# the fallback when a march on EQUITY_BOX's fit saturates at every step count (QQQ of 16 Oct: a local variance of
# 194 between its 3- and 4-day expiries, where the 4-day smile's density is nearly nil; the leverage there with a
# correlation of -0.3 is unstable, at -0.2 not)
EQUITY_BOX_NARROW = dict(kappa=(2.0, 8.0), theta=(0.01, 1.5), xi=(1.0, 2.0), rho=(-0.2, 0.2), v0=(0.01, 1.5))
EQUITY_START = dict(kappa=3.0, theta=0.25, xi=1.5, rho=-0.25, v0=0.2)


def variance_scale(surf, target: float = 0.2, days: float = 30.0) -> float:
    """The power of two c that puts the surface's at-the-money variance near `days` at about `target` in the
    scaled variance v' = c v (the v grid spans 0 .. 8 with its nodes dense below 1: crypto's variance sits
    there, a stock index's ten times lower).  The model is the same in v' (theta' = c theta, xi' = sqrt(c) xi,
    v0' = c v0, L'^2 = L^2 / c): the marks do not change, the v grid resolves the variance."""
    T = np.asarray(surf.T)
    n = int(np.argmin(np.abs(T * 365.0 - days)))
    v = float(surf.w(n, np.array([0.0]))[0]) / float(T[n])
    return float(2.0 ** round(np.log2(target / max(v, 1e-6))))


def heston_program(surf, p: lf.SvParams, idx, ks, cs, steps: int, scale: float = 1.0) -> fx.Program:
    """The coarse march that prices expiries idx (and runs through the earlier ones, but for those under
    lsv_float.SHORT_DAYS, as the chain's coarse march) with L = 1 (L^2 = 1 / scale with the variance scaled)."""
    T = surf.T
    f0 = int(np.sum(T * 365.0 < lf.SHORT_DAYS))
    g = lf.make_grid("coarse")
    steps = max(steps, max(idx) + 1 - f0 + lf.DAMPING)        # at least a step between two expiries
    sched = lf.schedule(T[f0:max(idx) + 1], steps, min_steps=1, damp_dt_max=lf.damping_cap(g, p, None))
    quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in idx]
    return fx.make_program("coarse", p, sched, T[f0:], surf=None, quotes=quotes, extrapolate=0,
                           price_at=[n - f0 for n in idx], lam_unit=1.0 / scale)


def fit_heston(cl: LsvClient, surf, start: Optional[lf.SvParams] = None, steps: int = FIT_STEPS,
               fit_days: float = FIT_DAYS, max_nfev: int = 60, verbose: bool = False, tol: float = FIT_TOL,
               scale: float = 1.0, box: Optional[dict] = None, start_box: Optional[dict] = None):
    """Heston fitted on the engine to the desk's marks of the expiries of fit_days and more: (SvParams, info).
    scale: the variance scale c (variance_scale; the parameters in v' = c v); box, start_box: the bounds and the
    start (default BOX, START; a stock's: EQUITY_BOX, EQUITY_START)."""
    from scipy.optimize import least_squares
    T = surf.T
    idx = [n for n in range(len(T)) if T[n] * 365.0 >= fit_days]
    if not idx:
        raise ValueError(f"no expiry of {fit_days:g} days or more")
    ks, cs, _, _ = quotes_of(surf)
    desk = np.concatenate([surf.iv(n, ks[n]) for n in idx])
    bx = box or BOX
    st0 = start_box or START
    lo = np.array([bx[n][0] for n in NAMES])
    hi = np.array([bx[n][1] for n in NAMES])
    x0 = np.array([getattr(start, n) if start is not None else st0[n] for n in NAMES], dtype=float)
    x0 = np.clip(x0, lo + 1e-9, hi - 1e-9)
    stats = dict(marches=0, cycles=0, seconds=0.0, start_rms=None)
    t0 = time.time()

    def resid(x):
        p = lf.SvParams(*x)
        res = cl.run(heston_program(surf, p, idx, ks, cs, steps, scale), rows=False, reuse=stats["marches"] > 0)
        stats["marches"] += 1
        stats["cycles"] += res.cycles
        stats["seconds"] += res.seconds
        iv = np.concatenate([smiles.implied_vol(np.array(res.prices[r], dtype=np.float64) / 2.0 ** fx.RESF,
                                                ks[n], T[n], cs[n]) for r, n in enumerate(idx)])
        e = np.where(np.isfinite(iv), iv - desk, 0.05)
        if stats["start_rms"] is None:               # the first evaluation is at the start: its fit as it stands
            stats["start_rms"] = float(np.sqrt(np.mean(e * e))) * 100
        if verbose:
            print(f"  {stats['marches']:3d}: " + " ".join(f"{n} {v:.4g}" for n, v in zip(NAMES, x))
                  + f"  rms {np.sqrt(np.mean(e * e)) * 100:.3f} vol pts", flush=True)
        return e

    sol = least_squares(resid, x0, bounds=(lo, hi), x_scale=hi - lo, diff_step=1e-3, max_nfev=max_nfev,
                        ftol=tol, xtol=tol, gtol=tol)
    sv = lf.SvParams(*sol.x)
    rms = float(np.sqrt(np.mean(sol.fun ** 2))) * 100
    info = dict(stats, rms=rms, expiries=idx, nquotes=len(desk), wall=time.time() - t0, status=sol.status)
    return sv, info


# ---- held or refitted: the stochastic part between snapshots ---------------------------------------------------
POLICIES = ("hold", "refit")
HOLD_THRESHOLD = 0.25          # vol points rms: a held stochastic part is replaced by a refit that fits this much better
REFIT_AT = "08:00"             # ... and at the first snapshot after this time of day (UTC; "" for never)


@dataclass
class HestonState:
    kappa: float
    theta: float
    xi: float
    rho: float
    v0: float
    rms: float                 # vol points rms over the fit's quotes, when fitted
    fitted_utc: str            # the surface's time when fitted
    reason: str = ""

    @property
    def params(self) -> lf.SvParams:
        return lf.SvParams(self.kappa, self.theta, self.xi, self.rho, self.v0)

    @staticmethod
    def of(p: lf.SvParams, rms: float, when: str, reason: str) -> "HestonState":
        return HestonState(p.kappa, p.theta, p.xi, p.rho, p.v0, float(rms), when, reason)

    def save(self, path: str):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(asdict(self), f, indent=1)
        os.replace(tmp, path)

    @staticmethod
    def load(path: str) -> Optional["HestonState"]:
        try:
            with open(path) as f:
                return HestonState(**json.load(f))
        except (OSError, ValueError, TypeError):
            return None


def _utc(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def update_heston(cl: LsvClient, surf, state: Optional[HestonState], policy: str = "hold",
                  threshold: float = HOLD_THRESHOLD, refit_at: str = REFIT_AT, **fit_kw) -> Tuple[HestonState, dict]:
    """The stochastic part for this surface, and what was done: info["action"] is "first fit", "refit" (the
    policy's, the day's, or one that fits better by more than threshold) or "held"; held_rms and refit_rms are the
    held parameters' and the refit's vol points rms on this surface."""
    if policy not in POLICIES:
        raise ValueError(f"policy {policy!r}: one of {POLICIES}")
    now = _utc(surf.now)
    if state is None:
        sv, fi = fit_heston(cl, surf, **fit_kw)
        return HestonState.of(sv, fi["rms"], surf.now, "first fit"), dict(fi, action="first fit", refit_rms=fi["rms"],
                                                                         held_rms=None)
    sv, fi = fit_heston(cl, surf, start=state.params, **fit_kw)
    held, new = fi["start_rms"], fi["rms"]
    info = dict(fi, held_rms=held, refit_rms=new)
    daily = False
    if refit_at:
        hh, mm = (int(v) for v in refit_at.split(":"))
        mark = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if mark > now:
            mark -= dt.timedelta(days=1)
        daily = _utc(state.fitted_utc) < mark <= now
    if policy == "refit":
        why = "the refit policy"
    elif daily:
        why = f"the day's refit ({refit_at} UTC)"
    elif held - new > threshold:
        why = f"a refit fits {held - new:.2f} vol pts better (threshold {threshold:g})"
    else:
        return state, dict(info, action="held")
    return HestonState.of(sv, new, surf.now, why), dict(info, action="refit", reason=why)
