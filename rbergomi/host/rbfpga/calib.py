"""Least-squares calibration of rough Bergomi to a chain: H, eta, rho and a
forward variance curve xi0 that is constant between expiries (one level per
expiry), so 3 + (number of expiries) parameters - and optionally two
extensions that change nothing in the engine (docs/design.md 7.7):

    cutoff   the kernel's cutoff rate lg (kernel.py): old shocks fade, so the
             skew falls off faster at long expiries than one power law allows
    jumps    lam, mu_j, delta: Merton jumps in the forward, independent of the
             variance (client.py), for the short end's curvature

The jumps' Jacobian columns cost no solve: the same paths are priced again
with other jumps (client.RbSolve.reprice).

Residuals are implied-vol differences, model minus market, one per quote.
Every solve uses the same seed, schedule and histogram edges (common random
numbers): the Monte Carlo prices are then a smooth function of the
parameters, and finite differences of them are differences of the
parameters' effect, not of noise.  What is left is the Monte Carlo error of
the fit as a whole - a fixed bias for a given seed - which shrinks like
1/sqrt(paths) (the fit's spread over seeds is printed by
rbergomi/host/price_rb.py --seeds).

The optimiser is a box-constrained Levenberg-Marquardt written out here (the
Heston/Bates host uses scipy's least_squares; this package runs without
scipy): steps projected onto the box, damping adapted by success, and no
step longer than a trust radius in units of each parameter's box width
(0.1 to start).  Without that radius the first Gauss-Newton step from a
poor start lands at the edge of the box (H = 0.01, eta = 0.1) and the fit
stays in that basin (found by selftest_rb.py).  A Jacobian costs one solve
per parameter.

The starting forward variance curve is bootstrapped from the market's
at-the-money vols, which is close to where it ends: in rough Bergomi the
level of the curve sets the at-the-money level, H, eta and rho the shape.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from .chain import Quotes
from .client import RbClient, plan_hist

from rb_float import RbParams

SHAPE = ("H", "eta", "rho")
JUMPS = ("lam", "mu_j", "delta")
BOX = dict(H=(0.01, 0.5), eta=(0.1, 4.0), rho=(-0.99, 0.99), xi=(0.002, 4.0), lg=(0.0, 30.0),
           lam=(0.0, 100.0), mu_j=(-0.3, 0.3), delta=(0.01, 0.3))
JUMP_START = dict(lam=10.0, mu_j=0.0, delta=0.05)
NAN_RESIDUAL = 1.0                  # a quote the model gives no implied vol: 100 vol points


def bootstrap_xi0(q: Quotes) -> np.ndarray:
    """Forward variance per expiry interval from the at-the-money vols (total variance differences),
    kept positive."""
    w = q.atm_vols() ** 2 * q.expiries
    dw = np.diff(np.concatenate([[0.0], w]))
    dt = np.diff(np.concatenate([[0.0], q.expiries]))
    out = dw / dt
    for s in range(len(out)):
        if out[s] <= BOX["xi"][0]:
            out[s] = w[s] / q.expiries[s]               # a non-increasing total variance: the average instead
    return np.clip(out, BOX["xi"][0] * 2, BOX["xi"][1] / 2)


@dataclass
class RbFit:
    params: RbParams
    rms: float                      # vol units
    worst: float
    residuals: np.ndarray           # per quote, vol units
    iv: np.ndarray                  # model vols at the optimum
    solves: int
    jacobians: int
    seconds: float
    engine_seconds: float
    history: List[float] = field(default_factory=list)
    at_bound: List[str] = field(default_factory=list)
    status: int = 0                 # the status word of the solve at the optimum
    trial_status: int = 0           # every solve of the fit, trial points included, OR-ed

    refused: int = 0                # trial points the engine's formats or the histograms could not take

    def summary(self) -> str:
        p = self.params
        xi = " ".join(f"{math.sqrt(v) * 100:.1f}" for v in np.atleast_1d(p.xi0))
        s = f"H {p.H:.3f}  eta {p.eta:.3f}  rho {p.rho:+.3f}"
        if p.lg:
            s += f"  cutoff {p.lg:.2f}/yr"
        if p.lam:
            s += f"  jumps: lam {p.lam:.2f}/yr mu_j {p.mu_j:+.4f} delta {p.delta:.4f}"
        s += (f"  forward vol curve (%) {xi}   "
             f"fit: rms {self.rms * 100:.2f} / max {self.worst * 100:.2f} vol pts   {self.jacobians} Jacobians, "
             f"{self.solves} solves, {self.seconds:.1f} s ({self.engine_seconds:.2f} s in the engine)")
        if self.at_bound:
            s += "   [at a limit of the search: " + ", ".join(self.at_bound) + "]"
        if self.refused:
            s += f"   [{self.refused} trial points outside the engine's formats or the histograms, refused]"
        if self.status & 0x1C:
            s += f"   [WARNING: status {self.status:#x} at the optimum]"
        elif self.trial_status & 0x1C:
            s += f"   [a trial point raised status {self.trial_status:#x}; the optimum's solve is clean]"
        return s


class _Problem:
    def __init__(self, cl: RbClient, q: Quotes, npaths: int, per_expiry: int, seed: int, lev: float, anti: bool,
                 xi_start: np.ndarray, cutoff: bool = False, jumps: bool = False):
        self.cl, self.q, self.npaths, self.seed, self.lev, self.anti = cl, q, npaths, seed, lev, anti
        self.sch = cl.schedule(q.expiries, per_expiry=per_expiry)
        self.hist = plan_hist(self.sch, xi_start, q.k, q.ei)     # one set of edges for the whole fit
        E = len(q.expiries)
        self.cutoff, self.jumps = cutoff, jumps
        shape = list(SHAPE) + (["lg"] if cutoff else [])
        self.ns = len(shape)                                      # engine parameters before the curve
        self.names = shape + [f"xi{s}" for s in range(E)] + (list(JUMPS) if jumps else [])
        self.lo = np.array([BOX[n][0] for n in shape] + [BOX["xi"][0]] * E + [BOX[n][0] for n in JUMPS if jumps])
        self.hi = np.array([BOX[n][1] for n in shape] + [BOX["xi"][1]] * E + [BOX[n][1] for n in JUMPS if jumps])
        self.ne = self.ns + E                                     # parameters that need a solve
        self.solves = 0
        self.refused = 0
        self.status = 0                  # every solve, OR-ed
        self.last_status = 0             # the latest solve

    def params(self, x) -> RbParams:
        E = len(self.q.expiries)
        j = dict(zip(JUMPS, x[self.ne:])) if self.jumps else {}
        return RbParams(H=float(x[0]), eta=float(x[1]), rho=float(x[2]), xi0=np.array(x[self.ns:self.ns + E], dtype=float),
                        lg=float(x[3]) if self.cutoff else 0.0, lam=float(j.get("lam", 0.0)),
                        mu_j=float(j.get("mu_j", 0.0)), delta=float(j.get("delta", 0.1)))

    def residuals(self, x):
        """(residuals, model vols, the solve); a point the engine or the histograms cannot take gets
        NAN_RESIDUAL everywhere (the step is then rejected), without a solve."""
        try:
            res = self.cl.solve(self.sch, self.params(x), self.npaths, k=self.q.k, seg=self.q.ei,
                                call=self.q.is_call, seed=self.seed, anti=self.anti, lev=self.lev, hist=self.hist,
                                full=self.jumps)
        except (ValueError, OverflowError):
            self.refused += 1
            return np.full(len(self.q), NAN_RESIDUAL), np.full(len(self.q), np.nan), None
        self.solves += 1
        self.status |= res.status
        self.last_status = res.status
        return self._resid(res.iv), res.iv, res

    def repriced(self, res, x):
        """Residuals of the same paths with the jumps of x."""
        p = self.params(x)
        _, iv = res.reprice(p.lam, p.mu_j, p.delta)
        return self._resid(iv)

    def _resid(self, iv):
        r = iv - self.q.iv
        return np.where(np.isfinite(r), r, NAN_RESIDUAL)


def calibrate(cl: RbClient, q: Quotes, start: Optional[RbParams] = None, npaths: int = 1 << 14,
              per_expiry: int = 32, seed: int = 0x5EED1234, lev: float = 1.0, anti: bool = True,
              max_solves: int = 300, tol: float = 1e-4, verbose: bool = False, cutoff: bool = False,
              jumps: bool = False) -> RbFit:
    """cutoff, jumps: fit the kernel's cutoff rate and Merton jumps as well (module docstring); they
    start from start's values if it has them (lg > 0, lam > 0), else from 2/yr and JUMP_START."""
    t0 = time.time()
    e0 = cl.engine_seconds
    if start is None:
        start = RbParams(H=0.1, eta=1.5, rho=-0.1, xi0=bootstrap_xi0(q))
    xi_start = np.broadcast_to(np.asarray(start.xi0, float), (len(q.expiries),)).copy()
    pb = _Problem(cl, q, npaths, per_expiry, seed, lev, anti, xi_start, cutoff, jumps)
    w = pb.hi - pb.lo
    x = [start.H, start.eta, start.rho] + ([start.lg if start.lg > 0 else 2.0] if cutoff else []) + list(xi_start)
    if jumps:
        x += [start.lam, start.mu_j, start.delta] if start.lam > 0 else [JUMP_START[n] for n in JUMPS]
    x = np.clip(np.array(x, dtype=float), pb.lo + 1e-6 * w, pb.hi - 1e-6 * w)
    r, iv, res = pb.residuals(x)
    if res is None:
        raise ValueError("the starting point cannot be priced")
    status_x = pb.last_status
    cost = float(r @ r)
    lam = 1e-2
    radius = 0.1                         # trust region: largest step, as a fraction of each parameter's box
    hist = [math.sqrt(cost / len(r))]
    jacs = 0
    while pb.solves + pb.ne + 1 <= max_solves:
        # Jacobian by forward differences, steps of 1 % of the box for the shape (backwards at the upper
        # face), 3 % of each curve level; the jumps' columns from the same paths
        J = np.zeros((len(r), len(x)))
        for i in range(len(x)):
            if i < pb.ns:
                h = 0.01 * w[i]
            elif i < pb.ne:
                h = max(0.03 * x[i], 1e-4)
            else:
                h = 1e-3 * w[i]
            if x[i] + h > pb.hi[i]:
                h = -h
            xh = x.copy()
            xh[i] += h
            if i >= pb.ne:
                J[:, i] = (pb.repriced(res, xh) - r) / h
                continue
            rh, _, rr = pb.residuals(xh)
            if rr is None and pb.lo[i] <= x[i] - h <= pb.hi[i]:      # refused: the other way
                h = -h
                xh[i] = x[i] + h
                rh, _, rr = pb.residuals(xh)
            J[:, i] = (rh - r) / h if rr is not None else 0.0
        jacs += 1
        g = J.T @ r
        A = J.T @ J
        D = np.diag(np.maximum(np.diag(A), 1e-12))
        # a parameter on a face of the box that the gradient pushes outwards stays there: the step is
        # solved for the others alone.  (Clipping a full step instead keeps the other parameters' share
        # of a move that cannot happen, so the step fails and the fit crawls along the face.)
        held = ((x <= pb.lo + 1e-9 * w) & (g > 0)) | ((x >= pb.hi - 1e-9 * w) & (g < 0))
        free = ~held
        if not free.any():
            break                            # a corner of the box, held there on every side
        improved = False
        while pb.solves < max_solves:
            step = np.zeros(len(x))
            step[free] = np.linalg.solve((A + lam * D)[np.ix_(free, free)], -g[free])
            big = float(np.max(np.abs(step) / w))
            if big > radius:                 # a Gauss-Newton step from far away overshoots into another basin
                step *= radius / big
            xn = np.clip(x + step, pb.lo, pb.hi)
            rn, ivn, resn = pb.residuals(xn)
            cn = float(rn @ rn)
            if cn < cost:
                rel = (cost - cn) / cost
                x, r, iv, cost, res = xn, rn, ivn, cn, resn
                status_x = pb.last_status
                lam = max(lam / 3.0, 1e-7)
                radius = min(2.0 * radius, 0.5)
                improved = True
                break
            lam *= 4.0
            radius = max(radius / 2.0, 1e-4)
            if lam > 1e8:
                break
        hist.append(math.sqrt(cost / len(r)))
        if verbose:
            p = pb.params(x)
            extra = (f" lg {p.lg:.2f}" if cutoff else "") + \
                (f" lam {p.lam:.2f} mu_j {p.mu_j:+.4f} delta {p.delta:.4f}" if jumps else "")
            print(f"  jacobian {jacs:2d}: rms {hist[-1] * 100:6.3f} vol pts  H {x[0]:.3f} eta {x[1]:.3f} rho {x[2]:+.3f}"
                  f"{extra}  ({pb.solves} solves)", flush=True)
        if not improved or rel < tol:
            break
    names = pb.names
    edge = [n for n, v, lo, hi in zip(names, x, pb.lo, pb.hi)
            if v > hi - 0.01 * (hi - lo) or v < (1.25 * lo if n.startswith("xi") else lo + 0.01 * (hi - lo))]
    edge = [n for n in edge if not (n == "lg" and x[3] <= pb.lo[3])]      # no cutoff is not a limit
    return RbFit(params=pb.params(x), rms=math.sqrt(cost / len(r)), worst=float(np.abs(r).max()), residuals=r, iv=iv,
                 solves=pb.solves, jacobians=jacs, seconds=time.time() - t0, engine_seconds=cl.engine_seconds - e0,
                 history=hist, at_bound=edge, status=status_x, trial_status=pb.status, refused=pb.refused)
