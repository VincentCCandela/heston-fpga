#!/usr/bin/env python3
"""Checks of the host software, all on the bit-accurate simulator of the
FPGA (no board, no network).

    python3 host/selftest.py            # everything, about fourteen minutes
    python3 host/selftest.py --quick    # skips the full calibrations, about six minutes

Both builds of the bitstream are simulated: "heston" (no jump unit, filter
4 x 1024) and "bates" (jump unit, jump-aware filter 2 x 1024).

What this does and does not show: the simulator executes the same integer
models the RTL is verified against word for word, behind the same serial
protocol, so a pass here means the host code is right about the device as
simulated.  It says nothing about the board itself or about the live feeds.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import math
import os
import sys
import tempfile
import time
import warnings

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
warnings.filterwarnings("ignore")

from hestonfpga import bars, calib, feeds, itch, link as lk, market, pde, pf, pricing, session   # noqa: E402

import pf_fixed                                                             # noqa: E402
from heston_cf import implied_vol, put_bates, put_lewis, puts_bates         # noqa: E402
from pf_float import FloatPF, simulate_bates, simulate_heston               # noqa: E402

CHAIN = os.path.join(HERE, "data", "deribit_btc_options_2026-10-04.csv")
CHAIN_SHORT = os.path.join(HERE, "data", "deribit_btc_options_2026-10-06_short.csv")
CHAIN_BTC = os.path.join(HERE, "data", "deribit_btc_options_2026-10-11.csv")      # whole chains
CHAIN_ETH = os.path.join(HERE, "data", "deribit_eth_options_2026-10-11.csv")
CHAIN_ZIGZAG = os.path.join(HERE, "data", "deribit_btc_options_2026-10-12_1717.csv")   # mids zig-zag near the money
BARS = os.path.join(HERE, "data", "deribit_btc_perp_1m_2026-10-04.csv")
results = []


def check(name: str, ok: bool, detail: str = ""):
    results.append(bool(ok))
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


# ----------------------------------------------------------------------
def test_link():
    link, info = session.connect(None)
    check("device identification, Heston build",
          info["id"] == 0x48535431 and (1 << info["lnx"], 1 << info["lnv"]) == (128, 64) and info["grids"] == 2
          and info["jump_lanes"] == 0 and info["pf_p"] == 4 and not info["pf_jumps"], session.describe(info))
    link_b, info_b = session.connect(None, build="bates")
    check("device identification, Bates build",
          info_b["jump_lanes"] == 32 and info_b["pf_p"] == 2 and info_b["pf_jumps"] == 1 and info_b["grids"] == 2,
          session.describe(info_b))
    return link, info, link_b, info_b


def test_pde(link):
    cl = pde.PdeClient(link, grid="wide")
    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    v0 = 0.36
    T = np.array([7, 28, 91, 182]) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for m in (-1.5, -0.75, 0.0, 0.75, 1.5):
            x.append(m * math.sqrt(v0 * tau)); ei.append(k)
    cl.load_chain(T, x, ei)
    p, dp = cl.solve(v0=v0, **par)
    ref = np.array([put_lewis(xx, T[k], v0, **par) for xx, k in zip(x, ei)])
    h = 1e-4
    dref = np.array([(put_lewis(xx, T[k], v0 + h, **par) - put_lewis(xx, T[k], v0 - h, **par)) / (2 * h)
                     for xx, k in zip(x, ei)])
    e, de = np.abs(p - ref).max(), np.abs(dp - dref).max()
    check("PDE solve against the closed form", e < 1e-4 and de < 3e-4 and not cl.clamped,
          f"20 quotes, max price error {e:.1e}, max error of dp/dv0 {de:.1e}, {cl.last_cycles} cycles")
    c = pde.put_to_call(p, x)
    cref = ref + np.exp(x) - 1.0
    check("put-call parity helper", np.abs(c - cref).max() < 1e-4)
    # out-of-range parameters must be reported, not silently wrong
    p2, _ = cl.solve(kappa=0.5, theta=0.3, sigma=5.6, rho=0.9, v0=0.3)
    check("extreme vol-of-vol (sigma = 5.6): no fixed-point clamp, prices sane",
          not cl.clamped and np.all(p2 > -1e-4) and np.all(p2 < 1.0), f"status 0b{cl.last_status:04b}")
    return cl


def vol_points(p, ref, x, tau):
    """Price errors in implied-vol points."""
    iv = np.array([implied_vol(r, xx, t) for r, xx, t in zip(ref, x, tau)])
    sd = iv * np.sqrt(tau)
    vega = np.exp(x) * np.exp(-0.5 * (x / sd + 0.5 * sd) ** 2) / math.sqrt(2 * math.pi) * np.sqrt(tau)
    return np.abs(p - ref) / vega * 100.0


def short_chain(v0, days=(0.5, 1, 2, 3, 7)):
    T = np.array(days) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for m in (-2.0, -1.0, 0.0, 1.0, 2.0):
            x.append(m * math.sqrt(v0 * tau)); ei.append(k)
    return T, np.array(x), np.array(ei)


def test_grids_and_bates(link, link_b):
    """The short grid, the Bates engine, and the promises around them."""
    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    jp = dict(lam=10.0, mu_j=-0.03, delta=0.06)
    v0 = 0.25
    T, x, ei = short_chain(v0)
    ch = pde.PdeClient(link)                         # Heston build
    ch.load_chain(T, x, ei)
    ph, _ = ch.solve(v0=v0, **par)
    ref = np.array([put_lewis(xx, T[k], v0, **par) for xx, k in zip(x, ei)])
    eh = vol_points(ph, ref, x, T[ei]).max()
    cw = pde.PdeClient(link, grid="wide")
    cw.load_chain(T, x, ei)
    pw, _ = cw.solve(v0=v0, **par)
    ew = vol_points(pw, ref, x, T[ei]).max()
    check("short-dated chain (12 hours to a week): the short grid is chosen and is accurate",
          ch.g.name == "short" and eh < 0.25 and ew > 3 * eh and not ch.clamped,
          f"worst error {eh:.2f} vol points on the short grid, {ew:.2f} on the wide one")

    cb = pde.PdeClient(link_b)                       # Bates build
    cb.load_chain(T, x, ei, lam_max=20.0)
    pb0, _ = cb.solve(v0=v0, **par)
    cyc0 = cb.last_cycles
    pb, _ = cb.solve(v0=v0, **par, **jp)
    cyc1 = cb.last_cycles
    refb = np.array([put_bates(xx, T[k], v0, **par, **jp) for xx, k in zip(x, ei)])
    eb = vol_points(pb, refb, x, T[ei]).max()
    check("Bates solve against the closed form", eb < 0.25 and not cb.clamped,
          f"25 quotes, worst error {eb:.2f} vol points, {cyc1} cycles ({cyc1 / cyc0:.2f} x a Heston solve)")
    pb1, _ = cb.solve(v0=v0, **par)                  # Heston again, after a Bates solve
    check("Heston on the Bates build is the Heston build, bit for bit, before and after a Bates solve",
          np.array_equal(pb0, ph) and np.array_equal(pb1, ph) and cyc0 == ch.last_cycles and cb.last_cycles == cyc0,
          f"{len(ph)} prices and the cycle count ({cyc0}) identical")
    errs = []
    cl = pde.PdeClient(link_b)                       # a chain out to half a year, for the last case
    Tl = np.array([7, 30, 91, 182]) / 365.0
    xl, el = [0.0, -0.1, 0.1] * 4, [0, 0, 0, 1, 1, 1, 2, 2, 2, 3, 3, 3]
    cl.load_chain(Tl, xl, el, lam_max=100.0)
    before, _ = cl.solve(v0=v0, **par, **jp)
    for what, fn in (("Bates on the Heston build", lambda: ch.solve(v0=v0, **par, **jp)),
                     ("lam above lam_max", lambda: cb.solve(v0=v0, **par, lam=25.0, mu_j=-0.03, delta=0.06)),
                     ("delta out of range", lambda: cb.solve(v0=v0, **par, lam=5.0, mu_j=0.0, delta=0.001)),
                     ("lam_max on the Heston build", lambda: ch.load_chain(T, x, ei, lam_max=5.0)),
                     ("an expiry of ten minutes", lambda: ch.load_chain([10.0 / 525600.0], [0.0], [0])),
                     ("jumps whose drift carries the last expiry across the grid",
                      lambda: cl.solve(v0=v0, **par, lam=60.0, mu_j=0.2, delta=0.1))):
        try:
            fn()
            errs.append(what)
        except ValueError:
            pass
    ch.load_chain(T, x, ei)
    after, _ = cl.solve(v0=v0, **par, **jp)
    check("requests the device cannot serve are refused with an explanation, and leave it as it was",
          not errs and np.array_equal(before, after),
          "six cases" if not errs else "accepted: " + ", ".join(errs))


def synthetic_set(par, T_days, n_per=7):
    T = np.array(T_days) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        sd = math.sqrt(max(par["v0"], par["theta"]) * tau)
        for m in np.linspace(-1.6, 1.6, n_per):
            x.append(m * sd); ei.append(k)
    x = np.array(x); ei = np.array(ei)
    p = np.array([put_lewis(xx, T[k], par["v0"], par["kappa"], par["theta"], par["sigma"], par["rho"])
                  for xx, k in zip(x, ei)])
    iv = np.array([implied_vol(pp, xx, T[k]) for pp, xx, k in zip(p, x, ei)])
    s = iv * np.sqrt(T[ei])
    vega = np.exp(x) * np.exp(-0.5 * (x / s + 0.5 * s) ** 2) / math.sqrt(2 * math.pi) * np.sqrt(T[ei])
    return market.CalibSet([f"q{n}" for n in range(len(x))], T, ei, x, p, vega, iv, np.full(len(x), np.nan))


def test_calibration_synthetic(link, quick):
    true = dict(kappa=4.0, theta=0.30, sigma=1.8, rho=-0.25, v0=0.20)
    cs = synthetic_set(true, [7, 21, 49, 91, 182] if not quick else [14, 49, 182], 7 if not quick else 5)
    start = dict(kappa=2.0, theta=0.40, sigma=1.2, rho=-0.05, v0=0.30)
    cl = pde.PdeClient(link)
    res = calib.calibrate(cl, cs, start, max_solves=12 if quick else None)
    if quick:
        check("calibration, twelve solves on synthetic quotes", res.rmse_vol < 0.5 * res.history[0],
              f"rms {res.history[0] * 100:.2f} -> {res.rmse_vol * 100:.2f} vol points in {res.solves} solves")
        return
    err = {n: res.params[n] - true[n] for n in calib.NAMES}
    ok = (res.rmse_vol < 5e-4 and abs(err["v0"]) < 0.004 and abs(err["theta"]) < 0.01 and abs(err["rho"]) < 0.02
          and abs(err["sigma"]) < 0.08 and abs(err["kappa"]) < 0.4 and res.clamped == 0)
    check("calibration recovers known parameters from synthetic quotes", ok,
          f"{len(cs)} quotes, {res.iterations} Jacobians, {res.solves} solves, residual rms {res.rmse_vol * 100:.3f} "
          f"vol points; errors " + " ".join(f"{n} {err[n]:+.4f}" for n in calib.NAMES))


def bates_set(true, T_days, n_per=9, noise=0.0, seed=1):
    """Synthetic Bates quotes at -2 .. 2 standard deviations, optionally with noise (vol units)."""
    rng = np.random.default_rng(seed)
    T = np.array(T_days) / 365.0
    x, ei, p, vg, ivs = [], [], [], [], []
    for k, tau in enumerate(T):
        atm = implied_vol(float(puts_bates([0.0], tau, **true)[0]), 0.0, tau)
        xs = np.linspace(-2.0, 2.0, n_per) * atm * math.sqrt(tau)
        ps = puts_bates(xs, tau, **true)
        for xx, pp in zip(xs, ps):
            iv = implied_vol(float(pp), xx, tau)
            sd = iv * math.sqrt(tau)
            vega = math.exp(xx) * math.exp(-0.5 * (xx / sd + 0.5 * sd) ** 2) / math.sqrt(2 * math.pi) * math.sqrt(tau)
            x.append(xx); ei.append(k); p.append(pp + noise * vega * rng.standard_normal()); vg.append(vega); ivs.append(iv)
    n = len(x)
    return market.CalibSet([f"q{k}" for k in range(n)], T, np.array(ei), np.array(x), np.array(p), np.array(vg),
                           np.array(ivs), np.full(n, np.nan))


def test_calibration_bates(link_b, quick):
    """The search (seeds, basins) with the closed-form pricer, where it costs
    seconds; the engine in the loop from a nearby start, where it costs a minute."""
    true = dict(v0=0.20, kappa=4.0, theta=0.30, sigma=1.2, rho=-0.25, lam=12.0, mu_j=-0.04, delta=0.07)
    cs = bates_set(true, [1, 2, 3, 5, 7, 14, 30] if not quick else [1, 3, 7, 30], 9 if not quick else 7, noise=0.0005)
    h, b = calib.calibrate_both(calib.ClosedFormPricer(), cs)
    err = {n: b.params[n] - true[n] for n in ("v0", "sigma", "rho", "lam", "mu_j", "delta")}
    ok = (b.rmse_vol < 0.001 and h.rmse_vol > 10 * b.rmse_vol and abs(err["lam"]) < 1.5 and abs(err["mu_j"]) < 0.005
          and abs(err["delta"]) < 0.005 and abs(err["v0"]) < 0.01 and abs(err["sigma"]) < 0.15)
    check("Bates calibration finds the jumps in synthetic quotes that Heston cannot fit (closed-form pricer)", ok,
          f"{len(cs)} quotes with 0.05 vol-point noise: Heston rms {h.rmse_vol * 100:.2f}, Bates rms "
          f"{b.rmse_vol * 100:.3f} vol points in {b.solves} solves; errors " + " ".join(f"{n} {e:+.4f}" for n, e in err.items()))
    # a Heston world: Bates must not do worse, and must not conjure jumps that matter
    trueh = dict(true, lam=0.0)
    csh = bates_set(trueh, [2, 7, 30, 91], 7, noise=0.0005)
    hh, bh = calib.calibrate_both(calib.ClosedFormPricer(), csh, max_solves=120)
    jv = bh.params["lam"] * (bh.params["mu_j"] ** 2 + bh.params["delta"] ** 2)       # variance rate of the jumps
    check("Bates calibration on Heston-generated quotes adds nothing that matters", bh.rmse_vol <= hh.rmse_vol * 1.02
          and jv < 0.1 * true["v0"], f"rms {hh.rmse_vol * 100:.3f} (Heston) and {bh.rmse_vol * 100:.3f} (Bates) "
          f"vol points; jump variance rate {jv:.4f} against v0 {true['v0']}")
    # a pricer that refuses part of the search box, as the engine does for a long chain: the true
    # jumps drift the last expiry by 0.45 of the 0.5 the engine allows, so the search runs into the limit
    class Limited(calib.ClosedFormPricer):
        def solve(self, kappa, theta, sigma, rho, v0, lam=0.0, mu_j=0.0, delta=0.1, dv_rel=1e-3):
            if abs(lam * math.expm1(mu_j + 0.5 * delta * delta)) * self.T[-1] > pde.SHIFT_MAX:
                raise ValueError("lam*kbar*T too large")
            return super().solve(kappa, theta, sigma, rho, v0, lam, mu_j, delta, dv_rel)

    truel = dict(v0=0.20, kappa=4.0, theta=0.30, sigma=1.2, rho=-0.25, lam=8.0, mu_j=-0.12, delta=0.05)
    csl = bates_set(truel, [7, 30, 91, 182], 7, noise=0.0005)
    lim = calib.calibrate(Limited(), csl, model="bates")
    errl = {n: lim.params[n] - truel[n] for n in ("lam", "mu_j", "delta")}
    drift = abs(lim.params["lam"] * math.expm1(lim.params["mu_j"] + 0.5 * lim.params["delta"] ** 2)) * csl.expiries[-1]
    check("Bates calibration steps around parameter sets the pricer refuses", lim.refused > 0 and lim.rmse_vol < 0.001
          and abs(errl["lam"]) < 1.5 and abs(errl["mu_j"]) < 0.02 and abs(errl["delta"]) < 0.02 and drift <= pde.SHIFT_MAX,
          f"{lim.refused} trial points refused on the way, {lim.solves} priced; fit rms {lim.rmse_vol * 100:.3f} vol "
          f"points; errors " + " ".join(f"{n} {e:+.4f}" for n, e in errl.items()))
    # the engine in the loop
    cl = pde.PdeClient(link_b)
    start = dict(v0=0.22, kappa=3.5, theta=0.32, sigma=1.3, rho=-0.2, lam=9.0, mu_j=-0.03, delta=0.06)
    res = calib.calibrate(cl, cs, start, model="bates", max_solves=16 if quick else 120)
    if quick:
        check("Bates calibration with the engine, sixteen solves", res.rmse_vol < 0.7 * res.history[0] and not res.clamped,
              f"rms {res.history[0] * 100:.2f} -> {res.rmse_vol * 100:.2f} vol points in {res.solves} solves on the "
              f"{cl.g.name} grid")
        return
    d = {n: res.params[n] - b.params[n] for n in ("v0", "sigma", "lam", "mu_j", "delta")}
    check("Bates calibration with the engine agrees with the closed-form calibration",
          res.rmse_vol < 0.002 and abs(d["lam"]) < 1.0 and abs(d["mu_j"]) < 0.004 and abs(d["delta"]) < 0.004
          and abs(d["v0"]) < 0.006 and res.clamped == 0,
          f"{res.solves} solves on the {cl.g.name} grid, rms {res.rmse_vol * 100:.3f} vol points; engine minus closed "
          f"form: " + " ".join(f"{n} {e:+.4f}" for n, e in d.items()))


def test_otm_and_clock(link_b, quick):
    """Calls above the forward from the mirrored solve; the business-time clock."""
    # a chain out to a year with far wings, at parameters like a BTC fit's (vol-of-vol at its bound, many
    # small jumps): the put solve's parity calls lose vol points far above the forward
    par = dict(kappa=8.5, theta=0.149, sigma=5.5, rho=-0.24, v0=0.045, lam=100.0, mu_j=0.0008, delta=0.025)
    T = np.array([1, 7, 49, 168, 350]) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for z in (-2.5, -1.8, -1.0, -0.3, 0.3, 1.0, 1.8, 2.5):
            x.append(-z * 0.38 * math.sqrt(tau)); ei.append(k)            # z: standard deviations above F
    x, ei = np.array(x), np.array(ei)
    cf = calib.ClosedFormPricer()
    cf.load_chain(T, x, ei)
    pc, dc = cf.solve(**par)
    worst = {}
    for otm in (False, True):
        cl = pde.PdeClient(link_b, otm=otm)
        cl.load_chain(T, x, ei, lam_max=100.0)
        pe, de = cl.solve(**par)
        worst[otm] = (vol_points(pe, pc, x, T[ei]).max(), np.abs(de - dc).max() / np.abs(dc).max(), cl.last_cycles)
    check("calls far above the forward from the mirrored solve (put-call symmetry)",
          worst[True][0] < 0.3 and worst[False][0] > 3 * worst[True][0] and worst[True][1] < 0.02
          and worst[True][2] == 2 * worst[False][2],
          f"worst error against the closed form {worst[False][0]:.2f} vol points by parity, {worst[True][0]:.2f} "
          f"from the mirrored solve, at twice the engine time; d/dv0 within {worst[True][1] * 100:.1f} %")

    # the clock: the engine at business times = the closed form there; the clock's Jacobian column from
    # one solve against a finite difference per speed; a fit that recovers a known clock
    hp = dict(kappa=3.0, theta=0.30, sigma=1.5, rho=-0.3, v0=0.12)
    Tc = np.array([1, 2, 3, 7, 14, 30]) / 365.0
    speeds = np.array([1.0, 0.3, 0.6, 1.2, 0.9])
    B = calib.clock_from_speeds(Tc, speeds)
    xc, ec = [], []
    for k, tau in enumerate(Tc):
        for z in (-1.5, -0.5, 0.0, 0.5, 1.5):
            xc.append(-z * 0.35 * math.sqrt(tau)); ec.append(k)
    xc, ec = np.array(xc), np.array(ec)
    cf.load_chain(Tc, xc, ec)
    cl = pde.PdeClient(link_b, otm=True)
    cl.load_chain(Tc, xc, ec, clock=True)
    pe, _ = cl.solve(**hp, clock=B)
    pc, _ = cf.solve(**hp, clock=B)
    ec_err = vol_points(pe, pc, xc, Tc[ec]).max()
    cal_err = vol_points(cl.solve(**hp)[0], cf.solve(**hp)[0], xc, Tc[ec]).max()
    eps = calib.CLOCK_BUMP
    drdB = (cf.solve(**hp, clock=B * (1 + eps))[0] - pc) / (eps * B[ec])
    dT = np.diff(np.concatenate([[0.0], Tc]))
    J1 = drdB[:, None] * dT[None, :len(speeds)] * (np.arange(len(speeds))[None, :] <= ec[:, None])
    J2 = np.zeros_like(J1)
    for j in range(len(speeds)):
        a = speeds.copy()
        a[j] *= 1.0 + eps
        J2[:, j] = (cf.solve(**hp, clock=calib.clock_from_speeds(Tc, a))[0] - pc) / (eps * speeds[j])
    jerr = np.abs(J1 - J2).max() / np.abs(J2).max()
    cs = market.CalibSet([f"q{n}" for n in range(len(xc))], Tc, ec, xc, pc,
                         np.exp(xc) * np.sqrt(Tc[ec]) * 0.3, np.full(len(xc), 0.35), np.full(len(xc), np.nan))
    res = calib.calibrate(calib.ClosedFormPricer(), cs, dict(kappa=2.0, theta=0.35, sigma=1.2, rho=-0.1, v0=0.15),
                          clock=True, max_solves=600)
    serr = np.abs(res.speeds - speeds).max()
    check("a business-time clock: the engine against the closed form, the clock's Jacobian, a known clock recovered",
          ec_err < 0.5 and jerr < 0.05 and serr < 0.01 and res.rmse_vol < 1e-4,
          f"worst engine error {ec_err:.2f} vol points with the clock ({cal_err:.2f} on the calendar); one-solve "
          f"Jacobian within {jerr * 100:.1f} % of a solve per speed; fit: speeds within {serr:.4f}, rms "
          f"{res.rmse_vol * 100:.4f} vol points in {res.solves} solves")

    # refusals leave the device as it was; a chain thinned to the quote table keeps every expiry
    before, _ = cl.solve(**hp, clock=B)
    errs = []
    for what, fn in (("a clock too fast for the damping steps", lambda: cl.solve(**hp, clock=B * 20.0)),
                     ("a clock that runs backwards", lambda: cl.solve(**hp, clock=B[::-1])),
                     ("a clock of the wrong length", lambda: cl.solve(**hp, clock=B[:-1]))):
        try:
            fn()
            errs.append(what)
        except ValueError:
            pass
    after, _ = cl.solve(**hp, clock=B)
    now = dt.datetime(2026, 10, 9, 7, 0, tzinfo=dt.timezone.utc)
    rows = []
    for d in range(12):
        exp = now.replace(hour=8) + dt.timedelta(days=1 + 9 * d)
        tau = (exp - now).total_seconds() / market.YEAR_SECONDS
        for m in np.linspace(-1.5, 1.5, 41):
            K = round(80000.0 * math.exp(m * 0.4 * math.sqrt(tau)))
            call = K >= 80000.0
            mark = market.black_btc(80000.0, K, tau, 0.4, call)
            rows.append(market.OptionRow(f"BTC-{exp:%d%b%y}-{K}-{'C' if call else 'P'}".upper(), exp, float(K), call,
                                         80000.0, mark, None, None, 0.4, 0.0))
    big = market.build_calib_set(rows, now, min_days=0.5)
    per = np.bincount(big.expiry_index)
    check("refused clocks leave the device as it was; a chain thinned to 256 quotes keeps every expiry",
          not errs and np.array_equal(before, after) and len(big) <= 256 and len(per) == 12 and per.min() >= 20,
          ("three refusals" if not errs else "accepted: " + ", ".join(errs)) +
          f"; {len(rows)} rows -> {len(big)} quotes in {len(per)} expiries ({per.min()} to {per.max()} each)")


def test_jump_terms(link_b, quick):
    """A jump term structure: an intensity per expiry interval (one law), a law per interval
    (MODE bit 2), against the closed form; the device's state across kinds of solve; a fit."""
    hp = dict(kappa=3.0, theta=0.20, sigma=1.5, rho=-0.3, v0=0.12)
    T = np.array([1, 3, 7, 21, 63, 182]) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for z in (-2.0, -1.0, -0.3, 0.3, 1.0, 2.0):
            x.append(-z * 0.4 * math.sqrt(tau)); ei.append(k)
    x, ei = np.array(x), np.array(ei)
    lam = np.array([60.0, 4.0, 0.0, 20.0, 1.5, 8.0])
    mu = np.array([0.01, -0.12, 0.0, -0.02, -0.08, 0.02])
    de = np.array([0.03, 0.15, 0.1, 0.05, 0.25, 0.04])
    B = calib.clock_from_speeds(T, [0.8, 0.5, 1.2, 0.9, 1.1])
    cf = calib.ClosedFormPricer()
    cf.load_chain(T, x, ei)
    cl = pde.PdeClient(link_b, otm=True)
    cl.load_chain(T, x, ei, lam_max=100.0, clock=True)
    worst, same = {}, True
    for what, (l_, m_, d_) in (("law", (lam, mu, de)), ("intensity", (lam, -0.02, 0.05))):
        pe, _ = cl.solve(**hp, lam=l_, mu_j=m_, delta=d_, clock=B)
        pc, _ = cf.solve(**hp, lam=l_, mu_j=np.broadcast_to(m_, len(T)), delta=np.broadcast_to(d_, len(T)), clock=B)
        worst[what] = vol_points(pe, pc, x, T[ei]).max()
        cl.solve(**hp, lam=30.0, mu_j=-0.01, delta=0.04, clock=B)        # one law, then Heston, then again
        cl.solve(**hp, clock=B)
        again, _ = cl.solve(**hp, lam=l_, mu_j=m_, delta=d_, clock=B)
        same &= np.array_equal(again, pe)
    errs = []
    for why, kw in (("a frame drift beyond the engine", dict(lam=np.full(len(T), 100.0), mu_j=np.full(len(T), 0.3),
                                                              delta=np.full(len(T), 0.1))),
                    ("a law per interval on one interval too many", dict(lam=np.ones(len(T) + 1), mu_j=0.0, delta=0.1))):
        try:
            cl.solve(**hp, clock=B, **kw)
            errs.append(why)
        except ValueError:
            pass
    after, _ = cl.solve(**hp, lam=lam, mu_j=-0.02, delta=0.05, clock=B)
    ok = worst["law"] < 0.3 and worst["intensity"] < 0.3 and same and not errs and cl.seg_laws
    check("a jump term structure: a law or an intensity per expiry interval, against the closed form", ok,
          f"worst error {worst['law']:.2f} vol points with a law per interval, {worst['intensity']:.2f} with an "
          f"intensity per interval; the same prices after one-law and Heston solves: {same}; "
          + ("refusals: both" if not errs else "accepted: " + ", ".join(errs)))
    # a fit that recovers a known term structure (closed form: seconds)
    cs = market.CalibSet([f"q{n}" for n in range(len(x))], T, ei, x,
                         cf.solve(**hp, lam=lam, mu_j=np.full(len(T), -0.02), delta=np.full(len(T), 0.05))[0],
                         np.exp(x) * np.sqrt(T[ei]) * 0.35, np.full(len(x), 0.4), np.full(len(x), np.nan))
    start = dict(hp, lam=10.0, mu_j=-0.01, delta=0.06)
    res = calib.calibrate(calib.ClosedFormPricer(), cs, start, model="bates", jumps="intensity",
                          max_solves=200 if quick else 600)
    err = np.abs(res.params["lam"] - lam)
    ok = res.rmse_vol < 2e-4 and err[lam > 1.0].max() < 0.1 * lam[lam > 1.0].max()
    check("calibration with an intensity per expiry interval (one solve for all of them per Jacobian)", ok,
          f"rms {res.rmse_vol * 100:.4f} vol points in {res.solves} solves; intensities "
          + " ".join(f"{a:.1f}" for a in res.params["lam"]) + " (true " + " ".join(f"{a:g}" for a in lam) + ")")


