"""American exercise in the LSV model, in float64: the option's value marched backward in time with the forward
march's leverage, and projected on the exercise value after every step.

The forward march (lsv_float.march) fits the leverage at every step from its density; a backward march cannot
(it has no density), and the engine has no room for the leverage of every step.  So the forward march keeps
what its leverage was made of, E[v | x] as extrapolated to each step's middle (Em), at SLOTS of its steps
(snapshot_plan: every K-th, K = ceil(steps / SLOTS)), and the backward march takes the leverage at each of its
own steps' middles from the two snapshots around it (linear in time) and Dupire's local variance there:

    lam = clip(sigma_loc^2(x, tau) / E(tau), LAM_MIN, LAM_MAX),   E(tau) = E_a + w (E_b - E_a)

The value u(t, x, v), in units of D(T) F(T) (the maturity's discount factor times its forward: the unit of the
forward march's European prices), from the payoff at T:

    u(T) = sum_t w_t (K_t - e^x)^+     (puts; calls (e^x - K_t)^+): the forward pricer's 4-point Lagrange blend
                                        of the node strikes around k, so that without exercise the backward march
                                        prices what the forward march's quote does (to 1e-6)
    u(t_n) = max(S^T-step(u(t_(n+1))), A_n + B_n e^x)       A_n = -k a(t_n), B_n = b(t_n) for a call,
                                                              A_n = k a(t_n), B_n = -b(t_n) for a put
    a(t) = D(t) / D(T),  b(t) = D(t) F(t) / (D(T) F(T))     what the strike earns, and the stock pays out, to T

The step is lsv_float.step_backward (the PDE engine's HV step with the leverage: the operators the forward march
uses the transposes of).  The backward march starts with DAMPING Douglas half steps (theta = 1) at the payoff's
kink.  A and B are linear within a segment (the engine's words: their value at the segment's first step end and
their change per step); segments end on the surface's expiries (Dupire's interpolation interval), on the
snapshots' times (the leverage's), and at every ex-dividend date, followed there by a step of DT_MIN (b drops at
an ex-date: the exercise just before it is the call's, just after it the put's).

The price is u at the start, the four start nodes weighted as lsv_float.initial_masses puts the start's mass on
them; the American premium is that minus the same march without the projection (the snapshots' error cancels
in the difference: lsv/docs/design.md section 13).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

import lsv_float as lf                      # (puts the PDE engine's model/ on the path)
import adi_float as af                      # noqa: E402
from grid import Grid, bracket, lagrange4   # noqa: E402

SLOTS = 32                      # snapshots of the forward march's E (the engine's second-density array: 32 x 256)
DAMPING_B = 4                   # Douglas half steps at the payoff's kink
STEPS_B = 200                   # the backward march's steps (damping half steps count one each)
MIN_PIECE = 1.0 / 365.0 / 24.0  # a snapshot cut closer than this to another cut is dropped (a shorter march's:
                                # a 48th of it, at least two of the engine's shortest steps)
SCALE = 1.0 / 16.0              # the engine holds u / 16 (a call's payoff is e^3 - k at the top rows)
MAX_SEG = 64


# ---- the forward march's snapshots ------------------------------------------------------------------------------
@dataclass
class SnapPlan:
    every: int                          # K: every K-th step of the march stores its Em
    first: List[int]                    # per segment: its first storing step, 1-based (> nsteps: none)
    steps: List[int]                    # the global steps that store, in order (slot = position)
    times: np.ndarray                   # their Em's time: the step's middle


def snapshot_plan(sched: Sequence[af.Segment], slots: int = SLOTS) -> SnapPlan:
    N = sum(s.nsteps for s in sched)
    K = max(1, math.ceil(N / slots))
    first, steps, times = [], [], []
    g0, t = 0, 0.0
    for seg in sched:
        f = (K - g0 % K) % K + 1
        first.append(f)
        for n in range(seg.nsteps):
            if (g0 + n) % K == 0:
                steps.append(g0 + n)
                times.append(t + (n + 0.5) * seg.dt)
        g0 += seg.nsteps
        t += seg.nsteps * seg.dt
    return SnapPlan(K, first, steps, np.array(times))


@dataclass
class Snapshots:
    times: np.ndarray                   # [S]
    E: np.ndarray                       # [S, NX]
    S0: Optional[np.ndarray] = None     # [S, NX] the rows' masses then (where E is more than the shrinkage)


@dataclass
class ForwardResult:
    run: lf.MarchResult
    snaps: Snapshots
    plan: SnapPlan


def forward(g: Grid, p: lf.SvParams, sched: Sequence[af.Segment], slices, extrapolate: int = 2,
            slots: int = SLOTS) -> ForwardResult:
    """lsv_float.march, keeping Em (the extrapolated conditional mean the leverage used) at the plan's steps."""
    plan = snapshot_plan(sched, slots)
    want = set(plan.steps)
    m = lf.initial_masses(g, p.v0)
    t, gstep = 0.0, 0
    hist: list = []
    taus, snaps, Es, S0s = [], [], [], []
    for seg in sched:
        tb = lf.seg_tables(g, p, seg)
        for _ in range(seg.nsteps):
            E = lf.cond_mean_v(g, m)
            Em = lf.extrapolated(E, hist, t, seg.dt, extrapolate)
            lam = lf.leverage(slices.local_var(t + 0.5 * seg.dt, lf.G_FLOOR, lf.LV_CAP), Em)
            hist = (hist + [(E, t)])[-2:]
            if gstep in want:
                Es.append(Em.copy())
                S0s.append(m.sum(axis=1))
            m = lf.step(g, m, lam, tb)
            t += seg.dt
            gstep += 1
        taus.append(t)
        snaps.append(m.copy())
    ex = af.segment_expiry_index(sched)
    run = lf.MarchResult(np.array(taus)[ex], [snaps[i] for i in ex])
    return ForwardResult(run, Snapshots(plan.times, np.array(Es), np.array(S0s)), plan)


