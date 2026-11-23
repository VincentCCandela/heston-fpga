#!/usr/bin/env python3
"""The pipeline's numerics in C (sw/lib: black, tm, carry, american) against their Python originals
(host/hestonfpga/equity.py), through ctypes:

  - Black's formula and implied total variance (the C: safeguarded Newton; the Python: 80 bisections);
  - New York's local time (zoneinfo) for every day of 2024 to 2031;
  - the Treasury curve, the projected dividends;
  - the carry's implied forwards on recorded Cboe chains, and the early-exercise premiums, at the computer's tree
    steps (the same algorithm: they should agree to rounding) and at the board's lighter 50.

    python3 -s tools/check_sw_numerics.py
"""
import ctypes as C
import datetime as dt
import glob
import math
import os
import random
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import equity as eq  # noqa: E402

BUILD = os.path.join(ROOT, "build", "sw_host")
LIB_SRC = ["black.c", "carry.c", "american.c", "chain.c", "tm.c", "marks.c", "surface.c", "lm.c"]
CHAINS = os.path.expanduser("~/lsv_runs/equities")


def build():
    os.makedirs(BUILD, exist_ok=True)
    so = os.path.join(BUILD, "libswtest.so")
    m = [os.path.join(ROOT, "sw", "lib", "m", f) for f in sorted(os.listdir(os.path.join(ROOT, "sw", "lib", "m")))
         if f.endswith(".c")]
    objs = []
    for f in m:
        o = os.path.join(BUILD, "pic_" + os.path.basename(f)[:-2] + ".o")
        subprocess.run(["gcc", "-O2", "-fPIC", "-ffp-contract=off", "-fno-fast-math", "-DTREE_MAX=400", "-I",
                        os.path.join(ROOT, "sw", "lib", "m"), "-c", f, "-o", o], check=True)
        objs.append(o)
    srcs = [os.path.join(ROOT, "sw", "host", "testlib.c")] + [os.path.join(ROOT, "sw", "lib", f) for f in LIB_SRC]
    subprocess.run(["gcc", "-O2", "-fPIC", "-shared", "-ffp-contract=off", "-fno-fast-math", "-DTREE_MAX=400", "-DROW_MAX=2048", "-DPAIR_MAX=512", "-Wall", "-Wextra",
                    "-Wno-unused-parameter", "-I", os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"),
                    "-o", so] + srcs + objs + ["-lm"], check=True)
    lib = C.CDLL(so)
    D, I, L = C.c_double, C.c_int, C.c_int64
    P = C.POINTER
    for name, res, args in [
        ("t_black", D, [D, D, I]), ("t_implied_w", D, [D, D, I]), ("t_tm_ny", L, [I, I, I, I, I, I]),
        ("t_tm_days", L, [I, I, I]), ("t_tm_ny_minute", I, [L]), ("t_tm_ny_days", L, [L]),
        ("t_curve", I, [P(D), P(D), I, P(D), P(D)]), ("t_curve_D", D, [D]),
        ("t_divs", I, [P(L), P(D), I, L, P(L), P(D), P(I)]),
        ("t_chain", I, [P(L), P(L), P(C.c_int32), P(C.c_int32), P(D), P(D), P(D), I, D, L]),
        ("t_carry_fit", I, [I, P(D), P(L), P(D)]), ("t_carry_F", D, [D]),
        ("t_premium", None, [P(D), P(I), P(D), I, D, I, I, P(D), P(I)]),
        ("t_select", I, [I, D, D, I, I, P(L)]),
        ("t_rows", I, [P(L), I, I, P(C.c_int32), P(C.c_int32), P(L), P(D), P(D), P(D), P(D)])]:
        f = getattr(lib, name)
        f.restype = res
        f.argtypes = args
    return lib


def arr(t, xs):
    return (t * len(xs))(*xs)


def ts(d: dt.datetime) -> int:
    return int(d.timestamp())