def test_law_fit(quick):
    """A law per expiry interval on a clock, closed form: the Jacobian the optimiser gets (the frame's
    drift as variables, the clock's columns from one solve) against finite differences; a fit."""
    hp = dict(kappa=3.0, theta=0.20, sigma=1.5, rho=-0.3, v0=0.12)
    T = np.array([1, 3, 7, 21, 63, 182]) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for z in (-2.0, -1.0, -0.3, 0.3, 1.0, 2.0):
            x.append(-z * 0.4 * math.sqrt(tau)); ei.append(k)
    x, ei = np.array(x), np.array(ei)
    lam = np.array([60.0, 4.0, 0.5, 20.0, 1.5, 8.0])
    mu = np.array([0.01, -0.12, 0.0, -0.02, -0.08, 0.02])
    de = np.array([0.03, 0.15, 0.1, 0.05, 0.25, 0.04])
    sp = np.array([0.8, 0.5, 1.2, 0.9, 1.1])
    cf = calib.ClosedFormPricer()
    cf.load_chain(T, x, ei)
    p = cf.solve(**hp, lam=lam, mu_j=mu, delta=de, clock=calib.clock_from_speeds(T, sp))[0]
    cs = market.CalibSet([f"q{n}" for n in range(len(x))], T, ei, x, p, np.exp(x) * np.sqrt(T[ei]) * 0.35,
                         np.full(len(x), 0.4), np.full(len(x), np.nan))
    names = calib.model_names("bates", len(T), "law")
    near = dict(hp, **{f"lam{i}": lam[i] * 1.1 for i in range(len(T))},
                **{f"mu_j{i}": mu[i] + 0.01 for i in range(len(T))},
                **{f"delta{i}": de[i] * 1.05 for i in range(len(T))})
    got = {}

    def capture(fun, y0, jac, bounds, **kw):      # the optimiser's view, without running it
        got.update(fun=fun, jac=jac, y0=y0)
        raise calib._Budget

    saved = calib.least_squares, calib.Box.bumps
    calib.least_squares, calib.Box.bumps = capture, lambda self, par: 1e-6 * (self.hi - self.lo)
    try:
        try:
            calib._run(cf, cs, names, np.concatenate([[near[n] for n in names], sp * 1.05]), 10 ** 6, 1e-6,
                       False, len(T) - 1, 1, calib.SHIFT_ACCURATE)
        except ValueError:                        # stopped before its first point: expected
            pass
        fun, jac, y0 = got["fun"], got["jac"], got["y0"]
        fun(y0)
        J = jac(y0)
        err = []
        for k in range(len(y0)):
            e = np.zeros(len(y0))
            e[k] = 1e-6 * max(abs(y0[k]), 1e-3)
            fd = (fun(y0 + e) - fun(y0 - e)) / (2.0 * e[k])
            err.append(np.abs(J[:, k] - fd).max() / max(np.abs(fd).max(), 1e-12))
    finally:
        calib.least_squares, calib.Box.bumps = saved
    check("a law per interval on a clock: the optimiser's Jacobian against finite differences", max(err) < 0.01,
          f"largest column error {max(err) * 100:.2f} % (drift variables in place of the means, the clock's "
          f"columns from one solve)")
    start = dict(hp, lam=10.0, mu_j=-0.01, delta=0.06)
    res = calib.calibrate(cf, cs, start, model="bates", jumps="law", clock=True, max_solves=300 if quick else 1500)
    drift = np.cumsum(res.params["lam"] * np.expm1(res.params["mu_j"] + 0.5 * res.params["delta"] ** 2)
                      * np.diff(np.concatenate([[0.0], res.clock])))
    ok = res.rmse_vol < (0.002 if quick else 0.001) and np.abs(drift).max() <= calib.SHIFT_ACCURATE + 1e-9
    check("calibration with a law per expiry interval and a clock (Broyden-updated laws, drift boxed)", ok,
          f"rms {res.rmse_vol * 100:.4f} vol points in {res.solves} solves, {res.iterations} Jacobians; "
          f"largest frame drift {np.abs(drift).max():.2f}")


