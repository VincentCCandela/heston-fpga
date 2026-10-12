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

A clock (calibrate(..., clock=True)).  Heston's and Bates' expected variance
can only move steadily towards one long-run level, while the market's
at-the-money term structure has weekends in it - and Heston has no other way
to shape the short end.  With a clock the model runs in business time: expiry
k is priced at B_k instead of its calendar time T_k, with B piecewise linear,
a speed a_j on each interval between expiries and the last interval's speed
fixed at 1 (it sets the unit of kappa, theta and lam).  That is the model
under a deterministic time change - forward and variance both run on B - and
it stays arbitrage-free for any positive speeds.  The engine does not know:
only the time steps the host sends change (pde.PdeClient).  The speeds' Jacobian
costs one solve, not one per speed: a price at expiry k depends on the clock
through B_k alone, so one solve with every B_k moved by the same fraction
gives dp/dB_k for every quote at once, and dB_k/da_j = T_j - T_(j-1) for j <= k.
With a jump term structure, a price also depends on each interval's jump
mass lam_i (B_i - B_(i-1)). The same solve, less the intensities' share (their
columns times lam_i), gives dp/dB_k with the masses held, and an interval's
own share comes from its intensity's column. So the clock still costs one
solve, and its columns stay exact.

A jump term structure (calibrate(..., jumps="intensity" or "law")).  Every
interval between expiries can have its own jump intensity ("intensity": one
law, lam per interval) or its own law ("law": lam, mu_j and delta per
interval; a bitstream with CAPS bit 8).  Jumps are independent of the
variance, so a price at expiry k depends on them through the jumps summed up
to it, and the engine's single march prices it exactly (pde.PdeClient).  With
one law that sum depends on the intensities only through Lam_k = sum of lam_i
times the interval's length, so the intensities' Jacobian costs one solve, as
the clock's does.  While such a fit searches, the engine prices points whose
jumps drift the frame up to pde.SHIFT_SEARCH (less accurately); the fit is
flagged if it ends beyond pde.SHIFT_MAX.

A law per interval costs a solve per parameter, three per interval. Two
things make it workable:

- Its columns are bumped afresh only every REFRESH_LAW-th Jacobian, and
  after a step that needed a second trial. In between, Broyden's update
  moves the last ones by the least change, in box units, that reproduces
  the residuals' change over the step just taken. A run that stops on an
  updated Jacobian goes on once more from its best point with every column
  bumped.
- The engine's prices are accurate only while the jumps' frame drift stays
  within SHIFT_ACCURATE. A fit allowed further finds price errors it can
  exploit: on 9 October one ended at drift 1.36 with an engine rms of 0.51
  that was 0.66 in exact prices. So the optimiser's variables hold the
  frame's drift at every expiry, D_k = sum over i <= k of lam_i kbar_i
  (B_i - B_(i-1)), boxed to +-SHIFT_ACCURATE, in place of the jumps' means.
  mu_i follows from lam_i, delta_i, the clock and D_i - D_(i-1). The
  Jacobian is still bumped in lam, mu_j and delta and carried over by the
  chain rule. An optimiser can slide along a bound it knows about; an engine
  refusal is a wall it can only back away from.

Bates has more than one basin: a few large jumps and many small ones can
fit one smile about equally well.  It is therefore started from several
jump seeds on top of the given point (JUMP_SEEDS), each run for a limited
number of solves, and only the best is run to convergence.  calibrate_both
fits Heston first and starts Bates from its optimum, so that whatever Bates
gains, it gains from the best jump-free fit.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
from scipy.optimize import least_squares

from . import link  # noqa: F401  (model/ on the path)
from .market import CalibSet

from heston_cf import puts_bates, puts_bates_terms

HESTON = ("kappa", "theta", "sigma", "rho", "v0")
BATES = HESTON + ("lam", "mu_j", "delta")
MODELS = {"heston": HESTON, "bates": BATES}
NAMES = HESTON                                  # (the name the first version exported)
JUMP_TERMS = ("one", "intensity", "law")        # one jump law; an intensity per interval; a law per interval
_TERM = re.compile(r"^(lam|mu_j|delta)(\d+)$")