def check_black(lib, rng):
    """Prices to a floor of 1e-8 (below it cancellation sets the digits), implied variances of out-of-the-money
    prices with some time value (the pipeline inverts only those: european_rows' otm_only)."""
    worst_p, worst_w, n = 0.0, 0.0, 0
    for _ in range(20000):
        k = math.exp(rng.uniform(-1.2, 1.2))
        w = math.exp(rng.uniform(math.log(1e-4), math.log(3.0)))
        call = rng.random() < 0.5
        p_py = float(eq.black(k, w, call))
        p_c = lib.t_black(k, w, int(call))
        worst_p = max(worst_p, abs(p_c - p_py) / max(abs(p_py), 1e-8))
        if p_py > 1e-7 and (k >= 1.0) == call:     # (near 1e-10 the put's parity leaves 1e-6 of the price's digits)
            w_c = lib.t_implied_w(p_py, k, int(call))
            w_py = float(eq.implied_w(np.array([p_py]), np.array([k]), np.array([call]))[0])
            if math.isfinite(w_py):
                n += 1
                worst_w = max(worst_w, abs(w_c - w_py) / w_py)
    return worst_p, worst_w, n


def check_time(lib):
    bad = 0
    d = dt.date(2024, 1, 1)
    while d < dt.date(2032, 1, 1):
        for hh, mm in ((9, 30), (16, 0), (0, 0), (23, 59)):
            py = ts(dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=eq.NY))
            if lib.t_tm_ny(d.year, d.month, d.day, hh, mm, 0) != py:
                bad += 1
        u = ts(dt.datetime(d.year, d.month, d.day, 13, 7, tzinfo=eq.UTC))
        local = dt.datetime.fromtimestamp(u, eq.NY)
        if lib.t_tm_ny_minute(u) != local.hour * 60 + local.minute:
            bad += 1
        if lib.t_tm_ny_days(u) != (local.date() - dt.date(1970, 1, 1)).days:
            bad += 1
        d += dt.timedelta(days=1)
    return bad


def check_curve(lib):
    row = {"1 Mo": "4.21", "1.5 Month": "4.18", "2 Mo": "4.15", "3 Mo": "4.10", "4 Mo": "4.05", "6 Mo": "3.95",
           "1 Yr": "3.80", "2 Yr": "3.60", "3 Yr": "3.55", "5 Yr": "3.62", "7 Yr": "3.78", "10 Yr": "4.01",
           "20 Yr": "4.55", "30 Yr": "4.62"}
    py = eq.RateCurve.from_treasury_row(row)
    ten = list(eq.TENORS.values())
    yl = [float(row[k]) for k in eq.TENORS]
    T = (C.c_double * 16)()
    r = (C.c_double * 16)()
    n = lib.t_curve(arr(C.c_double, ten), arr(C.c_double, yl), len(ten), T, r)
    worst = max(abs(r[i] - py.r[i]) for i in range(n)) if n == len(py.r) else math.inf
    worst = max(worst, max(abs(lib.t_curve_D(t) - float(py.D(t))) for t in np.linspace(0, 3, 301)))
    return py, worst


def check_divs(lib):
    now = dt.datetime(2026, 10, 16, 18, 0, tzinfo=eq.UTC)
    hist = [(dt.date(2024, 11, 7), 0.25), (dt.date(2025, 2, 6), 0.25), (dt.date(2025, 5, 8), 0.26),
            (dt.date(2025, 8, 7), 0.26), (dt.date(2025, 11, 6), 0.26), (dt.date(2026, 2, 5), 0.27),
            (dt.date(2026, 5, 7), 0.27), (dt.date(2026, 8, 6), 0.27), (dt.date(2026, 11, 5), 0.28)]
    py = eq.project_dividends(hist, now)
    days = [(d - dt.date(1970, 1, 1)).days for d, _ in hist]
    ex = (C.c_int64 * 24)()
    am = (C.c_double * 24)()
    pr = (C.c_int * 24)()
    n = lib.t_divs(arr(C.c_int64, days), arr(C.c_double, [a for _, a in hist]), len(hist), ts(now), ex, am, pr)
    same = n == len(py) and all(ex[i] == ts(py[i].ex) and am[i] == py[i].amount and bool(pr[i]) == py[i].projected
                                for i in range(n))
    return py, same, n


