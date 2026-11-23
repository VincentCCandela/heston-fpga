#!/usr/bin/env python3
"""Host software of the rough Bergomi build, on the simulated device.

    python3 rbergomi/host/selftest_rb.py

  1. registers of the simulated device: widths, read-back, identification
  2. a solve through the byte protocol = the model run directly on the same words, cycle count included
  3. the histogram method: edge prices = the average payoff of the simulated paths, to rounding
  4. strikes between edges: interpolated implied vols against direct Monte Carlo on the same paths
  5. the calibrator recovers known parameters from prices the engine made itself
  6. the chain loader on both saved Deribit chains
  7. antithetic pairs: how much they save, on the engine's own paths
  8. a chain with many quotes: the reads behind the wait fit the board's receive FIFO
  9. live chains without the network: a local stand-in for Deribit, snapshots, thinning
 10. path statistics: a path solve through the byte protocol = the model, every histogram
 11. their edge prices = the average payoff of the engine's own paths, for every statistic, the
     knocked and the surviving paths; knock-in + knock-out = all; leaving the knocked paths out
     changes no surviving path's histogram
 12. strikes between edges: interpolated prices on path statistics against direct Monte Carlo
 13. the kernel's cutoff: the scheme's variance against the closed form, a martingale on the engine
 14. jumps: the histograms' price against the exact average over the engine's own paths, and with
     eta = 0 against Merton's formula; repricing = a new solve
 15. the calibrator recovers the cutoff and the jumps from prices the engine made itself
 16. the board over Wi-Fi, through a stand-in for its ESP-01S: a solve over TCP = in-process, one
     program at a time, another build or a silent board behind the module told apart
 17. the checks that need no reference: static arbitrage of the prices, E[F_T/F_0] = 1 in standard
     errors from independent seeds, the prices' standard errors from the same seeds
"""
from __future__ import annotations

import datetime as dt
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rbfpga import calib, chain, client, session, simdev    # noqa: E402
from hestonfpga import link as lk                           # noqa: E402
import rb_fixed as rf                                       # noqa: E402
from kernel import make_schedule, model_variance, scheme_coefs, scheme_variance   # noqa: E402
from rb_float import RbParams, implied_vol                  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


def test_registers():
    L, info = session.connect("sim")
    ok = info["id"] == simdev.ID_TOP and (info["P"], info["NF"], info["LNM"]) == (6, 8, 5)
    L.write(0x0001, [0xFFFFFFFF, 0xFFFFFFFF, 0xDEADBEEF, 3, 0x0003FFFF, 0x00020000])
    back = L.read(0x0001, 9)
    want = [0x1F, 0xFFFFFF, 0xDEADBEEF, 3, 0xFFFFFFFF, 0xFFFE0000, 0, 0x52425247,
            (10 << 28) | (4 << 24) | (8 << 20) | (5 << 16) | (8 << 8) | 6]
    ok &= back == want
    dev = info["device"]
    L.write(0x400 + 16 + 8, [123])                     # d_8: the build has 8 factors, so no such word
    ok &= 24 not in dev.seg.get(0, {})
    ok &= L.read(0xC000, 4)[1] == 50_000_000 and L.read(0x0400, 1) == [0]
    check("simulated device: register widths, read-back, identification", ok,
          f"registers 1..9 read back {['%x' % v for v in back]}")


def small_problem(P=2, NF=8, LNM=4):
    cfg = rf.RbConfig(P=P, NF=NF, LNM=LNM)
    L, info = session.connect("sim", cfg=cfg)
    return L, info, client.RbClient(L, info)


def test_protocol():
    L, info, cl = small_problem()
    sch = make_schedule(np.array([2, 7, 30]) / 365.0, per_expiry=12, min_steps=4)
    p = RbParams(H=0.08, eta=1.7, rho=-0.6, xi0=[0.3, 0.25, 0.2])
    k = np.array([-0.1, 0.0, 0.05, -0.2, 0.1, -0.3, 0.2])
    seg = np.array([0, 0, 0, 1, 1, 2, 2])
    res = cl.solve(sch, p, npaths=320, k=k, seg=seg, call=k > 0, seed=0xABCD1234)
    dev = info["device"]
    ref = rf.RbEngine(cl.cfg).run(res.inp)
    n = sch.nseg * rf.NB
    same = np.array_equal(dev.cnt[:n], ref.cnt.reshape(-1)) and np.array_equal(dev.s1[:n], ref.s1.reshape(-1))
    ok = same and res.cycles == ref.cycles == res.expected_cycles and res.status == 2
    check("a solve through the byte protocol = the model on the same words", ok,
          f"{n} histogram entries {'identical' if same else 'DIFFERENT'}, cycles {res.cycles} "
          f"(model {ref.cycles}, predicted {res.expected_cycles}), status {res.status:#x}")
    return cl, sch, p


def engine_f(X: np.ndarray) -> np.ndarray:
    """f = 2^X as the histogram unit computes it (Q8.24), from X in engine units."""
    mf, nf = rf.pow2_parts(X, rf.XF)
    fs = nf + (rf.FF - rf.TM)
    return np.where(fs >= 0, mf << np.clip(fs, 0, 14), rf.rnd_var(mf, np.maximum(-fs, 1)))


