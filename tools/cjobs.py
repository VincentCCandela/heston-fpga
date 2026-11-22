"""The C versions of tools/jitter.py's jobs (tools/cjobs.c): build, set up, check against the float64 models, time.

    lib = cjobs.load()                      # compiles build/libcjobs.so when tools/cjobs.c is newer
    job = cjobs.make("bates", "heston")      # the job with the inputs tools/jitter.py gives its numpy version
    print(cjobs.check(job))                  # the C job against its float64 model
    s = cjobs.series(job, budget=30.0)       # warm-up and timed runs, all in C

The host's share of a job - the chain, the grid, the schedule, the rough Bergomi scheme's coefficients, the
quotes' interpolation weights - is made here in Python, once, as the host makes it for the engines.  Each build's
jobs need that build's models on the path (tools/jitter.py use_build).
"""
from __future__ import annotations

import ctypes as ct
import math
import os
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(HERE, "cjobs.c")
LIB = os.path.join(ROOT, "build", "libcjobs.so")
CFLAGS = ["-O3", "-march=native", "-ffast-math", "-fno-finite-math-only", "-fPIC", "-shared"]
CHAIN_SHORT = os.path.join(ROOT, "host", "data", "deribit_btc_options_2026-10-06_short.csv")
LSV_SURFACE = "surface_btc_2026-10-11.json"
KIND = {"pf": 0, "adi": 1, "rb": 2, "lsv": 3}

_lib = None
D = np.float64
P_D, P_I, P_I64, P_U64, P_I32 = (ct.POINTER(ct.c_double), ct.POINTER(ct.c_int), ct.POINTER(ct.c_int64),
                                 ct.POINTER(ct.c_uint64), ct.POINTER(ct.c_int32))


def build(force: bool = False) -> str:
    if force or not os.path.exists(LIB) or os.path.getmtime(LIB) < os.path.getmtime(SRC):
        os.makedirs(os.path.dirname(LIB), exist_ok=True)
        subprocess.run(["cc"] + CFLAGS + ["-o", LIB, SRC, "-lm"], check=True)
    return LIB


def load():
    global _lib
    if _lib is not None:
        return _lib
    lib = ct.CDLL(build())
    vp = ct.c_void_p
    sig = {
        "cj_normals": (None, [ct.c_uint64, ct.c_int64, P_D]),
        "cj_pf_new": (vp, [ct.c_int] + [ct.c_double] * 7 + [ct.c_uint64, ct.c_uint64, ct.c_double]),
        "cj_pf_set_h": (None, [vp, P_D]),
        "cj_pf_get_h": (None, [vp, P_D]),
        "cj_pf_step_given": (ct.c_double, [vp, ct.c_double, ct.c_double, P_D]),
        "cj_adi_new": (vp, [ct.c_int, ct.c_int, P_D, ct.c_int, P_D, P_D, P_I, P_I] + [ct.c_double] * 4 +
                       [ct.c_int] + [ct.c_double] * 3 + [ct.c_int, P_I, P_I, P_D, ct.c_int, P_D, ct.c_int]),
        "cj_adi_results": (None, [vp, P_D, P_D]),
        "cj_rb_new": (vp, [ct.c_int] * 5 + [P_I, P_I] + [P_D] * 8 + [ct.c_double, ct.c_double, P_D, P_D,
                                                                     ct.c_uint64]),
        "cj_rb_given": (None, [vp, P_D, P_D, P_D, P_D, P_I64, P_D]),
        "cj_rb_hist": (None, [vp, P_I64, P_D]),
        "cj_lsv_new": (vp, [ct.c_int, ct.c_int, P_D, ct.c_int, P_D, P_D, P_I, P_I, P_I] + [ct.c_double] * 5 +
                       [ct.c_int, ct.c_int, P_D, P_D, P_I, P_D, P_I, P_I, P_I, P_D, P_D]),
        "cj_lsv_results": (None, [vp, P_D, P_D, P_D, P_D]),
        "cj_run": (ct.c_uint64, [ct.c_int, vp]),
        "cj_series": (ct.c_int, [ct.c_int, vp, ct.c_int, ct.c_int] + [ct.c_double] * 4 +
                      [P_I64, P_I64, P_I32, P_I32, P_I64, P_I64, P_I64, P_U64]),
    }
    for name, (res, args) in sig.items():
        f = getattr(lib, name)
        f.restype = res
        f.argtypes = args
    for name in ("cj_pf_free", "cj_adi_free", "cj_rb_free", "cj_lsv_free"):
        getattr(lib, name).argtypes = [vp]
        getattr(lib, name).restype = None
    _lib = lib
    return lib


