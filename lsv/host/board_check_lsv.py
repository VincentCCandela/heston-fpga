#!/usr/bin/env python3
"""The LSV engine on the board against the bit-accurate model (lsv/model/lsv_fixed.py run_program): every price
of every march of the saved chains, the final marginal and the status flags, bit for bit.

    python3 -s lsv/host/board_check_lsv.py [--port auto] [--surfaces all] [--lev 1] [--products 1] [--american 1]

--products 1 adds the second density's marches as lsvfpga.products makes them, and two marches of the greeks'
and vega's surfaces (the surface moved 1 % in k; an expiry's vols up a point): per chain the greeks' bumped
marches (fine from F (1 + h), coarse from F (1 - h)), and for the first chain a 28-day double barrier option's
(0.90 / 1.10 on the spot, moving rows, 120 steps): its vanilla march, two knock-out corners and a control variate
corner; and a knock-out corner of a 20-day barrier with daily fixings (only the steps that end on one absorb).
--american 1 adds, for BTC 11 Oct and SPY 16 Oct, the fine and the coarse march with their snapshots (Program.snap),
each followed by four backward marches on its last expiry (an American put at and in the money, a European put,
an American call: lsv_fixed.BackwardProg): the snapshots' count, every node of the value, the flags, the clocks.
The model's marches take about half a minute each on the host (run in parallel processes: run this under
tools/spread.py); the board's a tenth of a second plus the upload.
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import program as pg, session  # noqa: E402
from lsvfpga.chain import programs  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from lsvfpga import products as prd  # noqa: E402

import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402

DATA = os.path.normpath(os.path.join(HERE, "..", "data"))


def marches(names, lev: bool, products: bool):
    """[(label, program)] of every check."""
    out = []
    for q, name in enumerate(names):
        surf = smiles.load(os.path.join(DATA, name))
        sv = lf.SURFACES[name]
        for mr, prog in programs(surf, sv, lev):
            out.append((f"{name} {mr.name}", prog))
        if not products:
            continue
        ks = [np.array([qq.k for qq in surf.quotes if qq.n == n]) for n in range(len(surf.T))]
        cs = [np.array([qq.call for qq in surf.quotes if qq.n == n]) for n in range(len(surf.T))]
        hsh = prd.short_bump(surf)                  # the greeks' plan: an expiry within hours bumped less
        for mr in lf.plan(surf.T, p=sv, surf=surf, x0s=prd.bumps(prd.BUMP), short_x0s=prd.bumps(hsh)):
            g = lf.make_grid(mr.profile)
            quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in mr.expiries]
            hm = hsh if mr.name == "short" else prd.BUMP
            x0 = prd.bumps(hm)[2 if mr.profile == "coarse" else 1]
            out.append((f"{name} {mr.name}, second density from F (1 {'+' if x0 > 0 else '-'} {hm:.4g})",
                        fx.march_program(mr, sv, surf, quotes, second_x0=x0)))
        if q == 0:
            opt = prd.BarrierOption(T=28 / 365.0, lo=0.90, hi=1.10, strikes=[0.95, 1.0, 1.05], calls=[False, True, True])
            _, progs = prd.barrier_programs(surf, sv, opt, steps=120)
            for i in (0, 1, 2, 5):
                kind, wt, prog = progs[i]
                rows = "" if prog.second is None else (f" rows {prog.segs[0].down}..{prog.segs[-1].down}, "
                                                       f"{prog.segs[0].up}..{prog.segs[-1].up}")
                out.append((f"{name} 28 d barrier option, {kind} march{rows}", prog))
            opt = prd.BarrierOption(T=20 / 365.0, lo=0.92, strikes=[1.0, 0.95], calls=[False, False], monitor="daily")
            pl, progs = prd.barrier_programs(surf, sv, opt, steps=120)
            kind, wt, prog = progs[1]
            out.append((f"{name} 20 d barrier, daily fixings, {kind} march ({len(prog.segs)} segments, "
                        f"{sum(1 for a in pl['absorb'] if a is not None)} absorbing)", prog))
            # the greeks' and the vega's surfaces (products.greeks, barrier_greeks, barrier_vega): moved by 1 % in k
            # (sticky strike), and an expiry's vols up one point (its correction refitted)
            for label, sf in (("the surface moved by 1 % in k", surf.shifted(math.log1p(0.01))),
                              (f"expiry {surf.T[3] * 365:.2f} d's vols up {prd.VEGA_BUMP * 100:g} point",
                               surf.vol_bumped(prd.VEGA_BUMP, [3]))):
                mr, prog = [mp for mp in programs(sf, sv, lev) if mp[0].name == "fine"][0]
                out.append((f"{name} fine, {label}", prog))
    return out


def american_cases(names):
    """[(label, the march with its snapshots, [(label, backward program)])]: per chain, the fine and the coarse
    march, and four options on its last expiry (flat r 4.5 %, q 1 %)."""
    import american as am
    out = []
    for name in names:
        surf = smiles.load(os.path.join(DATA, name))
        sv = lf.SURFACES[name]
        for mr in lf.plan(surf.T, p=sv, surf=surf):
            if mr.name == "short":
                continue
            g = lf.make_grid(mr.profile)
            quotes = [[fx.make_quote(g, qq.k, qq.call) for qq in surf.quotes if qq.n == n] for n in mr.expiries]
            fwd = fx.march_program(mr, sv, surf, quotes, snap=True)
            sub = surf.after(mr.first)
            times = am.snapshot_plan(mr.sched).times
            n = mr.expiries[-1]
            T = float(surf.T[n])
            sd = math.sqrt(float(surf.w(n, np.array([0.0]))[0]))
            backs = []
            for z, call, ex in ((0.0, False, True), (0.8, False, True), (-1.2, False, False), (-0.5, True, True)):
                k = z * sd
                bs = am.backward_schedule(T, sub.T, times, (), am.STEPS_B)
                am.set_exercise(bs, math.exp(k), call, am.flat_factors(0.045, 0.01, T), scale=am.SCALE)
                bp = fx.make_backward_program(mr.profile, sv, bs, sub, k, call, exercise=ex, scale=am.SCALE)
                backs.append((f"{'American' if ex else 'European'} {'call' if call else 'put'} at z {z:+.1f}, "
                              f"{T * 365:.2f} d", bp))
            out.append((f"{name} {mr.name} with its snapshots", fwd, backs))
    return out


def _model_american(args):
    fwd, backs = args
    t0 = time.time()
    res = fx.run_program(fwd)
    return res, [fx.run_backward(bp, res.snaps) for bp in backs], time.time() - t0


def check_american(cl, info, cases, models) -> bool:
    from lsvfpga.simdev import engine_cycles, engine_cycles_backward
    ok = True
    for (label, fwd, backs), (want, outs, tm) in zip(cases, models):
        t0 = time.time()
        res = cl.run(fwd, rows=False, reuse=False)
        tb = time.time() - t0
        wp = [v for r in want.prices for v in r]
        gp = [v for r in res.prices for v in r]
        bad = sum(1 for x, y in zip(gp, wp) if x != y) + abs(len(gp) - len(wp))
        good = bad == 0 and res.nsnap == len(want.snaps) and res.cycles == engine_cycles(fwd)
        ok &= good
        print(f"{label}: {len(wp) - bad}/{len(wp)} prices; {res.nsnap} snapshots (model {len(want.snaps)}); "
              f"{res.cycles} clocks {'=' if res.cycles == engine_cycles(fwd) else '!='} the formula; link {tb:.2f} s "
              f"(model, with its backward marches, {tm:.0f} s)  {'PASS' if good else 'FAIL'}", flush=True)
        for (bl_, bp), bo in zip(backs, outs):
            t0 = time.time()
            br = cl.run_backward(bp, full=True, reuse=False)
            tb = time.time() - t0
            nb = int(np.count_nonzero(br.u != bo.u))
            m_sat = bo.sat.total() > 0
            flags = bool(br.status & pg.ST_SAT) == m_sat and bool(br.status & pg.ST_BERR) == bool(bo.builder_err)
            cyc_ok = br.cycles == engine_cycles_backward(bp)
            good = nb == 0 and flags and cyc_ok
            ok &= good
            print(f"  then {bl_}: {8192 - nb}/8192 nodes equal the model's, price {br.price / 0.0625:.8f}; status "
                  f"{br.status:#04x} ({'as the model' if flags else 'NOT as the model'}); {br.steps} steps, "
                  f"{br.cycles} clocks = {br.cycles / info['clk_hz'] * 1e3:.0f} ms "
                  f"({'=' if cyc_ok else '!='} the formula); link {tb:.2f} s  {'PASS' if good else 'FAIL'}", flush=True)
    return ok


def _model(prog):
    t0 = time.time()
    return fx.run_program(prog), time.time() - t0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default="auto")
    ap.add_argument("--surfaces", default="all", help="all, or comma-separated file names in lsv/data")
    ap.add_argument("--lev", type=int, default=1)
    ap.add_argument("--allow-sim", action="store_true", help="run on the simulator if no board answers")
    ap.add_argument("--products", type=int, default=1, help="also the second density's marches")
    ap.add_argument("--jobs", type=int, default=12, help="model marches in parallel")
    ap.add_argument("--american", type=int, default=1, help="also the backward marches (American exercise)")
    a = ap.parse_args()
    L, info = session.connect(a.port)
    if info["simulated"] and not a.allow_sim:
        sys.exit(f"no board runs the LSV build ({info['note']}); --allow-sim checks the simulator against itself")
    cl = LsvClient(L, info)
    print(f"LSV engine on {'the simulator' if info['simulated'] else info['port']}: ID {info['id']:#010x}, "
          f"{info['clk_hz'] / 1e6:.0f} MHz")
    names = sorted(os.path.basename(p) for p in glob.glob(os.path.join(DATA, "surface_*.json")))
    if a.surfaces != "all":
        names = a.surfaces.split(",")
    ok = True
    todo = marches(names, bool(a.lev), bool(a.products))
    from multiprocessing import Pool
    t0 = time.time()
    am_cases = american_cases([n for n in names if n in ("surface_btc_2026-10-11.json", "surface_spy_2026-10-16.json")]) \
        if a.american else []
    with Pool(max(1, min(a.jobs, len(todo) + len(am_cases)))) as pool:
        am_async = pool.map_async(_model_american, [(f, [bp for _, bp in b]) for _, f, b in am_cases])
        models = pool.map(_model, [prog for _, prog in todo])
        am_models = am_async.get()
    print(f"the model's {len(todo)} marches and {len(am_cases)} with backward ones: {time.time() - t0:.0f} s in "
          f"parallel", flush=True)
    for (label, prog), (want, tm) in zip(todo, models):
        t0 = time.time()
        res = cl.run(prog)
        tb = time.time() - t0
        wp = [v for r in want.prices for v in r]
        gp = [v for r in res.prices for v in r]
        bad = sum(1 for x, y in zip(gp, wp) if x != y) + abs(len(gp) - len(wp))
        bad_s = int(np.count_nonzero(res.S0 != np.asarray(want.S0[-1])))
        m_sat = want.sat.data + want.sat.coef + want.sat.piv + want.sat.prod
        flags = (bool(res.status & (pg.ST_SAT | pg.ST_PSAT)) == bool(m_sat)
                 and bool(res.status & pg.ST_LEV) == bool(want.sat.lev)
                 and bool(res.status & pg.ST_BERR) == bool(want.builder_err))
        good = bad == 0 and bad_s == 0 and flags
        ok &= good
        print(f"{label}: {len(wp) - bad}/{len(wp)} prices, {256 - bad_s}/256 rows equal the model's; "
              f"flags {res.flags} ({'as the model' if flags else 'NOT as the model'}); {res.steps} steps, "
              f"{res.cycles} clocks = {res.cycles / info['clk_hz'] * 1e3:.0f} ms; link {tb:.2f} s "
              f"({res.words} words), model {tm:.0f} s  {'PASS' if good else 'FAIL'}", flush=True)
    if am_cases:
        ok &= check_american(cl, info, am_cases, am_models)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
