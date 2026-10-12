"""Bit-accurate model of the whole PDE engine (rtl/pde/pde_engine.v):
table builder + datapath + on-chip sampler, driven by exactly the words the
host writes into the engine's registers.

The host-side helpers at the bottom turn a market snapshot (strikes,
forwards, expiries, a trial v0) into those words; host/calibrate.py and the
testbenches both use them, so the real link and the simulation see the same
bits.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import numpy as np

import adi_float as af
import builder_fixed as bf
import fixed as fx
import jump_fixed as jf
from adi_fixed import Datapath
from grid import Grid, bracket, lagrange4

WW, WF = 27, 25          # interpolation weights: Q2.25
RW, RF = 32, 31          # result words: Q1.31
NQ_MAX = 256             # quote table depth
NSEG_MAX = 16            # schedule depth
DT_MIN = 2.0 ** -(fx.EXP_MAX + 1)   # smallest time step: the block exponent ends here (8 minutes)
NVS = 2                  # v-weight sets sampled per quote


def rnd(x: int, s: int) -> int:
    return (x + (1 << (s - 1))) >> s


def sat(x: int, w: int) -> int:
    hi = (1 << (w - 1)) - 1
    lo = -(1 << (w - 1))
    return hi if x > hi else lo if x < lo else x


@dataclass
class Quote:
    """One sampling point: after segment `seg`, interpolate around x row i0."""
    seg: int
    i0: int
    wx: Tuple[int, int, int, int]


@dataclass
class EngineInput:
    params: bf.HostParams
    schedule: List[bf.HostSegment]
    quotes: List[Quote]                 # sorted by seg
    j0: int
    wv: List[Tuple[int, int, int, int]]  # NVS weight sets
    jump: Optional[jf.JumpWords] = None  # Bates: jump kernel words (the schedule carries lam*dt)
    seg_jump: Optional[List[Optional[jf.JumpWords]]] = None   # a jump law per segment (MODE bit 2): the
                                                              # kernel is built again for every segment with
                                                              # lmd != 0, from its own words; `jump` is unused


@dataclass
class EngineOutput:
    results: List[List[int]]            # per quote, per weight set: RW-bit signed
    field: np.ndarray                   # final U (DW-bit ints)
    snaps: List[np.ndarray] = field(default_factory=list)
    builder_err: int = 0
    datapath_sat: int = 0               # saturations in the datapath, jump sweeps included
    jump_err: int = 0                   # a jump coefficient did not fit its word


def sample(U: np.ndarray, q: Quote, j0: int, wv: Sequence[Sequence[int]]) -> List[int]:
    """The sampler's arithmetic: separable 4x4 interpolation, exact sums,
    one rounding per stage."""
    out = []
    for s in range(len(wv)):
        acc = 0
        for a in range(4):
            accv = 0
            for b in range(4):
                accv += wv[s][b] * int(U[q.i0 + a, j0 + b])
            t = sat(rnd(accv, WF), fx.DW)
            acc += q.wx[a] * t
        r = sat(rnd(acc, WF), fx.DW)
        out.append(sat(rnd(r, fx.DF - RF), RW))
    return out


def run_engine(g: Grid, inp: EngineInput, keep_snaps: bool = False, jump_unit: bool = True) -> EngineOutput:
    """jump_unit = False models a build without the jump unit: it ignores
    inp.jump and the schedule's lmd words and solves Heston."""
    b = bf.Builder(g)
    b.phase_v(inp.params)
    ju = None
    if jump_unit and inp.seg_jump is not None:
        ju = jf.JumpUnit(g)                        # built segment by segment below
    elif jump_unit and inp.jump is not None:
        ju = jf.JumpUnit(g)
        ju.build(inp.jump)
    dp = Datapath(g, jump=ju)
    U = dp.payoff()
    results: List[List[int]] = []
    snaps = []
    qp = 0
    for k, hs in enumerate(inp.schedule):
        if ju is not None and inp.seg_jump is not None and hs.lmd != 0:
            ju.build(inp.seg_jump[k])              # this segment's law, before its tables and steps
        t = b.segment(hs)
        for _ in range(t.nsteps):
            U = dp.step(U, t)
        if keep_snaps:
            snaps.append(U.copy())
        while qp < len(inp.quotes) and inp.quotes[qp].seg == k:
            results.append(sample(U, inp.quotes[qp], inp.j0, inp.wv))
            qp += 1
    return EngineOutput(results=results, field=U, snaps=snaps, builder_err=b.err,
                        datapath_sat=dp.sc.count + (ju.sat if ju else 0), jump_err=ju.err if ju else 0)


# ----------------------------------------------------------------------
# timing of rtl/pde/pde_engine.v (what its CYCLES register reports)
# ----------------------------------------------------------------------
# Clock cycles on the 128 x 64 grid.  A pass streams the 8192 grid points
# once; a Hundsdorfer-Verwer step is four passes, a Douglas step two.  A
# Bates step adds one jump sweep per explicit stage (jump_fixed.sweep_cycles).
CYC_SOLVE = 9157          # payoff load and the v-operator rows (once per solve)
CYC_SEGMENT = 16307       # table builder, once per schedule segment
CYC_STEP_HV = 33167
CYC_STEP_DOUGLAS = 16585
CYC_QUOTE = 75            # sampler, per quote
CYC_JBUILD_EXTRA = 3      # handshake around the jump kernel build
CYC_JBUILD_SEG = 3        # the same around a segment's own kernel build (a law per segment)