def model_names(model: str, nexp: int, jumps: str = "one") -> tuple:
    """The parameters of a fit: Heston's five, Bates' three jump parameters - one each, or one per
    expiry interval (lam0, lam1, ...) for a jump term structure."""
    if model != "bates" or jumps == "one":
        return MODELS[model]
    if jumps == "intensity":
        return HESTON + tuple(f"lam{i}" for i in range(nexp)) + ("mu_j", "delta")
    if jumps == "law":
        return HESTON + tuple(f"{b}{i}" for b in ("lam", "mu_j", "delta") for i in range(nexp))
    raise ValueError(f"jumps: one of {JUMP_TERMS}")


def solve_args(names, par, nexp: int) -> dict:
    """Parameter vector -> the pricer's keyword arguments (per-interval values become arrays)."""
    kw, arrays = {}, {}
    for n, v in zip(names, par):
        m = _TERM.match(n)
        if m:
            arrays.setdefault(m.group(1), np.zeros(nexp))[int(m.group(2))] = v
        else:
            kw[n] = float(v)
    kw.update(arrays)
    return kw


def _base(n: str) -> str:
    m = _TERM.match(n)
    return m.group(1) if m else n
BOX = dict(kappa=(0.05, 30.0), theta=(0.005, 1.0), sigma=(0.05, 5.5), rho=(-0.95, 0.95), v0=(0.01, 3.0),
           lam=(0.02, 100.0), mu_j=(-0.4, 0.4), delta=(0.01, 0.4))
DEFAULT_START = dict(kappa=3.0, theta=0.25, sigma=1.5, rho=-0.1, v0=0.2)
CLOCK_BOX = (0.1, 4.0)          # the clock's speed on an interval between expiries (the last one runs at 1)
CLOCK_BUMP = 0.01               # relative move of every business time for the clock's Jacobian column


def clock_from_speeds(T, speeds) -> np.ndarray:
    """Business time of every expiry: the clock runs at speeds[j] between expiries j-1 and j, and at
    1 after the second-last expiry."""
    T = np.asarray(T, dtype=float)
    a = np.concatenate([np.asarray(speeds, dtype=float), np.ones(len(T) - len(speeds))])
    return np.cumsum(a * np.diff(np.concatenate([[0.0], T])))


def add_model_arguments(ap, jumps_default: str = "auto"):
    """--clock, --no-otm and --jumps, as the tools take them."""
    ap.add_argument("--clock", choices=["fit", "none"], default="fit",
                    help="fit: the model runs on a business-time clock fitted with it, a speed per interval between "
                         "expiries (default); none: calendar time, as before")
    ap.add_argument("--no-otm", action="store_true",
                    help="calls above the forward by parity from the put solve, one engine solve per price (default: "
                         "from a second, mirrored solve - accurate far above the forward)")
    ap.add_argument("--jumps", choices=["auto"] + list(JUMP_TERMS), default=jumps_default,
                    help="Bates: one jump law; an intensity per expiry interval; a law per interval (needs a "
                         "bitstream with CAPS bit 8); auto: a law per interval if the bitstream has it, else an "
                         f"intensity per interval (default: {jumps_default})")


def jump_terms(choice: str, pricer) -> str:
    """--jumps auto -> what the device offers."""
    if choice != "auto":
        return choice
    return "law" if getattr(pricer, "seg_laws", True) else "intensity"


def speeds_from_clock(T, B) -> np.ndarray:
    """The speeds of a clock (all intervals but the last)."""
    dT = np.diff(np.concatenate([[0.0], np.asarray(T, dtype=float)]))
    return (np.diff(np.concatenate([[0.0], np.asarray(B, dtype=float)])) / dT)[:-1]
# starting points for the jump parameters of a Bates fit: rare large jumps, some of
# middle size, many small ones
JUMP_SEEDS = [dict(lam=1.0, mu_j=-0.08, delta=0.10), dict(lam=10.0, mu_j=-0.02, delta=0.04),
              dict(lam=40.0, mu_j=0.0, delta=0.02)]