# ---- the backward schedule --------------------------------------------------------------------------------------
@dataclass
class BSeg:
    """One segment of the backward march: nsteps steps of dt from t_hi down."""
    t_hi: float
    dt: float
    nsteps: int
    mode: str                           # "hv" or "douglas"
    theta: float
    k: int                              # the surface's interval (lsv_fixed.SegProg.k): (T_(k-1), T_k] holds it
    a0: float                           # Dupire's interpolation point at the first step's middle ...
    da: float                           # ... and its change per step (negative: time runs backward)
    invdT: float
    sa: int                             # the snapshots around it: E = E_sa + w (E_sb - E_sa)
    sb: int
    w0: float
    dw: float
    A0: float = 0.0                     # the exercise value A_n + B_n e^x at the n-th step's end: A_n = A0 + n dA
    dA: float = 0.0
    B0: float = 0.0
    dB: float = 0.0

    @property
    def t_lo(self) -> float:
        return self.t_hi - self.nsteps * self.dt


def _interval(T: Sequence[float], t: float) -> int:
    """k with T[k-1] < t <= T[k] (T[-1] = 0)."""
    k = int(np.searchsorted(np.asarray(T), t - 1e-12, side="left"))
    return min(k, len(T) - 1)


def backward_schedule(T_end: float, surf_T: Sequence[float], snap_times: Sequence[float],
                      exdates: Sequence[float] = (), steps: int = STEPS_B, damping: int = DAMPING_B,
                      max_seg: int = MAX_SEG) -> List[BSeg]:
    """Segments from T_end down to 0: cut at the surface's expiries, the snapshots' times and the ex-dates (each
    then followed by one step of DT_MIN), steps in each piece in proportion to the arcsine law (denser near 0,
    where the leverage moves, and near T_end, at the payoff's kink and where the exercise boundary moves); the
    first damping half steps (Douglas, theta = 1) at T_end.  Snapshot cuts are dropped where pieces would get too
    short or too many.  No step is shorter than the engine's (lsv_float.DT_MIN): a maturity within hours takes as
    many steps as fit, the damping's half steps at least DT_MIN each."""
    T_end = float(T_end)
    surf_T = np.asarray(surf_T, dtype=float)
    piece = max(min(MIN_PIECE, T_end / 48.0), 2.0 * lf.DT_MIN)
    first = max(piece, (1.0 + damping / 2.0) * 2.0 * lf.DT_MIN * 1.01)   # room for the damping at T_end
    hard = sorted({float(t) for t in list(surf_T) + list(exdates) if 0.0 < t < T_end - first})
    soft = sorted(float(t) for t in snap_times if piece < t < T_end - first)
    soft = [t for t in soft if all(abs(t - h) > piece for h in hard)]
    while len(hard) + len(soft) + 2 * len(exdates) + 2 > max_seg and soft:
        soft = soft[::2] if len(soft) > 1 else []
    cuts = sorted(set(hard) | set(soft))
    edges = [T_end] + cuts[::-1] + [0.0]                     # descending
    asin = (lambda t: math.asin(math.sqrt(min(max(t / T_end, 0.0), 1.0))))
    budget = steps - damping
    w = np.array([asin(edges[i]) - asin(edges[i + 1]) for i in range(len(edges) - 1)])
    n = np.maximum(1, np.round(budget * w / w.sum()).astype(int))
    exset = {float(e) for e in exdates}
    out: List[BSeg] = []
    for i in range(len(edges) - 1):
        hi, lo = edges[i], edges[i + 1]
        pieces = []
        if hi in exset and hi - lo > 2.0 * lf.DT_MIN:        # just below an ex-date: one step of DT_MIN first
            pieces.append((hi, lf.DT_MIN, 1))
            hi = hi - lf.DT_MIN
        ni = max(1, int(n[i]) - len(pieces))
        if i == 0:                                           # the damping half steps at the kink
            ni = max(1, min(ni, int((hi - lo) / (2.0 * lf.DT_MIN) * (1.0 - 1e-9) - damping / 2.0)))
            dth = (hi - lo) / (ni + damping / 2.0)
            pieces.append((hi, 0.5 * dth, damping))
            hi -= damping * 0.5 * dth
        else:
            ni = max(1, min(ni, int((hi - lo) / lf.DT_MIN * (1.0 - 1e-9))))
        pieces.append((hi, (hi - lo) / ni, ni))
        for j, (h, dt, ns) in enumerate(pieces):
            mode = "douglas" if (i == 0 and ns == damping and dt < (hi - lo) / ni) else "hv"
            out.append(BSeg(t_hi=h, dt=dt, nsteps=ns, mode=mode, theta=1.0 if mode == "douglas" else af.THETA_HV,
                            k=0, a0=0.0, da=0.0, invdT=0.0, sa=0, sb=0, w0=0.0, dw=0.0))
    if len(out) > max_seg:
        raise ValueError(f"{len(out)} backward segments: the engine holds {max_seg}")
    for s in out:
        if s.dt < lf.DT_MIN * (1.0 - 1e-9):
            raise lf.StepError(f"a backward step of {s.dt * 525600:.2f} min: the engine's shortest is "
                               f"{lf.DT_MIN * 525600:.2f} min")
        mid0 = s.t_hi - 0.5 * s.dt
        s.k = _interval(surf_T, mid0)
        Tlo = surf_T[s.k - 1] if s.k > 0 else 0.0
        Thi = surf_T[s.k]
        if mid0 > Thi:                                       # beyond the last expiry (a march's T is at most it)
            raise ValueError("the backward march runs beyond the surface's last expiry")
        s.a0 = (mid0 - Tlo) / (Thi - Tlo)
        s.da = -s.dt / (Thi - Tlo)
        s.invdT = 1.0 / (Thi - Tlo)
        st = np.asarray(snap_times, dtype=float)
        mid = s.t_hi - 0.5 * s.nsteps * s.dt                 # the segment's middle picks its pair
        j = int(np.searchsorted(st, mid, side="right")) - 1
        if j < 0:
            s.sa = s.sb = 0
            s.w0, s.dw = 0.0, 0.0
        elif j >= len(st) - 1:
            s.sa = s.sb = len(st) - 1
            s.w0, s.dw = 0.0, 0.0
        else:
            s.sa, s.sb = j, j + 1
            span = st[j + 1] - st[j]
            s.w0 = (mid0 - st[j]) / span
            s.dw = -s.dt / span
    return out