def test_chain(link, quick):
    rows, now = market.read_snapshot(CHAIN)
    bad = []
    for r in rows:
        tau = (r.expiry - now).total_seconds() / market.YEAR_SECONDS
        if tau > 0 and abs(market.black_btc(r.forward, r.strike, tau, r.mark_iv, r.is_call) - r.mark) > max(0.03 * r.mark, 2e-4):
            bad.append(r.name)
    cs = market.build_calib_set(rows, now)
    check("real chain: load, self-consistency filter, quote selection",
          len(rows) == 103 and bad == ["BTC-30OCT26-106000-P"] and len(cs) == 43 and len(cs.expiries) == 7
          and now == dt.datetime(2026, 10, 4, 5, 22, 35, 320000, tzinfo=dt.timezone.utc),
          f"{len(rows)} rows, rejected {bad}, {len(cs)} quotes over {len(cs.expiries)} expiries")
    # round trip through the snapshot writer and the REST response parser
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "snap.csv")
        market.save_snapshot(path, rows, now)
        rows2, now2 = market.read_snapshot(path)
    js = dict(jsonrpc="2.0", result=[dict(instrument_name=r.name, underlying_price=r.forward, mark_price=r.mark,
                                          bid_price=r.bid, ask_price=r.ask, mark_iv=r.mark_iv * 100,
                                          open_interest=r.open_interest, creation_timestamp=1791091355320)
                                     for r in rows], usOut=1791091355400000)
    rows3, now3 = feeds.chain_from_response(js)
    same = all(a.name == b.name and abs(a.mark - b.mark) < 1e-12 and a.bid == b.bid for a, b in zip(rows, rows2))
    check("chain snapshot round trip and REST response parser",
          same and now2 == now and now3 == now and len(rows3) == len(rows))

    # the short-dated chain: rows with their own time stamps
    srows, snow = market.read_snapshot(CHAIN_SHORT)
    scs = market.build_calib_set(srows, snow, min_days=0.5)
    ages = [(snow - r.time).total_seconds() for r in srows]
    stale = [market.OptionRow(**{**r.__dict__, "time": r.time - dt.timedelta(hours=1)}) if k % 5 == 0 else r
             for k, r in enumerate(srows)]
    scs2 = market.build_calib_set(stale, snow, min_days=0.5)
    kept = sum(1 for k, r in enumerate(srows) if k % 5 and r.name in scs.names)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "snap.csv")
        market.save_snapshot(path, srows, snow)
        srows2, snow2 = market.read_snapshot(path)
    check("short-dated chain: per-row time stamps, stale rows dropped, round trip",
          len(srows) == 58 and len(scs) == 55 and len(scs.expiries) == 6 and 0.0 <= min(ages) and max(ages) < 300.0
          and abs(scs.expiries[0] * 365 - 0.84) < 0.01 and len(scs2) == kept and snow2 == snow
          and all(a.time == b.time for a, b in zip(srows, srows2)),
          f"{len(srows)} rows quoted within {max(ages):.0f} s -> {len(scs)} quotes over {len(scs.expiries)} expiries "
          f"from {scs.expiries[0] * 365:.2f} to {scs.expiries[-1] * 365:.1f} days; with every fifth row an hour old: {len(scs2)}")
    if quick:
        return
    cl = pde.PdeClient(link, grid="wide")
    res = calib.calibrate(cl, cs)
    cf = calib.ClosedFormPricer()
    cf.load_chain(cs.expiries, cs.x, cs.expiry_index)
    pe, _ = cl.solve(**res.params)
    pc, _ = cf.solve(**res.params)
    d = np.abs(pe - pc) / cs.vega * 100
    check("Heston calibration to the real chain of 4 October (5 to 173 days)",
          res.rmse_vol < 0.02 and res.clamped == 0 and d.max() < 0.3,
          res.summary() + f"; engine against closed form there: worst {d.max():.3f} vol points")
    return scs


def test_short_chain(link_b, scs):
    """The real short-dated chain on the Bates build: both models at the
    closed-form optima (the search itself is exercised in test_calibration_bates)."""
    cf = calib.ClosedFormPricer()
    h, b = calib.calibrate_both(cf, scs)
    cl = pde.PdeClient(link_b)
    cl.load_chain(scs.expiries, scs.x, scs.expiry_index, lam_max=calib.BOX["lam"][1])
    cf.load_chain(scs.expiries, scs.x, scs.expiry_index)
    worst = {}
    fit = {}
    for name, res in (("Heston", h), ("Bates", b)):
        pe, _ = cl.solve(**res.params)
        pc, _ = cf.solve(**res.params)
        worst[name] = float((np.abs(pe - pc) / scs.vega * 100).max())
        fit[name] = float(np.sqrt(np.mean(((pe - scs.p_mkt) / scs.vega) ** 2)) * 100)
    check("real short-dated chain of 6 October (20 hours to 17 days): Bates fits where Heston cannot",
          b.rmse_vol < 0.5 * h.rmse_vol and max(worst.values()) < 0.1 and not cl.clamped and cl.g.name == "short"
          and abs(fit["Bates"] - b.rmse_vol * 100) < 0.05,
          f"{len(scs)} quotes: Heston rms {h.rmse_vol * 100:.2f}, Bates rms {b.rmse_vol * 100:.2f} vol points "
          f"(lam {b.params['lam']:.1f}, mu_j {b.params['mu_j']:+.3f}, delta {b.params['delta']:.3f}); engine against "
          f"closed form at the two optima: worst {worst['Heston']:.3f} and {worst['Bates']:.3f} vol points")


def test_filter(link, info):
    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    dtb = 60.0 / bars.YEAR_SECONDS
    r, v = simulate_heston(600, dtb, 0.30, seed=11, **par)
    cl = pf.PfClient(link)
    cl.set_model(**par)
    cl.init(0.45, spread=0.3, seed=0xA5A5F00D)
    vh, sd = cl.run(r, dtb)
    fl = FloatPF(4096, seed=3, **par)
    fl.init(0.45, 0.3 * 2 * math.log(2))
    vf = np.array([2.0 ** (-2.0 * fl.step(float(x), dtb)) for x in r])
    burn = 100
    e_fix = float(np.sqrt(np.mean((np.log(vh[burn:]) - np.log(v[burn:])) ** 2)))
    e_flt = float(np.sqrt(np.mean((np.log(vf[burn:]) - np.log(v[burn:])) ** 2)))
    per = cl.last_cycles / len(r)
    check("particle filter tracks a simulated Heston path", e_fix < 1.25 * e_flt + 0.02 and cl.degenerate == 0,
          f"600 one-minute returns: rms error of ln v {e_fix:.3f} (float64 reference filter {e_flt:.3f}); "
          f"{per:.0f} cycles = {per / info['clk_hz'] * 1e6:.0f} us per observation")
    # bursts must not matter: the same stream in different burst sizes gives the same answers
    cl2 = pf.PfClient(link, burst=37)
    cl2.set_model(**par)
    cl2.init(0.45, spread=0.3, seed=0xA5A5F00D)
    vh2, _ = cl2.run(r[:200], dtb)
    check("filter output does not depend on the burst size", np.array_equal(vh2, vh[:200]))
    # a jump-aware filter of the same size with jumps off is the same filter
    link_j, _ = session.connect(None, pf_cfg=pf_fixed.PfConfig(P=info["pf_p"], JUMPS=True))
    cl3 = pf.PfClient(link_j)
    cl3.set_model(**par)
    cl3.init(0.45, spread=0.3, seed=0xA5A5F00D)
    vh3, sd3 = cl3.run(r[:200], dtb)
    check("a jump-aware filter with jumps off is the Heston filter, bit for bit",
          cl3.has_jumps and np.array_equal(vh3, vh[:200]) and np.array_equal(sd3, sd[:200]))


def test_filter_jumps(link_b, info_b):
    par = dict(kappa=6.0, theta=0.30, sigma=1.5, rho=-0.3)
    jumps = (5000.0, -0.002, 0.012)                  # a jump every hour and three quarters, 1.2 % typical size
    dtb = 60.0 / bars.YEAR_SECONDS
    n = 1440
    r, v, hit = simulate_bates(n, dtb, 0.25, seed=12, lam=jumps[0], mu=jumps[1], delta=jumps[2], **par)
    after = np.zeros(n, dtype=bool)
    for k in np.flatnonzero(hit):
        after[k + 1:k + 31] = True
    cl = pf.PfClient(link_b)
    est = {}
    for name, jp in (("Heston", None), ("Bates", jumps)):
        cl.set_model(**par, jumps=jp)
        cl.init(0.30, spread=0.25, seed=0x5EED0001)
        est[name], _ = cl.run(r, dtb)
    per = cl.last_cycles / n
    fl = FloatPF(4096, seed=3, jumps=jumps, **par)
    fl.init(0.30, 0.25 * 2 * math.log(2))
    vf = np.array([2.0 ** (-2.0 * fl.step(float(x), dtb)) for x in r])
    burn = 100

    def rms(e, m=None):
        d = (np.log(e) - np.log(v))[burn:]
        return float(np.sqrt(np.mean((d if m is None else d[m[burn:]]) ** 2)))
    eh, eb, ef = rms(est["Heston"]), rms(est["Bates"]), rms(vf)
    ah, ab = rms(est["Heston"], after), rms(est["Bates"], after)
    check("jump-aware filter on a simulated Bates path",
          eb < 0.75 * eh and ab < 0.6 * ah and eb < 1.25 * ef + 0.02 and cl.degenerate == 0,
          f"{n} one-minute returns, {int(hit.sum())} with a jump: rms error of ln v {eb:.3f} with jumps, {eh:.3f} "
          f"without (float64 reference {ef:.3f}); in the half hour after a jump {ab:.3f} against {ah:.3f}; "
          f"{per:.0f} cycles per observation on {info_b['pf_p']} x 1024 particles")
    try:
        pf.PfClient(session.connect(None)[0]).set_model(**par, jumps=jumps)
        refused = False
    except ValueError:
        refused = True
    check("jumps are refused by a filter that does not know them", refused)


def test_ticks():
    tb = bars.TickBuilder(min_dt_s=0.2)
    trades = [(100.00, 10.0), (100.05, 10.1), (100.19, 10.2),     # the first is the reference; two too soon
              (100.20, 10.3),                                     # 0.2 s after the reference: observation 1
              (100.20, 10.4), (100.10, 9.0),                      # same time stamp, out of order: folded in
              (100.90, 10.5),                                     # observation 2
              (5000.0, 11.0),                                     # 82 minutes later: a gap, not an observation
              (5000.5, 11.2), (5000.5, 0.0), (5001.0, 11.1)]      # observations 3 and 4; a zero price is ignored
    got = []
    for t, p in trades:
        got += tb.add(t, p)
    want = [(100.20, math.log(10.3 / 10.0), 0.20), (100.90, math.log(10.5 / 10.3), 0.70),
            (5000.5, math.log(11.2 / 11.0), 0.5), (5001.0, math.log(11.1 / 11.2), 0.5)]
    ok = len(got) == len(want) and all(abs(g[0] - w[0]) < 1e-9 and abs(g[1] - w[1]) < 1e-12
                                       and abs(g[2] * bars.YEAR_SECONDS - w[2]) < 1e-6 for g, w in zip(got, want))
    rng = np.random.default_rng(3)
    ts = np.cumsum(rng.exponential(0.07, 5000))
    px = 100.0 * np.exp(np.cumsum(rng.standard_normal(5000) * 1e-4))
    tb2 = bars.TickBuilder(0.2)
    obs = [o for t, p in zip(ts, px) for o in tb2.add(float(t), float(p))]
    span = sum(o[2] for o in obs) * bars.YEAR_SECONDS
    ok2 = (min(o[2] for o in obs) * bars.YEAR_SECONDS >= 0.2 - 1e-9 and abs(span - (obs[-1][0] - ts[0])) < 1e-6
           and abs(sum(o[1] for o in obs) - math.log(px[list(ts).index(obs[-1][0])] / px[0])) < 1e-9)
    check("tick builder: one observation per trade as it arrives, close trades folded, returns and time add up",
          ok and ok2 and tb.trades == 10, f"{len(got)} observations from {tb.trades} trades in the hand-made case; "
          f"{len(obs)} from 5000 random trades 70 ms apart on average, none closer than 0.2 s")