def test_edges_and_interpolation():
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    sch = make_schedule(np.array([1, 7, 45]) / 365.0, per_expiry=32, min_steps=4)
    p = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)
    hist = client.plan_hist(sch, p.xi0, [], [])
    inp, plan = rf.make_words(sch, p, cfg, nbatch=256, anti=True, hist=hist)
    out = rf.RbEngine(cfg).run(inp, keep_paths=True)
    Xp = out.state["paths_X"]                                  # (nseg, npaths), engine units
    worst_edge = 0.0
    worst_ideal = 0.0
    for s in range(sch.nseg):
        k_e, put_e = rf.edge_prices(out, plan, s)
        f = engine_f(Xp[s]).astype(float) / float(1 << rf.FF)
        X2 = Xp[s] / float(1 << rf.XF)
        for j in range(8, rf.NB - 8, 16):
            k2 = k_e[j - 1] / math.log(2.0)
            m = X2 < k2
            direct = float(np.sum(1.0 - f[m] * 2.0 ** -k2)) / len(f)
            ideal = float(np.mean(np.maximum(1.0 - 2.0 ** (X2 - k2), 0.0)))
            worst_edge = max(worst_edge, abs(direct - put_e[j - 1]))
            worst_ideal = max(worst_ideal, abs(ideal - put_e[j - 1]))
    check("edge prices = the average payoff of the engine's own paths", worst_edge < 1e-12,
          f"worst |difference| {worst_edge:.1e}; against exact 2^X instead of the 2^x table {worst_ideal:.1e}")
    # strikes between edges: the client's interpolation against direct Monte Carlo on the same paths
    L, info = session.connect("sim", cfg=cfg)
    cl = client.RbClient(L, info)
    # The direct price at k is a step function at the level of single paths (every path's X is a
    # kink); between two edges the client's price is smooth.  The difference is therefore measured
    # against the Monte Carlo standard error at the same strike (antithetic pairs averaged first).
    worst = worst_ratio = 0.0
    nq = 0
    for s in range(sch.nseg):
        T = sch.expiries[s]
        sd = math.sqrt(0.25 * T)
        ks = np.linspace(-2.5 * sd, 2.0 * sd, 23)
        res = cl.solve(sch, p, npaths=256 * cfg.batch, k=ks, seg=np.full(len(ks), s), call=ks > 0,
                       seed=inp.seed, hist=hist)
        X = Xp[s] / float(1 << rf.XF) * math.log(2.0)
        for kk, iv in zip(ks, res.iv):
            e = np.exp(X - kk)
            pay = np.maximum(e - 1.0, 0.0) if kk > 0 else np.maximum(1.0 - e, 0.0)
            pr = pay.mean()
            se = pay.reshape(-1, 2).mean(axis=1).std(ddof=1) / math.sqrt(len(pay) // 2)
            iv_direct = implied_vol(pr, kk, T, call=kk > 0)
            iv_se = implied_vol(pr + se, kk, T, call=kk > 0) - iv_direct
            if np.isfinite(iv_direct) and np.isfinite(iv_se):
                worst = max(worst, abs(iv - iv_direct))
                worst_ratio = max(worst_ratio, abs(iv - iv_direct) / iv_se)
                nq += 1
    check("strikes between edges: interpolated implied vol against direct Monte Carlo on the same paths",
          worst_ratio < 0.1, f"{nq} strikes from -2.5 to +2 sd, worst |difference| {worst * 100:.4f} vol pts = "
          f"{worst_ratio:.3f} Monte Carlo standard errors")


def test_calibration():
    L, info, cl = small_problem(P=2, NF=8, LNM=4)
    T = np.array([1, 3, 10]) / 365.0
    true = RbParams(H=0.08, eta=1.8, rho=-0.35, xi0=np.array([0.20, 0.26, 0.30]))
    k, ei = [], []
    for s, t in enumerate(T):
        sd = math.sqrt(0.25 * t)
        for m in (-2.0, -1.2, -0.6, -0.2, 0.2, 0.6, 1.2):
            k.append(m * sd)
            ei.append(s)
    k, ei = np.array(k), np.array(ei)
    sch = cl.schedule(T, per_expiry=24)
    hist = client.plan_hist(sch, true.xi0, k, ei)
    mk = cl.solve(sch, true, npaths=4096, k=k, seg=ei, call=k > 0, seed=0x5EED1234, hist=hist)
    q = chain.Quotes(names=[f"q{i}" for i in range(len(k))], expiries=T, ei=ei, k=k, is_call=k > 0, iv=mk.iv,
                     half_spread=np.full(len(k), 0.005), strike=np.exp(k), forward=np.ones(len(k)))
    t0 = time.time()
    fit = calib.calibrate(cl, q, start=RbParams(H=0.2, eta=1.0, rho=0.0, xi0=calib.bootstrap_xi0(q)),
                          npaths=4096, per_expiry=24, max_solves=250)
    f = fit.params
    ok = abs(f.H - true.H) < 0.01 and abs(f.eta - true.eta) < 0.05 and abs(f.rho - true.rho) < 0.02 and fit.rms < 2e-4
    check("the calibrator recovers parameters from the engine's own prices", ok,
          f"H {f.H:.4f} (true {true.H}), eta {f.eta:.4f} ({true.eta}), rho {f.rho:+.4f} ({true.rho}), "
          f"rms {fit.rms * 100:.4f} vol pts, {fit.solves} solves, {time.time() - t0:.0f} s")


def test_chains():
    ok = True
    notes = []
    for name in ("deribit_btc_options_2026-10-06_short.csv", "deribit_btc_options_2026-10-04.csv"):
        rows, now = chain.read_snapshot(os.path.join(ROOT, "host", "data", name))
        q = chain.build_quotes(rows, now)
        otm = bool(np.all((q.k >= 0) == q.is_call))
        ok &= len(q) > 30 and otm and bool(np.all((q.iv > 0.05) & (q.iv < 3.0))) and bool(np.all(np.diff(q.expiries) > 0))
        ok &= bool(np.all(np.diff(q.ei) >= 0))
        notes.append(f"{name}: {len(rows)} rows -> {len(q)} quotes, {len(q.expiries)} expiries")
    check("chain loader on the saved Deribit chains", ok, "; ".join(notes))


def _row_close(a, b) -> bool:
    """Two option rows alike, numbers to the 10 significant digits a snapshot file keeps."""
    for f in ("name", "expiry", "strike", "is_call", "time"):
        if getattr(a, f) != getattr(b, f):
            return False
    for f in ("forward", "mark", "mark_iv", "open_interest", "bid", "ask"):
        u, v = getattr(a, f), getattr(b, f)
        if (u is None) != (v is None) or (u is not None and not math.isclose(u, v, rel_tol=1e-9)):
            return False
    return True


def test_live_offline():
    """--live without the network: a local server answers like Deribit's get_book_summary_by_currency
    with a saved chain.  The fetched rows must equal the saved ones, a snapshot must read back the same,
    an error response must be refused, and a chain over max_quotes must keep every expiry."""
    import csv
    import http.server
    import io
    import json
    import tempfile
    import threading
    from rb_float import call_black, put_black
    path = os.path.join(ROOT, "host", "data", "deribit_btc_options_2026-10-06_short.csv")
    rows, now = chain.read_snapshot(path)
    with open(path) as f:
        recs = list(csv.DictReader(io.StringIO("".join(l for l in f if not l.startswith("#")))))

    def number(key, v):
        if v in (None, ""):
            return None
        return int(v) if key == "creation_timestamp" else (v if key == "instrument_name" else float(v))
    good = json.dumps(dict(jsonrpc="2.0", result=[{key: number(key, v) for key, v in r.items()} for r in recs],
                           usIn=0, usOut=0, usDiff=0, testnet=False)).encode()
    bad = json.dumps(dict(jsonrpc="2.0", error=dict(code=10004, message="currency not supported"))).encode()

    class Deribit(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = good if self.path.endswith("BTC") else bad
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), Deribit)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/"
    try:
        got, when = chain.fetch_deribit(url=base + "BTC")
        try:
            chain.fetch_deribit(url=base + "XYZ")
            refused = False
        except ValueError:
            refused = True
    finally:
        srv.shutdown()
    same = got == rows and when == max(r.time for r in rows)
    with tempfile.TemporaryDirectory() as d:
        chain.save_snapshot(os.path.join(d, "s.csv"), got, when, note="selftest")
        back, when2 = chain.read_snapshot(os.path.join(d, "s.csv"))
    round_trip = when2 == when and len(back) == len(got) and all(_row_close(a, b) for a, b in zip(back, got))
    # a full chain: 12 expiries x 61 out-of-the-money strikes, more than max_quotes
    t0 = dt.datetime(2026, 10, 9, 8, 0, tzinfo=dt.timezone.utc)
    big = []
    for days in (1, 2, 3, 7, 14, 21, 30, 60, 90, 120, 180, 270):
        exp = t0 + dt.timedelta(days=days)
        tau = days / 365.0
        for x in np.linspace(-0.6, 0.6, 61):
            K = round(60000.0 * math.exp(x))
            k = math.log(K / 60000.0)
            iv = 0.5 + 0.2 * k * k
            call = k >= 0.0
            mark = float(call_black(k, iv * iv * tau) if call else put_black(k, iv * iv * tau)) * K / 60000.0
            name = f"BTC-{exp.day}{['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'][exp.month - 1]}{exp.year % 100}-{K}-{'C' if call else 'P'}"
            big.append(chain.OptionRow(name, exp, float(K), call, 60000.0, mark, None, None, iv))
    q_all = chain.build_quotes(big, t0, max_quotes=10_000)
    q = chain.build_quotes(big, t0, max_quotes=256)
    per = np.bincount(q.ei, minlength=len(q.expiries))
    ends = all(q.k[q.ei == s].min() == q_all.k[q_all.ei == s].min() and q.k[q.ei == s].max() == q_all.k[q_all.ei == s].max()
               for s in range(len(q.expiries)))
    thin = len(q) <= 256 < len(q_all) and len(q.expiries) == len(q_all.expiries) == 12 and per.min() > 0 and ends
    check("live chains without the network: fetch, snapshot, errors, thinning", same and round_trip and refused and thin,
          f"{len(got)} rows fetched = the saved file's; written and read back to 10 digits "
          f"{'(the format of host/hestonfpga/market.py)' if round_trip else 'DIFFERENT'}; "
          f"an error response {'refused' if refused else 'ACCEPTED'}; {len(q_all)} quotes in 12 expiries thinned to "
          f"{len(q)} ({per.min()} to {per.max()} per expiry, the wings kept)")