def chain_to_c(lib, ch):
    qs = ch.quotes
    e = [ts(q.expiry) for q in qs]
    day = [(q.expiry.astimezone(eq.NY).date() - dt.date(1970, 1, 1)).days for q in qs]
    sm = [int(round(q.strike * 1000)) for q in qs]
    return lib.t_chain(arr(C.c_int64, e), arr(C.c_int64, day), arr(C.c_int32, sm), arr(C.c_int32, [int(q.call) for q in qs]),
                       arr(C.c_double, [q.bid or 0.0 for q in qs]), arr(C.c_double, [q.ask or 0.0 for q in qs]),
                       arr(C.c_double, [q.open_interest for q in qs]), len(qs), ch.spot, ts(ch.now))


def set_divs(lib, divs):
    """The C's dividends: these (their ex-dates and amounts, as declared ones)."""
    now = 0
    days = [(d.ex.astimezone(eq.NY).date() - dt.date(1970, 1, 1)).days for d in divs]
    ex = (C.c_int64 * 24)()
    am = (C.c_double * 24)()
    pr = (C.c_int * 24)()
    lib.t_divs(arr(C.c_int64, days or [0]), arr(C.c_double, [d.amount for d in divs] or [0.0]), len(divs), now, ex, am,
               pr)


def check_carry(lib, curve, divs, path, steps):
    ch = eq.read_chain(path)
    chain_to_c(lib, ch)
    set_divs(lib, divs)
    old = eq.FORWARD_TREE_STEPS
    eq.FORWARD_TREE_STEPS = steps
    try:
        cr = eq.Carry.fit(ch, curve, divs)
    finally:
        eq.FORWARD_TREE_STEPS = old
    spot = C.c_double()
    ie = (C.c_int64 * 64)()
    iF = (C.c_double * 64)()
    n = lib.t_carry_fit(steps, C.byref(spot), ie, iF)
    py = {ts(e): F for e, F in cr.implied.items()}
    c = {ie[i]: iF[i] for i in range(n)}
    keys = sorted(set(py) | set(c))
    worst = max((abs(c[k] / py[k] - 1.0) if k in c and k in py else math.inf) for k in keys) if keys else 0.0
    return ch, cr, abs(spot.value / cr.spot - 1.0), worst, len(keys)


def check_premium(lib, ch, cr, N_c, N_py):
    worst, n = 0.0, 0
    for e in ch.expiries()[:6]:
        T = eq.years(ch.now, e)
        if T <= 2.0 / 365:
            continue
        F = float(cr.F(T))
        unit = float(cr.D(T)) * F
        qs = [q for q in ch.of(e) if q.bid and q.ask and abs(math.log(q.strike / F)) < 0.5]
        if not qs:
            continue
        k = np.array([q.strike / F for q in qs])
        call = np.array([q.call for q in qs])
        am = np.array([0.5 * (q.bid + q.ask) for q in qs]) / unit
        eep_py, ok_py = eq.premium(k, call, am, T, cr, rounds=2, N=N_py)
        eep = (C.c_double * len(qs))()
        ok = (C.c_int * len(qs))()
        lib.t_premium(arr(C.c_double, k), arr(C.c_int, [int(c) for c in call]), arr(C.c_double, am), len(qs), T, 2,
                      N_c, eep, ok)
        for i in range(len(qs)):
            if ok_py[i] and ok[i]:
                n += 1
                worst = max(worst, abs(eep[i] - eep_py[i]) * unit)       # USD per share
    return worst, n


def check_rows(lib, ch, cr, steps):
    """select_expiries, then european_rows at `steps` tree steps (the C on its own carry, fitted on the same chain:
    the same as the Python's to rounding, check_carry), against the Python's at the computer's."""
    out = (C.c_int64 * 64)()
    n = lib.t_select(16, 15.0 / 1440.0, 400.0, 5, 6, out)
    py_sel = eq.select_expiries(ch)
    same_sel = [out[i] for i in range(n)] == [ts(e) for e in py_sel]
    rows, info = eq.european_rows(ch, cr, py_sel)
    N = 2048
    sm, cl = (C.c_int32 * N)(), (C.c_int32 * N)()
    ex = (C.c_int64 * N)()
    be, ae, mi, iv = ((C.c_double * N)() for _ in range(4))
    m = lib.t_rows(out, n, steps, sm, cl, ex, be, ae, mi, iv)
    c = {(ex[i], sm[i], cl[i]): (be[i], ae[i], mi[i], iv[i]) for i in range(m)}
    worst_p, worst_v, missing = 0.0, 0.0, 0
    for r in rows:
        a = info[r.name]
        key = (ts(r.expiry), int(round(r.strike * 1000)), int(r.is_call))
        if key not in c:
            missing += 1
            continue
        b_, a_, m_, v_ = c[key]
        worst_p = max(worst_p, abs((a.bid_e or 0.0) - b_), abs(a.ask_e - a_), abs(r.mark - m_) * a.unit)
        if math.isfinite(a.iv_mid) and math.isfinite(v_):
            worst_v = max(worst_v, abs(a.iv_mid - v_))
    return same_sel, n, len(rows), m, missing, worst_p, worst_v