def test_bars():
    # empty bars are merged; returns telescope; dt adds up
    trades = [(100.2, 10.0), (100.7, 10.1), (101.3, 10.2), (104.9, 10.0), (105.1, 10.3), (107.0, 10.3), (109.5, 10.4)]
    obs = list(bars.trades_to_observations(trades, 1.0))
    tot_r = sum(o[1] for o in obs)
    tot_dt = sum(o[2] for o in obs) * bars.YEAR_SECONDS
    ok = (abs(tot_r - math.log(10.4 / 10.0)) < 1e-12 and abs(tot_dt - (110.0 - 100.2)) < 1e-6
          and [round(o[0]) for o in obs] == [101, 102, 105, 106, 108, 110] and all(o[2] > 0 for o in obs))
    check("bar builder: empty bars merged, returns and time spans add up", ok, f"{len(obs)} observations from 7 trades")
    t, c = feeds.read_bars_csv(BARS)
    to, ro, do = bars.observations_from_bars(t, c, 60.0)
    rv = math.sqrt(sum(x * x for x in ro) / sum(do))
    check("recorded bars: 420 bars, 344 observations after merging flat bars",
          len(t) == 420 and len(ro) == 344 and abs(rv - 0.103) < 0.002 and abs(sum(ro) - math.log(c[-1] / c[0])) < 1e-12,
          f"realised volatility {rv * 100:.1f}% annualised")


def test_parsers():
    utc = dt.timezone.utc
    cb = {"type": "match", "trade_id": 10, "sequence": 50, "maker_order_id": "ac928c66-ca53-498f-9c13-a110027a60e8",
          "taker_order_id": "132fb6ae-456b-4654-b4e0-d681ac05cea1", "time": "2014-11-07T08:19:27.028459Z",
          "product_id": "BTC-USD", "size": "5.23512", "price": "400.23", "side": "sell"}
    kr = {"channel": "trade", "type": "update", "data": [
        {"symbol": "MATIC/USD", "side": "sell", "price": 0.5117, "qty": 40.0, "ord_type": "market",
         "trade_id": 4665906, "timestamp": "2023-09-25T07:49:37.708706Z"}]}
    de = {"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "trades.BTC-PERPETUAL.100ms", "data": [
        {"trade_seq": 30289442, "trade_id": "48079269", "timestamp": 1590484512188, "tick_direction": 2, "price": 8950,
         "mark_price": 8948.9, "instrument_name": "BTC-PERPETUAL", "index_price": 8955.88, "direction": "sell",
         "amount": 10, "contracts": 1}]}}
    bn = {"e": "trade", "E": 1672515782136, "s": "BNBBTC", "t": 12345, "p": "0.001", "q": "100",
          "T": 1672515782136, "m": True, "M": True}
    t_cb = dt.datetime(2014, 11, 7, 8, 19, 27, 28459, tzinfo=utc).timestamp()
    t_kr = dt.datetime(2023, 9, 25, 7, 49, 37, 708706, tzinfo=utc).timestamp()
    a = feeds.parse_coinbase(cb)
    b = feeds.parse_kraken(kr)
    c = feeds.parse_deribit(de)
    d = feeds.parse_binance(bn)
    ok = (len(a) == 1 and abs(a[0][0] - t_cb) < 1e-5 and a[0][1:] == (400.23, 5.23512)
          and len(b) == 1 and abs(b[0][0] - t_kr) < 1e-5 and b[0][1:] == (0.5117, 40.0)
          and c == [(1590484512.188, 8950.0, 10.0)] and d == [(1672515782.136, 0.001, 100.0)])
    # everything else a feed sends must be ignored without an exception
    junk = [{"type": "subscriptions", "channels": []}, {"type": "last_match", **{k: v for k, v in cb.items() if k != "type"}},
            {"channel": "heartbeat"}, {"method": "subscribe", "success": True, "result": {"channel": "trade"}},
            {"jsonrpc": "2.0", "id": 1, "result": ["trades.BTC-PERPETUAL.100ms"]}, {"e": "aggTrade"}, {}]
    n = 0
    for m in junk:
        for parse in (feeds.parse_coinbase, feeds.parse_kraken, feeds.parse_deribit, feeds.parse_binance):
            n += len(parse(m))
    check("feed parsers on the venues' documented example messages", ok and n == 1,
          "coinbase, kraken, deribit, binance; other message types ignored")


def test_itch():
    msgs = []
    ns = 34_200_000_000_000                       # 09:30:00
    msgs.append(itch.encode("S", 0, ns - 10))
    msgs.append(itch.encode("R", 7, ns - 9, stock="OTHER"))
    msgs.append(itch.encode("R", 13, ns - 8, stock="TEST"))
    msgs.append(itch.encode("A", 13, ns + 1_000, ref=1, side="S", shares=300, stock="TEST", price=100.25))
    msgs.append(itch.encode("A", 7, ns + 1_500, ref=2, side="S", shares=500, stock="OTHER", price=55.5))
    msgs.append(itch.encode("F", 13, ns + 2_000, ref=3, side="B", shares=200, stock="TEST", price=100.10))
    msgs.append(itch.encode("E", 13, ns + 3_000, ref=1, shares=100, match=1))             # print 100 @ 100.25
    msgs.append(itch.encode("E", 7, ns + 3_500, ref=2, shares=100, match=2))              # other symbol
    msgs.append(itch.encode("X", 13, ns + 4_000, ref=1, shares=50))
    msgs.append(itch.encode("U", 13, ns + 5_000, ref=1, new_ref=4, shares=150, price=100.30))
    msgs.append(itch.encode("E", 13, ns + 6_000, ref=4, shares=150, match=3))             # print 150 @ 100.30
    msgs.append(itch.encode("C", 13, ns + 7_000, ref=3, shares=50, match=4, printable="Y", price=100.12))   # print
    msgs.append(itch.encode("C", 13, ns + 8_000, ref=3, shares=50, match=5, printable="N", price=100.11))   # no print
    msgs.append(itch.encode("D", 13, ns + 9_000, ref=3))
    msgs.append(itch.encode("E", 13, ns + 9_500, ref=3, shares=10, match=6))              # dead order: ignored
    msgs.append(itch.encode("P", 13, ns + 10_000, side="B", shares=25, stock="TEST", price=100.28, match=7))
    lens_ok = all(int.from_bytes(m[:2], "big") == itch.LENGTHS[chr(m[2])] for m in msgs)
    with tempfile.TemporaryDirectory() as d:
        raw = os.path.join(d, "day.itch")
        with open(raw, "wb") as f:
            f.write(b"".join(msgs))
        gz = raw + ".gz"
        with gzip.open(gz, "wb") as f:
            f.write(b"".join(msgs))
        got = list(itch.trades(raw, "TEST"))
        got_gz = list(itch.trades(gz, "test"))
        other = list(itch.trades(raw, "OTHER"))
    exp = [(34200.000003, 100.25, 100), (34200.000006, 100.30, 150), (34200.000007, 100.12, 50), (34200.00001, 100.28, 25)]
    ok = (len(got) == 4 and all(abs(g[0] - e[0]) < 1e-9 and abs(g[1] - e[1]) < 1e-9 and g[2] == e[2]
                                for g, e in zip(got, exp)) and got == got_gz
          and len(other) == 1 and abs(other[0][1] - 55.5) < 1e-9)
    check("ITCH 5.0 reader on a synthetic file (own encoder)", ok and lens_ok,
          f"{len(msgs)} messages, {len(got)} prints of TEST, message lengths as in the specification")


def test_live_loop(build, extra=(), chain=CHAIN, what="Heston"):
    """The live loop with the network replaced: a synthetic trade stream
    instead of the websocket, the saved chain instead of the REST call.
    Everything in host/live.py except the sockets: trades become
    observations one at a time, the calibration runs in its thread and shares
    the link in short transfers, the disk is written in the background.

    Whatever the two threads do to each other's timing, the results must be
    those of each path run alone: the filter's estimates and the calibrated
    parameters are compared with a second device that sees one path after
    the other."""
    extra = list(extra)
    import asyncio
    import contextlib
    import io
    import live

    link, info = session.connect(None, build=build)
    tmp = tempfile.TemporaryDirectory()
    prices, log, rec, hist = (os.path.join(tmp.name, n) for n in ("prices.csv", "log.csv", "ticks.csv", "fits.csv"))
    # a new chain every second: calibrations run one after the other for the whole of the stream
    args = live.make_parser().parse_args(["--venue", "coinbase", "--chain-every", "1", "--calib-solves", "6",
                                          "--print-every", "1e9", "--prices", prices, "--log", log, "--record", rec,
                                          "--history", hist] + extra)
    rng = np.random.default_rng(5)
    n_tr = 500
    gaps = rng.exponential(0.4, n_tr)
    ts = 1_791_091_000.0 + np.cumsum(gaps)
    px = 85000.0 * np.exp(np.cumsum(rng.standard_normal(n_tr) * 0.30 * np.sqrt(gaps / bars.YEAR_SECONDS)))

    async def source():
        for k in range(n_tr):
            if k % 3 == 0:
                await asyncio.sleep(0.02)       # the gaps between trades, in which the calibration thread works
            while k == 50 and runner.fit is None:
                await asyncio.sleep(0.05)       # a quiet spell until the first fit is there (the simulator is slow)
            yield float(ts[k]), float(px[k]), 0.01

    obs = list(bars.trades_to_observations(zip(ts, px), 0.0, args.min_dt))
    runner = live.Runner(link, info, args)
    transfers = []
    link.on_transfer = lambda tx, rx: transfers.append((len(tx), len(rx)))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        asyncio.run(live.run_live(args, runner, source=source(), fetch_chain=lambda: market.read_snapshot(chain)))
        runner.finish()
    vol = float(np.sqrt(np.mean(runner.hist_v[-100:]))) if runner.hist_v else float("nan")
    table = [l for l in open(prices) if not l.startswith("#")] if os.path.exists(prices) else []
    n_log = sum(1 for _ in open(log)) - 1 if os.path.exists(log) else 0
    n_rec = sum(1 for _ in open(rec)) - 1 if os.path.exists(rec) else 0
    n_hist = sum(1 for _ in open(hist)) - 1 if os.path.exists(hist) else 0
    tmp.cleanup()

    # the same two jobs, one after the other, on a second device
    link2, info2 = session.connect(None, build=build)
    rows, now = market.read_snapshot(chain)
    cs = market.build_calib_set(rows, now, min_days=args.min_days)
    cl2 = pde.PdeClient(link2, otm=not args.no_otm)
    alone, first = None, None
    for _ in range(runner.n_fits):              # each calibration starts from the one before, as in the loop
        alone = calib.calibrate(cl2, cs, alone.params if alone else None, max_solves=6, model=what.lower(),
                                screen_solves=6, clock=args.clock == "fit",
                                clock_start=alone.clock if alone else None)
        first = first or alone
    f2 = pf.PfClient(link2)
    f2.set_model(**runner.pf_par, jumps=runner.pf_jumps)
    same_fit = (runner.fit is not None and alone is not None and alone.params == runner.fit.params
                and np.array_equal(alone.speeds, runner.fit.speeds))
    if first is not None:
        f2.init(first.params["v0"], spread=args.spread, seed=args.seed)     # the prior came from the first fit
        v2, _ = f2.run([o[1] for o in obs], [o[2] for o in obs])
        same_pf = np.array_equal(v2, np.array(runner.hist_v))
    else:
        same_pf = False
    singles = len(runner.lat_host)
    ok = (runner.n_obs == len(obs) and runner.fit is not None and runner.started and 0.15 < vol < 0.6
          and "Traceback" not in out.getvalue() and "chain: " not in out.getvalue()
          and runner.fit.model == what.lower() and len(table) == runner.n_priced + 1 and runner.n_priced > 40
          and same_fit and same_pf and n_log == runner.n_obs and n_rec == n_tr and runner.saver.error is None
          and n_hist == runner.n_fits
          and singles >= 100 and runner.n_bursts - singles <= 1 and runner.n_fits >= 2
          and "trade arrives -> filter result back" in out.getvalue())
    check(f"live loop, {what}, with a simulated feed and a saved chain (no sockets)", ok,
          f"{n_tr} trades -> {runner.n_obs} observations: {runner.n_obs - singles} in one burst once the first fit "
          f"had supplied the prior, then {singles} one by one as they came; "
          f"{runner.n_fits} {what} calibrations in a worker thread meanwhile ({runner.n_priced} options priced each "
          f"time); filter estimates and fitted parameters "
          f"{'identical to' if same_fit and same_pf else 'DIFFERENT from'} each path run alone; {n_log} log lines and "
          f"{n_rec} trades saved in the background; filtered vol {vol * 100:.0f}% on a 30% synthetic stream")