def test_antithetic():
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    sch = make_schedule([7 / 365.0], per_expiry=32, min_steps=4)
    p = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)
    ks = np.array([-0.1, -0.05, 0.0, 0.05])
    est = {True: [], False: []}
    for anti in (True, False):
        for rep in range(12):
            inp, plan = rf.make_words(sch, p, cfg, nbatch=32, seed=0x1000 + rep, anti=anti)
            out = rf.RbEngine(cfg).run(inp, keep_paths=True)
            X = out.state["paths_X"][0] / float(1 << rf.XF) * math.log(2.0)
            e = np.exp(X[:, None] - ks[None, :])
            est[anti].append(np.where(ks > 0, np.maximum(e - 1, 0).mean(axis=0), np.maximum(1 - e, 0).mean(axis=0)))
    ratio = np.var(np.array(est[False]), axis=0, ddof=1) / np.var(np.array(est[True]), axis=0, ddof=1)
    check("antithetic pairs on the engine's paths: variance of the price estimates, off / on", bool(np.all(ratio > 1.0)),
          ", ".join(f"k={kk:+.2f}: {r:.1f}x" for kk, r in zip(ks, ratio)) + " (12 seeds each; a ratio is noisy)")


def test_fifo():
    """A chain with many quotes: every transfer's commands behind its first wait or read fit the board's
    receive FIFO, and splitting the reads changes no result."""
    L, info, cl = small_problem()
    sent = []
    L.on_transfer = lambda tx, rx: sent.append(bytes(tx))
    T = np.arange(1, 17) / 365.0
    sch = make_schedule(T, per_expiry=4, min_steps=2)
    k = np.concatenate([np.linspace(-2.0, 1.5, 12) * math.sqrt(0.25 * t) for t in T])
    seg = np.repeat(np.arange(len(T)), 12)
    p = RbParams(H=0.1, eta=1.2, rho=-0.5, xi0=0.25)
    res = cl.solve(sch, p, npaths=64, k=k, seg=seg, call=k > 0)
    worst = max(client.queued_bytes(tx) for tx in sent)
    queue = client.QUEUE
    try:
        client.QUEUE = 1 << 20                          # everything in one transfer (fine on the simulator)
        one = cl.solve(sch, p, npaths=64, k=k, seg=seg, call=k > 0)
    finally:
        client.QUEUE = queue
    unsplit = client.queued_bytes(sent[-1])
    ok = res.transfers > 1 and worst <= client.QUEUE < client.FIFO_BYTES < unsplit and \
        np.array_equal(res.iv, one.iv, equal_nan=True) and one.transfers == 1
    check("a chain with many quotes fits the board's receive FIFO", ok,
          f"{len(k)} quotes: {res.transfers} transfers, at most {worst} bytes queued (FIFO {client.FIFO_BYTES}); "
          f"in one transfer {unsplit}; same prices either way")


