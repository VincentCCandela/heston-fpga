"""Least-squares calibration of Heston (kappa, theta, sigma, rho, v0) or
Bates (the same five plus lam, mu_j, delta).

The pricer is anything with `load_chain(expiries, x, expiry_index, lam_max)`
and `solve(kappa, theta, sigma, rho, v0, lam, mu_j, delta) -> (p, dp_dv0)`:

    PdeClient           the FPGA (or its bit-accurate simulator)
    ClosedFormPricer    semi-analytic Heston / Bates, float64 - the reference

Residuals are price errors divided by Black vega, i.e. implied-vol errors
to first order.  The optimiser is scipy's trust-region-reflective
least-squares solver inside a box.  A Jacobian costs one solve per parameter
except v0 (a bump each); the v0 column comes for free from the engine's
second v-weight set.  That is 4 solves per Jacobian for Heston and 7 for
Bates, plus one per trial point.

The box is chosen so that every point of it is inside the engine's
fixed-point ranges:

    sigma^2 <= 30.25,  kappa*theta <= 30,  kappa <= 30      (register format Q5.21: < 32)
    0.01 <= v0 <= 3                                          (usable part of the v grid)
    lam <= 100,  |mu_j| <= 0.4,  0.01 <= delta <= 0.4        (jump kernel: delta in [0.004, 0.5])

Not every point of the box can be priced.  The Bates engine works in a
frame that moves with the jumps' drift, and refuses parameter sets that would
carry a chain's last expiry too far across the grid (|lam*kbar*T| > 0.5:
only absurd combinations for a short chain, reachable ones for a long one).
A trial point the pricer refuses is given a residual far worse than any real
one, so the optimiser rejects that step and tries a shorter one; the count
is in the result (`refused`).

Bates has more than one basin: a few large jumps and many small ones can
fit one smile about equally well.  It is therefore started from several
jump seeds on top of the given point (JUMP_SEEDS), each run for a limited
number of solves, and only the best is run to convergence.  calibrate_both
fits Heston first and starts Bates from its optimum, so that whatever Bates
gains, it gains from the best jump-free fit.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
from scipy.optimize import least_squares

from . import link  # noqa: F401  (model/ on the path)
from .market import CalibSet

from heston_cf import puts_bates

HESTON = ("kappa", "theta", "sigma", "rho", "v0")
BATES = HESTON + ("lam", "mu_j", "delta")
MODELS = {"heston": HESTON, "bates": BATES}
NAMES = HESTON                                  # (the name the first version exported)
BOX = dict(kappa=(0.05, 30.0), theta=(0.005, 1.0), sigma=(0.05, 5.5), rho=(-0.95, 0.95), v0=(0.01, 3.0),
           lam=(0.02, 100.0), mu_j=(-0.4, 0.4), delta=(0.01, 0.4))
DEFAULT_START = dict(kappa=3.0, theta=0.25, sigma=1.5, rho=-0.1, v0=0.2)
# starting points for the jump parameters of a Bates fit: rare large jumps, some of
# middle size, many small ones
JUMP_SEEDS = [dict(lam=1.0, mu_j=-0.08, delta=0.10), dict(lam=10.0, mu_j=-0.02, delta=0.04),
              dict(lam=40.0, mu_j=0.0, delta=0.02)]


class ClosedFormPricer:
    """Reference pricer with the PdeClient interface."""
    clamped = False

    def __init__(self):
        self.T = self.x = self.ei = None

    def load_chain(self, expiries, x, expiry_index, lam_max: float = 0.0):
        self.T = np.asarray(expiries, dtype=float)
        self.x = np.asarray(x, dtype=float)
        self.ei = np.asarray(expiry_index, dtype=int)

    def solve(self, kappa, theta, sigma, rho, v0, lam: float = 0.0, mu_j: float = 0.0, delta: float = 0.1,
              dv_rel: float = 1e-3):
        dv = dv_rel * max(v0, 0.02)

        def price(v):
            p = np.zeros(len(self.x))
            for k, tau in enumerate(self.T):
                m = self.ei == k
                if m.any():
                    p[m] = puts_bates(self.x[m], tau, v, kappa, theta, sigma, rho, lam, mu_j, delta)
            return p
        p = price(v0)
        return p, (price(v0 + dv) - p) / dv


class Box:
    """The search box of a model."""
    def __init__(self, names):
        self.names = tuple(names)
        self.lo = np.array([BOX[n][0] for n in self.names])
        self.hi = np.array([BOX[n][1] for n in self.names])

    def clip(self, par) -> np.ndarray:
        """Into the box, a hair inside its faces (the optimiser wants an interior start)."""
        w = self.hi - self.lo
        return np.clip(np.asarray(par, dtype=float), self.lo + 1e-6 * w, self.hi - 1e-6 * w)

    def bumps(self, par) -> np.ndarray:
        """Finite-difference steps: 2 % of the box width scaled by z(1 - z), z the
        position inside the box, but never below 0.1 % of the width; signed so that
        the bumped point stays inside."""
        w = self.hi - self.lo
        z = (np.asarray(par, dtype=float) - self.lo) / w
        h = 0.02 * w * np.maximum(z * (1.0 - z), 0.05)
        return np.where(par + h > self.hi, -h, h)


@dataclass
class CalibResult:
    params: dict
    rmse_vol: float                 # root mean square implied-vol error (vol units)
    max_vol: float
    iterations: int                 # Jacobians evaluated by the final run
    solves: int
    seconds: float
    clamped: int = 0                # solves in which the engine reported a fixed-point clamp
    at_bound: List[str] = field(default_factory=list)   # parameters that ended at a face of the box (or the
                                                        # jumps' drift at the engine's limit)
    history: List[float] = field(default_factory=list)
    residuals: np.ndarray = None    # per quote, vol units
    model: str = "heston"
    refused: int = 0                # trial points the pricer could not price (steps that were then shortened)
    refused_why: str = ""

    def summary(self) -> str:
        p = self.params
        s = (f"kappa {p['kappa']:.3f}  theta {p['theta']:.4f}  sigma {p['sigma']:.3f}  rho {p['rho']:+.3f}  "
             f"v0 {p['v0']:.4f} (vol {np.sqrt(p['v0']) * 100:.1f}%)")
        if self.model == "bates":
            s += f"  lam {p['lam']:.3f}  mu_j {p['mu_j']:+.4f}  delta {p['delta']:.4f}"
        s += (f"   fit: rms {self.rmse_vol * 100:.2f} / max {self.max_vol * 100:.2f} vol points   "
              f"{self.iterations} Jacobians, {self.solves} solves, {self.seconds:.2f} s")
        if self.at_bound:
            s += "   [at a limit of the search: " + ", ".join(self.at_bound) + "]"
        if self.refused:
            s += f"   [{self.refused} trial points refused by the pricer: {self.refused_why}]"
        if self.clamped:
            s += f"   [WARNING: {self.clamped} solves hit a fixed-point limit]"
        return s


class _Budget(Exception):
    pass


REFUSED = 10.0                      # residual of a point the pricer refuses: 1000 vol points, worse than anything real


def _run(pricer, cs: CalibSet, names, x0: np.ndarray, max_solves: int, tol: float, verbose: bool):
    """One trust-region run from x0.  Returns (x, residuals, statistics, history)."""
    box = Box(names)
    iv0 = names.index("v0")
    w = 1.0 / np.maximum(cs.vega, 1e-6)
    stat = dict(solves=0, clamped=0, jac=0, refused=0, why="")
    cache = {}
    hist: List[float] = []
    best = [None, np.inf]

    def solve(par):
        """(residuals, d residuals / d v0), or None if the pricer cannot price this point."""
        if stat["solves"] >= max_solves or stat["refused"] > 500:
            raise _Budget
        try:
            p, dp = pricer.solve(**{n: float(v) for n, v in zip(names, par)})
        except ValueError as e:                 # outside the engine's ranges: costs no solve
            stat["refused"] += 1
            stat["why"] = str(e)
            return None
        stat["solves"] += 1
        stat["clamped"] += int(bool(getattr(pricer, "clamped", False)))
        return (p - cs.p_mkt) * w, dp * w

    def fun(par):
        out = solve(par)
        if out is None:
            return np.full(len(w), REFUSED)     # the optimiser rejects the step and shortens it
        r, dv = out
        cache["x"], cache["r"], cache["dv"] = par.copy(), r, dv
        c = float(r @ r)
        if c < best[1]:
            best[0], best[1] = (par.copy(), r), c
        return r

    def jac(par):
        if "x" in cache and np.array_equal(cache["x"], par):
            r, dv = cache["r"], cache["dv"]
        else:
            out = solve(par)
            if out is None:                     # only the starting point can get here
                raise ValueError(f"the starting point cannot be priced: {stat['why']}")
            r, dv = out
        stat["jac"] += 1
        hist.append(float(np.sqrt(r @ r / len(r))))
        if verbose:
            print(f"  jacobian {stat['jac']:2d}: rms {hist[-1] * 100:7.4f} vol pts   " +
                  " ".join(f"{n}={v:.4f}" for n, v in zip(names, par)), flush=True)
        J = np.zeros((len(r), len(names)))
        h = box.bumps(par)
        for k in range(len(names)):
            if k == iv0:
                J[:, k] = dv
                continue
            for step in (h[k], -h[k]):          # the other way if the first bump cannot be priced
                pk = par.copy()
                pk[k] += step
                if not box.lo[k] <= pk[k] <= box.hi[k]:
                    continue
                out = solve(pk)
                if out is not None:
                    J[:, k] = (out[0] - r) / step
                    break
        return J

    try:
        least_squares(fun, box.clip(x0), jac=jac, bounds=(box.lo, box.hi), method="trf",
                      x_scale=box.hi - box.lo, ftol=tol, xtol=1e-9, gtol=1e-12)
    except _Budget:
        pass
    if best[0] is None:
        raise ValueError(f"the starting point cannot be priced: {stat['why']}")
    x, r = best[0]
    return x, r, stat, hist


def calibrate(pricer, cs: CalibSet, start: Optional[dict] = None, max_solves: Optional[int] = None,
              tol: float = 1e-6, verbose: bool = False, model: str = "heston", seeds=None,
              screen_solves: int = 40) -> CalibResult:
    """model: "heston" or "bates".  start: parameter dict (missing entries
    come from DEFAULT_START).  The final run stops when a step lowers the
    sum of squares by less than `tol` of itself, or after max_solves solves
    (default 150 for Heston, 300 for Bates).  Bates only: `seeds` is a list of dicts with
    lam, mu_j, delta to try on top of `start` (default: the start's own jump
    parameters if it has them, else JUMP_SEEDS); with more than one seed each
    gets screen_solves solves before the best one is continued."""
    names = MODELS[model]
    box = Box(names)
    if max_solves is None:
        max_solves = 150 if model == "heston" else 300
    t0 = time.time()
    pricer.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=BOX["lam"][1] if model == "bates" else 0.0)
    st = dict(DEFAULT_START)
    st.update(start or {})
    solves = clamped = refused = 0
    why = ""
    if model == "bates":
        if seeds is None:
            seeds = [{k: st[k] for k in ("lam", "mu_j", "delta")}] if "lam" in st else JUMP_SEEDS
        cands = [np.array([{**st, **sd}[n] for n in names]) for sd in seeds]
        x0 = cands[0]
        if len(cands) > 1:
            trials = []
            for sd, xs in zip(seeds, cands):
                try:
                    x, r, st, _ = _run(pricer, cs, names, xs, screen_solves, tol, False)
                except ValueError as e:             # this seed cannot be priced on this chain at all
                    refused += 1
                    why = str(e)
                    continue
                solves += st["solves"]
                clamped += st["clamped"]
                refused += st["refused"]
                why = st["why"] or why
                trials.append((float(r @ r), x))
                if verbose:
                    print(f"  seed lam={sd['lam']:g} mu_j={sd['mu_j']:g} delta={sd['delta']:g}: "
                          f"rms {np.sqrt(trials[-1][0] / len(r)) * 100:.3f} vol pts after {st['solves']} solves", flush=True)
            if not trials:
                raise ValueError(f"none of the starting points can be priced: {why}")
            x0 = min(trials, key=lambda t: t[0])[1]
    else:
        x0 = np.array([st[n] for n in names])
    x, r, st, hist = _run(pricer, cs, names, x0, max_solves, tol, verbose)
    solves += st["solves"]
    clamped += st["clamped"]
    refused += st["refused"]
    why = st["why"] or why
    jacs = st["jac"]
    edge = [n for n, v, lo, hi in zip(names, x, box.lo, box.hi)
            if v > hi - 0.02 * (hi - lo) or v < (1.05 * lo if lo > 0.0 else lo + 0.02 * (hi - lo))]
    if model == "bates" and hasattr(pricer, "frame_use"):
        if pricer.frame_use(*(float(x[names.index(n)]) for n in ("lam", "mu_j", "delta"))) > 0.97:
            edge.append("lam*kbar*T (the engine's limit on the jumps' drift over the last expiry)")
    return CalibResult(params=dict(zip(names, map(float, x))), rmse_vol=float(np.sqrt(r @ r / len(r))),
                       max_vol=float(np.abs(r).max()), iterations=jacs, solves=solves,
                       seconds=time.time() - t0, clamped=clamped, at_bound=edge, history=hist, residuals=r,
                       model=model, refused=refused, refused_why=why)


def calibrate_both(pricer, cs: CalibSet, start: Optional[dict] = None, verbose: bool = False, **kw):
    """Heston, then Bates started from the Heston optimum with every jump
    seed.  Returns (heston, bates)."""
    h = calibrate(pricer, cs, start, verbose=verbose, model="heston",
                  **{k: v for k, v in kw.items() if k in ("tol",)})
    if verbose:
        print("  Bates, from the Heston optimum:")
    b = calibrate(pricer, cs, dict(h.params), verbose=verbose, model="bates", seeds=JUMP_SEEDS, **kw)
    return h, b