class ClosedFormPricer:
    """Reference pricer with the PdeClient interface."""
    clamped = False

    def __init__(self):
        self.T = self.x = self.ei = None

    def load_chain(self, expiries, x, expiry_index, lam_max: float = 0.0, clock: bool = False):
        self.T = np.asarray(expiries, dtype=float)
        self.x = np.asarray(x, dtype=float)
        self.ei = np.asarray(expiry_index, dtype=int)

    def solve(self, kappa, theta, sigma, rho, v0, lam: float = 0.0, mu_j: float = 0.0, delta: float = 0.1,
              dv_rel: float = 1e-3, clock=None):
        """lam, mu_j, delta: scalars, or one value per expiry interval (a jump term structure)."""
        dv = dv_rel * max(v0, 0.02)
        B = self.T if clock is None else np.asarray(clock, dtype=float)
        terms = np.ndim(lam) or np.ndim(mu_j) or np.ndim(delta)
        if terms:
            E = len(B)
            lam_i, mu_i, de_i = (np.broadcast_to(np.asarray(v, dtype=float), (E,)) for v in (lam, mu_j, delta))
            lt = lam_i * np.diff(np.concatenate([[0.0], B]))          # expected jumps in every interval

        def price(v):
            p = np.zeros(len(self.x))
            for k, tau in enumerate(B):
                m = self.ei == k
                if m.any():
                    if terms:
                        p[m] = puts_bates_terms(self.x[m], tau, v, kappa, theta, sigma, rho,
                                                [(lt[i], mu_i[i], de_i[i]) for i in range(k + 1)])
                    else:
                        p[m] = puts_bates(self.x[m], tau, v, kappa, theta, sigma, rho, lam, mu_j, delta)
            return p
        p = price(v0)
        return p, (price(v0 + dv) - p) / dv


class Box:
    """The search box of a model, and of nclock clock speeds after its parameters."""
    def __init__(self, names, nclock: int = 0):
        self.names = tuple(names) + tuple(f"a{j}" for j in range(nclock))
        self.lo = np.array([BOX[_base(n)][0] for n in names] + [CLOCK_BOX[0]] * nclock)
        self.hi = np.array([BOX[_base(n)][1] for n in names] + [CLOCK_BOX[1]] * nclock)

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
    clock: Optional[np.ndarray] = None      # business time of every expiry (None: the calendar)
    speeds: Optional[np.ndarray] = None     # the clock's speed on each interval but the last

    def summary(self) -> str:
        p = self.params
        s = (f"kappa {p['kappa']:.3f}  theta {p['theta']:.4f}  sigma {p['sigma']:.3f}  rho {p['rho']:+.3f}  "
             f"v0 {p['v0']:.4f} (vol {np.sqrt(p['v0']) * 100:.1f}%)")
        if self.model == "bates":
            if np.ndim(p["lam"]) or np.ndim(p["mu_j"]) or np.ndim(p["delta"]):
                f = lambda v, fmt: " ".join(format(a, fmt) for a in np.atleast_1d(v))
                s += (f"  jumps per interval: lam {f(p['lam'], '.1f')}  mu_j {f(p['mu_j'], '+.3f')}  "
                      f"delta {f(p['delta'], '.3f')}")
            else:
                s += f"  lam {p['lam']:.3f}  mu_j {p['mu_j']:+.4f}  delta {p['delta']:.4f}"
        if self.speeds is not None:
            s += "  clock speeds " + " ".join(f"{a:.2f}" for a in self.speeds) + " 1"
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
REFRESH_LAW = 4                     # a law per interval: its columns bumped every 4th Jacobian (_run)
SHIFT_ACCURATE = 0.5                # the jumps' frame drift up to which the engine's prices are accurate (pde.SHIFT_MAX)