PS = rf.PathSpec
PATH_SPECS = [PS("fwd", up=1.15, down=0.9), PS("max"), PS("avg", window=True, up=1.25), PS("min", window=True)]


def path_R(out: rf.EngineOutput, plan: rf.HostPlan) -> np.ndarray:
    """Every path's statistic as the histograms value it (f = 2^key, or the Asian key): (nseg, npaths)."""
    K = out.state["paths_key"]
    R = np.zeros(K.shape)
    for s in range(K.shape[0]):
        if plan.key[s] == rf.KEY_AVG:
            R[s] = (np.maximum(K[s], 0) >> (rf.XF - rf.FF)).astype(float) * plan.f_scale(s)
        else:
            R[s] = rf.pow2_f(K[s])[0].astype(float) / float(1 << rf.FF)
    return R


def test_path_protocol():
    L, info, cl = small_problem()
    sch = make_schedule(np.array([7, 30, 60, 91]) / 365.0, per_expiry=16, min_steps=4)
    p = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)
    ps = cl.solve_paths(sch, p, 1 << 11, PATH_SPECS, ki=True, seed=0x7A7B5EED)
    ref = rf.RbEngine(cl.cfg).run(ps.inp)
    same = np.array_equal(ps.cnt, ref.cnt) and np.array_equal(ps.s1, ref.s1)
    tot = all(ps.cnt[s, -1] + ps.cnt[sch.nseg + s, -1] == ps.npaths for s in range(sch.nseg))
    ok = same and tot and ps.cycles == ref.cycles == ps.expected_cycles and ps.status == 2 and ps.transfers == 1
    check("a path solve through the byte protocol = the model on the same words", ok,
          f"{ps.inp.nslot} histograms ({sch.nseg} expiries and their knocked paths) "
          f"{'identical' if same else 'DIFFERENT'}, every path in one of each pair: {tot}; cycles {ps.cycles} "
          f"(predicted {ps.expected_cycles}), one transfer")