def set_exercise(bsegs: Sequence[BSeg], kk: float, call: bool, factors: Callable[[float], Tuple[float, float]],
                 scale: float = 1.0):
    """The exercise value's words: A_n + B_n e^x at each step's end, linear within a segment through its first
    and last step ends (factors(t) -> (a(t), b(t)))."""
    for s in bsegs:
        e0 = s.t_hi - s.dt
        e1 = s.t_lo
        out = []
        for t in (e0, e1):
            a, b = factors(max(t, 0.0))
            out.append(((-kk * a, b) if call else (kk * a, -b)))
        (A0, B0), (A1, B1) = out
        s.A0, s.B0 = A0 * scale, B0 * scale
        s.dA = (A1 - A0) * scale / (s.nsteps - 1) if s.nsteps > 1 else 0.0
        s.dB = (B1 - B0) * scale / (s.nsteps - 1) if s.nsteps > 1 else 0.0


def blend_payoff(g: Grid, k: float, call: bool) -> np.ndarray:
    """The payoff at T whose value the forward march's quote at k is: the 4 node strikes' payoffs around k with
    the quote's Lagrange weights."""
    i0 = bracket(g.x, k)
    w = lagrange4(g.x[i0:i0 + 4], k)
    ex = np.exp(g.x)
    out = np.zeros(g.NX)
    for t in range(4):
        K = ex[i0 + t]
        out += w[t] * (np.maximum(ex - K, 0.0) if call else np.maximum(K - ex, 0.0))
    return out