def _run(pricer, cs: CalibSet, names, x0: np.ndarray, max_solves: int, tol: float, verbose: bool,
         nclock: int = 0, refresh: int = 1, drift_box: float = 0.0):
    """One trust-region run from x0 (the model's parameters, then nclock clock speeds).
    refresh > 1 (a law per interval): the laws' columns are bumped only every refresh-th
    Jacobian.  drift_box > 0 (a law per interval): the optimiser's variables hold, in the
    places of the jumps' means, the frame's drift at every expiry, boxed to +-drift_box
    (module docstring).  Returns (x, residuals, statistics, history), x the model's parameters."""
    box = Box(names, nclock)
    nm = len(names)
    nexp = len(cs.expiries)
    iv0 = names.index("v0")
    w = 1.0 / np.maximum(cs.vega, 1e-6)
    ei = np.asarray(cs.expiry_index)
    dT = np.diff(np.concatenate([[0.0], cs.expiries]))
    before = np.arange(nexp)[None, :] <= ei[:, None]      # (quote, interval): the interval comes before its expiry
    terms = [k for k, n in enumerate(names) if _TERM.match(n)]
    ilam = [k for k in terms if names[k].startswith("lam")]
    imu = [k for k in terms if names[k].startswith("mu_j")]
    idel = [k for k in terms if names[k].startswith("delta")]
    # one law with an intensity per interval: the intensities' columns from one solve (module docstring)
    one_law = bool(ilam) and "mu_j" in names
    # a law per interval: the columns that Broyden's update may carry from one Jacobian to the next
    ilaw = [] if one_law or refresh <= 1 else terms
    other = np.setdiff1d(np.arange(nm + nclock), ilaw)
    scale = box.hi - box.lo
    drift = drift_box > 0.0 and bool(imu)
    ybox = Box(names, nclock)                   # the optimiser's box
    if drift:
        ybox.lo[imu], ybox.hi[imu] = -drift_box, drift_box
    prev = {}                                   # the last Jacobian, its point and residuals (model's parameters)
    stat = dict(solves=0, clamped=0, jac=0, refused=0, why="", evals=0, lazy=False, trial_lazy=False, bumped=0)
    cache = {}
    hist: List[float] = []
    best = [None, np.inf]

    def lengths(v):
        """The intervals' lengths in business time at the speeds in v."""
        return np.diff(np.concatenate([[0.0], clock_from_speeds(cs.expiries, v[nm:]) if nclock else cs.expiries]))

    def to_model(y):
        """The model's parameters for the optimiser's variables y, or None if they make no law."""
        if not drift:
            return y
        x = y.copy()
        kb = np.diff(np.concatenate([[0.0], y[imu]])) / (y[ilam] * lengths(y))
        if (kb <= -0.99).any():
            return None
        x[imu] = np.log1p(kb) - 0.5 * y[idel] ** 2
        return x

    def to_vars(x):
        if not drift:
            return x
        y = x.copy()
        y[imu] = np.cumsum(x[ilam] * np.expm1(x[imu] + 0.5 * x[idel] ** 2) * lengths(x))
        return y

    def chain(y, x):
        """d (model's parameters) / d (optimiser's variables) at y; x = to_model(y)."""
        T = np.eye(len(y))
        if not drift:
            return T
        lam, dB = y[ilam], lengths(y)
        kb = np.expm1(x[imu] + 0.5 * x[idel] ** 2)
        for j, (km, kl, kd) in enumerate(zip(imu, ilam, idel)):
            T[km, km] = 1.0 / ((1.0 + kb[j]) * lam[j] * dB[j])
            if j:
                T[km, imu[j - 1]] = -T[km, km]
            T[km, kl] = -kb[j] / ((1.0 + kb[j]) * lam[j])
            T[km, kd] = -x[kd]
            if j < nclock:
                T[km, nm + j] = -kb[j] / ((1.0 + kb[j]) * y[nm + j])
        return T

    def solve(par, clock=None):
        """(residuals, d residuals / d v0), or None if the pricer cannot price this point."""
        if stat["solves"] >= max_solves or stat["refused"] > 500:
            raise _Budget
        kw = solve_args(names, par[:nm], nexp)
        if nclock:
            kw["clock"] = clock if clock is not None else clock_from_speeds(cs.expiries, par[nm:])
        try:
            p, dp = pricer.solve(**kw)
        except ValueError as e:                 # outside the engine's ranges: costs no solve
            stat["refused"] += 1
            stat["why"] = str(e)
            return None
        stat["solves"] += 1
        stat["clamped"] += int(bool(getattr(pricer, "clamped", False)))
        return (p - cs.p_mkt) * w, dp * w

    def fun(y):
        stat["evals"] += 1                      # trial points since the last Jacobian
        stat["trial_lazy"] = stat["lazy"]       # ... and whether the step to this one came from an updated one
        x = to_model(y)
        if x is None or (x[imu] < box.lo[imu]).any() or (x[imu] > box.hi[imu]).any():
            stat["refused"] += 1                # a drift the jumps' means cannot make
            stat["why"] = "a mean jump size outside the search box"
            out = None
        else:
            out = solve(x)
        if out is None:
            return np.full(len(w), REFUSED)     # the optimiser rejects the step and shortens it
        r, dv = out
        cache["y"], cache["x"], cache["r"], cache["dv"] = y.copy(), x, r, dv
        c = float(r @ r)
        if c < best[1]:
            best[0], best[1] = (y.copy(), r), c
        return r

    def jac(y):
        if "y" in cache and np.array_equal(cache["y"], y):
            x, r, dv = cache["x"], cache["r"], cache["dv"]
        else:
            x = to_model(y)
            out = None if x is None else solve(x)
            if out is None:                     # only the starting point can get here
                raise ValueError(f"the starting point cannot be priced: {stat['why']}")
            r, dv = out
        stat["jac"] += 1
        hist.append(float(np.sqrt(r @ r / len(r))))
        if verbose:
            print(f"  jacobian {stat['jac']:2d}: rms {hist[-1] * 100:7.4f} vol pts   " +
                  " ".join(f"{n}={v:.4f}" for n, v in zip(names, x)) +
                  ("   clock " + " ".join(f"{v:.2f}" for v in x[nm:]) if nclock else ""), flush=True)
        J = np.zeros((len(r), len(x)))
        h = box.bumps(x)
        # bump the laws afresh every refresh-th Jacobian, and whenever the last step needed a second trial
        lazy = bool(ilaw) and "J" in prev and prev["age"] + 1 < refresh and stat["evals"] <= 1
        stat["evals"] = 0
        for k in range(nm):
            if k == iv0:
                J[:, k] = dv
                continue
            if one_law and k in ilam:
                continue                        # below, all at once
            if lazy and k in ilaw:
                continue                        # below, Broyden's update
            for step in (h[k], -h[k]):          # the other way if the first bump cannot be priced
                pk = x.copy()
                pk[k] += step
                if not box.lo[k] <= pk[k] <= box.hi[k]:
                    continue
                out = solve(pk)
                if out is not None:
                    J[:, k] = (out[0] - r) / step
                    break
        if one_law:                             # every intensity moved by the same fraction: Lam_k too
            dB = lengths(x)
            lam_i = x[ilam]
            Lam = np.cumsum(lam_i * dB)
            for eps in (CLOCK_BUMP, -CLOCK_BUMP):
                pk = x.copy()
                pk[ilam] = lam_i * (1.0 + eps)
                if (pk[ilam] > box.hi[ilam]).any() or (pk[ilam] < box.lo[ilam]).any():
                    continue
                out = solve(pk)
                if out is not None:
                    drdL = (out[0] - r) / (eps * np.maximum(Lam[ei], 1e-12))
                    J[:, ilam] = drdL[:, None] * dB[None, :] * before
                    break
        moved = None                            # the clock: one solve with every business time moved
        if nclock:
            B = clock_from_speeds(cs.expiries, x[nm:])
            for eps in (CLOCK_BUMP, -CLOCK_BUMP):
                out = solve(x, clock=B * (1.0 + eps))
                if out is not None:
                    moved = (out[0] - r) / eps
                    break
        if ilaw:
            if lazy:                            # the least change (in box units) that fits the step just taken
                dx = x - prev["x"]
                t = dx[ilaw] / scale[ilaw]
                JL = prev["J"][:, ilaw]
                if t @ t > 0.0:
                    Jo = J.copy()
                    Jo[:, nm:] = prev["J"][:, nm:]      # the clock's columns follow the laws': the last ones
                    d = (r - prev["r"]) - Jo[:, other] @ dx[other] - JL @ dx[ilaw]
                    JL = JL + np.outer(d, t / scale[ilaw]) / (t @ t)
                J[:, ilaw] = JL
        if moved is not None:
            if ilam:                            # a term structure: d/dB_k with the jumps held, then each interval's
                JL = J[:, ilam] * before        # own share through its intensity (module docstring)
                g = (moved - JL @ x[ilam]) / B[ei]
                J[:, nm:] = dT[None, :nclock] * (g[:, None] + JL[:, :nclock] * (x[ilam] / lengths(x))[None, :nclock])
            else:                               # one law: prices depend on the clock through B_k alone
                J[:, nm:] = (moved / B[ei])[:, None] * dT[None, :nclock]
            J[:, nm:] *= before[:, :nclock]
        if ilaw:
            if lazy:
                prev["age"] += 1
            else:
                prev["age"] = 0
                stat["bumped"] += 1
            prev.update(x=x.copy(), r=r.copy(), J=J.copy())
            stat["lazy"] = lazy
        return J @ chain(y, x)

    start = ybox.clip(to_vars(np.asarray(x0, dtype=float)))
    for _ in range(8):
        try:
            least_squares(fun, start, jac=jac, bounds=(ybox.lo, ybox.hi), method="trf",
                          x_scale=ybox.hi - ybox.lo, ftol=tol, xtol=1e-9, gtol=1e-12)
        except _Budget:
            break
        if not stat["trial_lazy"]:
            break
        # it stopped after a step taken on an updated Jacobian: on from the best point, every column bumped
        prev.clear()
        stat["lazy"] = False
        start = ybox.clip(best[0][0])
    if best[0] is None:
        raise ValueError(f"the starting point cannot be priced: {stat['why']}")
    y, r = best[0]
    return to_model(y), r, stat, hist