def test_path_edges():
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    L, info = session.connect("sim", cfg=cfg)
    cl = client.RbClient(L, info)
    sch = make_schedule(np.array([7, 30, 60, 91]) / 365.0, per_expiry=16, min_steps=4)
    p = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)
    ps = cl.solve_paths(sch, p, 128 * cfg.batch, PATH_SPECS, ki=True, seed=0x1EDCE5)
    out = rf.RbEngine(cfg).run(ps.inp, keep_paths=True)
    R, kn = path_R(out, ps.plan), out.state["paths_knocked"]
    worst = 0.0
    for s in range(sch.nseg):
        key_edge = (ps.plan.x0[s] + np.arange(1, rf.NB) * ps.plan.width[s]) * float(1 << rf.XF)
        for which, m in (("out", ~kn[s]), ("in", kn[s]), ("all", np.ones_like(kn[s]))):
            E, put = ps.edge_put(s, which)
            for j in range(4, rf.NB - 4, 9):
                below = out.state["paths_key"][s] < key_edge[j]          # the path's bin is below edge j + 1
                direct = float(np.sum(np.where(below & m, E[j] - R[s], 0.0))) / R.shape[1]
                worst = max(worst, abs(direct - put[j]))
    io = max(abs(ps.call(s, K, "in") + ps.call(s, K, "out") - ps.call(s, K, "all"))
             for s in range(sch.nseg) for K in (0.9, 1.0, 1.1) if ps.plan.edges(s)[1] < K < ps.plan.edges(s)[-2])
    drop = cl.solve_paths(sch, p, 128 * cfg.batch, PATH_SPECS, ki=False, seed=0x1EDCE5)
    same_out = np.array_equal(drop.cnt, ps.cnt[:sch.nseg]) and np.array_equal(drop.s1, ps.s1[:sch.nseg])
    fwd = ps.mean(0, "all")
    ok = worst < 1e-12 and io < 1e-12 and same_out and abs(fwd - 1.0) < 0.01
    check("path statistics: edge prices = the average payoff of the engine's own paths", ok,
          f"forward, maximum, Asian average, minimum, for the surviving, knocked and all paths: worst |difference| "
          f"{worst:.1e}; knock-in + knock-out - all {io:.1e}; knocked paths left out: the surviving paths' histograms "
          f"{'identical' if same_out else 'DIFFERENT'}; E[F_T/F_0] {fwd:.4f}")


def test_path_interpolation():
    """PathSolve's prices between edges (a linear density in the bin, with its count and mean) against
    direct Monte Carlo on the same paths, measured in Monte Carlo standard errors.  A digital's
    payoff jumps inside the bin, where the paths' distribution is a staircase the histogram cannot
    see: its error relative to the standard error is about sqrt(bin share / p(1 - p)), a third for
    bins of 3 % of the paths, whatever the number of paths.  Calls and puts integrate the staircase."""
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    L, info = session.connect("sim", cfg=cfg)
    cl = client.RbClient(L, info)
    sch = make_schedule(np.array([7, 30, 60, 91]) / 365.0, per_expiry=16, min_steps=4)
    p = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25)
    ps = cl.solve_paths(sch, p, 256 * cfg.batch, PATH_SPECS, ki=True, seed=0x5EED0042)
    out = rf.RbEngine(cfg).run(ps.inp, keep_paths=True)
    R, kn = path_R(out, ps.plan), out.state["paths_knocked"]
    worst = {"put": 0.0, "call": 0.0, "digital": 0.0}
    worst_lin = 0.0
    n = 0
    for s in range(sch.nseg):
        E = ps.plan.edges(s)
        lo, hi = np.quantile(R[s], [0.03, 0.97])
        for K in np.linspace(max(lo, E[3]), min(hi, E[-4]), 41):
            for which, m in (("out", ~kn[s]), ("in", kn[s])):
                if m.sum() < 200:
                    continue
                for kind, pay in (("put", np.where(m, np.maximum(K - R[s], 0.0), 0.0)),
                                  ("call", np.where(m, np.maximum(R[s] - K, 0.0), 0.0)),
                                  ("digital", np.where(m & (R[s] >= K), 1.0, 0.0))):
                    v = pay.reshape(-1, 2).mean(axis=1)                       # antithetic pairs
                    se = v.std(ddof=1) / math.sqrt(len(v))
                    if se <= 0.0:
                        continue
                    got = {"put": ps.put, "call": ps.call, "digital": ps.prob_above}[kind](s, K, which)
                    # the plain chord between the two edge prices, for comparison
                    j = int(np.searchsorted(E, K, side="right"))
                    t = (K - E[j - 1]) / (E[j] - E[j - 1])
                    f_e = {"put": lambda x: ps.put(s, x, which), "call": lambda x: ps.call(s, x, which),
                           "digital": lambda x: ps.prob_above(s, x, which)}[kind]
                    chord = (1 - t) * f_e(E[j - 1]) + t * f_e(E[j])
                    worst[kind] = max(worst[kind], abs(got - pay.mean()) / se)
                    worst_lin = max(worst_lin, abs(chord - pay.mean()) / se)
                    n += 1
    ok = max(worst["put"], worst["call"]) < 0.25 and worst["digital"] < 0.5
    check("path statistics: strikes between edges, interpolated prices against direct Monte Carlo", ok,
          f"{n} prices on the four statistics, surviving and knocked paths: worst {worst['call']:.3f} standard "
          f"errors for calls, {worst['put']:.3f} for puts, {worst['digital']:.3f} for digitals (the chord between "
          f"the edge prices: {worst_lin:.3f})")