def _d(a) -> np.ndarray:
    return np.ascontiguousarray(np.asarray(a, dtype=D))


def _i(a) -> np.ndarray:
    return np.ascontiguousarray(np.asarray(a, dtype=np.int32))


def _p(a: np.ndarray, t=P_D):
    return a.ctypes.data_as(t)


@dataclass
class CJob:
    kind: str
    ctx: Any
    label: str
    free: Any
    keep: List[Any] = field(default_factory=list)     # arrays the context was made from (and the check's inputs)
    info: Dict[str, Any] = field(default_factory=dict)

    def run(self) -> int:
        return load().cj_run(KIND[self.kind], self.ctx)

    def close(self):
        if self.ctx:
            self.free(self.ctx)
            self.ctx = None


# ----------------------------------------------------------------------------------------------------
# the jobs, with tools/jitter.py's inputs
# ----------------------------------------------------------------------------------------------------
PF_PAR = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
PDE_SET = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20, v0=0.36)
PDE_JUMPS = dict(lam=6.4, mu_j=-0.013, delta=0.086)
RB_PAR = dict(H=0.1, eta=2.5, rho=-0.6)


def make_pf(build_name: str) -> CJob:
    from hestonfpga import bars
    lib = load()
    n = 2048 if build_name == "bates" else 4096
    dt = 0.3 / bars.YEAR_SECONDS
    ctx = lib.cj_pf_new(n, PF_PAR["kappa"], PF_PAR["theta"], PF_PAR["sigma"], PF_PAR["rho"], dt, 0.4, 0.35,
                        0x51CADA5, 4, 0.6 * math.sqrt(dt))
    return CJob("pf", ctx, f"one particle-filter observation ({n} particles)", lib.cj_pf_free,
                info=dict(n=n, dt=dt))


def _pde_setup(jumps: bool):
    """The chain as tools/jitter.py loads it for the board: grid and schedule from the PDE client (on the
    simulator), the quotes' interpolation weights at their places in the solve's frame."""
    from hestonfpga import market, pde, session
    from grid import bracket, lagrange4
    import bates_float as bj
    rows, now = market.read_snapshot(CHAIN_SHORT)
    cs = market.build_calib_set(rows, now, min_days=0.5)
    L, _ = session.connect(None, build="bates")
    cl = pde.PdeClient(L)
    cl.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=100.0 if jumps else 0.0)
    g, sched = cl.g, cl.schedule
    T = np.asarray(cs.expiries, dtype=float)
    ei = np.asarray(cs.expiry_index, dtype=int)
    z = np.asarray(cs.x, dtype=float)
    if jumps:                                       # the moving frame: a quote at (x, T) lives at x - lam kbar T
        jp = bj.Jumps(lam=PDE_JUMPS["lam"], mu=PDE_JUMPS["mu_j"], delta=PDE_JUMPS["delta"])
        z = z - jp.shift(T[ei])
    i0 = np.array([bracket(g.x, zz) for zz in z])
    wx = np.array([lagrange4(g.x[a:a + 4], zz) for a, zz in zip(i0, z)])
    v0 = PDE_SET["v0"]
    j0 = bracket(g.v, v0)
    wv = np.concatenate([lagrange4(g.v[j0:j0 + 4], v0), lagrange4(g.v[j0:j0 + 4], v0 * 1.01)])
    label = (f"one {'Bates' if jumps else 'Heston'} solve of the short-dated sample chain ({len(T)} expiries, "
             f"{sum(s.nsteps for s in sched)} steps, {len(z)} quotes, {g.name} grid)")
    return g, sched, ei + 1, i0, wx, j0, wv, label


