#!/usr/bin/env python3
"""Path-dependent options under rough Bergomi on the FPGA (or its simulator):
barriers, one-touches, lookbacks, Asians and forward-start options.

    python3 rbergomi/host/exotics_rb.py --chain rbergomi/data/deribit_btc_options_2026-10-09.csv --port auto
    python3 rbergomi/host/exotics_rb.py --chain FILE --params 0.01,2.37,-0.46      # no fit: H, eta, rho
    python3 rbergomi/host/exotics_rb.py --chain FILE --days 7,21,77                 # where to price
    python3 rbergomi/host/exotics_rb.py --live BTC --port auto

The model is first fitted to the chain's vanillas (as price_rb.py does), or
takes H, eta and rho from --params with the forward variance curve
bootstrapped from the at-the-money vols.  Then every product is priced at
the chosen expiries under the fitted rough Bergomi and under Black-Scholes
at the market's at-the-money vols (the engine with eta = 0 and the forward
variance curve bootstrapped from them: no smile, no vol of vol), with the
same random numbers.

Each solve gives one statistic per expiry and prices every strike of it:
seven solves per model (the forward with an up barrier, with a down barrier,
with both; the running maximum; the minimum; the Asian average; the
forward-start return between consecutive expiries).  Levels scale with each
expiry's standard deviation sd = sigma sqrt(T), sigma the curve's variance
swap vol.  Prices are undiscounted and in units of the forward at the start
(BTC options settle in BTC: 0.01 is 1 % of the forward); digitals and
touches pay 1 at the expiry.  Monitoring is discrete, at the schedule's
steps (--steps per expiry: 32 by default, about 12 a day at one week); a
continuously monitored barrier is close to a discrete one moved away by
exp(0.5826 sigma sqrt(dt)) (Broadie, Glasserman and Kou 1997).  --seeds
repeats everything with other seeds: the +- is the standard error over them.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rbfpga import calib, chain, client, session      # noqa: E402
import rb_fixed as rf                                 # noqa: E402
from kernel import make_schedule                      # noqa: E402
from rb_float import PiecewiseXi0, RbParams           # noqa: E402

PS = rf.PathSpec
BAR = 1.5                    # knock-out barriers at exp(+-1.5 sd)
TOUCH = 1.0                  # one-touches at exp(+-1 sd)


def solve_specs(kind: str, sd: np.ndarray):
    """(PathSpecs, ki) of one solve kind, one spec per pricing expiry."""
    n = len(sd)
    up = [math.exp(BAR * x) for x in sd]
    dn = [math.exp(-BAR * x) for x in sd]
    return {
        "up": ([PS("fwd", up=u) for u in up], True),
        "down": ([PS("fwd", down=d) for d in dn], True),
        "double": ([PS("fwd", up=u, down=d) for u, d in zip(up, dn)], False),
        "max": ([PS("max")] * n, False),
        "min": ([PS("min")] * n, False),
        "avg": ([PS("avg")] * n, False),
        "fwdstart": ([PS("fwd", window=s > 0) for s in range(n)], False),
    }[kind]


def products(sd: np.ndarray, sdf: np.ndarray, dtw: np.ndarray):
    """(name, solve kind, price(ps, s)) for the menu; sdf: the forward-start window's sd, dtw its length."""
    def fwd_vol(m):
        def f(ps, s):
            K = math.exp(m * sdf[s])
            pr = ps.call(s, K) if K >= 1.0 else ps.put(s, K)
            return float(client.implied_vols(pr / K, math.log(K), dtw[s], K >= 1.0)) * 100.0
        return f
    return [
        ("call, strike 1 (vanilla)", "up", lambda ps, s: ps.call(s, 1.0, "all")),
        ("up-and-out call, strike 1, barrier e^1.5sd", "up", lambda ps, s: ps.call(s, 1.0, "out")),
        ("up-and-in call, the same", "up", lambda ps, s: ps.call(s, 1.0, "in")),
        ("put, strike 1 (vanilla)", "down", lambda ps, s: ps.put(s, 1.0, "all")),
        ("down-and-out put, strike 1, barrier e^-1.5sd", "down", lambda ps, s: ps.put(s, 1.0, "out")),
        ("down-and-in put, the same", "down", lambda ps, s: ps.put(s, 1.0, "in")),
        ("double no-touch, e^-1.5sd and e^1.5sd", "double", lambda ps, s: ps.fraction(s, "out")),
        ("one-touch up, e^sd", "max", lambda ps, s: ps.prob_above(s, math.exp(TOUCH * sd[s]))),
        ("one-touch down, e^-sd", "min", lambda ps, s: ps.prob_below(s, math.exp(-TOUCH * sd[s]))),
        ("floating-strike lookback call, E[F_T - min]", "min", lambda ps, s: 1.0 - ps.mean(s)),
        ("floating-strike lookback put, E[max - F_T]", "max", lambda ps, s: ps.mean(s) - 1.0),
        ("lookback call on the maximum, strike e^sd", "max", lambda ps, s: ps.call(s, math.exp(sd[s]))),
        ("lookback put on the minimum, strike e^-sd", "min", lambda ps, s: ps.put(s, math.exp(-sd[s]))),
        ("Asian call, strike 1 (every step a fixing)", "avg", lambda ps, s: ps.call(s, 1.0)),
        ("Asian put, strike 1", "avg", lambda ps, s: ps.put(s, 1.0)),
        ("forward-start vol %, strike e^-sdf/2", "fwdstart", fwd_vol(-0.5)),
        ("forward-start vol %, at the money", "fwdstart", fwd_vol(0.0)),
        ("forward-start vol %, strike e^sdf/2", "fwdstart", fwd_vol(0.5)),
    ]