def test_sharing_the_link():
    """Turn-taking on the link: a filter burst that arrives while a long
    polite transfer is under way goes out after the piece in flight, not
    after the whole transfer."""
    import threading

    order = []
    gate = threading.Event()

    class Slow:                                    # a transport that lets the test act in mid-transfer
        def __init__(self, inner):
            self.inner = inner
            self.n = 0

        def send(self, data):
            who = threading.current_thread().name
            order.append((who, len(data)))
            if who == "slow-path":
                self.n += 1
                if self.n == 3:                    # third piece in flight: now the fast path wants the link
                    gate.set()
                    for _ in range(2000):
                        if link.lock.urgent_waiting:
                            break
                        time.sleep(0.001)
            self.inner.send(data)

        def recv(self, n):
            return self.inner.recv(n)

    from hestonfpga.simdev import SimDevice
    link = lk.Link(Slow(lk.SimTransport(SimDevice())))
    words = list(range(2048))                      # a quote table: 8 kB, 82 ms at 1 Mbaud in one transfer

    def slow_path():
        b = lk.Batch(pde.PIECE_WORDS)
        b.write(pde.QUOTE, words)
        b.read(pde.REG_CAPS, 1)
        link.run(b, piece=pde.PIECE)

    th = threading.Thread(target=slow_path, name="slow-path")
    th.start()
    gate.wait(10.0)
    got = link.run(lk.Batch().read(0xC000, 1), urgent=True)[0][0]
    th.join(10.0)
    names = [w for w, _ in order]
    pos = names.index("MainThread") if "MainThread" in names else -1
    pieces = sum(1 for w in names if w == "slow-path")
    check("sharing the link: an urgent transfer overtakes a long polite one after the piece in flight",
          got == 0x48535431 and pos == 3 and pieces == 18 and max(n for _, n in order) <= pde.PIECE
          and not th.is_alive(),
          f"8 kB of quote table went out in {pieces} pieces of at most {max(n for _, n in order)} bytes; the filter's "
          f"transfer, requested during piece 3, was transfer number {pos + 1}")

    # the polite client and the plain one return the same words
    T, x, ei = short_chain(0.3, days=(1, 3, 9))
    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2, v0=0.3)
    res = []
    for polite in (False, True):
        l2, _ = session.connect(None, build="bates")
        n = []
        l2.on_transfer = lambda tx, rx, n=n: n.append(max(len(tx), len(rx)))
        c = pde.PdeClient(l2, polite=polite)
        c.load_chain(T, x, ei, lam_max=20.0)
        res.append((c.solve(**par), c.solve(**par, lam=10.0, mu_j=-0.03, delta=0.06), c.last_cycles, max(n)))
    same = all(np.array_equal(a, b) for k in (0, 1) for a, b in zip(res[0][k], res[1][k])) and res[0][2] == res[1][2]
    check("sharing the link: a solve in short transfers returns the same words as a solve in one",
          same and res[1][3] <= pde.PIECE < res[0][3],
          f"Heston and Bates solve, 15 quotes: longest transfer {res[0][3]} bytes in one piece, {res[1][3]} when polite")


def test_fast_path_cost():
    """What the computer itself adds to the fast path: one observation
    through the host library with a device that answers at once (so neither
    the USB cable nor the FPGA nor the simulator is in the number)."""
    class Instant:
        def bus_write(self, a, d):
            pass

        def bus_read(self, a):
            return (1 << 28) if a == 0xC002 else 0          # "the filter knows jumps", zeros otherwise

    link = lk.Link(lk.SimTransport(Instant()))
    c = pf.PfClient(link)
    dtb = 0.3 / bars.YEAR_SECONDS
    rs = np.random.default_rng(1).standard_normal(2200) * 0.3 * math.sqrt(dtb)
    med = {}
    for name, jumps in (("Heston", None), ("Bates", (500.0, -0.002, 0.01))):
        c.set_model(kappa=10.0, theta=0.09, sigma=2.0, rho=-0.1, jumps=jumps)
        took = []
        n0 = link.bytes_tx
        for x in rs:
            t0 = time.perf_counter()
            c.run([x], [dtb])
            took.append(time.perf_counter() - t0)
        us = np.array(took[200:]) * 1e6
        med[name] = (float(np.median(us)), float(np.percentile(us, 99)), (link.bytes_tx - n0) // len(rs))
    wire = {n: (m[2] + 17) * 10e-3 for n, m in med.items()}     # ms at 1 Mbaud: bytes out, 17 back, 10 bits each
    check("fast path: what the computer adds to one observation (device that answers at once)",
          all(m[0] < 2000.0 for m in med.values()),
          "; ".join(f"{n} filter: median {m[0]:.0f} us, 99 % within {m[1]:.0f} us, {m[2]} bytes out and 17 back = "
                    f"{wire[n]:.2f} ms on the wire at 1 Mbaud" for n, m in med.items()))


def test_saver():
    """The background writer: order kept, nothing waits for a slow disk, an
    error on the disk stays there."""
    from hestonfpga import saver
    with tempfile.TemporaryDirectory() as d:
        a, b = os.path.join(d, "sub", "a.csv"), os.path.join(d, "b.txt")
        sv = saver.Saver()
        sv.do(time.sleep, 0.4)                                   # a disk that hangs for a while
        t0 = time.time()
        for k in range(2000):
            sv.append(a, f"{k}\n", header="n\n")
        took = time.time() - t0
        sv.do(lambda: open(b, "w").write("done"))
        sv.append(os.path.join(d, "sub"), "this is a directory\n")   # cannot be opened
        sv.append(a, "last\n")
        closed = sv.close(timeout=20.0)
        lines = open(a).read().splitlines()
        full = saver.Saver(max_pending=5)
        full.do(time.sleep, 0.3)
        time.sleep(0.05)                                         # (the sleeping job is off the queue now)
        for k in range(20):
            full.append(b + "2", "x\n")
        full.close(timeout=20.0)
        kept = len(open(b + "2").read().splitlines())
        check("background saver: order kept, the caller never waits, errors and overflow are counted not raised",
              closed and lines == ["n"] + [str(k) for k in range(2000)] + ["last"] and took < 0.2
              and open(b).read() == "done" and sv.error is not None and "IsADirectoryError" in sv.error
              and sv.written == 2003 and sv.peak >= 1900 and full.dropped == 15 and kept == 5,
              f"2000 lines queued in {took * 1e3:.1f} ms while the disk was busy for 400 ms; all written in order; "
              f"a file that cannot be opened: '{sv.error}'; a queue of 5 took 5 of 20 and counted {full.dropped} dropped")


def test_replay_paths(link, info):
    """host/live.py replaying a trade CSV and an ITCH file (both synthetic)."""
    import contextlib
    import io
    import live

    rng = np.random.default_rng(9)
    n_tr = 1200
    ts = 34_200.0 + np.cumsum(rng.exponential(0.5, n_tr))                  # seconds since midnight, from 09:30
    px = np.round(150.0 * np.exp(np.cumsum(rng.standard_normal(n_tr) * 0.20 * np.sqrt(0.5 / bars.YEAR_SECONDS))), 2)
    expected = len(list(bars.trades_to_observations(zip(ts, px), 1.0)))
    with tempfile.TemporaryDirectory() as d:
        tcsv = os.path.join(d, "trades.csv")
        rec = feeds.TradeRecorder(tcsv)
        for t, p in zip(ts, px):
            rec.add(float(t), float(p), 100.0)
        rec.close()
        day = os.path.join(d, "day.itch.gz")
        with gzip.open(day, "wb") as f:
            f.write(itch.encode("R", 5, 1, stock="NOISE"))
            f.write(itch.encode("R", 9, 2, stock="SYNTH"))
            for k, (t, p) in enumerate(zip(ts, px)):
                ns = int(round(t * 1e9))
                f.write(itch.encode("A", 5, ns - 50, ref=10_000_000 + k, side="B", shares=10, stock="NOISE", price=7.0))
                if k % 2:
                    f.write(itch.encode("P", 9, ns, side="B", shares=100, stock="SYNTH", price=float(p), match=k))
                else:
                    f.write(itch.encode("A", 9, ns - 100, ref=k, side="S", shares=100, stock="SYNTH", price=float(p)))
                    f.write(itch.encode("E", 9, ns, ref=k, shares=100, match=k))
        outs = []
        for extra in (["--trades", tcsv], ["--itch", day, "--symbol", "SYNTH"]):
            args = live.make_parser().parse_args(extra + ["--bar", "1", "--v-guess", "0.04", "--print-every", "1e9"])
            runner = live.Runner(link, info, args)
            with contextlib.redirect_stdout(io.StringIO()):
                live.run_replay(args, runner)
            runner.saver.close()
            outs.append((runner.n_obs, np.array(runner.hist_v)))
    vol = float(np.sqrt(outs[0][1][-200:].mean()))
    ok = (outs[0][0] == expected and outs[1][0] == expected and np.array_equal(outs[0][1], outs[1][1])
          and 0.12 < vol < 0.32)
    check("replay of a trade CSV and of an ITCH file give the same filter output", ok,
          f"{n_tr} synthetic trades, {expected} one-second observations each way, filtered vol {vol * 100:.0f}% "
          f"on a 20% stream")


def test_serial_path(build):
    """pyserial over a pseudo-terminal with the simulator behind it: the
    whole session of host/board_check.py gives the same words as the
    in-process transport."""
    try:
        import serial  # noqa: F401
        import board_check
        from hestonfpga.simdev import SimDevice
        from virtual_board import VirtualBoard
    except ImportError as e:
        print(f"[skip] serial path through a pseudo-terminal: {e}")
        return
    vb = VirtualBoard(SimDevice(build=build)).start()
    try:
        link_s, info_s = session.connect(vb.port, timeout=300.0)     # the simulator behind the tty is slow
        notes = []
        same = board_check.compare(link_s, info_s, say=notes.append)
        check(f"serial path through a pseudo-terminal ({session.build_name(info_s)} build: pyserial, virtual board, "
              "board_check session)", same and not info_s["simulated"],
              f"{vb.port}: {link_s.bytes_tx} bytes sent, {link_s.bytes_rx} received, "
              f"{sum(1 for n in notes if n.startswith('  ok'))} groups of words identical to the in-process transport")
    finally:
        vb.stop()


def test_usb_link():
    """What the USB link has to survive: a host that was killed in the
    middle of a transfer, a port with no design behind it, two programs at
    once - and finding the board without being told where it is."""
    try:
        import serial
        from hestonfpga.simdev import SimDevice
        from virtual_board import VirtualBoard
    except ImportError as e:
        print(f"[skip] USB link: {e}")
        return

    class Deaf:                                     # a board without a bitstream: takes bytes, says nothing
        def feed(self, data):
            return b""

    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2, v0=0.3)
    T, x, ei = short_chain(0.3, days=(1, 3))

    def solve(link):
        cl = pde.PdeClient(link, total_steps=12)
        cl.load_chain(T, x, ei)
        return cl.solve(**par)[0], cl.last_cycles

    ref = solve(session.connect(None)[0])
    vb = VirtualBoard(SimDevice()).start()
    deaf = VirtualBoard(interp=Deaf()).start()
    try:
        # 1. interrupted transfers, each followed by a normal session
        cases = [("a write cut off after 100 of 4000 bytes", b"W" + bytes([0x00, 0x60, 0xE8, 0x03]) + b"U" * 100, 16400),
                 ("a header promising 262 140 bytes", b"\x00W\x10\x00\xff\xff\x01\x02\x03", 262156),
                 ("a read whose reply nobody collected", lk.cmd_read(0x1000, 2000), 0),
                 ("half a command header", b"R\x00", 0)]
        notes = []
        ok = True
        for what, junk, want in cases:
            raw = serial.Serial(vb.port, 1000000, timeout=1)
            raw.write(junk)
            raw.flush()
            time.sleep(0.2)
            raw.close()
            link_s, info_s = session.connect(vb.port, timeout=60.0)
            got = solve(link_s)
            same = np.array_equal(got[0], ref[0]) and got[1] == ref[1]
            ok &= same and link_s.resync == want and (("filler" in info_s["note"]) == (want > 0))
            notes.append(f"{what}: {link_s.resync} filler bytes" + ("" if same else " - RESULTS DIFFER"))
            link_s.t.close()
        check("USB link: back in step after a transfer that was cut off", ok, "; ".join(notes))

        # 2. the port is somebody's, or nobody's
        link_s, _ = session.connect(vb.port, timeout=60.0)
        msgs = {}
        for what, port in (("in use", vb.port), ("missing", "/dev/ttyUSB_none"), ("deaf", deaf.port)):
            try:
                session.connect(port, timeout=5.0)
                msgs[what] = "(no error)"
            except IOError as e:
                msgs[what] = str(e)
        link_s.t.close()
        check("USB link: a port in use, a missing port and a board without the design are told apart",
              "in use by another program" in msgs["in use"] and "cannot open" in msgs["missing"]
              and "nothing on it answers" in msgs["deaf"] and "bitstream" in msgs["deaf"],
              "; ".join(f"{k}: {v[:60]}..." for k, v in msgs.items()))

        # 3. finding the board
        found = {}
        keep = session.find_ports
        try:
            for what, ports in (("none", []), ("one", [vb.port]), ("deaf then one", [deaf.port, vb.port]), ("deaf", [deaf.port])):
                session.find_ports = lambda ports=ports: list(ports)
                try:
                    l, i = session.connect("auto", timeout=60.0)
                    found[what] = (i["simulated"], i["port"], i["note"])
                    if not i["simulated"]:
                        l.t.close()
                except IOError as e:
                    found[what] = ("error", str(e), "")
        finally:
            session.find_ports = keep
        check("USB link: the board is found by itself; without one the simulator is used and says so",
              found["none"][:2] == (True, None) and found["none"][2].startswith("no board found on USB")
              and found["one"][:2] == (False, vb.port)
              and found["deaf then one"][:2] == (False, vb.port) and found["deaf"][0] == "error"
              and "nothing on it answers" in found["deaf"][1],
              f"no port: simulator; one port: {found['one'][1]}; a silent port first: {found['deaf then one'][1]}; "
              f"only a silent port: an error that says so")
    finally:
        vb.stop()
        deaf.stop()