def test_cutoff():
    sch = make_schedule(np.array([1, 7, 30, 91, 365]) / 365.0, per_expiry=24, min_steps=4)
    worst = 0.0
    for H, lg in ((0.1, 5.0), (0.25, 5.0), (0.05, 20.0), (0.4, 1.0)):
        co = scheme_coefs(sch, H, 8, lg=lg)
        v = scheme_variance(sch, co.c1, co.c2, co.d, co.a)
        worst = max(worst, float(np.abs(v[1:] / model_variance(sch.times[1:], H, lg) - 1.0).max()))
    L, info, cl = small_problem(P=2, NF=8, LNM=4)
    sch = cl.schedule(np.array([2, 30, 182]) / 365.0, per_expiry=16)
    res = cl.solve(sch, RbParams(H=0.2, eta=3.5, rho=-0.3, xi0=0.16, lg=6.0), 1 << 15, seed=0x00C0FFEE)
    n = res.npaths
    sd = np.sqrt(np.expm1(0.16 * sch.expiries * 3.0) / n)          # a generous bound on the standard error
    ok = worst < 5e-3 and bool(np.all(np.abs(res.mean_forward - 1.0) < 4.0 * sd)) and res.status == 2
    check("the kernel's cutoff: Var Y of the scheme against the closed form; E[F_T/F_0] = 1 on the engine", ok,
          f"worst relative difference {worst:.1e} (the sum of exponentials' fit); E[F_T/F_0] - 1 = "
          + ", ".join(f"{m - 1.0:+.1e}" for m in res.mean_forward))


def _merton(k, T, w, lam, mu, delta, call):
    """Out-of-the-money price under Black-Scholes with total variance w plus Merton jumps."""
    kbar = math.expm1(mu + 0.5 * delta * delta)
    lt = lam * T
    tot = 0.0
    for n in range(int(lt + 10.0 * math.sqrt(lt) + 20.0)):
        pn = math.exp(-lt + n * math.log(lt) - math.lgamma(n + 1.0))
        m = -lam * kbar * T + n * mu - 0.5 * w
        v = w + n * delta * delta
        sv = math.sqrt(v)
        d2 = (m - k) / sv
        F = math.exp(m + 0.5 * v - k)
        tot += pn * (F * client.ncdf(d2 + sv) - client.ncdf(d2) if call else client.ncdf(-d2) - F * client.ncdf(-d2 - sv))
    return float(tot)


def _path_jump_price(X, k, lt, mu, delta, call):
    """The jumps' price averaged over given paths X = ln(F_T/F_0), exactly, lt jumps expected:
    (mean, standard error)."""
    kbar = math.expm1(mu + 0.5 * delta * delta)
    pay = np.zeros(len(X))
    for n in range(int(lt + 8.0 * math.sqrt(lt) + 10.0) + 1):
        pn = math.exp(-lt + n * math.log(lt) - math.lgamma(n + 1.0))
        mn = n * mu - lt * kbar
        if n == 0:
            e = np.exp(X + mn - k)
            pay += pn * (np.maximum(e - 1.0, 0.0) if call else np.maximum(1.0 - e, 0.0))
            continue
        sd = math.sqrt(n) * delta
        y = k - X
        d2 = (mn - y) / sd
        F = np.exp(mn + 0.5 * sd * sd - y)
        pay += pn * (F * client.ncdf(d2 + sd) - client.ncdf(d2) if call else client.ncdf(-d2) - F * client.ncdf(-d2 - sd))
    pairs = pay.reshape(-1, 2).mean(axis=1)                         # antithetic pairs
    return float(pay.mean()), float(pairs.std(ddof=1) / math.sqrt(len(pairs)))