def main():
    lib = build()
    rng = random.Random(3)
    wp, ww, nw = check_black(lib, rng)
    print(f"[{'ok  ' if wp < 1e-10 and ww < 1e-9 else 'FAIL'}] Black: prices to {wp:.1e} (relative, from 1e-8; msun's "
          f"and scipy's normal distributions where the formula cancels), implied variance of {nw} out-of-the-money "
          f"prices to {ww:.1e} (relative)")
    bad = check_time(lib)
    print(f"[{'ok  ' if not bad else 'FAIL'}] New York time, every day of 2024-2031: {bad} differ from zoneinfo")
    py_curve, wc = check_curve(lib)
    print(f"[{'ok  ' if wc < 1e-15 else 'FAIL'}] the Treasury curve: rates and discount factors to {wc:.1e}")
    py_divs, same, nd = check_divs(lib)
    print(f"[{'ok  ' if same else 'FAIL'}] projected dividends: {nd} ex-dates and amounts "
          f"{'identical' if same else 'different'}")
    paths = sorted(glob.glob(os.path.join(CHAINS, "cboe_*_options_*.csv")))
    for path in [p for p in paths if any(s in p for s in ("_amc_", "_sofi_", "_f_", "_aapl_", "_spy_"))][:5]:
        sym = os.path.basename(path).split("_")[1].upper()
        ch, cr, ds, wf, nf = check_carry(lib, py_curve, py_divs if sym == "AAPL" else [], path, 200)
        _, _, ds50, wf50, _ = check_carry(lib, py_curve, py_divs if sym == "AAPL" else [], path, 50)
        cr = eq.Carry.fit(ch, py_curve, py_divs if sym == "AAPL" else [])
        set_divs(lib, py_divs if sym == "AAPL" else [])
        lib.t_carry_fit(eq.FORWARD_TREE_STEPS, C.byref(C.c_double()), (C.c_int64 * 64)(), (C.c_double * 64)())
        wpm, npm = check_premium(lib, ch, cr, eq.TREE_STEPS, eq.TREE_STEPS)
        wpm50, _ = check_premium(lib, ch, cr, 50, eq.TREE_STEPS)
        sel, nsel, npy, nc, miss, wr, wv = check_rows(lib, ch, cr, eq.TREE_STEPS)
        _, _, _, _, _, wr50, wv50 = check_rows(lib, ch, cr, 50)
        okr = sel and npy == nc and not miss and wr < 1e-9 and wv < 1e-9
        print(f"[{'ok  ' if okr else 'FAIL'}] {sym:5s} the surface's {nsel} expiries {'as' if sel else 'NOT as'} the "
              f"Python's; {nc} European equivalents (the Python {npy}, {miss} missing), prices to {wr:.1e} USD and "
              f"vols to {wv:.1e} at the computer's steps; at 50 steps up to {wr50:.4f} USD and {wv50 * 100:.3f} vol "
              f"points")
        ok = ds < 1e-9 and wf < 1e-9 and wpm < 1e-9
        print(f"[{'ok  ' if ok else 'FAIL'}] {sym:5s} {len(ch.quotes):4d} quotes: the carry's implied spot to "
              f"{ds:.1e} and {nf} forwards to {wf:.1e} (relative), {npm} premiums to {wpm:.1e} USD, at the "
              f"computer's tree steps; at the board's 50 steps the forwards move by {wf50:.1e} and the premiums by "
              f"up to {wpm50:.4f} USD")


if __name__ == "__main__":
    main()