def make_adi(jumps: bool, keep: bool = False) -> CJob:
    lib = load()
    g, sched, qseg, i0, wx, j0, wv, label = _pde_setup(jumps)
    grid = _d(np.concatenate([g.x, g.l, g.r, g.gm, g.gp, g.xmid, g.idm, g.idp, g.omega, g.payoff()[:, 0],
                              g.v, g.dvm, g.dvp, g.hm, g.hp]))
    sdt = _d([s.dt for s in sched])
    sth = _d([s.theta for s in sched])
    sn = _i([s.nsteps for s in sched])
    shv = _i([s.mode == "hv" for s in sched])
    qs, qi, qw, wvv = _i(qseg), _i(i0), _d(wx), _d(wv)
    s = PDE_SET
    jm = PDE_JUMPS
    ctx = lib.cj_adi_new(g.NX, g.NV, _p(grid), len(sched), _p(sdt), _p(sth), _p(sn, P_I), _p(shv, P_I), s["kappa"],
                         s["theta"], s["sigma"], s["rho"], int(jumps), jm["lam"], jm["mu_j"], jm["delta"], len(qs),
                         _p(qs, P_I), _p(qi, P_I), _p(qw), int(j0), _p(wvv), int(keep))
    return CJob("adi", ctx, label, lib.cj_adi_free, keep=[grid, sdt, sth, sn, shv, qs, qi, qw, wvv],
                info=dict(g=g, sched=sched, jumps=jumps, nq=len(qs), qseg=qseg, i0=i0, wx=wx, j0=j0, wv=wv))