def test_jumps():
    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    L, info = session.connect("sim", cfg=cfg)
    cl = client.RbClient(L, info)
    T = np.array([1, 7, 45, 182]) / 365.0
    sch = make_schedule(T, per_expiry=24, min_steps=4)
    notes = []
    ok = True
    for p in (RbParams(H=0.15, eta=2.5, rho=-0.3, xi0=[0.25, 0.1, 0.2, 0.3], lg=4.0, lam=15.0, mu_j=0.0, delta=0.05),
              RbParams(H=0.1, eta=0.0, rho=0.0, xi0=0.2, lam=4.0, mu_j=-0.08, delta=0.1)):
        ks, ss = [], []
        for s_, t in enumerate(T):
            sd = math.sqrt(0.25 * t + p.lam * t * (p.delta ** 2 + p.mu_j ** 2))
            for z in (-2.5, -1.5, -0.6, -0.1, 0.3, 1.0, 2.0):
                ks.append(z * sd)
                ss.append(s_)
        ks, ss = np.array(ks), np.array(ss)
        hist = client.plan_hist(sch, p.xi0, ks, ss)
        res = cl.solve(sch, p, npaths=512 * cfg.batch, k=ks, seg=ss, call=ks > 0, seed=0x51A1E5ED, hist=hist)
        inp, plan = rf.make_words(sch, p, cfg, nbatch=512, seed=0x51A1E5ED, anti=True, hist=hist)
        out = rf.RbEngine(cfg).run(inp, keep_paths=True)
        X = out.state["paths_X"] / float(1 << rf.XF) * math.log(2.0)        # ln(F_T/F_0), per expiry and path
        means = client.jump_means(plan, p.lam)              # the variance curve's clock (a flat curve: lam T)
        worst_h = worst_m = 0.0
        for q, (kk, s_) in enumerate(zip(ks, ss)):
            exact, se = _path_jump_price(X[s_], kk, means[s_], p.mu_j, p.delta, kk > 0)
            worst_h = max(worst_h, abs(res.price[q] - exact) / se)
            if p.eta == 0.0:
                ref = _merton(kk, T[s_], 0.2 * T[s_], p.lam, p.mu_j, p.delta, kk > 0)
                worst_m = max(worst_m, abs(exact - ref) / se)
        again = cl.solve(sch, dataclasses_replace(p, lam=0.0), npaths=512 * cfg.batch, k=ks, seg=ss, call=ks > 0,
                         seed=0x51A1E5ED, hist=hist, full=True).reprice(p.lam, p.mu_j, p.delta)
        same = np.array_equal(again[0], res.price)
        ok &= worst_h < 0.2 and worst_m < 4.0 and same
        notes.append(f"eta {p.eta}: histograms against the exact average over the same paths, worst "
                     f"{worst_h:.3f} standard errors" + (f"; those paths against Merton {worst_m:.2f}" if p.eta == 0 else "")
                     + f"; repricing {'=' if same else '!='} a solve")
    check("jumps on top of the engine's paths: histograms, Merton's formula, repricing", ok, "; ".join(notes))


def dataclasses_replace(p, **kw):
    import dataclasses
    return dataclasses.replace(p, **kw)


def test_calibration_extended():
    L, info, cl = small_problem(P=2, NF=8, LNM=4)
    T = np.array([1, 3, 10, 30]) / 365.0
    true = RbParams(H=0.15, eta=2.2, rho=-0.3, xi0=np.array([0.20, 0.24, 0.27, 0.30]), lg=8.0, lam=12.0,
                    mu_j=-0.01, delta=0.06)
    k, ei = [], []
    for s, t in enumerate(T):
        sd = math.sqrt(0.3 * t)
        for m in (-2.5, -1.5, -0.8, -0.3, 0.2, 0.6, 1.2, 2.0):
            k.append(m * sd)
            ei.append(s)
    k, ei = np.array(k), np.array(ei)
    sch = cl.schedule(T, per_expiry=24)
    hist = client.plan_hist(sch, true.xi0, k, ei)
    mk = cl.solve(sch, true, npaths=4096, k=k, seg=ei, call=k > 0, seed=0x5EED1234, hist=hist)
    q = chain.Quotes(names=[f"q{i}" for i in range(len(k))], expiries=T, ei=ei, k=k, is_call=k > 0, iv=mk.iv,
                     half_spread=np.full(len(k), 0.005), strike=np.exp(k), forward=np.ones(len(k)))
    t0 = time.time()
    fit = calib.calibrate(cl, q, start=RbParams(H=0.1, eta=1.5, rho=0.0, xi0=calib.bootstrap_xi0(q)),
                          npaths=4096, per_expiry=24, max_solves=400, cutoff=True, jumps=True)
    f = fit.params
    ok = fit.rms < 0.002 and abs(f.lam - true.lam) < 4.0 and abs(f.delta - true.delta) < 0.015 and abs(f.rho - true.rho) < 0.1
    check("the calibrator with the cutoff and jumps on the engine's own prices", ok,
          f"rms {fit.rms * 100:.3f} vol pts; H {f.H:.3f} ({true.H}), eta {f.eta:.2f} ({true.eta}), rho {f.rho:+.3f} "
          f"({true.rho}), cutoff {f.lg:.1f} ({true.lg}), lam {f.lam:.1f} ({true.lam}), mu_j {f.mu_j:+.3f} ({true.mu_j}), "
          f"delta {f.delta:.3f} ({true.delta}); {fit.solves} solves, {time.time() - t0:.0f} s")