def test_tcp_link():
    """The board through its ESP-01S, with a stand-in for the module and the
    board on this computer (virtual_board.TcpBoard): the whole board_check
    session over TCP, and what the Wi-Fi link has to survive - a second
    program, a program killed in mid-transfer, a module that gives up on its
    client, a name or a port with nothing behind it, and a module whose board
    does not answer."""
    import socket
    try:
        import board_check
        from hestonfpga.simdev import SimDevice
        from virtual_board import TcpBoard
    except ImportError as e:
        print(f"[skip] Wi-Fi link: {e}")
        return

    class Deaf:                                     # SW0 down, or no bitstream: the module answers, the board not
        def feed(self, data):
            return b""

    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2, v0=0.3)
    T, x, ei = short_chain(0.3, days=(1, 3))

    def solve(link):
        cl = pde.PdeClient(link, total_steps=12)
        cl.load_chain(T, x, ei)
        return cl.solve(**par)[0], cl.last_cycles

    ref = solve(session.connect(None)[0])
    tb = TcpBoard(lambda: lk.StreamInterpreter(SimDevice())).start()
    spec = f"tcp:127.0.0.1:{tb.port}"
    try:
        # 1. a whole board_check session, word for word
        link_t, info_t = session.connect(spec, timeout=300.0)
        notes = []
        same = board_check.compare(link_t, info_t, say=notes.append)
        check("Wi-Fi path through a stand-in ESP-01S (TCP, board_check session)",
              same and not info_t["simulated"] and info_t["port"] == spec and link_t.resync == 0,
              f"{link_t.bytes_tx} bytes sent, {link_t.bytes_rx} received, "
              f"{sum(1 for n in notes if n.startswith('  ok'))} groups of words identical to the in-process transport")

        # 2. one program at a time; the next one gets the board when the first has gone
        msgs = {}
        try:
            session.connect(spec, timeout=10.0)
            msgs["busy"] = "(no error)"
        except IOError as e:
            msgs["busy"] = str(e)
        link_t.t.close()
        time.sleep(0.2)
        # 3. a program killed in the middle of a write: the module resets the engines for the next
        #    client, so that one needs no filler at all
        raw = socket.create_connection(("127.0.0.1", tb.port))
        raw.sendall(b"W" + bytes([0x00, 0x60, 0xE8, 0x03]) + b"U" * 100)
        time.sleep(0.2)
        raw.close()
        time.sleep(0.2)
        link_t, info_t = session.connect(spec, timeout=60.0)
        got = solve(link_t)
        after_kill = np.array_equal(got[0], ref[0]) and got[1] == ref[1] and link_t.resync == 0 and not info_t["note"]
        link_t.t.close()
    finally:
        tb.stop()
    check("Wi-Fi link: one program at a time, and a program killed in mid-write leaves nothing behind",
          "serving another program" in msgs["busy"] and "one program at a time" in msgs["busy"] and after_kill,
          f"second program: {msgs['busy'][:70]}...; after the kill: the same solve, no filler")

    # 4. the module gives up on its client (it does when it has lost bytes): an error, not a hang
    drop = TcpBoard(lambda: lk.StreamInterpreter(SimDevice()), drop_after=200).start()
    try:
        link_d, _ = session.connect(f"tcp:127.0.0.1:{drop.port}", timeout=20.0)
        t0 = time.time()
        try:
            solve(link_d)
            dropped = "(no error)"
        except ConnectionError as e:
            dropped = str(e)
        took = time.time() - t0
    finally:
        drop.stop()

    # 5. nothing there, or a module without a board behind it
    deaf = TcpBoard(lambda: Deaf()).start()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    free = srv.getsockname()[1]
    srv.close()
    try:
        for what, sp in (("refused", f"tcp:127.0.0.1:{free}"), ("unknown", "tcp:no-such-board.invalid"),
                         ("deaf", f"tcp:127.0.0.1:{deaf.port}"), ("garbled", "tcp:127.0.0.1:x")):
            try:
                session.connect(sp, timeout=5.0)
                msgs[what] = "(no error)"
            except IOError as e:
                msgs[what] = str(e)
    finally:
        deaf.stop()
    check("Wi-Fi link: a dropped connection, nothing listening, an unknown name, a module whose board is silent "
          "and a garbled address are told apart",
          "closed the connection" in dropped and took < 5.0 and "nothing listens" in msgs["refused"]
          and "cannot find" in msgs["unknown"] and "board behind it does not answer" in msgs["deaf"]
          and "SW0" in msgs["deaf"] and "port must be a number" in msgs["garbled"],
          f"drop: an error after {took:.1f} s; " + "; ".join(f"{k}: {v[:48]}..." for k, v in msgs.items() if k != "busy"))


def test_reference_free():
    """hestonfpga/reference_free.py, the checks that need no reference, on chains made from discrete
    distributions with mean 1 (no model at all, arbitrage-free by construction; the later expiry a
    mean-preserving spread of the earlier): clean as made, and each fault caught by its own check - a
    butterfly, a calendar spread, a price below intrinsic, put-call parity, a marginal that lost mass, a Monte
    Carlo mean off the forward."""
    from hestonfpga import reference_free as rfree

    def prices(atoms, probs, k, call):
        K = np.exp(k)
        c = np.array([(probs * np.maximum(atoms - x, 0.0)).sum() for x in K])
        return np.where(call, c, c - 1.0 + K)

    a1, p1 = np.array([0.8, 1.0, 1.2]), np.array([0.25, 0.5, 0.25])
    a2, p2 = np.concatenate([a1 - 0.1, a1 + 0.1]), np.concatenate([p1, p1]) / 2.0
    k = np.linspace(-0.4, 0.4, 33)
    call = k > 0
    T = [0.05, 0.10]
    P = [prices(a1, p1, k, call), prices(a2, p2, k, call)]
    clean = rfree.chain(T, [k, k], P, [call, call])

    def caught(change, check):
        Q = [x.copy() for x in P]
        change(Q)
        r = rfree.chain(T, [k, k], Q, [call, call])
        return getattr(r, check).count > 0

    def bump(n, i, d):
        def f(Q):
            Q[n][i] += d
        return f
    faults = dict(convex=caught(bump(0, 12, 1e-5), "convex"),                 # between two atoms: a straight line
                  calendar=caught(bump(1, 10, -0.02), "calendar"),
                  bounds=caught(bump(0, 0, -P[0][0] - 1e-4), "bounds"))
    k5, c5 = np.array([-0.1, 0.0, 0.0, 0.1]), np.array([False, False, True, True])
    P5 = prices(a1, p1, k5, c5)
    P5[2] += 1e-4
    faults["parity"] = rfree.chain([0.05], [k5], [P5], [c5]).parity.count == 1
    d0 = rfree.density(np.log(a2), p2)
    d1 = rfree.density(np.log(a2), p2 * np.r_[1.0, 1, 1, 1, 1, 0.99])
    faults["mass"] = abs(d0["mass"]) < 1e-15 and abs(d0["forward"]) < 1e-15 and d1["mass"] < -1e-3
    reps = np.random.default_rng(7).normal(1.0, 1e-3, size=(8, 4))
    se = rfree.replicates(reps)["se"]
    faults["martingale"] = bool(np.all(np.abs(rfree.martingale(reps[0], se)) < 6.0)
                                and np.abs(rfree.martingale(reps[0] + 0.02, se)).min() > 6.0)
    check("reference-free checks (no model, no Black-Scholes): an arbitrage-free chain is clean, and every kind of "
          "fault is caught by its own check", clean.clean() and all(faults.values()),
          clean.summary() + "; caught: " + ", ".join(n for n, ok in faults.items() if ok)
          + ("; MISSED: " + ", ".join(n for n, ok in faults.items() if not ok) if not all(faults.values()) else ""))