def calibrate(pricer, cs: CalibSet, start: Optional[dict] = None, max_solves: Optional[int] = None,
              tol: float = 1e-6, verbose: bool = False, model: str = "heston", seeds=None,
              screen_solves: int = 40, clock: bool = False, clock_start=None, jumps: str = "one",
              refresh: Optional[int] = None, drift_box: Optional[float] = None) -> CalibResult:
    """model: "heston" or "bates".  start: parameter dict (missing entries
    come from DEFAULT_START).  The final run stops when a step lowers the
    sum of squares by less than `tol` of itself, or after max_solves solves
    (default 150 for Heston, 300 for Bates; with a clock 250 and 400; a jump term structure 600
    with an intensity per interval, 1600 with a law per interval).  Bates only: `seeds` is a
    list of dicts with lam, mu_j, delta to try on top of `start` (default: the start's own jump
    parameters if it has them, else JUMP_SEEDS); with more than one seed each
    gets screen_solves solves before the best one is continued.  clock: fit a
    business-time clock as well (a speed per interval between expiries but the
    last), starting from clock_start (business times of the expiries, e.g.
    another fit's .clock; default: the calendar).  jumps (Bates): "one" law,
    an "intensity" per expiry interval, or a "law" per interval (module
    docstring); a term structure starts from start's jump parameters (scalars
    fill every interval), best those of a one-law fit (calibrate_both).
    refresh and drift_box (a law per interval, module docstring): bump the
    laws' columns every refresh-th Jacobian (default REFRESH_LAW, 1 = always),
    and keep the frame's drift within +-drift_box (default SHIFT_ACCURATE, 0 =
    as far as the engine prices)."""
    nexp = len(cs.expiries)
    names = model_names(model, nexp, jumps)
    terms = model == "bates" and jumps != "one"
    nclock = nexp - 1 if clock else 0
    box = Box(names, nclock)
    if max_solves is None:
        max_solves = (150 if model == "heston" else 300) + (100 if nclock else 0)
        if terms:
            max_solves = 600 if jumps == "intensity" else 1600
    t0 = time.time()
    pricer.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=BOX["lam"][1] if model == "bates" else 0.0,
                      **({"clock": True} if clock else {}))
    st = dict(DEFAULT_START)
    st.update({k: v for k, v in (start or {}).items() if not k.startswith("_")})
    a0 = np.ones(nclock)
    if nclock and clock_start is not None:
        a0 = np.clip(speeds_from_clock(cs.expiries, clock_start), *CLOCK_BOX)

    def start_value(n, d):
        m = _TERM.match(n)
        if m:
            v = d[m.group(1)]
            return float(np.atleast_1d(v)[int(m.group(2))] if np.ndim(v) else v)
        return float(d[n])

    solves = clamped = refused = 0
    why = ""
    if model == "bates" and not terms:
        if seeds is None:
            seeds = [{k: st[k] for k in ("lam", "mu_j", "delta")}] if "lam" in st else JUMP_SEEDS
        cands = [np.concatenate([[{**st, **sd}[n] for n in names], a0]) for sd in seeds]
        x0 = cands[0]
        if len(cands) > 1:
            trials = []
            for sd, xs in zip(seeds, cands):
                try:
                    x, r, st, _ = _run(pricer, cs, names, xs, screen_solves, tol, False, nclock)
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
        if terms:
            st = {**dict(JUMP_SEEDS[1]), **st}
        x0 = np.concatenate([[start_value(n, st) for n in names], a0])
    law = terms and jumps == "law"
    if refresh is None:
        refresh = REFRESH_LAW if law else 1
    if drift_box is None:
        drift_box = SHIFT_ACCURATE if law else 0.0
    x, r, st, hist = _run(pricer, cs, names, x0, max_solves, tol, verbose, nclock, refresh, drift_box)
    solves += st["solves"]
    clamped += st["clamped"]
    refused += st["refused"]
    why = st["why"] or why
    jacs = st["jac"]
    edge = [n for n, v, lo, hi in zip(box.names, x, box.lo, box.hi)
            if v > hi - 0.02 * (hi - lo) or v < (1.05 * lo if lo > 0.0 else lo + 0.02 * (hi - lo))]
    nm = len(names)
    edge = [e if e in names else "clock speed " + e for e in edge]
    B = clock_from_speeds(cs.expiries, x[nm:]) if nclock else None
    params = solve_args(names, x[:nm], nexp)
    if model == "bates" and hasattr(pricer, "frame_use"):
        Bx = cs.expiries if B is None else B
        if terms:
            lam_i, mu_i, de_i = (np.broadcast_to(np.asarray(params[n], float), (nexp,)) for n in ("lam", "mu_j", "delta"))
            drift = np.abs(np.cumsum(lam_i * np.expm1(mu_i + 0.5 * de_i ** 2) * np.diff(np.concatenate([[0.0], Bx]))))
            if drift.max() > SHIFT_ACCURATE:
                edge.append(f"the jumps drift the frame by {drift.max():.2f}, beyond the engine's accurate "
                            f"{SHIFT_ACCURATE}: prices less accurate")
            elif law and drift_box and drift.max() > 0.98 * drift_box:
                edge.append(f"the jumps' frame drift ({drift.max():.2f})")
        elif pricer.frame_use(params["lam"], params["mu_j"], params["delta"], t_last=Bx[-1]) > 0.97:
            edge.append("lam*kbar*T (the engine's limit on the jumps' drift over the last expiry)")
    return CalibResult(params=params, rmse_vol=float(np.sqrt(r @ r / len(r))),
                       max_vol=float(np.abs(r).max()), iterations=jacs, solves=solves,
                       seconds=time.time() - t0, clamped=clamped, at_bound=edge, history=hist, residuals=r,
                       model=model, refused=refused, refused_why=why, clock=B,
                       speeds=np.array(x[nm:]) if nclock else None)


def calibrate_both(pricer, cs: CalibSet, start: Optional[dict] = None, verbose: bool = False, clock: bool = False,
                   jumps: str = "one", **kw):
    """Heston, then Bates started from the Heston optimum with every jump
    seed, and with a jump term structure (jumps "intensity" or "law") Bates
    once more from that one-law optimum.  Returns (heston, bates)."""
    h = calibrate(pricer, cs, start, verbose=verbose, model="heston", clock=clock,
                  **{k: v for k, v in kw.items() if k in ("tol",)})
    if verbose:
        print("  Bates, from the Heston optimum:")
    b = calibrate(pricer, cs, dict(h.params), verbose=verbose, model="bates", seeds=JUMP_SEEDS, clock=clock,
                  clock_start=h.clock, **({k: v for k, v in kw.items() if k != "max_solves"} if jumps != "one" else kw))
    if jumps != "one":
        if verbose:
            print(f"  Bates with a jump term structure ({jumps}), from the one-law optimum:")
        b1 = b
        b = calibrate(pricer, cs, dict(b1.params), verbose=verbose, model="bates", clock=clock, clock_start=b1.clock,
                      jumps=jumps, **kw)
        b.solves += b1.solves
        b.seconds += b1.seconds
    return h, b