# ---- the backward march ----------------------------------------------------------------------------------------
def snapshot_E(snaps: Snapshots, s: BSeg, n: int) -> np.ndarray:
    w = s.w0 + n * s.dw
    return snaps.E[s.sa] + w * (snaps.E[s.sb] - snaps.E[s.sa])


@dataclass
class BackwardResult:
    price: float                        # u at the start (units of D(T) F(T))
    u0: np.ndarray                      # the value at t = 0 on the grid
    exercised: Optional[np.ndarray] = None


def backward(g: Grid, p: lf.SvParams, bsegs: Sequence[BSeg], slices, snaps: Snapshots, terminal: np.ndarray,
             exercise: bool = True, leverage: bool = True) -> BackwardResult:
    """The backward march (module docstring) from the payoff `terminal` (per row) at the first segment's t_hi:
    as given, the blend's small negative value next to the strike included (blend_payoff: what the forward quote
    prices).  slices: the march's surface's (surf.after(first)) at the grid's nodes; snaps: the forward march's."""
    u = np.repeat(np.asarray(terminal, dtype=float)[:, None], g.NV, axis=1)
    ex = np.exp(g.x)
    for s in bsegs:
        seg = af.Segment(dt=s.dt, nsteps=s.nsteps, mode=s.mode, theta=s.theta)
        tb = lf.seg_tables(g, p, seg)
        for n in range(s.nsteps):
            if leverage:
                a = s.a0 + n * s.da
                T = slices.T
                Tlo = T[s.k - 1] if s.k > 0 else 0.0
                tau = Tlo + a * (T[s.k] - Tlo)
                lam = lf.leverage(slices.local_var(tau, lf.G_FLOOR, lf.LV_CAP), snapshot_E(snaps, s, n))
            else:
                lam = np.ones(g.NX)
            u = lf.step_backward(g, u, lam, tb)
            if exercise:
                gx = (s.A0 + n * s.dA) + (s.B0 + n * s.dB) * ex
                u = np.maximum(u, gx[:, None])
    w0 = lf.initial_masses(g, p.v0)
    return BackwardResult(float((w0 * u).sum()), u)


# ---- one option --------------------------------------------------------------------------------------------------
@dataclass
class AmericanResult:
    american: float                     # units of D(T) F(T)
    european_backward: float            # the same march without the projection
    european_forward: float             # the forward march's quote (the chain's mark)
    premium: float                      # american - european_backward
    mark: float                         # european_forward + premium
    T: float