def test_tcp_link():
    """The board through its ESP-01S, with a stand-in for the module on this computer
    (host/virtual_board.py's TcpBoard, which behaves as esp01s/'s firmware): a solve over
    TCP = the same solve in-process; one program at a time; another build behind the
    module, and a module whose board is silent, told apart."""
    import socket
    from hestonfpga.simdev import SimDevice
    from virtual_board import TcpBoard

    class Deaf:                                     # SW0 down, or no bitstream: the module answers, the board not
        def feed(self, data):
            return b""

    cfg = rf.RbConfig(P=2, NF=8, LNM=4)
    sch = make_schedule(np.array([2, 7, 30]) / 365.0, per_expiry=12, min_steps=4)
    p = RbParams(H=0.08, eta=1.7, rho=-0.6, xi0=[0.3, 0.25, 0.2])
    k = np.array([-0.1, 0.0, 0.05, -0.2, 0.1, -0.3, 0.2])
    seg = np.array([0, 0, 0, 1, 1, 2, 2])

    def solve(L, info):
        return client.RbClient(L, info).solve(sch, p, npaths=320, k=k, seg=seg, call=k > 0, seed=0xABCD1234)

    ref = solve(*session.connect("sim", cfg=cfg))
    tb = TcpBoard(lambda: lk.StreamInterpreter(simdev.RbSimDevice(cfg=cfg))).start()
    spec = f"tcp:127.0.0.1:{tb.port}"
    msgs = {}
    try:
        L, info = session.connect(spec, timeout=60.0)
        got = solve(L, info)
        same = (np.array_equal(got.iv, ref.iv, equal_nan=True) and got.cycles == ref.cycles
                and not info["simulated"] and info["port"] == spec and info["id"] == simdev.ID_TOP)
        try:
            session.connect(spec, timeout=10.0)
            msgs["busy"] = "(no error)"
        except IOError as e:
            msgs["busy"] = str(e)
        L.t.close()
    finally:
        tb.stop()
    other = TcpBoard(lambda: lk.StreamInterpreter(SimDevice())).start()      # the Heston build behind the module
    deaf = TcpBoard(lambda: Deaf()).start()
    try:
        for what, sp in (("other", f"tcp:127.0.0.1:{other.port}"), ("deaf", f"tcp:127.0.0.1:{deaf.port}")):
            try:
                session.connect(sp, timeout=5.0)
                msgs[what] = "(no error)"
            except IOError as e:
                msgs[what] = str(e)
    finally:
        other.stop()
        deaf.stop()
    ok = (same and "serving another program" in msgs["busy"] and "another bitstream" in msgs["other"]
          and "board behind it does not answer" in msgs["deaf"])
    check("the board over Wi-Fi (a stand-in for its ESP-01S): a solve over TCP = in-process; one program at a "
          "time; another build, or a silent board, behind the module told apart", ok,
          f"{L.bytes_tx} bytes sent, {L.bytes_rx} received; " + "; ".join(f"{w}: {m[:52]}..." for w, m in msgs.items()))


def test_reference_free():
    """The checks that need no reference (client.reference_free: no closed form, no Black-Scholes, no market) on
    the saved short-dated chain: the solve's prices free of static arbitrage, E[F_T/F_0] within MARTINGALE_Z
    standard errors of 1 at every expiry (the errors from independent seeds), every price's standard error
    finite and the repeats' first solve the solve itself, path for path."""
    L, info, cl = small_problem()
    rows, now = chain.read_snapshot(os.path.join(ROOT, "host", "data", "deribit_btc_options_2026-10-06_short.csv"))
    q = chain.build_quotes(rows, now, min_days=0.25, max_days=400.0)
    sch = cl.schedule(q.expiries, per_expiry=16)
    p = RbParams(H=0.1, eta=1.9, rho=-0.6, xi0=calib.bootstrap_xi0(q))
    r = client.reference_free(cl, sch, p, 4096, q.k, q.ei, q.is_call, seed=0x5EED1234, replicates=6)
    same = client.RbClient(L, info).solve(sch, p, 4096, k=q.k, seg=q.ei, call=q.is_call, seed=0x5EED1234)
    ok = (r["arbitrage"].clean() and bool(np.all(np.abs(r["z"]) < client.MARTINGALE_Z))
          and bool(np.all(np.isfinite(r["price_se"]) & (r["price_se"] > 0)))
          and np.array_equal(r["forward"], same.mean_forward - 1.0))
    check("reference-free: the solve's prices free of static arbitrage, E[F_T/F_0] = 1 within its standard errors "
          "from 6 independent seeds, every price's standard error from their spread", ok,
          client.reference_free_summary(r, q.expiries).replace("\n", "; "))


def main():
    t0 = time.time()
    test_registers()
    test_protocol()
    test_fifo()
    test_path_protocol()
    test_path_edges()
    test_path_interpolation()
    test_edges_and_interpolation()
    test_chains()
    test_live_offline()
    test_antithetic()
    test_calibration()
    test_cutoff()
    test_jumps()
    test_calibration_extended()
    test_tcp_link()
    test_reference_free()
    n_ok = sum(ok for _, ok in RESULTS)
    print(f"\n{n_ok} of {len(RESULTS)} checks passed ({time.time() - t0:.0f} s)")
    print("PASS" if n_ok == len(RESULTS) else "FAIL")
    sys.exit(0 if n_ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