def make_rb() -> CJob:
    from rbfpga import calib, chain, client
    import rb_fixed as rf
    import rb_float as rfl
    from kernel import leverage_beta, make_schedule, scheme_coefs, scheme_variance
    lib = load()
    rows, now = chain.read_snapshot(CHAIN_SHORT)
    q = chain.build_quotes(rows, now)
    xi0 = calib.bootstrap_xi0(q)
    cfg = rf.RbConfig()
    sch = make_schedule(q.expiries, per_expiry=32, min_steps=max(cfg.P, 4))
    p = rfl.RbParams(xi0=xi0, **RB_PAR)
    co = scheme_coefs(sch, p.H, cfg.NF, lg=p.lg)
    varY = scheme_variance(sch, co.c1, co.c2, co.d, co.a)
    vh = rfl.xi0_cells(sch, p.xi0) * sch.step_h
    mb = 1.0 * p.rho * leverage_beta(sch.step_h, p.H, p.eta)
    nrm = 1.0 / np.sqrt(1.0 + 2.0 * mb * mb)
    plan = client.plan_hist(sch, xi0, q.k, q.ei)
    x0 = _d([x for _, x in plan])
    wid = _d([2.0 ** -sh for sh, _ in plan])
    npaths = -(-(1 << 14) // cfg.batch) * cfg.batch
    arrs = [_i(sch.step_seg), _i(sch.step_end), _d(co.c1), _d(co.c2), _d(co.d), _d(co.a), _d(vh), _d(varY),
            _d(mb), _d(nrm), x0, wid]
    ctx = lib.cj_rb_new(npaths, sch.nstep, sch.nseg, cfg.NF, rf.NB, _p(arrs[0], P_I), _p(arrs[1], P_I),
                        *[_p(a) for a in arrs[2:10]], p.eta, p.rho, _p(x0), _p(wid), 0x5EED1234)
    label = (f"one rough Bergomi calibration solve of the short-dated sample chain ({sch.nseg} expiries, "
             f"{sch.nstep} steps, {npaths} paths, {len(q.k)} quotes)")
    return CJob("rb", ctx, label, lib.cj_rb_free, keep=arrs,
                info=dict(sch=sch, p=p, coefs=co, npaths=npaths, x0=x0, wid=wid, nf=cfg.NF, nb=rf.NB))


def _pieces(smile, lo: float, hi: float) -> np.ndarray:
    """smiles.Smile.pieces with each interval's right knot: rows (t_left, t_right, s0, s1, s2, s3)."""
    import smiles as sm
    t = smile.knots
    j = [k for k in range(len(t) - 1) if t[k + 1] > t[k] and t[k + 1] > lo and t[k] <= hi]
    if not j:
        return np.zeros((0, 6))
    x0 = t[j]
    d = [sm._bspline(smile._tp, smile._c, x0, nu) for nu in range(4)]
    return np.stack([x0, t[np.array(j) + 1], d[0], d[1], d[2] / 2.0, d[3] / 6.0], axis=1)


def make_lsv(which: str) -> CJob:
    import lsv_fixed as fx  # noqa: F401  (the LSV model path)
    import lsv_float as lf
    import smiles
    from grid import bracket, lagrange4
    from lsvfpga.chain import quotes_of
    lib = load()
    surf = smiles.load(os.path.join(ROOT, "lsv", "data", LSV_SURFACE))
    sv = lf.SURFACES[LSV_SURFACE]
    mr = [m for m in lf.plan(surf.T, p=sv, surf=surf) if m.name == which][0]
    g = lf.make_grid(mr.profile)
    sub = surf.after(mr.first)
    ks, cs = quotes_of(surf)[:2]
    ne = len(sub.smiles)
    pcs = [_pieces(s, g.x[0], g.x[-1]) for s in sub.smiles]
    q_n, q_i0, q_call, q_w = [], [], [], []
    for le in range(ne):
        e = mr.first + le
        if e in mr.expiries:
            for k, c in zip(ks[e], cs[e]):
                a = bracket(g.x, k)
                q_i0.append(a)
                q_call.append(int(c))
                q_w.append(lagrange4(g.x[a:a + 4], k))
            q_n.append(len(ks[e]))
        else:
            q_n.append(0)
    seg_price = [-1] + [le if (mr.first + le) in mr.expiries else -1 for le in range(len(mr.sched) - 1)]
    grid = _d(np.concatenate([g.x, g.l, g.r, g.gm, g.gp, g.v, g.dvm, g.dvp, g.hm, g.hp]))
    arrs = dict(grid=grid, sdt=_d([s.dt for s in mr.sched]), sth=_d([s.theta for s in mr.sched]),
                sn=_i([s.nsteps for s in mr.sched]), shv=_i([s.mode == "hv" for s in mr.sched]), sp=_i(seg_price),
                T=_d(sub.T), svi=_d(np.concatenate([s.svi for s in sub.smiles])), pc_n=_i([len(p) for p in pcs]),
                pc=_d(np.concatenate(pcs) if pcs else np.zeros((0, 6))), q_n=_i(q_n), q_i0=_i(q_i0),
                q_call=_i(q_call), q_w=_d(np.array(q_w) if q_w else np.zeros((0, 4))),
                m0=_d(lf.initial_masses(g, sv.v0)))
    a = arrs
    ctx = lib.cj_lsv_new(g.NX, g.NV, _p(a["grid"]), len(mr.sched), _p(a["sdt"]), _p(a["sth"]), _p(a["sn"], P_I),
                         _p(a["shv"], P_I), _p(a["sp"], P_I), sv.kappa, sv.theta, sv.xi, sv.rho, lf.EPS_ROW,
                         int(mr.extrapolate), ne, _p(a["T"]), _p(a["svi"]), _p(a["pc_n"], P_I), _p(a["pc"]),
                         _p(a["q_n"], P_I), _p(a["q_i0"], P_I), _p(a["q_call"], P_I), _p(a["q_w"]), _p(a["m0"]))
    nq = int(sum(q_n))
    label = (f"the {which} LSV march of BTC 11 Oct ({sum(s.nsteps for s in mr.sched)} steps, {len(mr.expiries)} "
             f"expiries, {nq} quotes, {mr.profile} grid)")
    return CJob("lsv", ctx, label, lib.cj_lsv_free, keep=list(arrs.values()),
                info=dict(g=g, mr=mr, sv=sv, sub=sub, ks=ks, cs=cs, nq=nq, ne=ne))


def make(build_name: str, job: str) -> CJob:
    if job == "pf":
        return make_pf(build_name)
    if job in ("heston", "bates"):
        return make_adi(job == "bates")
    if job == "rb":
        return make_rb()
    return make_lsv(job)


# ----------------------------------------------------------------------------------------------------
# checks: each C job against its float64 model
# ----------------------------------------------------------------------------------------------------
def check_normals(n: int = 4_000_000) -> dict:
    lib = load()
    z = np.empty(n)
    lib.cj_normals(12345, n, _p(z))
    from math import erf, sqrt
    tails = {t: float(np.mean(np.abs(z) > t)) for t in (1.0, 2.0, 3.0, 3.442619855899, 4.0)}
    exact = {t: 1.0 - erf(t / sqrt(2.0)) for t in tails}
    return dict(mean=float(z.mean()), var=float(z.var()), skew=float((z ** 3).mean()), kurt=float((z ** 4).mean()),
                tails={t: (tails[t], exact[t]) for t in tails})


def check_pf(build_name: str = "bates") -> float:
    """One step from the same particles with the same random numbers: max |h_C - h_numpy|."""
    from pf_float import FloatPF
    lib = load()
    job = make_pf(build_name)
    n, dt = job.info["n"], job.info["dt"]
    flt = FloatPF(n, **PF_PAR, seed=2)
    flt.init(0.4, 0.35)
    h0 = flt.h.copy()
    r = 0.6 * math.sqrt(dt) * 1.3
    st = flt.rng.bit_generator.state
    rng = np.random.default_rng()
    rng.bit_generator.state = st
    U1 = rng.random()
    rng.random(n)                                   # the jump branch's draws (no jumps: unused)
    z = rng.standard_normal(n)
    est_np = flt.step(r, dt)
    hc = _d(h0)
    lib.cj_pf_set_h(job.ctx, _p(hc))
    zc = _d(z)
    est_c = lib.cj_pf_step_given(job.ctx, r, U1, _p(zc))
    out = np.empty(n)
    lib.cj_pf_get_h(job.ctx, _p(out))
    job.close()
    return max(float(np.abs(out - flt.h).max()), abs(est_c - est_np))


def check_adi(jumps: bool) -> dict:
    """The whole field after every segment, and the sampled quotes, against adi_float / bates_float."""
    import adi_float as af
    import bates_float as bj
    job = make_adi(jumps, keep=True)
    job.run()
    g, sched, nq = job.info["g"], job.info["sched"], job.info["nq"]
    res = np.empty(2 * nq)
    snap = np.empty(len(sched) * g.NX * g.NV)
    load().cj_adi_results(job.ctx, _p(res), _p(snap))
    snap = snap.reshape(len(sched), g.NX, g.NV)
    s = PDE_SET
    p = af.Params(kappa=s["kappa"], theta=s["theta"], sigma=s["sigma"], rho=s["rho"])
    if jumps:
        jp = bj.Jumps(lam=PDE_JUMPS["lam"], mu=PDE_JUMPS["mu_j"], delta=PDE_JUMPS["delta"])
        ref = bj.solve(g, p, sched, jumps=jp)[1]
    else:
        ref = af.solve(g, p, sched)[1]
    ref = np.array(ref)
    i = job.info
    samp = np.empty(2 * nq)
    for q in range(nq):
        for st in range(2):
            U = ref[i["qseg"][q]]
            samp[2 * q + st] = i["wx"][q] @ U[i["i0"][q]:i["i0"][q] + 4, i["j0"]:i["j0"] + 4] @ i["wv"][4 * st:4 * st + 4]
    job.close()
    return dict(field=float(np.abs(snap - ref).max()), quotes=float(np.abs(res - samp).max()),
                scale=float(np.abs(ref).max()))


def check_rb() -> dict:
    """The paths from the same Gaussians against rb_float.simulate_soe, and the histograms against numpy's."""
    import rb_float as rfl
    job = make_rb()
    i = job.info
    sch, p, npaths, nb = i["sch"], i["p"], i["npaths"], i["nb"]
    rng = np.random.default_rng(7)
    x1, x2, x3 = rfl.gaussians(npaths, sch.nstep, rng, antithetic=True)
    ref = rfl.simulate_soe(sch, p, x1, x2, x3, nf=i["nf"], coefs=i["coefs"])
    t1, t2, t3 = (_d(a.T) for a in (x1, x2, x3))
    xo = np.empty(sch.nseg * npaths)
    cnt = np.empty(sch.nseg * nb, dtype=np.int64)
    s1 = np.empty(sch.nseg * nb)
    load().cj_rb_given(job.ctx, _p(t1), _p(t2), _p(t3), _p(xo), _p(cnt, P_I64), _p(s1))
    xo = xo.reshape(sch.nseg, npaths).T
    cnt = cnt.reshape(sch.nseg, nb)
    bad = 0
    for s in range(sch.nseg):                      # a path exactly on a bin edge may fall either side: count those
        j = np.clip(np.floor((ref[:, s] / math.log(2.0) - i["x0"][s]) / i["wid"][s]).astype(int), 0, nb - 1)
        bad += int(np.abs(np.bincount(j, minlength=nb) - cnt[s]).sum())
    job.close()
    return dict(paths=float(np.abs(xo - ref).max()), hist_moved=bad, paths_total=npaths * sch.nseg)


def check_lsv(which: str) -> dict:
    """The prices of the march against lsv_float.march, and the smiles at the grid against smiles.Slices."""
    import lsv_float as lf
    job = make_lsv(which)
    job.run()
    i = job.info
    g, mr, sv, sub, ks, cs = i["g"], i["mr"], i["sv"], i["sub"], i["ks"], i["cs"]
    pr = np.empty(i["nq"])
    W, W1, W2 = (np.empty(i["ne"] * g.NX) for _ in range(3))
    load().cj_lsv_results(job.ctx, _p(pr), _p(W), _p(W1), _p(W2))
    sl = sub.slices(g.x)
    res = lf.march(g, sv, mr.sched, slices=sl, extrapolate=mr.extrapolate)
    ref = []
    for e in mr.expiries:
        C, P = lf.node_prices(g, res.snaps[e - mr.first])
        ref.append(lf.quote_prices(g, C, P, ks[e], cs[e]))
    ref = np.concatenate(ref)
    job.close()
    sm = max(float(np.abs(W.reshape(i["ne"], -1) - sl.W).max()), float(np.abs(W1.reshape(i["ne"], -1) - sl.W1).max()),
             float(np.abs(W2.reshape(i["ne"], -1) - sl.W2).max()))
    return dict(prices=float(np.abs(pr - ref).max()), price_scale=float(np.abs(ref).max()), smiles=sm)


def check(build_name: str, job: str) -> str:
    """One line: how close the C job comes to its float64 model."""
    if job == "pf":
        return f"one step, every particle: within {check_pf(build_name):.1e} of pf_float"
    if job in ("heston", "bates"):
        r = check_adi(job == "bates")
        return (f"the field after every segment within {r['field']:.1e} (of values up to {r['scale']:.2f}), the "
                f"quotes within {r['quotes']:.1e}, of {'bates_float' if job == 'bates' else 'adi_float'}")
    if job == "rb":
        r = check_rb()
        return (f"from the same Gaussians, every path at every expiry within {r['paths']:.1e} of rb_float; "
                f"histograms: {r['hist_moved']} of {r['paths_total']} entries in another bin")
    r = check_lsv(job)
    return (f"every price within {r['prices']:.1e} (of prices up to {r['price_scale']:.3f}) of lsv_float.march; "
            f"the smiles at the grid within {r['smiles']:.1e} of smiles.Slices")


# ----------------------------------------------------------------------------------------------------
# timing
# ----------------------------------------------------------------------------------------------------
def series(job: CJob, budget: float = 30.0, nmin: int = 20, nmax: int = 200_000, warm: float = 1.0,
           gap_min: float = 0.001, gap_share: float = 0.15) -> dict:
    """Warm-up, then runs until `budget` seconds have passed (at least nmin, at most nmax), all in C."""
    lib = load()
    wall, cpu, niv, nv, mf = (np.zeros(nmax, dtype=np.int64) for _ in range(5))
    c0, c1 = np.zeros(nmax, dtype=np.int32), np.zeros(nmax, dtype=np.int32)
    dig = np.zeros(nmax, dtype=np.uint64)
    n = lib.cj_series(KIND[job.kind], job.ctx, nmin, nmax, budget, warm, gap_min, gap_share, _p(wall, P_I64),
                      _p(cpu, P_I64), _p(c0, P_I32), _p(c1, P_I32), _p(niv, P_I64), _p(nv, P_I64), _p(mf, P_I64),
                      _p(dig, P_U64))
    digests: Dict[str, int] = {}
    for d in dig[:n]:
        if d:
            k = f"{int(d):016x}"
            digests[k] = digests.get(k, 0) + 1
    return dict(wall_ns=wall[:n].tolist(), cpu_ns=cpu[:n].tolist(), cpu0=c0[:n].tolist(), cpu1=c1[:n].tolist(),
                nivcsw=niv[:n].tolist(), nvcsw=nv[:n].tolist(), minflt=mf[:n].tolist(), digests=digests)