def march_for(T: float, marches: Sequence[lf.March], surf_T: Sequence[float]) -> lf.March:
    """The march whose expiries reach T (the first one that covers it)."""
    for mr in marches:
        last = surf_T[mr.expiries[-1]]
        first = surf_T[mr.first - 1] if mr.first > 0 else 0.0
        if T <= last + 1e-12 and (mr.name != "short" or T <= last + 1e-12):
            return mr
    raise ValueError(f"no march reaches T = {T * 365:.2f} d")


def price(g: Grid, p: lf.SvParams, fw: ForwardResult, slices, surf_T_march: Sequence[float], T: float, k: float,
          call: bool, factors: Callable[[float], Tuple[float, float]], exdates: Sequence[float] = (),
          steps: int = STEPS_B, quote: Optional[float] = None) -> AmericanResult:
    """An American option at k = ln(K / F(T)) maturing at T (years, at most the march's last expiry) under the
    forward march fw (its grid g, stochastic part p, surface slices and expiries surf_T_march); quote: the forward
    march's European price at k (the chain's mark) if known."""
    bs = backward_schedule(T, surf_T_march, fw.snaps.times, exdates, steps)
    set_exercise(bs, math.exp(k), call, factors)
    term = blend_payoff(g, k, call)
    am = backward(g, p, bs, slices, fw.snaps, term, exercise=True)
    eu = backward(g, p, bs, slices, fw.snaps, term, exercise=False)
    fe = eu.price if quote is None else quote
    return AmericanResult(am.price, eu.price, fe, am.price - eu.price, fe + am.price - eu.price, T)


# ---- checks -------------------------------------------------------------------------------------------------------
def flat_factors(r: float, q: float, T: float):
    """a(t), b(t) of a flat rate r and dividend yield q, maturity T."""
    return lambda t: (math.exp(r * (T - t)), math.exp(q * (T - t)))


def bs_american_tree(kk: float, sig: float, T: float, call: bool, factors, N: int = 2000) -> Tuple[float, float]:
    """Black-Scholes American and European prices on a binomial tree in x = ln(S/F(t)) (units of D(T) F(T))."""
    dt = T / N
    h = sig * math.sqrt(dt)
    pu = (1.0 - math.exp(-h)) / (math.exp(h) - math.exp(-h))
    j = np.arange(N + 1)
    ex = np.exp((2 * j - N) * h)
    V = np.maximum(ex - kk, 0.0) if call else np.maximum(kk - ex, 0.0)
    E = V.copy()
    for n in range(N - 1, -1, -1):
        V = pu * V[1:] + (1 - pu) * V[:-1]
        E = pu * E[1:] + (1 - pu) * E[:-1]
        a, b = factors(n * dt)
        x = np.exp((2 * np.arange(n + 1) - n) * h)
        V = np.maximum(V, (b * x - kk * a) if call else (kk * a - b * x))
    return float(V[0]), float(E[0])