def engine_cycles(g: Grid, inp: EngineInput, lnl: int = 0) -> int:
    """Exact cycle count of a solve (checked against the RTL by tb/run_pde_engine.py).
    lnl: log2 of the jump unit's lanes, 0 for a build without it."""
    assert (g.NX, g.NV) == (128, 64), "the timing constants are for the 128 x 64 grid"
    per_seg = lnl > 0 and inp.seg_jump is not None
    bates = lnl > 0 and (inp.jump is not None or per_seg)
    n = CYC_SOLVE
    if bates and not per_seg:
        n += jf.build_cycles(g) + CYC_JBUILD_EXTRA
    qp = 0
    for k, h in enumerate(inp.schedule):
        if per_seg and h.lmd != 0:
            n += jf.build_cycles(g) + CYC_JBUILD_SEG
        step = CYC_STEP_HV if h.hv else CYC_STEP_DOUGLAS
        if bates and h.lmd != 0:
            step += (2 if h.hv else 1) * (jf.sweep_cycles(g, lnl) + 1)
        n += CYC_SEGMENT + h.nsteps * step
        while qp < len(inp.quotes) and inp.quotes[qp].seg == k:
            n += CYC_QUOTE
            qp += 1
    return n


# ----------------------------------------------------------------------
# host-side helpers (float -> register words)
# ----------------------------------------------------------------------
def damping_cap(g: Grid, margin: float = 0.9) -> float:
    """Largest damping step (years) for which the first explicit increment
    stays inside the datapath's range [-2, 2): at the payoff's kink, in the
    top variance row, it is dt * v_max * X with X = l*Dm + r*Dp of the payoff
    - about 1/(4h), so 29 on the wide grid and 139 on the short one."""
    p = np.maximum(1.0 - np.exp(g.x), 0.0)
    X = g.l[1:-1] * (p[:-2] - p[1:-1]) + g.r[1:-1] * (p[2:] - p[1:-1])
    return float(margin * 2.0 / (g.v[-1] * np.abs(X).max()))



def weights_fix(nodes: np.ndarray, x: float) -> Tuple[int, Tuple[int, int, int, int]]:
    i0 = bracket(nodes, x)
    w = lagrange4(nodes[i0:i0 + 4], x)
    q = [int(v) for v in fx.to_fix(w, WF, w=WW, name="interp weight")]
    q[int(np.argmax(np.abs(w)))] += (1 << WF) - sum(q)       # weights sum to exactly one
    return i0, (q[0], q[1], q[2], q[3])


def v_weights(g: Grid, v0: float, dv: float):
    """Window and weight sets for v0 and v0 + dv (same window)."""
    j0 = bracket(g.v, v0)
    sets = []
    for v in (v0, v0 + dv):
        w = lagrange4(g.v[j0:j0 + 4], v)
        q = [int(x) for x in fx.to_fix(w, WF, w=WW, name="v weight")]
        q[int(np.argmax(np.abs(w)))] += (1 << WF) - sum(q)
        sets.append((q[0], q[1], q[2], q[3]))
    return j0, sets


def make_quotes(g: Grid, xs: Sequence[float], seg_of: Sequence[int]) -> Tuple[List[Quote], np.ndarray]:
    """Quotes sorted by segment; also returns the permutation applied."""
    order = np.argsort(np.asarray(seg_of), kind="stable")
    qs = []
    for n in order:
        i0, wx = weights_fix(g.x, float(xs[n]))
        qs.append(Quote(seg=int(seg_of[n]), i0=i0, wx=wx))
    return qs, order


def result_to_float(r: int) -> float:
    return r / float(1 << RF)


if __name__ == "__main__":
    # self-check: engine results vs closed form on a small chain
    import warnings
    warnings.filterwarnings("ignore")
    from heston_cf import put_lewis

    g = Grid()
    pd = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20)
    v0 = 0.36
    days = [7, 28, 91, 182]
    T = np.array(days) / 365.0
    sched = af.schedule_for(T)
    hs = bf.host_schedule(sched)
    xs, segs = [], []
    for k, tau in enumerate(T):
        for m in (-1.0, -0.5, 0.0, 0.5, 1.0):
            xs.append(m * np.sqrt(v0 * tau))
            segs.append(k + 1)                       # segment 0 is the damping segment
    quotes, order = make_quotes(g, xs, segs)
    j0, wv = v_weights(g, v0, 1e-3)
    out = run_engine(g, EngineInput(bf.HostParams.from_model(**pd), hs, quotes, j0, wv))
    worst = 0.0
    for n, r in zip(order, out.results):
        tau = T[segs[n] - 1]
        ref = put_lewis(xs[n], tau, v0, **pd)
        worst = max(worst, abs(result_to_float(r[0]) - ref))
    print(f"{len(quotes)} quotes over {len(T)} expiries: max |engine - closed form| = {worst:.2e}, "
          f"builder err {out.builder_err}, datapath saturations {out.datapath_sat}")
    assert worst < 1e-4 and not out.builder_err and not out.datapath_sat, "engine model self-check failed"