def pick_expiries(q, days):
    """The chain's expiries nearest to the wanted days (at most 8: knocked-path histograms)."""
    T = q.expiries
    out = sorted({int(np.argmin(np.abs(T * 365.0 - d))) for d in days})
    return T[out[:8]]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--chain", help="a saved snapshot (host/data/*.csv, rbergomi/data/*.csv)")
    src.add_argument("--live", metavar="CUR", help="fetch the chain of BTC or ETH options from Deribit now")
    ap.add_argument("--port", default="sim", help="sim (default), auto, a serial port, or tcp:HOST[:PORT] (Wi-Fi)")
    ap.add_argument("--paths", type=int, default=0,
                    help="paths per solve, the fit's and the exotics' (default: 262144 on the board, 16384 on the "
                         "simulator)")
    ap.add_argument("--steps", type=int, default=32, help="steps per expiry")
    ap.add_argument("--days", default="7,21,77,168", help="price at the chain's expiries nearest to these days")
    ap.add_argument("--params", default="", help="H,eta,rho: no fit (xi0 bootstrapped from the chain)")
    ap.add_argument("--seeds", type=int, default=0, help="repeat with this many seeds (default 4 on the board, 2 "
                                                         "on the simulator)")
    ap.add_argument("--max-solves", type=int, default=200)
    ap.add_argument("--out", default="exotics_rb.csv")
    args = ap.parse_args()

    L, info = session.connect(args.port)
    sim = info["simulated"]
    args.paths = args.paths or (1 << 14 if sim else 1 << 18)
    args.seeds = args.seeds or (2 if sim else 4)
    where = "simulator (bit-accurate model of the build)" if sim else f"board on {info['port']}"
    print(f"rough Bergomi engine: {where}; {info['P']} lanes, {info['NF']} factors, {info['clk_hz'] / 1e6:.0f} MHz"
          + (f"  [{info['note']}]" if info.get("note") not in ("", None, "simulator") else ""))
    if args.live:
        rows, now = chain.fetch_deribit(args.live.upper())
        name = f"Deribit {args.live.upper()} options at {now:%Y-%m-%d %H:%M} UTC"
    else:
        rows, now = chain.read_snapshot(args.chain)
        name = os.path.basename(args.chain)
    q = chain.build_quotes(rows, now)
    print(f"chain {name}: {len(q)} quotes, {len(q.expiries)} expiries from {q.expiries[0] * 365:.1f} to "
          f"{q.expiries[-1] * 365:.0f} days")
    cl = client.RbClient(L, info)
    t0 = time.time()
    if args.params:
        H, eta, rho = (float(v) for v in args.params.split(","))
        p = RbParams(H=H, eta=eta, rho=rho, xi0=calib.bootstrap_xi0(q))
        print(f"parameters given: H {H} eta {eta} rho {rho}, forward variance curve from the at-the-money vols")
    else:
        print(f"fitting the vanillas ({args.paths} paths per solve) ...", flush=True)
        fit = calib.calibrate(cl, q, npaths=args.paths, per_expiry=args.steps, max_solves=args.max_solves)
        print("  " + fit.summary())
        p = fit.params
    curve = PiecewiseXi0(q.expiries, np.broadcast_to(np.asarray(p.xi0, float), q.expiries.shape))
    T = pick_expiries(q, [float(v) for v in args.days.split(",")])
    sch = cl.schedule(T, per_expiry=args.steps)
    var = curve.integral(T)
    sd = np.sqrt(var)
    Tw = np.concatenate([[0.0], T[:-1]])
    dtw = T - Tw
    sdf = np.sqrt(var - curve.integral(Tw))
    atm = q.atm_vols()
    bs_curve = PiecewiseXi0(q.expiries, calib.bootstrap_xi0(q))           # the market's at-the-money vols
    models = [("rough Bergomi", RbParams(H=p.H, eta=p.eta, rho=p.rho, xi0=curve)),
              ("Black-Scholes", RbParams(H=p.H, eta=0.0, rho=p.rho, xi0=bs_curve))]
    menu = products(sd, sdf, dtw)
    kinds = list(dict.fromkeys(k for _, k, _ in menu))
    print(f"pricing at {', '.join(f'{t * 365:.0f}' for t in T)} days: {sch.nstep} steps {list(sch.nsteps)}, "
          f"{args.paths} paths per solve, {len(kinds)} solves per model and seed, {args.seeds} seeds")
    vals = np.full((len(models), args.seeds, len(menu), len(T)), np.nan)
    flagged = {}                                                  # (model, seed) -> status bits 2..5
    t1, e1 = time.time(), cl.engine_seconds
    for mi, (mname, mp) in enumerate(models):
        for si in range(args.seeds):
            seed = 0xE7071C5 + 7919 * si
            solved = {}
            for kind in kinds:
                specs, ki = solve_specs(kind, sd)
                solved[kind] = cl.solve_paths(sch, mp, args.paths, specs, ki=ki, seed=seed)
                if solved[kind].status & 0x3C:
                    flagged[(mname, si)] = flagged.get((mname, si), 0) | solved[kind].status
            for pi, (_, kind, f) in enumerate(menu):
                for s in range(len(T)):
                    vals[mi, si, pi, s] = f(solved[kind], s)
    el, eng = time.time() - t1, cl.engine_seconds - e1
    for mname, _ in models:
        hit = {si: st for (mn, si), st in flagged.items() if mn == mname}
        if hit:
            st = 0
            for v in hit.values():
                st |= v
            why = ("  The datapath's edge: path-steps with a variance above V h = 32 or a forward below 2^-32 F_0, "
                   "whose forward is ~0 either way (rbergomi/docs/design.md 7.5)" if st & 0x3C == 0x04 else "")
            print(f"  [{mname}: status {st:#x} ({client.status_flags(st)}) in the solves of seed(s) "
                  f"{', '.join(str(si) for si in sorted(hit))} of {args.seeds}.{why}]")
    mean = vals.mean(axis=1)
    se = vals.std(axis=1, ddof=1) / math.sqrt(args.seeds) if args.seeds > 1 else np.full(mean.shape, np.nan)
    for s in range(len(T)):
        ia = int(np.argmin(np.abs(q.expiries - T[s])))
        print(f"\n{T[s] * 365:.0f} days: the market's at-the-money vol {atm[ia] * 100:.1f} %, the model's variance "
              f"swap vol {sd[s] / math.sqrt(T[s]) * 100:.1f} %, sd {sd[s]:.4f}"
              + (f"; forward-start window from {Tw[s] * 365:.0f} days, sd {sdf[s]:.4f}" if s else ""))
        print(f"  {'':46s} {'rough Bergomi':>20s} {'Black-Scholes':>20s}")
        for pi, (pname, _, _) in enumerate(menu):
            cells = []
            for mi in range(len(models)):
                m, e = mean[mi, pi, s], se[mi, pi, s]
                d = 2 if "vol" in pname else 5
                cells.append(f"{m:.{d}f}" + (f" +- {e:.{d}f}" if np.isfinite(e) else ""))
            print(f"  {pname:46s} {cells[0]:>20s} {cells[1]:>20s}")
    print(f"\n{len(models) * args.seeds * len(kinds)} solves in {el:.1f} s, {eng:.2f} s of it in the engine; "
          f"{time.time() - t0:.0f} s in all")
    with open(args.out, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["days", "product", "model", "price", "stderr"])
        for s in range(len(T)):
            for pi, (pname, _, _) in enumerate(menu):
                for mi, (mname, _) in enumerate(models):
                    wr.writerow([f"{T[s] * 365:.2f}", pname, mname, f"{mean[mi, pi, s]:.6f}",
                                 "" if not np.isfinite(se[mi, pi, s]) else f"{se[mi, pi, s]:.6f}"])
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