def check_bs(verbose: bool = True) -> bool:
    """Flat smiles and xi ~ 0 (Black-Scholes): the backward march's American premium against the binomial tree,
    and its European price against the forward march's quote."""
    import smiles
    sig, r, q = 0.25, 0.05, 0.02
    T = np.array([7, 30, 91, 182]) / 365.0
    sm = [smiles.Smile(T=t, forward=1.0, svi=np.array([sig * sig * t, 0.0, 0.0, 0.0, 0.1]),
                       knots=np.linspace(-3.0, 3.0, 8), coef=np.zeros(4)) for t in T]
    surf = smiles.Surface(now="", smiles=sm, quotes=[])
    p = lf.SvParams(1.0, 0.2, 0.01, 0.0, 0.2)
    ok = True
    for mr in lf.plan(T, p=p, surf=surf):
        g = lf.make_grid(mr.profile)
        sl = surf.after(mr.first).slices(g.x)
        fw = forward(g, p, mr.sched, sl, mr.extrapolate)
        for n in mr.expiries:
            Tn = T[n]
            C, P = lf.node_prices(g, fw.run.snaps[n - mr.first])
            for z, call in ((-1.0, False), (0.0, False), (0.7, False), (0.0, True), (1.0, True)):
                k = z * sig * math.sqrt(Tn)
                fe = float(lf.quote_prices(g, C, P, [k], [call])[0])
                res = price(g, p, fw, sl, surf.after(mr.first).T, Tn, k, call, flat_factors(r, q, Tn), quote=fe)
                A_, E_ = bs_american_tree(math.exp(k), sig, Tn, call, flat_factors(r, q, Tn))
                rel = (res.premium - (A_ - E_)) / max(A_ - E_, 1e-6)
                good = abs(res.european_backward - fe) < 2e-5 and (abs(rel) < 0.06 or abs(res.premium - (A_ - E_)) < 2e-6)
                ok &= good
                if verbose:
                    print(f"  {mr.name} T {Tn * 365:5.0f} d {'call' if call else 'put '} k {k:+.3f}: euro backward - forward "
                          f"{res.european_backward - fe:+.1e}; premium {res.premium:.3e} tree {A_ - E_:.3e} "
                          f"({rel * 100:+.1f} %)  {'ok' if good else 'OFF'}")
    return ok


def dividend_factors(r: float, T: float, t_ex: float, delta: float):
    """a(t), b(t) of a flat rate r and one dividend at t_ex, delta of the forward then (the forward drops by it):
    an exercise before t_ex <= T takes the dividend with it."""
    return lambda t: (math.exp(r * (T - t)), (1.0 / (1.0 - delta)) if t < t_ex <= T else 1.0)


def check_dividend(verbose: bool = True) -> bool:
    """Black-Scholes again (flat smiles, xi ~ 0), a dividend of 1.5 % of the forward at 20 days, and one at 4 days
    before a weekly expiry at 7: the backward march's premium of calls (exercised just before the ex-date: the cut
    and the DT_MIN step there) and puts (after it) against the binomial tree with the same factors."""
    ok = _check_dividend(np.array([10, 30, 60]) / 365.0, 20.0 / 365.0, verbose)
    return _check_dividend(np.array([2, 7, 14]) / 365.0, 4.0 / 365.0, verbose) and ok


def _check_dividend(T, t_ex, verbose: bool) -> bool:
    import smiles
    sig, r, delta = 0.25, 0.045, 0.015
    sm = [smiles.Smile(T=t, forward=1.0, svi=np.array([sig * sig * t, 0.0, 0.0, 0.0, 0.1]),
                       knots=np.linspace(-3.0, 3.0, 8), coef=np.zeros(4)) for t in T]
    surf = smiles.Surface(now="", smiles=sm, quotes=[])
    p = lf.SvParams(1.0, 0.2, 0.01, 0.0, 0.2)
    ok = True
    for mr in lf.plan(T, p=p, surf=surf):
        g = lf.make_grid(mr.profile)
        sl = surf.after(mr.first).slices(g.x)
        fw = forward(g, p, mr.sched, sl, mr.extrapolate)
        for n in mr.expiries:
            Tn = T[n]
            if Tn < t_ex:
                continue
            C, P = lf.node_prices(g, fw.run.snaps[n - mr.first])
            fac = dividend_factors(r, Tn, t_ex, delta)
            for z, call in ((-1.0, True), (0.0, True), (0.5, True), (0.0, False), (0.7, False)):
                k = z * sig * math.sqrt(Tn)
                fe = float(lf.quote_prices(g, C, P, [k], [call])[0])
                res = price(g, p, fw, sl, surf.after(mr.first).T, Tn, k, call, fac, exdates=[t_ex], quote=fe)
                A_, E_ = bs_american_tree(math.exp(k), sig, Tn, call, fac)
                rel = (res.premium - (A_ - E_)) / max(A_ - E_, 1e-6)
                good = abs(rel) < 0.06 or abs(res.premium - (A_ - E_)) < 2e-6
                ok &= good
                if verbose:
                    print(f"  {mr.name} T {Tn * 365:5.0f} d {'call' if call else 'put '} k {k:+.3f}: premium "
                          f"{res.premium:.3e} tree {A_ - E_:.3e} ({rel * 100:+.1f} %)  {'ok' if good else 'OFF'}")
    return ok