def test_desk_surface(quick):
    """The desk surface (hestonfpga/surface.py): real chains against their order books and against Deribit's own
    mark, static arbitrage, a warm start, a known surface recovered from its quotes, quotes that are wrong, an
    expiring day without bids."""
    from hestonfpga import surface
    # 1. four real chains
    ok, notes = True, []
    for path in (CHAIN, CHAIN_SHORT, CHAIN_BTC, CHAIN_ETH):
        rows, now = market.read_snapshot(path)
        surf = surface.fit(rows, now)
        q, a = surf.quality(rows), surf.arbitrage()
        sq, mq = q["surface"], q["mark"]
        ok &= (a["clean"] and sq["between"] >= max(mq["between"], 0.98 * sq["quotes"]) and sq["median"] < 0.15
               and sq["worst_beyond"] < 0.05 and surf.seconds < 10.0)
        notes.append(f"{os.path.basename(path)[7:-4]}: {sq['between']} of {sq['quotes']} (mark {mq['between']}), "
                     f"median {sq['median']:.3f} vol points from the mid (mark {mq['median']:.3f}), {surf.seconds:.2f} s")
    check("desk surface: four real chains - inside the bid-ask spreads at least as often as Deribit's mark, no static "
          "arbitrage", ok, "; ".join(notes))

    # 1b. between the listed expiries, interpolated in time: in calendar order, no butterflies
    worst_cal, worst_g, worst_same = np.inf, np.inf, 0.0
    kk = surface._KF
    for path in (CHAIN, CHAIN_SHORT, CHAIN_BTC, CHAIN_ETH):
        rows, now = market.read_snapshot(path)
        surf = surface.fit(rows, now)
        worst_same = max(worst_same, max(float(np.abs(surf.w_at(sm.T, kk) - sm.w(kk)).max()) for sm in surf.smiles))
        for a_, b_ in zip(surf.smiles[:-1], surf.smiles[1:]):
            prev = a_.w(kk)
            for f in (0.25, 0.5, 0.75):
                w = surf.w_at(a_.T + f * (b_.T - a_.T), kk)
                worst_cal = min(worst_cal, float((w - prev).min()))
                prev = w
                w1 = np.gradient(w, kk)
                worst_g = min(worst_g, float(surface._g(kk, w, w1, np.gradient(w1, kk))[0][np.abs(kk) < 3].min()))
            worst_cal = min(worst_cal, float((b_.w(kk) - prev).min()))
    check("desk surface: between the listed expiries, interpolated in time - the listed smiles kept, calendar spreads "
          "in order, no butterflies", worst_same < 1e-12 and worst_cal >= 0.0 and worst_g >= 0.0,
          f"four chains, three times between every two expiries: smallest calendar step {worst_cal:.1e}, smallest g "
          f"{worst_g:.3f}; at the listed expiries {worst_same:.0e}")

    # 1c. near the money no hole in the density (surface.G_NEAR): on 12 Oct 17:17 UTC (BTC) the 16 Oct mids zig-zag
    # there, and without the floor that smile had g = 0.010 half a width from the money: Dupire's local vol spiked
    # to 3 between neighbours at 0.33, and the LSV engine's march of the chain could not follow it
    rows, now = market.read_snapshot(CHAIN_ZIGZAG)
    surf = surface.fit(rows, now)
    sq, arb = surf.quality(rows)["surface"], surf.arbitrage()
    low = np.inf
    for sm in surf.smiles:
        sd = math.sqrt(float(sm.w(np.array([0.0]))[0]))
        kz = np.linspace(-sd, sd, 801)
        hz = kz[1] - kz[0]
        wz = sm.w(kz)
        w1z = np.gradient(wz, hz)
        w2z = np.gradient(w1z, hz)
        low = min(low, float(surface._g(kz[5:-5], wz[5:-5], w1z[5:-5], w2z[5:-5])[0].min()))
    check("desk surface: near the money no hole in the density - g held near G_NEAR within one width of the money "
          "where the mids zig-zag", low >= 0.8 * surface.G_NEAR and arb["clean"] and sq["between"] >= 0.98 * sq["quotes"],
          f"BTC 12 Oct 17:17 UTC: smallest g within one width of the money {low:.3f} (G_NEAR {surface.G_NEAR:g}; 0.010 "
          f"without it); {sq['between']} of {sq['quotes']} quotes inside their spreads; no static arbitrage: {arb['clean']}")

    # 2. the next snapshot starts from this one: the same chain does not move it, and it is quicker
    rows, now = market.read_snapshot(CHAIN_BTC)
    s0 = surface.fit(rows, now)
    s1 = surface.fit(rows, now, prev=s0)
    qs = surface._quotes(rows, now)
    # (over the quotes with a bid: an expiry within hours has asks alone far out in its wings, where nothing trades
    # and a refit may move the extrapolated smile by hundredths of a vol point)
    moved = max(float(np.abs(s1.smile(q["expiry"]).iv(q["k"]) - s0.smile(q["expiry"]).iv(q["k"]))[q["bid"] > 0].max())
                for q in qs if (q["bid"] > 0).any())
    check("desk surface: refitted from the last surface, an unchanged chain stays where it was (two-sided quotes), "
          "sooner",
          moved * 100 < 0.02 and s1.seconds < s0.seconds and s1.arbitrage()["clean"],
          f"largest change {moved * 100:.4f} vol points; {s0.seconds:.2f} s from scratch, {s1.seconds:.2f} s from the last surface")

    # 3. quotes it was not given: every fourth strike of each expiry hidden in turn (put and call), the surface fitted
    #    to the rest and the hidden quotes marked - against Deribit's mark (which saw them) and a straight line in
    #    total variance between the neighbouring quotes
    qs = surface._quotes(rows, now)
    fold = {}
    for q in qs:
        for j, n in enumerate(n for n, m in zip(q["names"], q["mid"]) if np.isfinite(m)):
            fold[n] = j % 4
    strike_of = {r.name: (r.expiry, r.strike) for r in rows}
    z = {"surface": [], "mark": [], "line": []}
    for f in range(4):
        held = {n for n, g in fold.items() if g == f}
        sf = surface.fit([r for r in rows if (r.expiry, r.strike) not in {strike_of[n] for n in held}], now)
        for q in qs:
            two = np.isfinite(q["mid"])
            hm = np.array([n in held for n in q["names"]]) & two
            kept = two & ~hm
            if not hm.any() or sf.smile(q["expiry"]) is None or kept.sum() < 2:
                continue
            line = np.sqrt(np.interp(q["k"], q["k"][kept], q["mid"][kept] ** 2 * q["T"]) / q["T"])
            h = 0.5 * (q["ask"] - q["bid"])
            for lab, v in (("surface", sf.smile(q["expiry"]).iv(q["k"])), ("mark", q["mark"]), ("line", line)):
                z[lab].append(((v - q["mid"]) / h)[hm])
    z = {k: np.concatenate(v) for k, v in z.items()}
    inside = {k: int((np.abs(v) <= 1.0).sum()) for k, v in z.items()}
    n = z["surface"].size
    check("desk surface: quotes it was not given (every fourth strike hidden in turn), marked inside their spread",
          inside["surface"] >= 0.94 * n and inside["surface"] > inside["line"] and np.median(np.abs(z["surface"])) < 0.25,
          f"{inside['surface']} of {n} hidden quotes of the 11 October BTC chain inside their bid-ask spread, a median "
          f"{np.median(np.abs(z['surface'])):.2f} half-spreads from the mid; Deribit's mark, which saw them, {inside['mark']}; "
          f"a straight line between the neighbouring quotes {inside['line']}")

    # 4. a known arbitrage-free surface (Bates, closed form) behind noisy quotes of 0.4 vol points half-spread
    t0 = dt.datetime(2026, 10, 6, 8, 0, tzinfo=dt.timezone.utc)
    fwd = 80000.0
    par = dict(v0=0.12, kappa=3.0, theta=0.16, sigma=1.2, rho=-0.4, lam=2.0, mu_j=-0.1, delta=0.15)
    rng = np.random.default_rng(11)
    syn, truth = [], {}
    for d in (1, 3, 7, 21, 63, 182, 364):
        tau = d / 365.0
        exp = t0 + dt.timedelta(days=d)
        xs = np.linspace(2.4, -2.4, 25) * 0.35 * math.sqrt(tau)                       # ln(F/K)
        ivs = pricing.implied_vols(puts_bates(xs, tau, **par), xs, np.full(xs.size, tau))
        for x, iv in zip(xs, ivs):
            strike = fwd * math.exp(-x)
            call = strike > fwd
            mid = iv + rng.normal(0.0, 0.001)
            bid, ask = (market.black_btc(fwd, strike, tau, v, call) for v in (mid - 0.004, mid + 0.004))
            name = f"SYN-{d}-{strike:.0f}-{'C' if call else 'P'}"
            syn.append(market.OptionRow(name, exp, strike, call, fwd, 0.5 * (bid + ask), bid, ask, mid, 1.0))
            truth[name] = iv
    surf = surface.fit(syn, t0)
    err = np.array([surf.iv(r.expiry, r.strike, r.forward) - truth[r.name] for r in syn]) * 100
    q = surf.quality(syn)["surface"]
    check("desk surface: a known surface (Bates) recovered from noisy quotes",
          q["between"] == q["quotes"] and float(np.sqrt(np.mean(err ** 2))) < 0.2 and float(np.abs(err).max()) < 0.5
          and surf.arbitrage()["clean"],
          f"{len(syn)} quotes over 7 expiries from 1 to 364 days: all inside their spreads; against the true implied vols "
          f"rms {np.sqrt(np.mean(err ** 2)):.3f}, worst {np.abs(err).max():.3f} vol points; no static arbitrage")

    # 5. quotes that are wrong: a spike the market itself could be arbitraged against, a crossed quote, an expiry
    #    without bids - the surface stays free of arbitrage, leaves the spike outside its spread and nothing else
    import copy
    rows, now = market.read_snapshot(CHAIN_SHORT)
    bad = [copy.copy(r) for r in rows]
    exp2 = sorted({r.expiry for r in rows})[2]
    otm = sorted((r for r in bad if r.expiry == exp2 and (r.strike > r.forward) == r.is_call and r.bid),
                 key=lambda r: r.strike)
    spike = otm[len(otm) // 2]
    tau = (spike.expiry - now).total_seconds() / market.YEAR_SECONDS
    spike.bid, spike.ask = (market.black_btc(spike.forward, spike.strike, tau, spike.mark_iv + dv, spike.is_call)
                            for dv in (0.08, 0.085))
    crossed = otm[0]
    crossed.bid, crossed.ask = crossed.ask, crossed.bid
    last = max(r.expiry for r in rows)
    for r in bad:
        if r.expiry == last:
            r.bid = None
    surf = surface.fit(bad, now)
    q = surf.quality(bad)["surface"]
    per = {e["expiry"]: e for e in q["per_expiry"]}
    check("desk surface: wrong quotes - a spike of 8 vol points, a crossed quote, an expiry without bids",
          surf.arbitrage()["clean"] and q["between"] == q["quotes"] - 1 and per[exp2]["between"] == per[exp2]["quotes"] - 1
          and last not in per and surf.smile(last) is not None,
          f"the spike is left {q['worst_beyond']:.1f} vol points outside its spread, every other two-sided quote is inside "
          f"({q['between']} of {q['quotes']}); the crossed quote is not used; the expiry without bids is bounded by its asks")

    # 6. an expiring day without bids (an expiring day's options on a cheap stock are bid at nothing, offered at a
    #    cent): nothing in its quotes holds the smile up, and the fit let its variance at the money sink to nothing
    #    (NIO's and GRAB's 23 Oct expiry of 22 Oct: 0.3 and 10 % against 52 and 46 % a week out; the LSV engine's
    #    march through it diverged).  The first expiry (20 hours) of the 6 Oct chain, bids taken away: its level at
    #    the money from Deribit's marks; without them too (as Cboe's chains are), from the next expiry's; never
    #    above its lowest ask
    first = sorted({r.expiry for r in rows})[0]
    nxt = sorted({r.expiry for r in rows})[1]
    truth = float(surface.fit(rows, now).smile(first).iv(0.0))
    got, ok = {}, True
    for marks in (True, False):
        bare = [copy.copy(r) for r in rows]
        for r in bare:
            if r.expiry == first:
                r.bid = None
                r.mark_iv = r.mark_iv if marks else 0.0
        surf = surface.fit(bare, now)
        q0 = next(q for q in surface._quotes(bare, now, itm=surface.ITM_QUOTES) if q["expiry"] == first)
        atm, cap = float(surf.smile(first).iv(0.0)), float(q0["ask"].min())
        want = truth if marks else min(float(surf.smile(nxt).iv(0.0)), cap)
        q = surf.quality(bare)["surface"]
        ok &= (abs(atm - want) < 0.005 and float(np.max(surf.smile(first).iv(q0["k"]) - q0["ask"])) <= 0.0
               and surf.arbitrage()["clean"] and q["between"] == q["quotes"])
        got[marks] = (atm, want)
    check("desk surface: an expiring day without bids - its level at the money from the exchange's marks, else from "
          "the expiries around it, under its asks", ok,
          f"the 6 Oct chain's 20-hour expiry, bids taken away: at the money {got[True][0]:.2%} with Deribit's marks "
          f"({truth:.2%} with the bids), {got[False][0]:.2%} without them (the next expiry's, under the lowest ask: "
          f"{got[False][1]:.2%}); every other two-sided quote inside its spread, no static arbitrage")


def test_greeks(link_b):
    """The greeks: the FPGA model's delta and gamma off the engine's grid against the closed form's, Black's
    against finite differences, and the delta with the model's smile dynamics."""
    import copy
    rows, now = market.read_snapshot(CHAIN_SHORT)
    cs = market.build_calib_set(rows, now, min_days=0.5)
    par = dict(kappa=12.0, theta=0.15, sigma=2.0, rho=-0.1, v0=0.09, lam=6.0, mu_j=-0.02, delta=0.08)
    te = pricing.price_rows(pde.PdeClient(link_b), rows, now, par, cs.expiries, fit_names=cs.names, lam_max=100.0)
    tc = pricing.price_rows(calib.ClosedFormPricer(), rows, now, par, cs.expiries, fit_names=cs.names, greeks=False)

    def bumped(eps):                       # the closed form with every forward moved: no grid, no sampling
        rr = [copy.copy(r) for r in rows]
        for r in rr:
            r.forward *= 1.0 + eps
        return pricing.price_rows(calib.ClosedFormPricer(), rr, now, par, cs.expiries, greeks=False)
    up, dn = bumped(1e-4), bumped(-1e-4)
    d_err, g_rel = [], []
    for a, b, u, d in zip(te.options, tc.options, up.options, dn.options):
        dF = a.forward * 1e-4
        vu, vd, v0 = u.model * u.forward, d.model * d.forward, b.model * b.forward
        d_err.append(abs(a.model_delta - (vu - vd) / (2 * dF)))
        g = (vu - 2 * v0 + vd) / dF ** 2
        g_rel.append(abs(a.model_gamma - g) / max(abs(g), 1e-12))
    d_err, g_rel = np.array(d_err), np.array(g_rel)
    check("greeks: the Bates engine's delta and gamma, sampled off its grid in the same solve, against the closed form's",
          len(d_err) == 58 and te.solves == 1 and d_err.max() < 0.002 and np.median(g_rel) < 0.01 and g_rel.max() < 0.06,
          f"{len(d_err)} options in {te.solves} solve: delta within {d_err.max():.4f}, gamma within {np.median(g_rel) * 100:.2f} % "
          f"at the median and {g_rel.max() * 100:.1f} % at worst")

    # the static-arbitrage checks price.py and live.py print (pricing.reference_free): clean on the engine's prices
    # and the closed form's, and a price pushed up by 0.002 of the forward caught
    ce, cc = pricing.reference_free(te), pricing.reference_free(tc)
    spiked = copy.deepcopy(te)
    first = [o for o in spiked.options if abs(o.days - spiked.options[0].days) < 1e-9]
    first.sort(key=lambda o: o.x)
    first[len(first) // 2].model += 0.002
    cb = pricing.reference_free(spiked)
    check("greeks: static arbitrage of the engine's priced chain (pricing.reference_free): none, and a spike is caught",
          ce.clean() and cc.clean() and not cb.clean() and ce.quotes == len(te.options),
          f"engine: {ce.summary()}; with the spike: {'; '.join(cb.problems())}")

    errs = []
    for F, K, T, sg, call in ((85000.0, 80000.0, 0.05, 0.6, True), (85000.0, 92000.0, 0.5, 0.45, False),
                              (85000.0, 85000.0, 2 / 365, 0.35, True)):
        dl, gm, vg, th = pricing.black_greeks(F, K, T, sg, call)
        P = lambda F_, s_, T_: market.black_btc(F_, K, T_, s_, call) * F_
        e = 1e-4
        fd = ((P(F * (1 + e), sg, T) - P(F * (1 - e), sg, T)) / (2 * e * F),
              (P(F * (1 + e), sg, T) - 2 * P(F, sg, T) + P(F * (1 - e), sg, T)) / (e * F) ** 2,
              (P(F, sg + 1e-6, T) - P(F, sg - 1e-6, T)) / 2e-6, -(P(F, sg, T + 1e-7) - P(F, sg, T - 1e-7)) / 2e-7)
        errs += [abs(a - b) / max(abs(b), 1e-12) for a, b in zip((dl, gm, vg, th), fd)]
    ident = []
    for o in te.options:
        if not math.isfinite(o.model_iv):
            continue
        tau = o.days / 365.0
        dl, gm, vg, th = pricing.black_greeks(o.forward, o.strike, tau, o.model_iv, o.is_call)
        ident.append(abs(dl + vg * (o.model_delta - dl) / vg - o.model_delta))     # the desk's vol = the model's
    check("greeks: Black's delta, gamma, vega and theta against finite differences; the smile delta at the model's own "
          "vol is the model's delta", max(errs) < 2e-4 and max(ident) < 1e-12,
          f"worst relative difference {max(errs):.1e}; smile delta - model delta {max(ident):.0e} over {len(ident)} options")


def test_book():
    """The book (hestonfpga/book.py): the sample book marked and risked on the desk surface; scenarios against
    the greeks; the P&L from one snapshot to the next explained."""
    from hestonfpga import book, surface
    import copy
    positions = book.read(os.path.join(HERE, "data", "sample_book.csv"))
    rows, now = market.read_snapshot(CHAIN_BTC)
    surf = surface.fit(rows, now)
    lines = book.risk(positions, rows, surf)
    tot = book.totals(lines)["total"]
    s = 0.01
    grid = book.scenarios(positions, rows, surf, spot=(-s, 0.0, s), vol=(-1.0, 0.0, 1.0), sticky="strike")
    pred_up = sum(ln.delta * ln.forward * s + 0.5 * (ln.gamma1 / (ln.forward * 0.01)) * (ln.forward * s) ** 2 for ln in lines)
    pred_dn = sum(-ln.delta * ln.forward * s + 0.5 * (ln.gamma1 / (ln.forward * 0.01)) * (ln.forward * s) ** 2 for ln in lines)
    ok = (len(lines) == len(positions) and abs(grid[1, 1]) < 1e-6
          and abs(grid[2, 1] - pred_up) < 0.05 * abs(pred_up) + 50 and abs(grid[0, 1] - pred_dn) < 0.05 * abs(pred_dn) + 50
          and abs(grid[1, 2] - tot["vega"]) < 0.05 * abs(tot["vega"]) + 20
          and any(ln.source == "between expiries" for ln in lines))
    check("book: the sample book marked on the desk surface; no shock revalues to zero, 1 % of spot and 1 vol point "
          "revalue as the greeks say", ok,
          f"{len(lines)} positions, one of them in an expiry the chain does not list; value {tot['value']:,.0f} USD, delta "
          f"{tot['delta']:.2f}; spot +1 %: {grid[2, 1]:,.0f} revalued, {pred_up:,.0f} from delta and gamma; spot -1 %: "
          f"{grid[0, 1]:,.0f} and {pred_dn:,.0f}; vol +1 point: {grid[1, 2]:,.0f} revalued, vega {tot['vega']:,.0f}")

    # a known move: every forward up 1 %, every vol up 1 point, one hour later - and the real two days before
    rows1 = [copy.copy(r) for r in rows]
    now1 = now + dt.timedelta(hours=1)
    for r in rows1:
        tau1 = (r.expiry - now1).total_seconds() / market.YEAR_SECONDS
        if tau1 <= 0:
            continue
        r.forward *= 1.01
        r.mark_iv += 0.01
        r.mark = market.black_btc(r.forward, r.strike, tau1, r.mark_iv, r.is_call)
        r.bid, r.ask = (market.black_btc(r.forward, r.strike, tau1, r.mark_iv + d, r.is_call) for d in (-0.002, 0.002))
        r.time = None
    surf1 = surface.fit(rows1, now1)
    ex = book.explain(positions, rows, surf, rows1, surf1)
    rows0, now0 = market.read_snapshot(os.path.join(os.path.dirname(HERE), "rbergomi", "data", "deribit_btc_options_2026-10-09.csv")) \
        if os.path.exists(os.path.join(os.path.dirname(HERE), "rbergomi", "data", "deribit_btc_options_2026-10-09.csv")) else (None, None)
    real = None
    if rows0 is not None:
        real = book.explain(positions, rows0, surface.fit(rows0, now0), rows, surf)
    check("book: the P&L from one snapshot to the next, explained by the first one's greeks",
          abs(ex.residual) < 0.1 * abs(ex.actual) and (real is None or abs(real.residual) < 0.1 * abs(real.actual)),
          f"forwards +1 %, vols +1 point, an hour later: {ex.actual:,.0f} USD, of it delta {ex.delta:,.0f}, gamma "
          f"{ex.gamma:,.0f}, vega {ex.vega:,.0f}, theta {ex.theta:,.0f}, residual {ex.residual:,.0f}"
          + ("" if real is None else f"; 9 to 11 October, 41 hours: {real.actual:,.0f}, residual {real.residual:,.0f}"))


def test_marks_against_trades():
    """The desk's marks against the trades of the six hours after a snapshot (saved): as close as Deribit's own."""
    import check_marks
    out = []
    for cur in ("btc", "eth"):
        rows, now = market.read_snapshot(os.path.join(HERE, "data", f"deribit_{cur}_options_2026-10-11.csv"))
        trades = check_marks.read_trades(os.path.join(HERE, "data", f"deribit_{cur}_option_trades_2026-10-11.csv"))
        res = check_marks.compare(rows, now, trades)
        tv = np.array([r[2] for r in res]); dv = np.array([r[3] for r in res]); mv = np.array([r[4] for r in res])
        half = np.array([r[8] for r in res])
        ok = np.isfinite(mv)
        hm = np.isfinite(half) & ok
        out.append((cur.upper(), len(res), np.median(np.abs(dv[ok] - tv[ok])) * 100, np.median(np.abs(mv[ok] - tv[ok])) * 100,
                    int((np.abs(dv - tv)[hm] <= half[hm]).sum()), int((np.abs(mv - tv)[hm] <= half[hm]).sum()), int(hm.sum())))
    check("desk marks against the trades of the six hours after the 11 October snapshots: about as close as "
          "Deribit's own mark", all(n > 50 and d <= 1.25 * m and wd >= 0.85 * wm for _, n, d, m, wd, wm, _ in out),
          "; ".join(f"{c}: {n} trades, median distance {d:.2f} vol points (Deribit's mark {m:.2f}), within the "
                    f"snapshot's half-spread {wd} (mark {wm}) of {nh}" for c, n, d, m, wd, wm, nh in out))


def test_price_tool(link, link_b, quick):
    """host/price.py and what it is made of: the price table against the
    closed form, a chain too large for one solve, the tool itself."""
    import contextlib
    import io
    import price

    # 1. the engine's table against the closed form's, on the real short-dated chain
    rows, now = market.read_snapshot(CHAIN_SHORT)
    cs = market.build_calib_set(rows, now, min_days=0.5)
    par = dict(kappa=12.0, theta=0.15, sigma=2.0, rho=-0.1, v0=0.09, lam=6.0, mu_j=-0.02, delta=0.08)
    cl = pde.PdeClient(link_b)
    te = pricing.price_rows(cl, rows, now, par, cs.expiries, fit_names=cs.names, lam_max=100.0)
    tc = pricing.price_rows(calib.ClosedFormPricer(), rows, now, par, cs.expiries, fit_names=cs.names)
    d_iv = np.array([abs(a.model_iv - b.model_iv) * 100 for a, b in zip(te.options, tc.options)])
    check("price table: the engine's Bates prices of the real short-dated chain against the closed form",
          len(te.options) == 58 and te.solves == 1 and np.nanmax(d_iv) < 0.25 and not te.clamped
          and sum(o.in_fit for o in te.options) == len(cs) and all(o.model > 0 for o in te.options),
          f"{len(te.options)} options in {te.solves} solve, {te.cycles} cycles: implied vols within {np.nanmax(d_iv):.3f} "
          f"vol points of the closed form")

    # 2. more sampling points than one solve takes
    T0 = dt.datetime(2026, 10, 6, 12, 0, tzinfo=dt.timezone.utc)
    big = []
    for d in (2, 5, 9, 16, 30):
        exp = T0 + dt.timedelta(days=d)
        tau = d / 365.0
        for k in range(70):
            strike = 86000.0 * math.exp((k - 34.5) * 0.9 * math.sqrt(0.09 * tau) / 10.0)
            for is_call in (False, True):
                iv = 0.30 + 0.1 * abs(math.log(86000.0 / strike))
                big.append(market.OptionRow(f"SYN-{d}-{k}-{'C' if is_call else 'P'}", exp, strike, is_call, 86000.0,
                                            market.black_btc(86000.0, strike, tau, iv, is_call), None, None, iv, 1.0))
    Tb = np.array([2, 5, 9, 16, 30]) / 365.0
    hp = {k: par[k] for k in calib.HESTON}
    tb = pricing.price_rows(pde.PdeClient(link), big, T0, hp, Tb, max_abs_x=2.0, greeks=False)
    tr = pricing.price_rows(calib.ClosedFormPricer(), big, T0, hp, Tb, max_abs_x=2.0, greeks=False)
    err = np.array([abs(a.model - b.model) * a.forward / a.strike for a, b in zip(tb.options, tr.options)])
    by_point = {}
    for o in tb.options:
        by_point.setdefault((o.expiry, o.strike), []).append(o)
    parity = max(abs((g[1].model - g[0].model) - (1.0 - g[0].strike / g[0].forward))
                 for g in (sorted(g, key=lambda o: o.is_call) for g in by_point.values()))
    check("price table: a chain of 700 options is split over several solves; calls and puts obey parity",
          len(tb.options) == 700 and tb.solves == 2 and err.max() < 2e-4 and tb.skipped == 0
          and len(by_point) == 350 and all(len(g) == 2 for g in by_point.values()) and parity < 1e-12,
          f"{len(tb.options)} options, 350 sampling points, {tb.solves} solves; worst error of a normalised price "
          f"{err.max():.1e} against the closed form; call minus put equals forward minus strike to {parity:.0e}")

    # 3. the tool, twice round, with the network replaced by the saved chain
    keep = feeds.fetch_deribit_chain
    calls = []

    def fake_fetch(currency="BTC", timeout=15.0, url=None):
        calls.append(currency)
        if len(calls) == 2:
            raise OSError("network is unreachable")          # one bad round in the middle
        return market.read_snapshot(CHAIN_SHORT)
    feeds.fetch_deribit_chain = fake_fetch
    out = io.StringIO()
    try:
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out):
            csv_path, hist = os.path.join(d, "prices.csv"), os.path.join(d, "history.csv")
            price.main(["--port", "sim", "--model", "heston", "--watch", "0.01", "--rounds", "3", "--out", csv_path,
                        "--history", hist, "--calib-solves", "30" if quick else "150", "--top", "3"])
            lines = [l for l in open(csv_path) if not l.startswith("#")]
            head = [l for l in open(csv_path) if l.startswith("#")]
            hlines = open(hist).read().splitlines()
    finally:
        feeds.fetch_deribit_chain = keep
    text = out.getvalue()
    cols = lines[0].strip().split(",")
    body = [dict(zip(cols, l.strip().split(","))) for l in lines[1:]]
    solves = [int(l.split(",")[6]) for l in hlines[1:]]
    rms = [float(l.split(",")[4]) for l in hlines[1:]]
    # the later round starts from the earlier fit: it is done sooner, or (a short budget) it gets further
    carried = solves[1] < solves[0] or (quick and rms[1] <= rms[0])
    quoted = [b for b in body if b["desk_vs_quotes"]]
    inside = sum(b["desk_vs_quotes"] == "inside" for b in quoted)
    check("host/price.py: fetch, calibrate, price, report - three rounds, one of them without a network",
          len(body) == 58 and tuple(cols) == pricing.FIELDS and len(hlines) == 3 and len(calls) == 3
          and "round skipped: OSError" in text and "SIMULATOR" in text and len(head) == 5
          and all(float(b["model"]) > 0 for b in body) and carried
          and {b["type"] for b in body} == {"call", "put"}
          and all(b["desk"] for b in body) and len(quoted) > 50 and inside == len(quoted)
          and "free of static arbitrage" in text,
          f"{len(body)} options in the table, {len(cols)} columns; rounds 1 and 3 used {solves[0]} and {solves[1]} "
          f"solves and fitted to {rms[0]:.2f} and {rms[1]:.2f} vol points (the later one starts from the earlier fit), "
          f"round 2 was skipped and said why; the desk's marks are inside the bid-ask spread for {inside} of the "
          f"{len(quoted)} quoted options")


def test_http_fetch():
    """The option chain over HTTP, from a local server: a good response, an
    error object as Deribit sends it, a server error."""
    import http.server
    import json
    import threading

    rows, now = market.read_snapshot(CHAIN_SHORT)
    good = dict(jsonrpc="2.0", result=[dict(instrument_name=r.name, underlying_price=r.forward, mark_price=r.mark,
                                            bid_price=r.bid, ask_price=r.ask, mark_iv=r.mark_iv * 100,
                                            open_interest=r.open_interest, volume=0.0, mid_price=None,
                                            creation_timestamp=int(r.time.timestamp() * 1000)) for r in rows],
                usIn=1, usOut=2, usDiff=1, testnet=False)
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["agent"] = self.headers.get("User-Agent")
            if "currency=XXX" in self.path:
                code, body = 400, dict(jsonrpc="2.0", error=dict(message="Invalid params", code=-32602))
            elif "currency=ERR" in self.path:
                code, body = 200, dict(jsonrpc="2.0", error=dict(message="too_many_requests", code=10028))
            elif "currency=HTML" in self.path:
                code, body = 200, None
            else:
                code, body = 200, good
            data = json.dumps(body).encode() if body is not None else b"<html>maintenance</html>"
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/api/v2/public/get_book_summary_by_currency?kind=option&currency="
    try:
        got, when = feeds.fetch_deribit_chain(url=base + "BTC")
        errs = {}
        for cur in ("XXX", "ERR", "HTML"):
            try:
                feeds.fetch_deribit_chain(url=base + cur)
                errs[cur] = "(no error)"
            except (OSError, ValueError) as e:
                errs[cur] = f"{type(e).__name__}: {e}"
    finally:
        srv.shutdown()
        srv.server_close()
    same = len(got) == len(rows) and all(a.name == b.name and abs(a.mark - b.mark) < 1e-12 and a.time == b.time
                                         for a, b in zip(got, rows))
    check("option chain over HTTP from a local server: a chain, and three kinds of refusal", same and when == now
          and "400" in errs["XXX"] and "too_many_requests" in errs["ERR"] and "not JSON" in errs["HTML"]
          and seen["agent"].startswith("heston-fpga"),
          f"{len(got)} options; " + "; ".join(errs.values()))


def test_websocket_feeds():
    """The websocket client against local servers that speak each venue's
    documented dialect: subscribe request, acknowledgements, heartbeats,
    trades, and a dropped connection."""
    try:
        import websockets
    except ImportError as e:
        print(f"[skip] websocket client against local servers: {e}")
        return
    import asyncio
    import json

    T0 = 1_791_100_000

    def trade_msgs(venue, k):
        """one message carrying trade number k (two trades for kraken's batched form)"""
        price = 85000.0 + k
        iso = dt.datetime.fromtimestamp(T0 + k, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.250000Z")
        if venue == "coinbase":
            return {"type": "match", "trade_id": k, "sequence": 50 + k, "maker_order_id": "a", "taker_order_id": "b",
                    "time": iso, "product_id": "BTC-USD", "size": "0.01", "price": f"{price:.2f}", "side": "sell"}
        if venue == "kraken":
            return {"channel": "trade", "type": "update", "data": [
                {"symbol": "BTC/USD", "side": "buy", "price": price, "qty": 0.01, "ord_type": "market",
                 "trade_id": k, "timestamp": iso}]}
        if venue == "deribit":
            return {"jsonrpc": "2.0", "method": "subscription", "params": {
                "channel": "trades.BTC-PERPETUAL.100ms", "data": [
                    {"trade_seq": k, "trade_id": str(k), "timestamp": (T0 + k) * 1000 + 250, "tick_direction": 2,
                     "price": price, "mark_price": price, "instrument_name": "BTC-PERPETUAL",
                     "index_price": price, "direction": "sell", "amount": 10, "contracts": 1}]}}
        return {"e": "trade", "E": (T0 + k) * 1000 + 251, "s": "BTCUSDT", "t": k, "p": f"{price:.2f}", "q": "0.01",
                "T": (T0 + k) * 1000 + 250, "m": True, "M": True}

    preamble = {
        "coinbase": [{"type": "subscriptions", "channels": [{"name": "matches", "product_ids": ["BTC-USD"]}]}],
        "kraken": [{"channel": "status", "type": "update", "data": [{"api_version": "v2", "system": "online"}]},
                   {"method": "subscribe", "result": {"channel": "trade", "symbol": "BTC/USD"}, "success": True},
                   {"channel": "heartbeat"}],
        "deribit": [{"jsonrpc": "2.0", "id": 1, "result": ["trades.BTC-PERPETUAL.100ms"], "testnet": False}],
        "binance": [],
    }
    want_sub = {
        "coinbase": lambda m: m.get("type") == "subscribe" and m.get("product_ids") == ["BTC-USD"] and "matches" in m.get("channels", []),
        "kraken": lambda m: m.get("method") == "subscribe" and m["params"]["channel"] == "trade" and m["params"]["symbol"] == ["BTC/USD"],
        "deribit": lambda m: m.get("method") == "public/subscribe" and m["params"]["channels"] == ["trades.BTC-PERPETUAL.100ms"],
    }

    async def scenario(venue):
        state = dict(conn=0, sub_ok=True, path="")

        async def handler(ws):
            state["conn"] += 1
            first = state["conn"] == 1
            state["path"] = ws.request.path if hasattr(ws, "request") else ws.path     # websockets >= 13, older
            if venue in want_sub:
                state["sub_ok"] &= bool(want_sub[venue](json.loads(await ws.recv())))
            for m in preamble[venue]:
                await ws.send(json.dumps(m))
            await ws.send("not json at all")
            for k in (range(0, 3) if first else range(3, 6)):
                await ws.send(json.dumps(trade_msgs(venue, k)))
            if first:
                return                              # drop the connection: the client must come back
            await ws.wait_closed()

        got, notes = [], []
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}" + ("/ws/btcusdt@trade" if venue == "binance" else "")
            agen = feeds.live_trades(venue, url=url, on_status=notes.append)
            async for tr in agen:
                got.append(tr)
                if len(got) == 6:
                    break
            await agen.aclose()                     # closes the socket now rather than at garbage collection
        exp = [(T0 + k + 0.25, 85000.0 + k) for k in range(6)]
        ok = (len(got) == 6 and all(abs(g[0] - e[0]) < 1e-3 and abs(g[1] - e[1]) < 1e-9 for g, e in zip(got, exp))
              and state["conn"] == 2 and state["sub_ok"] and any("reconnecting" in n for n in notes)
              and (venue != "binance" or state["path"] == "/ws/btcusdt@trade"))
        return ok

    oks = {v: asyncio.run(asyncio.wait_for(scenario(v), 30)) for v in ("coinbase", "kraken", "deribit", "binance")}
    check("websocket client against local servers speaking each venue's documented dialect", all(oks.values()),
          ", ".join(f"{v} {'ok' if o else 'FAILED'}" for v, o in oks.items()) + "; includes a dropped connection each")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    link, info, link_b, info_b = test_link()
    test_pde(link)
    test_grids_and_bates(link, link_b)
    test_calibration_synthetic(link, args.quick)
    test_calibration_bates(link_b, args.quick)
    test_otm_and_clock(link_b, args.quick)
    test_jump_terms(link_b, args.quick)
    test_law_fit(args.quick)
    test_desk_surface(args.quick)
    test_greeks(link_b)
    test_book()
    test_marks_against_trades()
    scs = test_chain(link, args.quick)
    if not args.quick:
        test_short_chain(link_b, scs)
    test_filter(link, info)
    test_filter_jumps(link_b, info_b)
    test_ticks()
    test_bars()
    test_parsers()
    test_itch()
    test_saver()
    test_fast_path_cost()
    test_sharing_the_link()
    test_replay_paths(link, info)
    test_live_loop("heston")
    if not args.quick:
        test_live_loop("bates", ["--model", "bates", "--pf-jumps", "500,-0.002,0.01"], CHAIN_SHORT, "Bates")
    test_price_tool(link, link_b, args.quick)
    test_http_fetch()
    test_serial_path("heston")
    if not args.quick:
        test_serial_path("bates")
    test_usb_link()
    test_tcp_link()
    test_reference_free()
    test_websocket_feeds()
    print(f"\n{sum(results)} of {len(results)} checks passed in {time.time() - t0:.0f} s")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