def check_short(verbose: bool = True) -> bool:
    """Black-Scholes again at an expiry within hours (20 minutes, 3 hours, 10 hours: the short march), each with
    one 2 days out (the fine march), a rate of 20 % so that a put's premium shows that soon: the backward march's
    steps all at least DT_MIN, its European price the forward march's quote, its premium the binomial tree's
    within 6 % or 2e-6 of the forward (within hours the premium itself is that small: under a tenth of a cent on
    a $500 stock, with only as many steps as DT_MIN allows; 20 minutes off by up to half of it)."""
    import smiles
    sig, r, q = 0.25, 0.20, 0.0
    p = lf.SvParams(1.0, 0.2, 0.01, 0.0, 0.2)
    ok = True
    for t0 in (20.0 / 1440.0, 3.0 / 24.0, 10.0 / 24.0):
        ok &= _check_short(np.array([t0, 2.0]) / 365.0, sig, r, q, p, verbose)
    return ok


def _check_short(T, sig, r, q, p, verbose) -> bool:
    import smiles
    sm = [smiles.Smile(T=t, forward=1.0, svi=np.array([sig * sig * t, 0.0, 0.0, 0.0, 0.1]),
                       knots=np.linspace(-3.0, 3.0, 8), coef=np.zeros(4)) for t in T]
    surf = smiles.Surface(now="", smiles=sm, quotes=[])
    ok = True
    for mr in lf.plan(T, p=p, surf=surf):
        g = lf.make_grid(mr.profile)
        sub = surf.after(mr.first)
        sl = sub.slices(g.x)
        fw = forward(g, p, mr.sched, sl, mr.extrapolate)
        for n in mr.expiries:
            Tn = T[n]
            C, P = lf.node_prices(g, fw.run.snaps[n - mr.first])
            for z, call in ((0.0, False), (0.7, False), (1.5, False), (0.0, True)):
                k = z * sig * math.sqrt(Tn)
                fe = float(lf.quote_prices(g, C, P, [k], [call])[0])
                bs = backward_schedule(Tn, sub.T, fw.snaps.times, (), STEPS_B)
                shortest = min(b.dt for b in bs)
                res = price(g, p, fw, sl, sub.T, Tn, k, call, flat_factors(r, q, Tn), quote=fe)
                A_, E_ = bs_american_tree(math.exp(k), sig, Tn, call, flat_factors(r, q, Tn))
                rel = (res.premium - (A_ - E_)) / max(A_ - E_, 1e-6)
                good = (shortest >= lf.DT_MIN * (1.0 - 1e-9) and abs(res.european_backward - fe) < 2e-6
                        and (abs(rel) < 0.06 or abs(res.premium - (A_ - E_)) < 2e-6))
                ok &= good
                if verbose:
                    print(f"  {mr.name} T {Tn * 525600:7.0f} min {'call' if call else 'put '} k {k:+.4f}: "
                          f"{sum(b.nsteps for b in bs)} steps in {len(bs)} segments, the shortest "
                          f"{shortest * 525600:.2f} min; euro backward - forward {res.european_backward - fe:+.1e}; "
                          f"premium {res.premium:.3e} tree {A_ - E_:.3e} ({rel * 100:+.1f} %)  {'ok' if good else 'OFF'}")
    return ok


if __name__ == "__main__":
    import time
    t0 = time.time()
    good = check_bs()
    print(f"Black-Scholes limit ({time.time() - t0:.0f} s): {'PASS' if good else 'FAIL'}")
    t0 = time.time()
    good2 = check_dividend()
    print(f"Black-Scholes limit, a dividend at 20 days ({time.time() - t0:.0f} s): {'PASS' if good2 else 'FAIL'}")
    t0 = time.time()
    good3 = check_short()
    print(f"Black-Scholes limit, expiries within hours ({time.time() - t0:.0f} s): {'PASS' if good3 else 'FAIL'}")
    import sys
    sys.exit(0 if good and good2 and good3 else 1)
