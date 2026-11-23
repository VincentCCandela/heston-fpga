#!/usr/bin/env python3
"""The LSV host software on the simulated device (no board): the program words, the client, a chain, the fit.

    python3 -s lsv/host/selftest_lsv.py

  - program words: three marches (leverage on and off, HV and Douglas steps) written as the host writes them,
    decoded by the simulated device as the RTL decodes them, run: prices, final marginal and status equal the
    model's run of the original program, and the cycle counter is the engine's formula
  - a chain through the client (lsvfpga.chain.price_surface) equals the model's chain (lsv_fixed.price_chain)
  - the Heston fit on the engine runs (a few evaluations of a short march: the plumbing, not the fit)
  - products: the second density's words (a bumped start, barrier rows that move per segment, mass quotes);
    greeks and a barrier option assembled by lsvfpga.products from the engine's marches = the same quantities
    from the float64 model's marches (products.march_pair)
  - expiries within hours: a march of their own; the other marches = those of the surface without them; the
    client's prices of such a chain = the integer model's; the greeks' plan of such a chain (the short expiry
    bumped by its own width) and its short second density through the client = the model; a short march that
    cannot be built (its steps under the engine's shortest) left out: its expiries nan, the others priced
  - a damping cap under the engine's shortest step: steps of it, at most D0_OVER times the cap (refused past
    that); MARA of 22 Oct (100 % vol): its fine march so built, its first expiries through the client = the
    integer model, nothing saturated, = float64
  - an expiring day without bids (NIO of 22 Oct, its 23 Oct options offered at a cent): the desk surface holds it
    at the next expiry's level (surface._anchors), and the march through it on the board is clean and = the desk
  - greeks with the leverage refitted: the surface moved in k exactly and a vol bump to 3 % of itself; the chain's
    sticky-strike and sticky-moneyness greeks through the client = float64's marches of the same plan, and = the
    desk surface's own greeks by the same bumps but for the LSV's repricing error; a barrier's bumped pricings
    pinned to its rows moved by whole rows; the uneven differences exact on a parabola
  - taking turns at the board: a program holding the lock (session.connect's) makes another wait, BoardBusy past
    its wait, and lets it in once closed
  - the board over Wi-Fi, through a stand-in for its ESP-01S (host/virtual_board.py): a march over TCP = in process;
    the lock on the module's address; a module serving a program without the lock waited for, BoardBusy past the
    wait, the board taken once free; another build behind the module refused
  - the service's e-mail (lsv_service.Mailer, messages written to files): a notice at start with the time down,
    one message for a new alert and none while it stays on, a reminder after --alert-repeat hours, the cleared
    ones, a daily summary
  - a chain whose mids zig-zag near the money (BTC, 12 Oct 17:17 UTC): with the desk surface's floor on g there
    (surface.G_NEAR) the 28-day barrier option's march (400 fine steps) stays stable in float64; without it, it
    left the leverage's bounds and saturated the datapath on the board
  - fixings: every step of a fixing schedule at least the engine's shortest, every fixing on a step end (54
    awkward cases); the product checks (lsvfpga/checks.py sanity) on made-up results; the stochastic part's
    policy (hold, refit, the day's refit) on the simulated device
  - American exercise: a march keeping its snapshots, then backward marches on them (American and European, a
    call with a dividend, one without the leverage) through the client = the integer model (every node, the
    clocks); the American pricer (lsvfpga/american.py: a put at an expiry, a call between two) = float64's
    marches (prices, premiums, delta and gamma), and at an expiry an hour away (the short march, the backward
    steps as many as the engine's shortest allows); float64's backward march = the binomial tree in
    Black-Scholes's limit, with and without a dividend, and 20 minutes to 10 hours from expiry
  - US stock options from files (Cboe's SPY and AAPL chains of 16 Oct 16:15 New York, the Treasury's curve, the
    dividends): the tree's textbook American put; the carry (the implied spot, the forwards, no premium for calls
    without a dividend before them); the desk's American marks inside the market's spread; deep puts at least
    K - S; the LSV marks' check (flags, bounds, the march's European against the surface's); an expiry the same
    day, made up two hours out (the spot from the next expiry, the desk's marks at the made-up prices, an LSV mark
    30 minutes out left to the desk's); an expiry asked for kept; a march with more quotes than the engine holds in
    parts (on the device: the
    prices of the whole march); the service's marks of the Alpaca account's stock options (a made-up account, on
    Alpaca's quotes made up from the file)
  - Alpaca's quotes against Cboe's at the same moment (validate_quotes.py, quotes made up from the file): a
    session's moments, Cboe's chain fetched until it shows Alpaca's moment, a move of the forward found and taken
    off, the mids inside the market's spread, a moment's files and their report
  - the strategy (lsvfpga/strategy.py) on made-up chains: the candidates, the desk's chances, an earnings-like
    jump in the variance found and the expiries after it kept out (a flat stretch of the term structure no event),
    a chain of the last session refused in the session, an engine's failure logged once and its end in log.txt,
    the filters and the caps, a dry run (fills only
    by a later chain, half the credit made, expiry, the expiry day near a sold strike, STOP), the paper orders'
    words; and the American pricer's European prices of its forward march (price_with) on the simulated device
"""
from __future__ import annotations

import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import program as pg, session  # noqa: E402
from lsvfpga.chain import price_surface, quotes_of  # noqa: E402
from lsvfpga.client import LsvClient, runs_of  # noqa: E402
from lsvfpga.simdev import engine_cycles  # noqa: E402

import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402

DATA = os.path.normpath(os.path.join(HERE, "..", "data"))


def short(surf, sv, profile, lev, steps, damping, mode="hv", E=2):
    g = lf.make_grid(profile)
    sl = surf.slices(g.x)
    sched = lf.schedule(surf.T[:E], steps, damping_steps=damping, min_steps=1, mode=mode,
                        damp_dt_max=lf.damping_cap(g, sv, sl if lev else None))
    ks, cs, _, _ = quotes_of(surf)
    quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in range(E)]
    return fx.make_program(profile, sv, sched, surf.T, surf=surf if lev else None, quotes=quotes, extrapolate=2,
                           price_at=list(range(E)))


def short2(surf, sv, x0, steps=12, E=3):
    """A short march with the second density from x0, its barrier rows moving inwards per segment, and a mass
    quote at every priced expiry."""
    g = lf.make_grid("fine")
    sl = surf.slices(g.x)
    sched = lf.schedule(surf.T[:E], steps, damping_steps=2, min_steps=1, damp_dt_max=lf.damping_cap(g, sv, sl, (0.0, x0)))
    ks, cs, _, _ = quotes_of(surf)
    quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] + [fx.make_mass_quote()] for n in range(E)]
    prog = fx.make_program("fine", sv, sched, surf.T, surf=surf, quotes=quotes, extrapolate=2,
                           price_at=list(range(E)), second_x0=x0, down=-0.06, up=0.08)
    for s, sp in enumerate(prog.segs):
        sp.down += s
        sp.up -= s
    return prog


def products_checks(cl, surf, sv) -> bool:
    """lsvfpga.products on the simulated device against the float64 model's marches of the same plan."""
    import math
    import products as pm
    from lsvfpga import products as prd
    ok = True
    # greeks on the first three expiries (a short fine march): the client's against float64's
    s3 = smiles.Surface(now=surf.now, smiles=surf.smiles[:3], quotes=[q for q in surf.quotes if q.n < 3],
                        source=surf.source)
    t0 = time.time()
    gk = prd.greeks(cl, s3, sv, h=0.01, fine_steps=60)
    ks, cs, _, _ = quotes_of(s3)
    mr = lf.plan(s3.T, fine_steps=60, p=sv, surf=s3, x0s=(0.0, math.log1p(0.01), math.log1p(-0.01)))[0]
    g = lf.make_grid(mr.profile)
    sl = s3.after(mr.first).slices(g.x)
    fp = {}
    for x0 in (math.log1p(0.01), math.log1p(-0.01)):
        pair = pm.march_pair(g, sv, mr.sched, sl, pm.Second(start=lf.initial_masses(g, sv.v0, x0)))
        fp[x0] = pair
    dmax = gmax = 0.0
    for r, n in enumerate(mr.expiries):
        pv = {}
        for x0, pair in fp.items():
            C, P = lf.node_prices(g, pair.snaps2[n - mr.first])
            pv[x0] = lf.quote_prices(g, C, P, ks[n], cs[n])
        C, P = lf.node_prices(g, fp[math.log1p(0.01)].snaps[n - mr.first])
        p0 = lf.quote_prices(g, C, P, ks[n], cs[n])
        d = (pv[math.log1p(0.01)] - pv[math.log1p(-0.01)]) / 0.02
        gm = (pv[math.log1p(0.01)] - 2 * p0 + pv[math.log1p(-0.01)]) / 1e-4
        dmax = max(dmax, float(np.abs(d - gk.delta[n]).max()))
        gmax = max(gmax, float((np.abs(gm - gk.gamma[n]) / np.maximum(np.abs(gm), 1e-3)).max()))
    good = dmax < 1e-4 and gmax < 2e-2
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] greeks (3 expiries, 60 steps, {len(gk.runs)} marches) = float64's: delta to "
          f"{dmax:.1e}, gamma to {gmax * 100:.2f} % ({time.time() - t0:.0f} s)", flush=True)
    # a 3-day double barrier (continuous) and a single one with daily fixings (at 08:00 UTC: the march's steps end
    # on them and only those absorb): the host's corners, weights and control variate against float64 marches
    for label, opt in (("double barrier 0.96 / 1.05, continuous",
                        prd.BarrierOption(T=3.0 / 365.0, lo=0.96, hi=1.05, strikes=[0.98, 1.0, 1.02],
                                          calls=[False, True, True])),
                       ("down-and-out 0.96, daily fixings",
                        prd.BarrierOption(T=3.0 / 365.0, lo=0.96, strikes=[0.98, 1.0], calls=[False, True],
                                          monitor="daily"))):
        t0 = time.time()
        br = prd.price_barrier(cl, surf, sv, opt, steps=48)
        pl = prd.barrier_plan(surf, sv, opt, steps=48)
        g, sched = pl["g"], pl["sched"]
        sl = surf.slices(g.x)

        def fmarch(p, slices):
            ko = np.zeros(len(pl["kap"]))
            surv = 0.0
            for wt, rr in prd._corners(pl["rows"]):
                pair = pm.march_pair(g, p, sched, slices, prd.float_second(pl, rr, p.v0))
                C, P = lf.node_prices(g, pair.snaps2[-1])
                ko += wt * lf.quote_prices(g, C, P, np.log(pl["kap"]), opt.calls)
                surv += wt * float(pair.snaps2[-1].sum())
            return ko, surv
        raw, sraw = fmarch(sv, sl)
        bm, sbm = fmarch(pl["pbs"], None)
        e1 = max(float(np.abs(raw - br.raw_ko).max()), abs(sraw - br.raw_survival))
        e2 = max(float(np.abs(bm - br.cv_march_ko).max()), abs(sbm - br.cv_march_survival))
        sane = bool(np.all(br.ko <= br.vanilla + 1e-12) and np.all(br.ko >= 0) and 0.0 < br.survival < 1.0)
        nm = 1 + 2 * 2 ** len(pl["rows"])
        good = e1 < 2e-6 and e2 < 2e-6 and sane and len(br.runs) == nm
        ok &= good
        print(f"[{'ok  ' if good else 'FAIL'}] barrier option, 3 d {label} ({len(sched)} segments, "
              f"{sum(sg.nsteps for sg in sched)} steps, {len(br.runs)} marches): the engine's corners = float64's to "
              f"{e1:.1e} (control variate {e2:.1e}); no-touch {br.survival:.4f} (at the absorbing steps "
              f"{br.raw_survival:.4f}) ({time.time() - t0:.0f} s)", flush=True)
    return ok


def short_checks(cl) -> bool:
    """A chain with an expiry within hours (BTC, 12 Oct 06:57 UTC: 1.04 h): its own march, the others unchanged."""
    import export_surface as ex
    from hestonfpga import market
    from lsvfpga.chain import programs
    t0 = time.time()
    rows, now = market.read_snapshot(os.path.join(HERE, "..", "..", "host", "data", "deribit_btc_options_2026-10-12.csv"))
    surf = ex.from_rows(rows, now, "btc 12 Oct", verbose=False)
    sv = lf.SvParams(9.292, 0.1961, 3.789, -0.2073, 0.1439)
    f0 = int(np.sum(surf.T * 365.0 < lf.SHORT_DAYS))
    with_ = programs(surf, sv)
    without = programs(surf.after(f0), sv)
    same = [pg.program_words(a[1]) == pg.program_words(b[1]) for a, b in zip(with_[1:], without)]
    names = [m.name for m, _ in with_]
    # the short march through the client = the integer model's run of it
    mr, prog = with_[0]
    res = cl.run(prog, rows=False)
    want = fx.run_program(prog)
    good = (f0 >= 1 and names[0] == "short" and len(with_) == len(without) + 1 and all(same)
            and res.prices == want.prices and min(sg.dt for sg in mr.sched) >= lf.DT_MIN)
    print(f"[{'ok  ' if good else 'FAIL'}] an expiry {surf.T[0] * 8760:.2f} h away: marches {names}; the others' "
          f"programs = those without it: {all(same)}; the short march ({sum(sg.nsteps for sg in mr.sched)} steps, the "
          f"shortest {min(sg.dt for sg in mr.sched) * 525600:.2f} min) through the client = the model "
          f"({time.time() - t0:.0f} s)", flush=True)
    # the greeks' plan: starts 1 % away would make the short march's damping cap ask for steps under the
    # engine's 2 minutes; its starts are bumped by the expiry's own width (products.short_bump)
    from lsvfpga import products as prd
    from lsvfpga.chain import ChainResult, quotes_of
    t0 = time.time()
    hsh = prd.short_bump(surf)
    gp = lf.plan(surf.T, p=sv, surf=surf, x0s=prd.bumps(prd.BUMP), short_x0s=prd.bumps(hsh))
    smr = gp[0]
    ks, cs, bid, ask = quotes_of(surf)
    g = lf.make_grid(smr.profile)
    quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in smr.expiries]
    prog2 = fx.march_program(smr, sv, surf, quotes, second_x0=prd.bumps(hsh)[1])
    r2 = cl.run(prog2, rows=False)
    good2 = (smr.name == "short" and hsh < prd.BUMP and min(sg.dt for sg in smr.sched) >= lf.DT_MIN
             and r2.prices == fx.run_program(prog2).prices)
    # a short march that cannot be built is left out: its expiries nan (unpriced), the others priced as ever
    sub = smiles.Surface(now=surf.now, smiles=surf.smiles[:2], quotes=[q for q in surf.quotes if q.n < 2],
                         source=surf.source)
    skip = lf.plan(sub.T, p=sv, surf=sub, short_x0s=prd.bumps(prd.BUMP))
    full = lf.plan(sub.T, p=sv, surf=sub)
    kk, cc, bb, aa = quotes_of(sub)
    p_skip = lf.price_chain(sub, sv, kk, cc, plan_=skip)
    p_full = lf.price_chain(sub, sv, kk, cc, plan_=full)
    iv = [smiles.implied_vol(p_skip[n], kk[n], sub.T[n], cc[n]) for n in range(2)]
    cr = ChainResult(T=sub.T, k=kk, call=cc, price=p_skip, iv=iv, desk=[sub.iv(n, kk[n]) for n in range(2)], bid=bb,
                     ask=aa, unpriced=lf.unpriced(skip, 2))
    st = cr.stats()
    good3 = ([m.name for m in skip] == ["fine"] and cr.unpriced == [0] and np.isnan(p_skip[0]).all()
             and np.array_equal(p_skip[1], p_full[1]) and st[5] == len(kk[1]) and np.isfinite(st[1]))
    print(f"[{'ok  ' if good2 and good3 else 'FAIL'}] greeks with an expiry within hours: its starts bumped by "
          f"{hsh * 100:.3f} % (not {prd.BUMP * 100:g} %), the short march's second density through the client = the "
          f"model: {good2}; a short march that cannot be built left out, its expiry nan and outside the statistics, "
          f"the next one priced as ever: {good3} ({time.time() - t0:.0f} s)", flush=True)
    return good and good2 and good3


def step_floor_checks(cl) -> bool:
    """A damping cap under the engine's shortest step (lsv_float.schedule's damp_over, plan's D0_OVER): steps of
    DT_MIN instead, longer than the cap by at most damp_over (a StepError as ever past it, or with damp_over 1);
    MARA of 22 Oct 15:22 New York (about 100 % vol, its stochastic part as the engine fitted it at 12:01): the
    plan's fine march built so (before, a StepError), its first two expiries through the client = the integer
    model, no word saturated, = float64's march."""
    t0 = time.time()
    T = np.array([1.06, 8.06]) / 365.0
    span = lambda s: s[0].dt * s[0].nsteps                                  # noqa: E731
    ref = lf.schedule(T, 300, first_min=lf.FIRST_MIN)
    cap = 0.8 * lf.DT_MIN
    s1 = lf.schedule(T, 300, first_min=lf.FIRST_MIN, damp_dt_max=cap, damp_over=1.5)
    refused = []
    for kw in (dict(damp_dt_max=cap), dict(damp_dt_max=0.6 * lf.DT_MIN, damp_over=1.5)):
        try:
            lf.schedule(T, 300, first_min=lf.FIRST_MIN, **kw)
            refused.append(False)
        except lf.StepError:
            refused.append(True)
    good = (lf.DT_MIN * (1 - 1e-9) <= s1[0].dt <= 1.5 * cap and abs(span(s1) - span(ref)) < 1e-12
            and s1[1:] == ref[1:] and all(refused))
    # MARA's surface: the plan, then its first two expiries' march on the device
    from lsvfpga.chain import quotes_of
    surf = smiles.load(os.path.join(DATA, "surface_mara_2026-10-22.json"))
    sv = lf.SvParams(7.468642, 0.2019358, 2.4999999902, -0.0669705, 0.2333861)    # (the variance scaled by 1/4)
    mr = lf.plan(surf.T, p=sv, surf=surf, fine_steps=300, cut_days=1000.0)[0]
    g = lf.make_grid(mr.profile)
    sub = surf.after(mr.first)
    c = lf.damping_cap(g, sv, sub.slices(g.x))
    inc = mr.sched[0].dt / c
    sched = mr.sched[:3]
    ks, cs, _, _ = quotes_of(surf)
    E = (mr.first, mr.first + 1)
    quotes = [[fx.make_quote(g, k, q) for k, q in zip(ks[n], cs[n])] for n in E]
    prog = fx.make_program(mr.profile, sv, sched, sub.T, surf=sub, quotes=quotes, extrapolate=2, price_at=[0, 1])
    res = cl.run(prog, rows=False)
    want = fx.run_program(prog)
    fl = lf.march(g, sv, sched, slices=sub.slices(g.x), extrapolate=2)
    off = 0.0
    for r, n in enumerate(E):
        C, P = lf.node_prices(g, fl.snaps[r])
        off = max(off, float(np.abs(np.array(want.prices[r]) / 2.0 ** fx.RESF
                                    - lf.quote_prices(g, C, P, ks[n], cs[n])).max()))
    good2 = (mr.name == "fine" and c < lf.DT_MIN and mr.sched[0].dt >= lf.DT_MIN * (1 - 1e-9) and 1.0 < inc <= lf.D0_OVER
             and res.prices == want.prices and not res.status & pg.ST_SAT and want.sat.total() == 0 and off < 1e-6)
    print(f"[{'ok  ' if good and good2 else 'FAIL'}] damping caps under the engine's {lf.DT_MIN * 525600:.2f} min: "
          f"steps of it, at most 1.5 times the cap, refused past that or by default: {good}; MARA 22 Oct (cap "
          f"{c * 525600:.2f} min): the fine march's {mr.sched[0].nsteps} damping steps of {mr.sched[0].dt * 525600:.2f} "
          f"min (the first increment {inc:.2f}), its first two expiries through the client = the model, no word "
          f"saturated, {off:.1e} of the forward from float64: {good2} ({time.time() - t0:.0f} s)", flush=True)
    return good and good2


def bidless_expiry_checks(cl) -> bool:
    """An expiring day without bids, the desk surface (hestonfpga.surface._anchors) and the engine's march through
    it: NIO of 22 Oct 15:59 New York (host/data: Cboe's chain; no dividends), whose 23 Oct options are bid at
    nothing and offered at a cent.  The desk surface put that day at 0.3 % vol at the money (52 % a week out), and
    the engine's march through it saturated at every step count, 600 vol points off.  Now: the day at the next
    expiry's level; every expiry within two months on the board, no word saturated, the two-sided quotes within a
    few hundredths of a vol point of the desk and inside their spreads."""
    from hestonfpga import equity as eq
    from lsvfpga.equity_marks import EquityMarks
    t0 = time.time()
    hd = os.path.normpath(os.path.join(HERE, "..", "..", "host", "data"))
    ch = eq.read_chain(os.path.join(hd, "cboe_nio_options_2026-10-22.csv"))
    curve = eq.RateCurve.parse_treasury_csv(open(os.path.join(hd, "treasury_par_2026-10-16.csv")).read(),
                                            ch.now.astimezone(eq.NY).date())
    exps = [e for e in eq.select_expiries(ch) if eq.years(ch.now, e) * 365.0 <= 60.0]
    em = EquityMarks.build("NIO", chain=ch, curve=curve, divs=[], expiries=exps)
    sf = em.desk_surf
    atm = [math.sqrt(max(float(sf.w(n, np.array([0.0]))[0]), 0.0) / sf.T[n]) for n in (0, 1)]
    em.fit(cl)
    res = em.european(cl)
    med, rms, worst, ins, dins, n = res.stats(two_sided=True)
    sat = any(r.status & pg.ST_SAT for r in res.runs)
    day = np.asarray(res.iv[0]) - np.asarray(res.desk[0])          # (asks alone: far out, some below the grid's reach)
    seen = np.isfinite(day)
    good = (abs(atm[0] - atm[1]) < 0.02 and not sat and rms < 0.05 and ins == n and 2 * seen.sum() >= len(day)
            and float(np.median(np.abs(day[seen]))) < 0.01)
    print(f"[{'ok  ' if good else 'FAIL'}] an expiring day without bids: NIO 22 Oct, the 23 Oct expiry at "
          f"{atm[0]:.1%} vol at the money on the desk surface (30 Oct {atm[1]:.1%}); {len(exps)} expiries on the board, "
          f"saturated: {sat}; the {n} two-sided quotes {rms:.3f} vol points rms from the desk (worst {worst:.3f}), "
          f"{ins} inside their spreads; {seen.sum()} of the {len(day)} 23 Oct ones priced, "
          f"{np.median(np.abs(day[seen])) * 100 if seen.any() else float('nan'):.2f} vol points from the desk (median) "
          f"({time.time() - t0:.0f} s)", flush=True)
    return good


def dynamics_checks(cl, surf, sv) -> bool:
    """Greeks with the leverage refitted (lsvfpga.products greeks' sticky dynamics, barrier_greeks' whole rows)."""
    import math
    from lsvfpga import products as prd
    ok = True
    t0 = time.time()
    sh, vb = smiles.check_bumps(surf)
    good = sh < 1e-12 and vb < 0.03
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] the surface moved by 1 % in k: exact to {sh:.1e}; one vol point up: within "
          f"{vb * 100:.2f} % of it over four standard deviations ({time.time() - t0:.0f} s)", flush=True)
    # the chain's sticky greeks on the first three expiries (a short fine march): the client's against float64's
    t0 = time.time()
    s3 = smiles.Surface(now=surf.now, smiles=surf.smiles[:3], quotes=[q for q in surf.quotes if q.n < 3],
                        source=surf.source)
    h = 0.01
    dyn = ("sticky_strike", "sticky_moneyness")
    gk = prd.greeks(cl, s3, sv, h=h, fine_steps=60, dynamics=dyn)
    ks, cs, _, _ = quotes_of(s3)
    shifted = {sg: s3.shifted(math.log1p(sg * h)) for sg in (1, -1)}
    cases = [(sv, s3, (0.0,), (0.0,))] + [(sv, shifted[sg], (0.0,), (0.0,)) for sg in (1, -1)]
    mr = prd.common_plan(s3.T, cases, fine_steps=60)[0]
    g = lf.make_grid(mr.profile)

    def fprices(sf, d):
        run = lf.march(g, sv, mr.sched, sf.after(mr.first).slices(g.x), extrapolate=mr.extrapolate)
        out = {}
        for n in mr.expiries:
            C, P = lf.node_prices(g, run.snaps[n - mr.first])
            out[n] = lf.quote_prices(g, C, P, ks[n] - d, cs[n])
        return out
    base = fprices(s3, 0.0)
    emax = gmax = dmax = gdesk = 0.0
    for dy in dyn:
        v = {sg: fprices(s3 if dy == "sticky_moneyness" else shifted[sg], math.log1p(sg * h)) for sg in (1, -1)}
        for n in mr.expiries:
            up, dn = (1 + h) * v[1][n], (1 - h) * v[-1][n]
            d = (up - dn) / (2 * h)
            gm = (up - 2 * base[n] + dn) / (h * h)
            dl, gg = gk.by_dynamics[dy]
            j = int(np.argmin(np.abs(ks[n])))
            emax = max(emax, float(np.abs(d - dl[n]).max()))
            gmax = max(gmax, float(np.abs(gm - gg[n]).max() / abs(gm[j])))
            rd, rg = gk.desk[dy]
            dmax = max(dmax, float(np.abs(dl[n] - rd[n]).max()))
            gdesk = max(gdesk, float(np.abs(gg[n] - rg[n]).max() / abs(rg[n][j])))
    good = emax < 1e-4 and gmax < 2e-2 and dmax < 3e-3 and gdesk < 0.05
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] greeks, sticky strike and sticky moneyness (3 expiries, 60 steps, "
          f"{len(gk.runs)} marches) = float64's marches: delta to {emax:.1e}, gamma to {gmax * 100:.2f} % of the ATM "
          f"gamma; against the desk surface's own: delta to {dmax:.4f}, gamma to {gdesk * 100:.1f} % "
          f"({time.time() - t0:.0f} s)", flush=True)
    # a barrier's bumped pricings: its rows moved by whole rows, the weight kept (no device)
    opt = prd.BarrierOption(T=28 / 365.0, lo=0.90, hi=1.12, strikes=[1.0], calls=[False])
    pl = prd.barrier_plan(surf, sv, opt)
    good = True
    for k in (-2, 1, 3):
        rr, dist = prd.moved_rows(pl, k)
        f = math.exp(-float(np.mean(list(dist.values()))))       # the spot move that brings the barriers there
        pl2 = prd.barrier_plan(surf, sv, prd.bumped_option(opt, f), rows=rr)
        for side, (lo_r, w) in pl["rows"].items():
            r2, w2 = pl2["rows"][side]
            good &= list(r2) == [r + k for r in lo_r] and w2 == w and (dist[side] < 0) == (k < 0)
    u1, u2 = -0.0047, 0.0051
    a, b, c = 0.3, -1.7, 42.0
    q = (lambda u: a + b * u + 0.5 * c * u * u)
    d1, d2 = prd.uneven_derivatives(u1, u2, q(u1), q(0.0), q(u2))
    good &= abs(d1 - b) < 1e-9 and abs(d2 - c) < 1e-6
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] barrier greeks: the bumped pricings pinned to the base's rows moved by "
          "whole rows with its weight (a double barrier, three moves); uneven differences exact on a parabola",
          flush=True)
    return ok


def lock_checks() -> bool:
    """session's board lock between two processes, on a made-up port name (no board needed)."""
    import subprocess
    t0 = time.time()
    port = f"/dev/lsv-selftest-{os.getpid()}"
    child = subprocess.Popen([sys.executable, "-s", "-c", (
        "import os, sys, time; sys.path.insert(0, %r); from lsvfpga import session; "
        "fd = session._lock(%r, 5.0); print('held', flush=True); time.sleep(3.0); os.close(fd); print('free', flush=True)")
        % (HERE, port)], stdout=subprocess.PIPE, text=True)
    good = child.stdout.readline().strip() == "held"
    try:
        session._lock(port, 0.5)
        good = False                                  # the child holds it: this must not get it
    except session.BoardBusy as e:
        good &= f"PID {child.pid}" in str(e)
    t1 = time.time()
    fd = session._lock(port, 10.0)                    # waits for the child to let go
    waited = time.time() - t1
    os.close(fd)
    child.wait(timeout=10)
    good &= 1.0 < waited < 5.0
    try:
        os.unlink(os.path.join(session.LOCK_DIR, f"lsv-{os.path.basename(port)}.lock"))
    except OSError:
        pass
    print(f"[{'ok  ' if good else 'FAIL'}] taking turns at the board: a second program is refused past its wait "
          f"(naming the holder), and let in {waited:.1f} s later when the first lets go ({time.time() - t0:.0f} s)",
          flush=True)
    return good


def tcp_checks() -> bool:
    """The board over Wi-Fi, through a stand-in for its ESP-01S on this computer (host/virtual_board.py's TcpBoard,
    which behaves as esp01s/'s firmware): a march over TCP = the same march in-process; the lock is the module's
    address; a module serving a program that takes no lock is waited for, BoardBusy past the wait, and the board
    taken once it is free; another build behind the module is refused."""
    import socket
    import threading
    from hestonfpga import link as lk
    from hestonfpga.simdev import SimDevice
    from lsvfpga.simdev import LsvSimDevice
    from virtual_board import TcpBoard
    t0 = time.time()
    surf = smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json"))
    prog = short(surf, lf.SvParams(2.0, 0.3, 1.1, -0.5, 0.3), "coarse", False, 4, 1, E=1)
    L0, i0 = session.connect(None)
    ref = LsvClient(L0, i0).run(prog)
    tb = TcpBoard(lambda: lk.StreamInterpreter(LsvSimDevice())).start()
    spec = f"tcp:127.0.0.1:{tb.port}"
    lockfile = os.path.join(session.LOCK_DIR, f"lsv-tcp_127.0.0.1_{tb.port}.lock")
    msgs = {}
    try:
        L, info = session.connect(spec, timeout=120.0, wait=0.0)
        got = LsvClient(L, info).run(prog)
        same = (got.prices == ref.prices and np.array_equal(got.S0, ref.S0) and got.cycles == ref.cycles
                and not info["simulated"] and info["port"] == spec)
        locked = os.path.exists(lockfile)
        try:                                          # another LSV program on this computer: the lock
            session.connect(spec, timeout=10.0, wait=0.5)
            msgs["lock"] = "(no error)"
        except session.BoardBusy as e:
            msgs["lock"] = str(e)
        session.close(L)
        raw = socket.create_connection(("127.0.0.1", tb.port))   # a program without the lock has the module
        time.sleep(0.3)
        t1 = time.time()
        try:
            session.connect(spec, timeout=10.0, wait=2.0)
            msgs["busy"] = "(no error)"
        except session.BoardBusy as e:
            msgs["busy"] = str(e)
        refused_after = time.time() - t1
        threading.Timer(1.5, raw.close).start()       # ... and lets go while the next one waits
        t1 = time.time()
        L2, _ = session.connect(spec, timeout=60.0, wait=20.0)
        let_in = time.time() - t1
        session.close(L2)
    finally:
        tb.stop()
        try:
            os.unlink(lockfile)
        except OSError:
            pass
    other = TcpBoard(lambda: lk.StreamInterpreter(SimDevice())).start()      # the Heston build behind the module
    try:
        session.connect(f"tcp:127.0.0.1:{other.port}", timeout=10.0, wait=0.0)
        msgs["other"] = "(no error)"
    except IOError as e:
        msgs["other"] = str(e)
    finally:
        other.stop()
        try:
            os.unlink(os.path.join(session.LOCK_DIR, f"lsv-tcp_127.0.0.1_{other.port}.lock"))
        except OSError:
            pass
    good = (same and locked and "PID" in msgs["lock"] and "serving another program" in msgs["busy"]
            and 2.0 <= refused_after < 5.0 and 1.0 < let_in < 6.0 and "another bitstream" in msgs["other"])
    print(f"[{'ok  ' if good else 'FAIL'}] the board over Wi-Fi (a stand-in for its ESP-01S): a march over TCP = "
          f"in-process ({got.cycles} clocks); the lock on the module's address; a module serving another program: "
          f"BoardBusy after {refused_after:.1f} s of waiting, the board {let_in:.1f} s later once it is free; another "
          f"build behind the module refused ({time.time() - t0:.0f} s)", flush=True)
    if not good:
        print("       " + "; ".join(f"{w}: {m[:90]}" for w, m in msgs.items()), flush=True)
    return good


def reference_free_checks(res) -> bool:
    """A chain's checks that need no reference (ChainResult.reference_free: no closed form, no Black-Scholes, no
    market): its prices free of static arbitrage, each march's final marginal holding its mass to the last bit,
    its mean forward within FWD_TOL of 1, no negative mass; and a marginal that lost one row (a word lost on the
    link) caught."""
    import dataclasses
    from lsvfpga.chain import FWD_TOL, NEG_TOL
    r = res.reference_free()
    good = (r["arbitrage"].clean() and len(r["marginals"]) == len(res.marginals) >= 1
            and all(d["mass_bits"] == 0 and abs(d["forward"]) < FWD_TOL and d["negative"] >= -NEG_TOL
                    for d in r["marginals"]))
    bad = dataclasses.replace(res, marginals=[(pf, T, S0.copy()) for pf, T, S0 in res.marginals])
    bad.marginals[0][2][128] = 0                     # the row at the money, its two words lost
    caught = bad.reference_free()["marginals"][0]["mass_bits"] != 0
    fwd = ", ".join(f"{d['forward']:+.1e}" for d in r["marginals"])
    print(f"[{'ok  ' if good and caught else 'FAIL'}] reference-free: the chain's prices free of static arbitrage, every "
          f"march's final marginal exact in mass, E[e^x] - 1 within {FWD_TOL:.0e} ({fwd}), no negative mass; a lost "
          f"row caught: {res.reference_free_brief()}", flush=True)
    return good and caught


def mail_checks() -> bool:
    """lsv_service.Mailer through a made-up day, its messages written to files (LSV_MAIL_DIR)."""
    import datetime as dt
    import email
    import glob
    import tempfile
    from types import SimpleNamespace
    import lsv_service as svc_mod
    keep = {k: os.environ.get(k) for k in ("LSV_MAIL_DIR", "LSV_MAIL_TO")}
    d = tempfile.mkdtemp(prefix="lsv-mail-")
    os.environ.update(LSV_MAIL_DIR=d, LSV_MAIL_TO="test@example.invalid")
    real_now = svc_mod.utcnow
    clock = [dt.datetime(2026, 10, 13, 6, 0, tzinfo=dt.timezone.utc)]
    svc_mod.utcnow = lambda: clock[0]
    try:
        fake = SimpleNamespace(a=SimpleNamespace(alert_repeat=6.0, daily_utc="08:30", every=5.0), dir=d,
                               curs=["BTC", "ETH"], log=lambda m: None)
        m = svc_mod.Mailer(fake)
        m.started("2026-10-13T02:10:00+00:00")

        def cycle(alerts):
            for cur, msg in alerts:
                m.alert(cur, msg)
            for cur in fake.curs:
                m.note(cur, dict(ok=True, lsv_ok=True, marks=dict(rms=0.02, inside=380, desk_inside=381, quotes=437),
                                 heston_action="held", products=[1], problems=[]))
            m.end_cycle()
            clock[0] += dt.timedelta(minutes=5)
        cycle([("BTC", "the marks are off: rms 0.214 vol points")])
        for i in range(5):
            cycle([("BTC", f"the marks are off: rms 0.{190 + i} vol points")])
        clock[0] += dt.timedelta(hours=6)
        cycle([("BTC", "the marks are off: rms 0.205 vol points"), ("ETH", "the board does not answer")])
        cycle([])
        subjects = [email.message_from_bytes(open(f, "rb").read())["Subject"]
                    for f in sorted(glob.glob(os.path.join(d, "*.eml")))]
        # the same to a file (--notify-file): one block a notification
        nf = os.path.join(d, "notifications.txt")
        m2 = svc_mod.Mailer(fake, nf)
        m2.started("")
        m2.alert("ETH", "the board does not answer")
        m2.end_cycle()
        blocks = [b for b in open(nf).read().split("==== ") if b.strip()]
        file_ok = len(blocks) == 2 and "started" in blocks[0] and "1 new alert (ETH)" in blocks[1]
    finally:
        svc_mod.utcnow = real_now
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    want = ["LSV: the service started on", "LSV: 1 new alert (BTC)", "LSV: 1 new alert, 1 still on (BTC, ETH)",
            "LSV: the day to", "LSV: 2 cleared (BTC, ETH)"]
    good = len(subjects) == len(want) and all(s_.startswith(w) for s_, w in zip(subjects, want)) and file_ok
    print(f"[{'ok  ' if good else 'FAIL'}] the service's notifications through a made-up day: {len(subjects)} "
          "messages - " + "; ".join(s_[5:] for s_ in subjects) + f"; to a file as well: {file_ok}", flush=True)
    return good


def zigzag_checks() -> bool:
    """The march of a 28-day barrier option on a chain whose mids zig-zag near the money, in float64: no negative
    mass and the leverage well inside its bounds (the desk surface keeps g >= surface.G_NEAR near the money)."""
    import export_surface as ex
    from hestonfpga import market
    from lsvfpga import products as prd
    t0 = time.time()
    rows, now = market.read_snapshot(os.path.join(HERE, "..", "..", "host", "data",
                                                   "deribit_btc_options_2026-10-12_1717.csv"))
    surf = ex.from_rows(rows, now, "btc 12 Oct 17:17", verbose=False)
    sv = lf.SvParams(8.40, 0.198, 3.52, -0.202, 0.140)
    pl = prd.barrier_plan(surf, sv, prd.BarrierOption(T=28 / 365.0, lo=0.90, strikes=[1.0], calls=[False]),
                          prd.BARRIER_STEPS)
    run = lf.march(pl["g"], sv, pl["sched"], pl["surf"].slices(pl["g"].x), keep_lam=True)
    lam = np.array(run.lam_hist)
    neg = min(float(m.min()) for m in run.snaps)
    good = neg > -1e-9 and lam.min() > 0.05 and lam.max() < 1000.0
    print(f"[{'ok  ' if good else 'FAIL'}] a chain whose mids zig-zag near the money (BTC 12 Oct 17:17): the 28-day "
          f"barrier's march ({sum(sg.nsteps for sg in pl['sched'])} steps) stable in float64: smallest mass {neg:.1e}, "
          f"leverage^2 {lam.min():.2f}..{lam.max():.0f} (without the surface's floor on g: -8.9e-04, 0.001..2780) "
          f"({time.time() - t0:.0f} s)", flush=True)
    return good


def fixing_and_check_checks() -> bool:
    """The fixing schedules and the product checks (no device)."""
    from lsvfpga import checks, products as prd
    ok = True
    cases = 0
    bad = []
    for fh in (0.05, 0.2, 0.26, 0.4, 0.56, 1.0, 3.0, 7.9, 23.5):
        for Td in (0.3, 1.0, 1.5, 7.0, 7.3, 28.0):
            T = Td / 365.0
            bounds = [b for b in (1.0 / 365, 2.0 / 365, 8.0 / 365) if b < T - 1e-9] + [T]
            t1 = fh / 24.0 / 365.0
            sched, ends, absorb = prd.fixing_schedule(bounds, t1, 1.0 / 365.0, 400, first_min=40, damp_dt_max=1e-4)
            t, fixed = 0.0, []
            for seg, ab in zip(sched, absorb):
                for n in range(seg.nsteps):
                    t += seg.dt
                    if ab is not None and n + 1 >= ab[0] and (n + 1 - ab[0]) % ab[1] == 0:
                        fixed.append(t)
            tf = t1 if t1 >= lf.MIN_EXPIRY_DAYS / 365.0 else t1 + 1.0 / 365.0
            want = [x for x in np.arange(tf, T - 3.0 / 525600.0, 1.0 / 365.0)]
            if not want or abs(want[-1] - T) > 3.0 / 525600.0:
                want.append(T)
            cases += 1
            if not (len(fixed) == len(want) and max(abs(a - b) for a, b in zip(fixed, want)) < 3.5 / 525600.0
                    and min(sg.dt for sg in sched) >= lf.DT_MIN * (1 - 1e-9)):
                bad.append((fh, Td))
    good = not bad
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] fixing schedules: {cases - len(bad)}/{cases} awkward cases with every step >= "
          f"{lf.DT_MIN * 525600:.2f} min and every fixing on a step end", flush=True)
    base = dict(name="x", spot=100.0, vanilla=[0.03], ko=[0.01], ki=[0.02], no_touch=0.7, raw_ko=[0.011],
                raw_no_touch=0.71, cv_ko=[0.0105], cv_march_ko=[0.0115], cv_exact_no_touch=0.70,
                cv_march_no_touch=0.71)
    moved = dict(base, no_touch=0.75, raw_no_touch=0.76)          # the march moved too: the same correction
    clean = checks.sanity(base)
    over = checks.sanity(dict(base, raw_ko=[0.035], cv_ko=[0.035], cv_march_ko=[0.035]))
    big = checks.sanity(dict(base, no_touch=0.62, cv_exact_no_touch=0.62))
    jump = checks.sanity(moved, prev=base, held=True)
    jump_refit = checks.sanity(moved, prev=base, held=False)
    good = (not clean and any(lv == "alert" and "outside [0, vanilla]" in m for lv, m in over)
            and any(lv == "warn" and "control variate" in m for lv, m in big)
            and [lv for lv, m in jump] == ["warn"] and "moved since" in jump[0][1] and not jump_refit)
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] product checks: a clean result passes; a knock-out above its vanilla is an "
          "alert; an oversized control variate a warning; a jump with the stochastic part held a warning, with it "
          "refitted none", flush=True)
    return ok


def policy_checks(cl) -> bool:
    """The stochastic part's policies on the simulated device (short fits: the plumbing and the decisions)."""
    from lsvfpga.calib import HestonState, update_heston
    t0 = time.time()
    surf = smiles.load(os.path.join(DATA, "surface_eth_2026-10-11.json"))
    kw = dict(steps=30, max_nfev=1)                 # the decisions need the start's and the fit's rms only
    p0 = lf.SURFACES["surface_eth_2026-10-11.json"]
    st = HestonState.of(p0, 0.0, surf.now, "test")
    a, ia = update_heston(cl, surf, st, policy="hold", threshold=100.0, refit_at="", **kw)
    b, ib = update_heston(cl, surf, st, policy="hold", threshold=-100.0, refit_at="", **kw)
    c, ic = update_heston(cl, surf, st, policy="refit", **kw)
    yday = HestonState.of(p0, 0.0, "2026-10-10T09:00:00Z", "test")
    d, idd = update_heston(cl, surf, yday, policy="hold", threshold=100.0, refit_at="00:00", **kw)
    good = (ia["action"] == "held" and a is st and ib["action"] == "refit" and ic["action"] == "refit"
            and idd["action"] == "refit" and "day" in d.reason and ia["held_rms"] is not None)
    print(f"[{'ok  ' if good else 'FAIL'}] the stochastic part's policy: held while a refit is not enough better "
          f"(held {ia['held_rms']:.2f}, refit {ia['refit_rms']:.2f} vol pts), refitted past the threshold, every time "
          f"with 'refit', and at the day's refit time ({time.time() - t0:.0f} s)", flush=True)
    return good


class FakeDeribit:
    """Deribit's public API, made up: three BTC_USDC calls, their books and tickers, delivery prices."""

    def __init__(self):
        import datetime as dt
        self.dt = dt
        exp = lambda d: int(dt.datetime(2026, 10, d, 8, tzinfo=dt.timezone.utc).timestamp() * 1000)   # noqa: E731
        base = dict(kind="option", settlement_currency="USDC", option_type="call", price_index="btc_usdc",
                    min_trade_amount=0.01, tick_size=5.0, tick_size_steps=[dict(above_price=1000.0, tick_size=20.0)],
                    taker_commission=0.0003, maker_commission=0.0003)
        self.inst = {"BTC_USDC-23OCT26-86000-C": dict(base, strike=86000.0, expiration_timestamp=exp(23),
                                                      settlement_period="week"),
                     "BTC_USDC-23OCT26-87000-C": dict(base, strike=87000.0, expiration_timestamp=exp(23),
                                                      settlement_period="week"),
                     "BTC_USDC-14OCT26-84000-C": dict(base, strike=84000.0, expiration_timestamp=exp(14),
                                                      settlement_period="day")}
        self.books = {"BTC_USDC-23OCT26-86000-C": dict(bids=[[815.0, 0.005], [810.0, 1.0]], asks=[[845.0, 1.0]]),
                      "BTC_USDC-23OCT26-87000-C": dict(bids=[[630.0, 1.0]], asks=[[640.0, 1.0]]),
                      "BTC_USDC-14OCT26-84000-C": dict(bids=[[300.0, 1.0]], asks=[[320.0, 1.0]])}
        self.marks = {"BTC_USDC-23OCT26-86000-C": 825.0, "BTC_USDC-23OCT26-87000-C": 635.0,
                      "BTC_USDC-14OCT26-84000-C": 310.0}
        self.S, self.index, self.delivery = 83396.65, 83000.0, {}

    def instrument(self, name):
        from lsvfpga import paper as pp
        if name not in self.inst:
            raise pp.PaperError(f"no {name}")
        return self.inst[name]

    def book(self, name, depth=20):
        return self.books[name]

    def ticker(self, name):
        b = self.books[name]
        return dict(best_bid_price=b["bids"][0][0] if b["bids"] else 0, best_bid_amount=b["bids"][0][1] if b["bids"] else 0,
                    best_ask_price=b["asks"][0][0] if b["asks"] else 0, best_ask_amount=b["asks"][0][1] if b["asks"] else 0,
                    mark_price=self.marks[name], index_price=self.index, underlying_price=self.S, greeks={})

    def delivery_price(self, index, day, now=None):
        return self.delivery.get(day.isoformat())


def paper_checks() -> bool:
    """Paper trading on Deribit (lsvfpga/paper.py) against a made-up market: the book walked, Deribit's fees and
    minimums, the margin estimate and a refusal, an order of two legs done whole or not at all, limit orders
    (waiting, filled once the bid reaches them, marketable at once), settlement at the delivery price (a weekly
    option's delivery fee, a daily one's none), the accounting identity, a look's records and margin alert, and the
    service's own marks from latest_<CUR>.json."""
    import datetime as dt
    import json
    import tempfile
    from lsvfpga import paper as pp
    d = tempfile.mkdtemp(prefix="lsv-paper-")
    m = FakeDeribit()
    now = dt.datetime(2026, 10, 13, 6, 0, tzinfo=dt.timezone.utc)
    A, B, C = "BTC_USDC-23OCT26-86000-C", "BTC_USDC-23OCT26-87000-C", "BTC_USDC-14OCT26-84000-C"
    fails = []

    def check(cond, what):
        if not cond:
            fails.append(what)
    acct = pp.Account.create(d, 1000.0, now)
    # amounts: whole multiples of 0.01 BTC
    for bad in (0.005, 0.015):
        try:
            acct.trade(m, [("sell", A, bad)], now)
            fails.append(f"{bad} BTC accepted")
        except pp.PaperError:
            pass
    # a sale walks the bids: 0.005 at 815 and 0.005 at 810; Deribit's fee 0.03 % of the index, at most 12.5 %
    acct.trade(m, [("sell", A, 0.01)], now)
    p = acct.positions[A]
    fee1 = min(0.0003 * 83000 * 0.01, 0.125 * 812.5 * 0.01)
    check(abs(p["avg_price"] - 812.5) < 1e-9 and abs(p["amount"] + 0.01) < 1e-12, "the walk of the bids")
    check(abs(acct.s["cash"] - (1000 + 8.125 - fee1)) < 1e-9 and abs(fee1 - 0.249) < 1e-9, "cash and fee of a sale")
    # the margin estimate: max(0.15 S - OTM, 0.10 S) + mark, maintenance 0.075 S + mark
    im, mm = pp.margin(-0.01, 86000, True, m.S, 825.0)
    check(abs(im - 0.01 * (0.15 * m.S - (86000 - m.S) + 825)) < 1e-9 and abs(mm - 0.01 * (0.075 * m.S + 825)) < 1e-9,
          "the margin estimate")
    # two legs, whole or not at all: with no asks for the second, nothing is booked
    m.books[B]["asks"], keep_cash = [], acct.s["cash"]
    try:
        acct.trade(m, [("sell", A, 0.01), ("buy", B, 0.01)], now)
        fails.append("a leg without a book accepted")
    except pp.PaperError:
        pass
    check(acct.s["cash"] == keep_cash and abs(acct.positions[A]["amount"] + 0.01) < 1e-12, "the legs not both done")
    m.books[B]["asks"] = [[640.0, 1.0]]
    acct.trade(m, [("buy", B, 0.01)], now)
    # a limit order waits below the market, fills at its price once the bid reaches it; a marketable one at once
    out = acct.place(m, "sell", B, 0.01, 700.0, now=now)
    check(len(acct.orders) == 1 and "waiting" in out[0], "a limit order waits")
    try:
        acct.place(m, "sell", B, 0.01, 702.5, now=now)
        fails.append("a price off the tick accepted")
    except pp.PaperError:
        pass
    m.books[B]["bids"] = [[705.0, 1.0]]
    ev, _ = acct.catch_up(m, now + dt.timedelta(minutes=5))
    last = list(csv_rows(os.path.join(d, "paper", "trades.csv")))[-1]
    check(len(acct.orders) == 0 and len(ev) == 1 and "filled" in ev[0] and B not in acct.positions
          and last["kind"] == "limit" and float(last["price"]) == 700.0, "a limit order filled at its price")
    out = acct.place(m, "buy", B, 0.01, 800.0, now=now)          # the ask (640) is below: it trades now, at 640
    check(abs(acct.positions[B]["amount"] - 0.01) < 1e-12 and abs(acct.positions[B]["avg_price"] - 640) < 1e-9,
          "a marketable limit order trades at the market's price")
    # the identity: equity - start = realized + unrealized - fees
    v = acct.value(m, now, with_ours=False)
    unreal = sum(r["pnl_mark"] for r in v["rows"])
    check(abs(v["equity"] - 1000 - (acct.s["realized"] + unreal - acct.s["fees"])) < 1e-9, "the accounting identity")
    # a margin refusal: 50 USDC cannot carry a short 0.01 BTC call
    d2 = tempfile.mkdtemp(prefix="lsv-paper-")
    a2 = pp.Account.create(d2, 50.0, now)
    try:
        a2.trade(m, [("sell", A, 0.01)], now)
        fails.append("a sale without the margin accepted")
    except pp.PaperError as e:
        check("not enough margin" in str(e), "the margin refusal's words")
    # a daily option, then settlement at the delivery price
    acct.trade(m, [("sell", C, 0.01)], now)
    m.delivery = {"2026-10-14": 84500.0}
    fees_before, cash_before = acct.s["fees"], acct.s["cash"]
    ev, waiting = acct.catch_up(m, dt.datetime(2026, 10, 14, 9, 0, tzinfo=dt.timezone.utc))
    check(C not in acct.positions and abs(acct.s["cash"] - (cash_before - 0.01 * 500)) < 1e-9
          and acct.s["fees"] == fees_before, "a daily option settled without a delivery fee")
    later = dt.datetime(2026, 10, 23, 8, 10, tzinfo=dt.timezone.utc)
    ev, waiting = acct.catch_up(m, later)
    check(set(waiting) == {A, B} and A in acct.positions, "an expiry waits for its delivery price")
    m.delivery["2026-10-23"] = 86500.0
    fees_before, cash_before = acct.s["fees"], acct.s["cash"]
    ev, waiting = acct.catch_up(m, later)
    dfee = min(0.00015 * 86500 * 0.01, 0.125 * 500 * 0.01)
    check(not acct.positions and abs(acct.s["cash"] - (cash_before - 0.01 * 500 - dfee)) < 1e-9
          and abs(acct.s["fees"] - fees_before - dfee) < 1e-12 and len(ev) == 2, "a weekly option's settlement")
    check(abs(acct.s["cash"] - 1000 - (acct.s["realized"] - acct.s["fees"])) < 1e-9, "the identity after expiry")
    # a look: its records, and the alert below the maintenance margin
    d3 = tempfile.mkdtemp(prefix="lsv-paper-")
    a3 = pp.Account.create(d3, 120.0, now)
    a3.trade(m, [("sell", A, 0.01)], now)
    lk = pp.look(d3, m, now)
    check(lk.alert is None and os.path.exists(os.path.join(d3, "paper", "equity.csv")), "a look's records")
    m.marks[A] = 6000.0
    lk = pp.look(d3, m, now)
    check(lk.alert is not None and "maintenance" in lk.alert, "the alert below the maintenance margin")
    rows = list(csv_rows(os.path.join(d3, "paper", "marks.csv")))
    check(len(rows) == 2 and rows[-1]["instrument"] == A, "marks.csv")
    # the service's marks: exact at a listed strike (the LSV's price), between two by the vols
    q = lambda K, k, iv, lp: dict(instrument=f"BTC-23OCT26-{K}-C", expiry_utc="2026-10-23T08:00:00Z",   # noqa: E731
                                  T=10.0 / 365, k=k, type="call", desk_iv=iv, lsv_iv=iv + 0.001, lsv_price_fwd=lp)
    F = 83400.0
    tab = [q(K, math.log(K / F), iv, 0.01) for K, iv in ((86000, 0.33), (88000, 0.34))]
    with open(os.path.join(d3, "latest_BTC.json"), "w") as f:
        json.dump(dict(snapshot_utc="2026-10-13T06:00:00+00:00", lsv_ok=True, quotes_table=tab), f)
    o = pp.our_marks(d3, A, now)
    check(o is not None and abs(o["lsv"] - 0.01 * F) < 1e-6 and abs(o["F"] - F) < 1e-6
          and abs(o["desk"] - pp.black(F, 86000, 10 / 365, 0.33, True)) < 1e-9, "the service's marks, exact")
    o = pp.our_marks(d3, B, now)
    check(o is not None and o["desk"] is not None and pp.black(F, 87000, 10 / 365, 0.33, True) < o["desk"] <
          pp.black(F, 87000, 10 / 365, 0.34, True), "the service's marks, between strikes")
    check(pp.our_marks(d3, "BTC_USDC-23OCT26-90000-C", now)["desk"] is None, "no marks beyond the quotes")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] paper trading on Deribit, made-up market: fills, fees, minimums, margin, "
          f"limit orders, two legs whole, settlement, records, the service's marks" +
          (f"; failed: {', '.join(fails)}" if fails else ""), flush=True)
    return good


def csv_rows(path):
    import csv
    with open(path, newline="") as f:
        yield from csv.DictReader(f)


def alpaca_checks() -> bool:
    """The Alpaca paper client (lsvfpga/alpaca.py) against a made-up server: the key file (owner-only, keys left
    empty), live trading refused, OCC symbols, the orders it sends (one leg; a spread as one "mleg" order), and a
    look's records and the fills since the last one."""
    import datetime as dt
    import tempfile
    from lsvfpga import alpaca as ap
    fails = []

    def check(cond, what):
        if not cond:
            fails.append(what)
    d = tempfile.mkdtemp(prefix="lsv-alpaca-")
    path = os.path.join(d, "alpaca.env")
    ap.init(path)
    check(os.stat(path).st_mode & 0o077 == 0, "the key file owner-only")
    check(ap.ready(ap.load(path)) is not None, "empty keys reported")
    os.chmod(path, 0o644)
    try:
        ap.load(path)
        fails.append("a key file others can read accepted")
    except ap.AlpacaError:
        pass
    cfg = dict(ALPACA_KEY_ID="k", ALPACA_SECRET_KEY="s")
    try:
        ap.Alpaca(cfg, trading="https://api.alpaca.markets")
        fails.append("the live endpoint accepted")
    except ap.AlpacaError:
        pass
    check(ap.occ("AAPL", dt.date(2026, 10, 23), True, 252.5) == "AAPL261023C00252500" and
          ap.parse_occ("SPY261023P00600000") == ("SPY", dt.date(2026, 10, 23), False, 600.0), "OCC symbols")
    sent = []
    fills = [dict(side="sell", qty="1", symbol="AAPL261023C00260000", price="1.25",
                  transaction_time="2026-10-13T14:31:00Z")]

    def transport(method, url, body):
        sent.append((method, url, body))
        if url.endswith("/v2/account"):
            return 200, dict(equity="100000", last_equity="99990", cash="100125", long_market_value="0",
                             short_market_value="-125", options_buying_power="99000")
        if url.endswith("/v2/positions"):
            return 200, [dict(symbol="AAPL261023C00260000", qty="-1", avg_entry_price="1.25", current_price="1.30",
                              market_value="-130", unrealized_pl="-5")]
        if "/v2/orders" in url and method == "GET":
            return 200, []
        if "/v2/account/activities/FILL" in url:
            return 200, fills
        if url.endswith("/v2/orders") and method == "POST":
            return 200, dict(id="abc", status="accepted", **{k: v for k, v in body.items() if k != "legs"})
        if "/v1beta1/options/snapshots/SPY" in url:          # two pages
            if "page_token=p2" in url:
                return 200, dict(snapshots={"B": dict(latestQuote=dict(bp=1.0, ap=1.1))})
            return 200, dict(snapshots={"A": dict(latestQuote=dict(bp=2.0, ap=2.1))}, next_page_token="p2")
        return 404, dict(message="not found")
    api = ap.Alpaca(cfg, transport=transport)
    api.submit(ap.single("AAPL261023C00260000", "sell", 1, 1.25))
    o = sent[-1][2]
    check(o == dict(symbol="AAPL261023C00260000", qty="1", side="sell", type="limit", time_in_force="day",
                    limit_price="1.25"), "a one-leg order's fields")
    api.submit(ap.spread("AAPL261023C00260000", "AAPL261023C00265000", 2, -0.80))
    o = sent[-1][2]
    check(o["order_class"] == "mleg" and o["qty"] == "2" and o["limit_price"] == "-0.80" and
          [(l_["side"], l_["position_intent"]) for l_ in o["legs"]] == [("sell", "sell_to_open"), ("buy", "buy_to_open")],
          "a spread as one mleg order")
    # ---- two to four legs ----
    words = "buy SPY261023P00600000 sell SPY261023P00610000 sell SPY261023C00700000 buy SPY261023C00710000"
    held = {"SPY261023P00600000": 2.0}
    condor = [(s, x, r, ap.intent(s, x, held)) for s, x, r in ap.parse_legs(words.split())]
    api.submit(ap.legs_order(condor, 1, -1.20))
    o = sent[-1][2]
    check(o["order_class"] == "mleg" and o["limit_price"] == "-1.20" and o["qty"] == "1" and
          [(l_["side"], l_["ratio_qty"], l_["position_intent"]) for l_ in o["legs"]] ==
          [("buy", "1", "buy_to_open"), ("sell", "1", "sell_to_open"), ("sell", "1", "sell_to_open"),
           ("buy", "1", "buy_to_open")], "an iron condor as one mleg order")
    check(ap.intent("sell", "A", {"A": 2.0}) == "sell_to_close" and ap.intent("buy", "A", {"A": -1.0}) == "buy_to_close"
          and ap.intent("buy", "A", {"A": 2.0}) == "buy_to_open" and ap.intent("sell", "B", {}) == "sell_to_open",
          "a leg's intent from what is held")
    fly = ap.parse_legs(["buy", "SPY261023C00650000", "sell", "2", "SPY261023C00655000", "buy", "SPY261023C00660000"])
    check(fly == [("buy", "SPY261023C00650000", 1), ("sell", "SPY261023C00655000", 2), ("buy", "SPY261023C00660000", 1)],
          "legs from words")
    fly = [(s, x, r, f"{s}_to_open") for s, x, r in fly]
    o = ap.legs_order(fly, 3, 0.85)
    check([l_["ratio_qty"] for l_ in o["legs"]] == ["1", "2", "1"] and o["qty"] == "3" and o["limit_price"] == "0.85",
          "a butterfly's ratios")
    snaps = {"SPY261023C00650000": dict(latestQuote=dict(bp=5.0, ap=5.2)),
             "SPY261023C00655000": dict(latestQuote=dict(bp=2.9, ap=3.0)),
             "SPY261023C00660000": dict(latestQuote=dict(bp=1.4, ap=1.5))}
    check(ap.natural_net(fly, snaps) == 0.90 and ap.natural_net(fly, {}) is None,
          "the natural price: bought at the ask, sold at the bid, times the ratios")
    for legs, why in (([fly[0]], "one leg"),
                      (fly + [("buy", "SPY261023C00665000", 1, "buy_to_open"),
                              ("sell", "SPY261023C00670000", 1, "sell_to_open")], "five legs"),
                      ([("buy", "SPY261023C00650000", 2, "buy_to_open"),
                        ("sell", "SPY261023C00655000", 4, "sell_to_open")], "ratios 2:4"),
                      ([fly[0], fly[0]], "a symbol twice"),
                      ([("buy", "SPY261023C00650000", 1, "sell_to_open"), fly[1]], "an intent against its side")):
        try:
            ap.legs_order(legs, 1, 0.5)
            fails.append(f"an order of {why} accepted")
        except ap.AlpacaError:
            pass
    for w in (["hold", "SPY261023C00650000"], ["buy"], ["buy", "2"], ["sell", "XYZ"]):
        try:
            ap.parse_legs(w)
            fails.append(f"the legs {' '.join(w)!r} accepted")
        except ap.AlpacaError:
            pass
    legs, qty = ap.closing_legs(["SPY261023C00650000", "SPY261023C00655000", "SPY261023C00660000"],
                                {"SPY261023C00650000": 3.0, "SPY261023C00655000": -6.0, "SPY261023C00660000": 3.0})
    check(qty == 3 and legs == [("sell", "SPY261023C00650000", 1, "sell_to_close"),
                                ("buy", "SPY261023C00655000", 2, "buy_to_close"),
                                ("sell", "SPY261023C00660000", 1, "sell_to_close")], "a butterfly held closed as one order")
    try:
        ap.closing_legs(["SPY261023C00650000", "SPY261023C00999000"], {"SPY261023C00650000": 1.0})
        fails.append("closing a leg not held accepted")
    except ap.AlpacaError:
        pass
    snap = api.snapshots("SPY", expiration_date_lte="2027-11-20")
    urls = [u for _, u, _ in sent if "/options/snapshots/SPY" in u]
    check(sorted(snap) == ["A", "B"] and len(urls) == 2 and "expiration_date_lte=2027-11-20" in urls[0] and
          "limit=1000" in urls[0] and "page_token=p2" in urls[1], "a chain's snapshots page by page")
    line, ev = ap.look(d, api, dt.datetime(2026, 10, 13, 14, 0, tzinfo=dt.timezone.utc))
    check(not ev and "equity 100,000.00" in line, "the first look")
    line, ev = ap.look(d, api, dt.datetime(2026, 10, 13, 14, 35, tzinfo=dt.timezone.utc))
    check(len(ev) == 1 and "AAPL261023C00260000" in ev[0], "the fills since the last look")
    check(len(list(csv_rows(os.path.join(d, "paper", "alpaca_equity.csv")))) == 2 and
          len(list(csv_rows(os.path.join(d, "paper", "alpaca_positions.csv")))) == 2, "the look's records")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] paper trading on Alpaca, made-up server: the key file, live refused, OCC "
          f"symbols, the orders sent (one leg, a spread, two to four legs with ratios and Alpaca's rules for them, "
          f"closing a combination, the natural price), a chain's pages, a look's records and fills"
          + (f"; failed: {', '.join(fails)}" if fails else ""), flush=True)
    return good


def american_checks(cl) -> bool:
    """American exercise (lsv/docs/design.md 13) on the simulated device and in float64."""
    import american as am
    from lsvfpga.american import AmericanPricer, FlatCarry
    from lsvfpga.simdev import engine_cycles_backward
    ok = True
    surf = smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json"))
    sv = lf.SURFACES["surface_btc_2026-10-11.json"]
    # ---- the words: a short march keeping its snapshots, backward marches on them -----------------------------
    t0 = time.time()
    E = 2
    g = lf.make_grid("fine")
    sched = lf.schedule(surf.T[:E], 12, damping_steps=2, min_steps=1,
                        damp_dt_max=lf.damping_cap(g, sv, surf.slices(g.x)))
    ks, cs, _, _ = quotes_of(surf)
    quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in range(E)]
    fwd = fx.make_program("fine", sv, sched, surf.T, surf=surf, quotes=quotes, extrapolate=2,
                          price_at=list(range(E)), snap=True)
    res = cl.run(fwd, rows=False)
    want = fx.run_program(fwd)
    plan = am.snapshot_plan(sched)
    fails = []
    if res.prices != want.prices:
        fails.append("the forward prices")
    if not res.nsnap == len(want.snaps) == len(plan.steps):
        fails.append("the snapshots")
    if res.cycles != engine_cycles(fwd):
        fails.append("the forward clocks")
    T = float(surf.T[E - 1])
    sd = math.sqrt(float(surf.w(E - 1, np.array([0.0]))[0]))
    labels = []
    for z, call, ex, lev, exd in ((0.0, False, True, True, ()), (-1.0, False, False, True, ()),
                                  (-0.5, True, True, True, (0.55 * T,)), (0.6, False, True, False, ())):
        k = z * sd
        bs = am.backward_schedule(T, surf.T, plan.times, exd, 16)
        fac = am.dividend_factors(0.045, T, exd[0], 0.01) if exd else am.flat_factors(0.045, 0.01, T)
        am.set_exercise(bs, math.exp(k), call, fac, scale=am.SCALE)
        bp = fx.make_backward_program("fine", sv, bs, surf if lev else None, k, call, exercise=ex, scale=am.SCALE)
        br = cl.run_backward(bp, full=True)
        bo = fx.run_backward(bp, want.snaps)
        lab = (f"{'American' if ex else 'European'} {'call' if call else 'put'} z {z:+.1f}"
               + (", a dividend" if exd else "") + ("" if lev else ", no leverage"))
        labels.append(lab)
        if not np.array_equal(br.u, bo.u):
            fails.append(f"{lab}: {int(np.count_nonzero(br.u != bo.u))} nodes")
        if br.cycles != engine_cycles_backward(bp):
            fails.append(f"{lab}: the clocks")
        if bool(br.status & pg.ST_SAT) != (bo.sat.total() > 0):
            fails.append(f"{lab}: the saturation flag")
    good = not fails
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] American words: a march keeping {res.nsnap} snapshots, then backward marches "
          f"on them ({'; '.join(labels)}): prices, snapshots, all 8192 nodes and the clocks = the integer model's "
          f"({time.time() - t0:.0f} s)" + (f"; failed: {', '.join(fails)}" if fails else ""), flush=True)
    # ---- the pricer (lsvfpga.american) = float64's marches of the same plan -------------------------------------
    t0 = time.time()
    s3 = smiles.Surface(now=surf.now, smiles=surf.smiles[:3], quotes=[q for q in surf.quotes if q.n < 3],
                        source=surf.source)
    carry = FlatCarry(spot=1.0, r=0.05, q=0.01)
    pr = AmericanPricer(cl, s3, sv, carry, steps=40, fine_steps=50)
    T1, T2 = float(s3.T[1]), float(s3.T[2])
    Tm = 0.5 * (T1 + T2)
    opts = [(T2, float(carry.F(T2)), False), (Tm, 0.97 * float(carry.F(Tm)), True),
            (T2, 2.3 * float(carry.F(T2)), False)]       # a put worth more than the forward: from its call
    rs = pr.price_many(opts)
    mr = pr.march_for(T2)
    g = lf.make_grid(mr.profile)
    sub = s3.after(mr.first)
    sl = sub.slices(g.x)
    fw = am.forward(g, sv, mr.sched, sl, mr.extrapolate)
    w0 = lf.initial_masses(g, sv.v0)
    i0 = int(np.nonzero(w0.sum(axis=1))[0][0])
    j0 = int(np.nonzero(w0.sum(axis=0))[0][0])
    wv = float(w0[:, j0 + 1].sum() / w0.sum())
    rows = [i0 - 1, i0, i0 + 1, i0 + 2]
    worst = dict(price=0.0, premium=0.0, forward=0.0, delta=0.0, gamma=0.0)
    g_atm = None                                          # the scale of gamma: the put at the money's
    for (T, K, call), r in zip(opts, rs):
        kk = K / float(carry.F(T))
        k = math.log(kk)
        bs = am.backward_schedule(T, sub.T, fw.snaps.times, (), 40)
        am.set_exercise(bs, kk, call, lambda t: tuple(float(v) for v in carry.factors(T, t)))
        A = am.backward(g, sv, bs, sl, fw.snaps, am.blend_payoff(g, k, call))
        Eb = am.backward(g, sv, bs, sl, fw.snaps, am.blend_payoff(g, k, call), exercise=False)
        worst["price"] = max(worst["price"], abs(r.american - A.price), abs(r.european_backward - Eb.price))
        worst["premium"] = max(worst["premium"], abs(r.premium - (A.price - Eb.price)))
        if r.european_forward is not None:
            n = [n for n in mr.expiries if abs(s3.T[n] - T) < 1e-12][0]
            C, P = lf.node_prices(g, fw.run.snaps[n - mr.first])
            worst["forward"] = max(worst["forward"],
                                   abs(r.european_forward - float(lf.quote_prices(g, C, P, [k], [call])[0])))
        S = float(carry.F(0.0)) * np.exp(g.x[rows])
        V = ((1.0 - wv) * A.u0[rows, j0] + wv * A.u0[rows, j0 + 1]) * r.unit
        c3 = np.polyfit(S - float(carry.F(0.0)), V, 3)
        worst["delta"] = max(worst["delta"], abs(r.delta - c3[2]))
        g_atm = g_atm or abs(2.0 * c3[1])
        worst["gamma"] = max(worst["gamma"], abs(r.gamma - 2.0 * c3[1]) / g_atm)
    good = (worst["price"] < 1e-6 and worst["premium"] < 5e-7 and worst["forward"] < 1e-6 and worst["delta"] < 1e-4
            and worst["gamma"] < 2e-3 and rs[1].european_forward is None and len(pr._fwd) == 1
            and all(r.premium > 0 for r in rs))
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] the American pricer (puts at an expiry, at the money and deep in it, a "
          f"call between two: one forward march, {sum(r.marches for r in rs)} backward ones) = float64's marches: "
          f"prices to {worst['price']:.1e}, "
          f"premiums to {worst['premium']:.1e}, the forward's European to {worst['forward']:.1e}; delta to "
          f"{worst['delta']:.1e}, gamma to {worst['gamma'] * 100:.2f} % of the ATM put's ({time.time() - t0:.0f} s)",
          flush=True)
    # ---- an expiry an hour away (BTC 12 Oct 06:57 UTC: 1.04 h): the short march, then backward marches whose steps
    # are as many as the engine's shortest allows, through the client = float64's -------------------------------
    t0 = time.time()
    s12 = smiles.load(os.path.join(DATA, "surface_btc_2026-10-12.json"))
    sv12 = lf.SvParams(9.292, 0.1961, 3.789, -0.2073, 0.1439)
    s12 = smiles.Surface(now=s12.now, smiles=s12.smiles[:2], quotes=[q for q in s12.quotes if q.n < 2],
                         source=s12.source)
    carry = FlatCarry(spot=1.0, r=0.05, q=0.0)
    pr = AmericanPricer(cl, s12, sv12, carry, fine_steps=40)
    T0 = float(s12.T[0])
    opts = [(T0, 1.0, False), (T0, 1.004, False), (T0, 0.997, True)]
    rs = pr.price_many(opts)
    mr = pr.march_for(T0)
    g = lf.make_grid(mr.profile)
    sub = s12.after(mr.first)
    sl = sub.slices(g.x)
    fw = am.forward(g, sv12, mr.sched, sl, mr.extrapolate)
    worst = 0.0
    shortest = 1.0
    for (T, K, call), r in zip(opts, rs):
        kk = K / float(carry.F(T))
        bs = am.backward_schedule(T, sub.T, fw.snaps.times, (), am.STEPS_B)
        shortest = min(shortest, min(b.dt for b in bs))
        am.set_exercise(bs, kk, call, lambda t: tuple(float(v) for v in carry.factors(T, t)))
        A = am.backward(g, sv12, bs, sl, fw.snaps, am.blend_payoff(g, math.log(kk), call)).price
        worst = max(worst, abs(r.american - A))
    good = (mr.name == "short" and worst < 1e-6 and shortest >= lf.DT_MIN * (1 - 1e-9)
            and all(r.status & pg.ST_SAT == 0 for r in rs))
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] American options {T0 * 8760:.2f} h from expiry: the short march, backward "
          f"marches of {sum(b.nsteps for b in bs)} steps (the shortest {shortest * 525600:.2f} min) through the client "
          f"= float64's to {worst:.1e} ({time.time() - t0:.0f} s)", flush=True)
    # ---- float64 against the binomial tree, Black-Scholes's limit -----------------------------------------------
    t0 = time.time()
    g1, g2, g3 = am.check_bs(verbose=False), am.check_dividend(verbose=False), am.check_short(verbose=False)
    good = g1 and g2 and g3
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] Black-Scholes's limit (flat smiles, xi ~ 0): the backward march's premium = "
          f"the binomial tree's within 6 %, without a dividend {'ok' if g1 else 'OFF'}, with one at 20 days (calls "
          f"exercised before it) {'ok' if g2 else 'OFF'}, and 20 minutes to 10 hours from expiry (or within 2e-6) "
          f"{'ok' if g3 else 'OFF'} ({time.time() - t0:.0f} s)", flush=True)
    return ok


def equity_checks(cl) -> bool:
    """US stock options from files (host/data: Cboe's delayed SPY and AAPL chains of 16 Oct 2026 16:15 New York,
    the Treasury's curve, the dividends; no network)."""
    import csv as csv_mod
    import datetime as dt
    from hestonfpga import equity as eq
    from lsvfpga.chain import programs, quote_parts
    from lsvfpga.equity_marks import CUT_DAYS, FINE_STEPS, EquityMarks
    fails = []

    def check(cond, what):
        if not cond:
            fails.append(what)
    t0 = time.time()
    # the tree: S = K = 100, r 5 %, vol 20 %, a year: the American put 6.090, the European 5.5735
    cr = eq.Carry(dt.datetime(2026, 1, 2, 21, 0, tzinfo=dt.timezone.utc), 100.0, eq.RateCurve.flat(0.05), [])
    A, E = eq.tree(np.array([100.0 / cr.F(1.0)]), np.array([0.2]), np.array([False]), 1.0, cr)
    u = float(cr.D(1.0)) * cr.F(1.0)
    check(abs(A[0] * u - 6.090) < 0.005 and abs(E[0] * u - 5.5735) < 0.003, "the tree's textbook put")
    hd = os.path.normpath(os.path.join(HERE, "..", "..", "host", "data"))
    curve_txt = open(os.path.join(hd, "treasury_par_2026-10-16.csv")).read()
    with open(os.path.join(hd, "dividends_2026-10-16.csv")) as f:
        hist = list(csv_mod.DictReader(line for line in f if not line.startswith("#")))
    notes = []
    em_spy = None
    for sym in ("SPY", "AAPL"):
        ch = eq.read_chain(os.path.join(hd, f"cboe_{sym.lower()}_options_2026-10-16.csv"))
        curve = eq.RateCurve.parse_treasury_csv(curve_txt, ch.now.astimezone(eq.NY).date())
        divs = eq.project_dividends([(dt.date.fromisoformat(r["ex_date"]), float(r["amount"])) for r in hist
                                     if r["symbol"] == sym], ch.now)
        em = EquityMarks.build(sym, chain=ch, curve=curve, divs=divs)
        c = em.carry
        check(len(em.surf.smiles) == 16, f"{sym}: 16 expiries")
        check(abs(c.spot / c.quoted_spot - 1.0) < 0.005, f"{sym}: the implied spot")
        check(max(abs(math.log(F / c.F(eq.years(ch.now, e)))) for e, F in c.implied.items()) < 1e-9,
              f"{sym}: the forwards at the expiries")
        first_ex = min(eq.years(ch.now, d.ex) for d in divs if d.ex > ch.now)
        aq = list(em.info.values())
        check(min(a.eep for a in aq) >= 0.0, f"{sym}: premiums at least 0")
        check(max([a.eep for a in aq if a.q.call and a.T < first_ex] or [0.0]) < 1e-6,
              f"{sym}: no premium for calls before the first dividend")
        n = inside = 0
        for a in aq:
            if a.q.bid:
                mk, _ = em.desk(a.T, a.q.strike, a.q.call)
                n += 1
                inside += int(a.q.bid - 1e-9 <= mk <= a.q.ask + 1e-9)
        check(inside >= 0.93 * n, f"{sym}: the desk's marks inside the spread")
        for e in em.expiries[:8:3]:
            T = em.expiry_T(e)
            for K in (1.25 * c.spot, 1.5 * c.spot):
                check(em.desk(T, K, False)[0] >= K - c.spot - 1e-9, f"{sym}: a deep put at least K - S")
        notes.append(f"{sym} {inside}/{n}")
        if sym == "SPY":
            em_spy, ch_spy = em, ch
    # the LSV marks' check (EquityMarks.check) on made-up results: a mark, one the size of the spot (the coarse
    # march that went negative on the board), one with the saturation flag
    from lsvfpga.american import AmericanResult
    T = em_spy.expiry_T(em_spy.expiries[10])
    F = float(em_spy.carry.F(T))
    unit = float(em_spy.carry.D(T)) * F
    K = 0.92 * F
    eu = float(eq.black(K / F, em_spy.iv(T, K, em_spy.surf) ** 2 * T, False))
    good_r = AmericanResult(T=T, K=K, call=False, k=math.log(K / F), unit=unit, american=eu + 1e-4,
                            european_backward=eu, european_forward=eu, premium=1e-4, mark=eu + 1e-4, delta=-0.2,
                            gamma=0.01, status=pg.ST_DONE | pg.ST_LEV)
    import dataclasses
    spot_r = dataclasses.replace(good_r, mark=em_spy.carry.spot / unit, european_forward=em_spy.carry.spot / unit)
    sat_r = dataclasses.replace(good_r, status=pg.ST_DONE | pg.ST_SAT)
    cks = [em_spy.check(r) for r in (good_r, spot_r, sat_r)]
    check(cks[0] == "" and "outside" in cks[1] and "flags" in cks[2], "the LSV marks' check")
    # an expiry the same day, made up 2 hours after the chain's time (validate_equities.with_intraday): too few
    # pairs for the spot there, so the next expiry's; the desk's marks at the made-up prices; an LSV mark at 30
    # minutes is under the grid's resolution
    import validate_equities as ve
    chx, exp, truth = ve.with_intraday(ch_spy, 2.0, em_spy.carry.curve, em_spy.carry.divs, em_spy)
    em2 = EquityMarks.build("SPY", chain=chx, curve=em_spy.carry.curve, divs=em_spy.carry.divs)
    T2 = em2.expiry_T(exp)
    dev = max(abs(em2.desk(T2, q.strike, q.call)[0] - truth[q.symbol]) for q in chx.of(exp) if q.bid)
    check(abs(em2.carry.spot / em_spy.carry.spot - 1.0) < 2e-5 and dev < 0.03, "the same day's spot and marks")
    T30 = 0.5 / 8760.0
    F30 = float(em2.carry.F(T30))
    r30 = dataclasses.replace(good_r, T=T30, K=F30, k=0.0, unit=float(em2.carry.D(T30)) * F30)
    check("cells of the grid" in em2.check(r30), "an LSV mark 30 minutes out left to the desk's")
    # an expiry asked for is among the surface's (8 of the file's 16); a march with more quotes than the engine
    # holds runs in parts
    exps = eq.select_expiries(ch_spy, max_n=8)
    extra = [e for e in ch_spy.expiries() if e not in exps and 30 < eq.years(ch_spy.now, e) * 365 < 300][0]
    with_ = eq.select_expiries(ch_spy, max_n=8, include=[extra])
    check(extra in with_ and len(with_) == 8, "an expiry asked for kept")
    sv = lf.SURFACES["surface_spy_2026-10-16.json"]
    mr, prog = programs(em_spy.surf, sv, fine_steps=FINE_STEPS, cut_days=CUT_DAYS)[0]
    parts = quote_parts(prog)
    nq = sum(len(q) for q in prog.quotes)
    cover = all(sorted(np.concatenate([idx[r] for _, idx in parts]).tolist()) == list(range(len(prog.quotes[r])))
                for r in range(len(prog.quotes)))
    check(nq > pg.MAX_QUOTES and len(parts) == 2 and cover
          and all(sum(len(q) for q in p.quotes) <= pg.MAX_QUOTES for p, _ in parts), "the quotes in parts")
    # the parts on the device: a short march's 120 quotes in parts of 50 = the march with all of them
    s_short = short(smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json")),
                    lf.SURFACES["surface_btc_2026-10-11.json"], "fine", True, 8, 2, E=3)
    whole = cl.run(s_short, rows=False).prices
    got = [np.zeros(len(q), dtype=np.int64) for q in s_short.quotes]
    sp = quote_parts(s_short, max_quotes=50)
    for part, idx in sp:
        rr = cl.run(part, rows=False, reuse=True)
        for r in range(len(got)):
            got[r][idx[r]] = rr.prices[r]
    check(len(sp) > 1 and all(list(a) == list(b) for a, b in zip(got, whole)), "a march's quotes in parts on the device")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] US stock options from files: the tree's textbook put; the carry (the implied "
          f"spot, the forwards, no premium for calls without a dividend before them); the desk's American marks "
          f"inside the spread ({', '.join(notes)}); deep puts at least K - S; the LSV marks' check; an expiry the same "
          f"day, made up (the spot from the next expiry, the desk's marks within {dev * 100:.1f} cents, the LSV's left "
          f"to them 30 minutes out); an expiry asked for kept; {nq} quotes of a march in {len(parts)} parts, and on "
          f"the device in {len(sp)} = the whole march "
          f"({time.time() - t0:.0f} s)" + (f"; failed: {', '.join(fails)}" if fails else ""), flush=True)
    return good


def equity_service_checks() -> bool:
    """The service's marks of the Alpaca paper account's stock options (lsv_service.Service.equity_look) against a
    made-up account holding a SPY put and the stock, on Alpaca's quotes made up from Cboe's chain in the file and
    one of the day before: the chain (equity.chain_from_alpaca: the time its newest quote's, the old one left
    out), the desk's mark into paper/alpaca_marks.csv and latest_ALPACA.json, the stock left out; Cboe's chain
    instead (equity_marks.fetch_chain)."""
    import datetime as dt
    import json as json_mod
    import tempfile
    import types
    from types import SimpleNamespace
    from hestonfpga import equity as eq
    from lsvfpga import alpaca as ap
    from lsvfpga.equity_marks import fetch_chain
    import lsv_service as svc_mod
    t0 = time.time()
    path = os.path.normpath(os.path.join(HERE, "..", "..", "host", "data", "cboe_spy_options_2026-10-16.csv"))
    ch = eq.read_chain(path)
    e = [x for x in ch.expiries() if 60 < eq.years(ch.now, x) * 365 < 70][0]
    q = min((x for x in ch.of(e) if not x.call and x.bid and x.ask), key=lambda x: abs(x.strike - 0.92 * ch.spot))
    sym = ap.occ("SPY", e.astimezone(eq.NY).date(), False, q.strike)
    old = ap.occ("SPY", e.astimezone(eq.NY).date(), True, 1.0)

    def stamp(t):
        return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    class FakeAlpaca:
        def positions(self):
            return [dict(symbol=sym, qty="-1", current_price=str(q.ask)), dict(symbol="SPY", qty="10")]

        def stock(self, symbol):
            return dict(latestTrade=dict(p=ch.spot), latestQuote=dict(bp=ch.stock_bid or 0, ap=ch.stock_ask or 0))

        def snapshots(self, underlying, **filters):
            out = {x.symbol: dict(latestQuote=dict(bp=x.bid or 0, ap=x.ask or 0, bs=x.bid_size, t=stamp(ch.now)))
                   for x in ch.quotes}
            out[old] = dict(latestQuote=dict(bp=5.0, ap=5.5, t=stamp(ch.now - dt.timedelta(days=1))))
            return out

    def no_cboe(symbol, **kw):
        raise RuntimeError("Cboe's chain fetched")
    saved = (ap.ready, ap.Alpaca, eq.fetch_cboe)
    d = tempfile.mkdtemp(prefix="lsv-eqmarks-")
    src = True
    try:
        ap.ready = lambda *a: None
        ap.Alpaca = FakeAlpaca
        eq.fetch_cboe = no_cboe
        cha = eq.chain_from_alpaca(FakeAlpaca(), "SPY")
        logged = []
        fake = SimpleNamespace(a=SimpleNamespace(equity_marks="lsv", equity_every=3, equity_quotes="alpaca"), dir=d,
                               cycle=3, cl=None, log=logged.append)
        fake.append_csv = types.MethodType(svc_mod.Service.append_csv, fake)
        svc_mod.Service.equity_look(fake)
        fake.cycle = 4                                   # not a marking cycle
        svc_mod.Service.equity_look(fake)
        eq.fetch_cboe = lambda symbol, **kw: ("cboe", symbol)
        src = fetch_chain("SPY", "cboe") == ("cboe", "SPY")
        try:
            fetch_chain("SPY", "deribit")
            src = False
        except ValueError:
            pass
    finally:
        ap.ready, ap.Alpaca, eq.fetch_cboe = saved
    rows = list(csv_rows(os.path.join(d, "paper", "alpaca_marks.csv")))
    with open(os.path.join(d, "latest_ALPACA.json")) as f:
        js = json_mod.load(f)
    p0 = js["positions"][0] if js.get("positions") else {}
    chain_ok = (cha.source == "alpaca" and cha.now == ch.now and len(cha.quotes) == len(ch.quotes)
                and old not in {x.symbol for x in cha.quotes} and cha.spot == ch.spot)
    good = (chain_ok and src and len(rows) == 1 and rows[0]["symbol"] == sym and len(js["positions"]) == 1
            and not js["lsv"] and p0.get("desk") is not None and q.bid - 1e-9 <= p0["desk"] <= q.ask + 1e-9
            and p0.get("lsv") is None and p0.get("error") is None
            and any("1 option position marked (desk) on alpaca quotes" in m for m in logged))
    print(f"[{'ok  ' if good else 'FAIL'}] the service's marks of the Alpaca account's stock options (a made-up "
          f"account: {sym} short and the stock) on Alpaca's quotes (made up from the file; the chain's time its newest "
          f"quote's, one of the day before left out{'' if chain_ok else ': WRONG'}): the desk's "
          f"{p0.get('desk', float('nan')):.3f} inside {q.bid:.2f} .. {q.ask:.2f}, into paper/alpaca_marks.csv and "
          f"latest_ALPACA.json, the stock left out, every third cycle; Cboe's chain on request"
          f"{'' if src else ': WRONG'} ({time.time() - t0:.0f} s)", flush=True)
    return good


def quotes_checks() -> bool:
    """validate_quotes.py on quotes made up from Cboe's SPY chain in the file: a session's moments; Cboe's chain
    fetched until it shows Alpaca's moment, the nearest kept (or the first, at once); Alpaca's quotes as the
    market's after the forward moved 20 cents (each by its delta), every tenth besides half its spread and a cent
    higher: the move found, the moved mids inside the market's spread but those tenths, fewer raw; a moment
    recorded (a made-up Alpaca server, the chain for Cboe's) into its files, and their report; Cboe's requests
    spaced and paused after its "too many requests" (a made-up clock); the underlyings' own bands; a followed
    underlying's new file of Cboe's paired with Alpaca's chain nearest it, none further than MAX_GAP."""
    import datetime as dt
    import gzip
    import json as json_mod
    import tempfile
    from hestonfpga import equity as eq
    import validate_quotes as vq
    t0 = time.time()
    fails = []

    def check(cond, what):
        if not cond:
            fails.append(what)
    o = dt.datetime(2026, 10, 19, 13, 30, tzinfo=dt.timezone.utc)
    plan = vq.moments(o, o + dt.timedelta(hours=6, minutes=30), 5, 30)
    hm = [T.astimezone(eq.NY).strftime("%H:%M") for T, _ in plan]
    full = [T.astimezone(eq.NY).strftime("%H:%M") for T, f in plan if f]
    check(len(plan) == 77 and hm[0] == "09:35" and hm[-1] == "15:55" and len(full) == 12 and full[0] == "10:00"
          and full[-1] == "15:30", "a session's moments")
    m = dt.datetime(2026, 10, 19, 14, 0, tzinfo=dt.timezone.utc)
    w = vq.Want("SPY", "100000", m, m + dt.timedelta(minutes=17))
    nxt = [vq.step(w, m + dt.timedelta(seconds=s), m + dt.timedelta(minutes=15, seconds=10 + 5 * i), b"%d" % i)
           for i, s in enumerate((-8, -3, 2))]
    check(nxt[0] is not None and nxt[1] is not None and nxt[2] is None and w.polls == 3
          and w.best[1] == m + dt.timedelta(seconds=2), "Cboe's chain fetched until it shows the moment")
    w = vq.Want("SPY", "100000", m, m + dt.timedelta(minutes=17), at_once=True)
    check(vq.step(w, m - dt.timedelta(hours=1), m, b"") is None and w.best is not None, "at once")
    ch = eq.read_chain(os.path.normpath(os.path.join(HERE, "..", "..", "host", "data",
                                                     "cboe_spy_options_2026-10-16.csv")))
    cjs = dict(timestamp=(ch.now + eq.CBOE_DELAY).strftime("%Y-%m-%d %H:%M:%S"), symbol="SPY",
               data=dict(symbol="SPY", current_price=ch.spot, bid=ch.stock_bid, ask=ch.stock_ask,
                         last_trade_time=ch.now.astimezone(eq.NY).strftime("%Y-%m-%dT%H:%M:%S"),
                         options=[dict(option=q.symbol, bid=q.bid or 0, ask=q.ask, bid_size=q.bid_size,
                                       ask_size=q.ask_size, open_interest=q.open_interest) for q in ch.quotes]))
    _, by_e, _, delta = vq.market(cjs)
    move, snaps, pushed = 0.20, {}, set()
    for i, q in enumerate(q for qs in by_e.values() for q in qs):
        up = move * delta[q.symbol] + ((0.5 * (q.ask - q.bid) + 0.01) if i % 10 == 9 else 0.0)
        if q.bid + up > 0:
            snaps[q.symbol] = dict(latestQuote=dict(bp=q.bid + up, ap=q.ask + up, t=vq.iso(ch.now - dt.timedelta(seconds=3))))
            if i % 10 == 9:
                pushed.add(q.symbol)
    items = sorted(snaps.items())
    half = len(items) // 2

    def page(lo, hi, part):
        return dict(t0=vq.iso(ch.now + dt.timedelta(seconds=lo)), t1=vq.iso(ch.now + dt.timedelta(seconds=hi)),
                    snapshots=dict(part))
    rec = dict(symbol="SPY", full=False, pages=[page(-2, -1, items[:half]), page(1, 2, items[half:])])
    c, s = vq.compare_quotes(rec, cjs)
    n, ins, raw = len(c["d"]), int(c["inside"].sum()), int(c["inside_raw"].sum())
    check(n == len(snaps) and abs(s["gap"]) < 1e-6 and abs(s["dF"] - move) < 0.005, "the forward's move found")
    check(ins == n - len(pushed) and raw < ins and abs(float(np.max(c["age"])) - 4.5) < 1e-6, "the moved mids inside")

    class FakeAlpaca:
        data = "https://data.example"

        def stock(self, symbol):
            return dict(latestTrade=dict(p=ch.spot), latestQuote=dict(bp=ch.stock_bid, ap=ch.stock_ask))

        def _req(self, method, url, params=None, body=None):
            if params.get("page_token") == "p2":
                return dict(snapshots=dict(items[half:]))
            return dict(snapshots=dict(items[:half]), next_page_token="p2")
    d = tempfile.mkdtemp(prefix="lsv-quotes-")
    gz = gzip.compress(json_mod.dumps(cjs).encode())
    r = vq.Recorder(FakeAlpaca(), d, ["SPY"], at_once=True, fetch=lambda sym: (gz, cjs))
    r.log = lambda msg: None
    r.run([(dt.datetime.now(dt.timezone.utc), False)])
    names = sorted(os.listdir(os.path.join(d, "cboe")))
    text = vq.report(d, max_gap=1e12, log=lambda msg: None)
    rows = list(csv_rows(os.path.join(d, "moments.csv")))
    check(len(names) == 1 and os.path.exists(os.path.join(d, "alpaca", names[0])) and len(rows) == 1
          and int(rows[0]["options"]) == n and f"{'all':12s} {n:7d} {ins / n * 100:6.1f} %" in text,
          "a moment recorded and reported")
    clock = [100.0]
    slept = []

    def sleep(s):
        slept.append(round(s, 6))
        clock[0] += s

    def too_many():
        raise vq.urllib.error.HTTPError("https://cdn.cboe.com", 429, "Too Many Requests", {}, None)
    g = vq.Gate(spacing=1.5, backoff=(30.0, 300.0), clock=lambda: clock[0], sleep=sleep)
    out = [g.call(lambda: 1), g.call(lambda: 2)]
    for _ in range(2):
        try:
            g.call(too_many)
        except vq.urllib.error.HTTPError:
            pass
    g.call(lambda: 3)
    check(out == [1, 2] and slept == [1.5, 1.5, 30.0, 60.0] and g.throttled == 2 and g.pause == 30.0,
          "Cboe's requests spaced, paused after too many")
    syms, bands = vq.parse_symbols("spy, GRAB:0.35,F", 0.10)
    check(syms == ["SPY", "GRAB", "F"] and bands == dict(SPY=0.10, GRAB=0.35, F=0.10), "the underlyings' bands")
    d2 = tempfile.mkdtemp(prefix="lsv-quotes-")
    r2 = vq.Recorder(FakeAlpaca(), d2, ["SPY", "GRAB"], follow=["GRAB"])
    r2.log = lambda msg: None
    t = ch.now
    kept = [(t + dt.timedelta(seconds=s), dict(rec, symbol="GRAB", full=True)) for s in (-70, -40, -10, 20)]
    r2.pair("GRAB", (gz, t, t + dt.timedelta(minutes=16)), kept)
    r2.pair("GRAB", (gz, t + dt.timedelta(minutes=5), t + dt.timedelta(minutes=21)), kept)
    rows2 = list(csv_rows(os.path.join(d2, "cboe.csv")))
    name = t.astimezone(eq.NY).strftime("%H%M%S")
    check(r2.symbols == ["SPY"] and sorted(os.listdir(os.path.join(d2, "cboe"))) == [f"GRAB_{name}.json.gz"]
          and os.path.exists(os.path.join(d2, "alpaca", f"GRAB_{name}.json.gz")) and len(rows2) == 1
          and float(rows2[0]["gap_s"]) == 10.0, "a followed underlying: Cboe's file with Alpaca's chain nearest it")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] Alpaca's quotes against Cboe's at the same moment (validate_quotes.py, "
          f"made up from Cboe's SPY chain in the file): a session's moments, Cboe's chain fetched until it shows "
          f"Alpaca's moment, a {move * 100:.0f}-cent move of the forward found ({s['dF'] * 100:.2f} cents), {ins} of "
          f"{n} moved mids inside the market's spread (all but the {len(pushed)} pushed out; raw {raw}), a moment "
          f"recorded into its files and reported, Cboe's requests spaced and paused after too many, a followed "
          f"underlying's file paired with Alpaca's chain nearest it" + (f"; failed: {', '.join(fails)}" if fails else "")
          + f" ({time.time() - t0:.0f} s)", flush=True)
    return good


def made_up_chain(sym, S, now, days, vol, step=0.5, oi=1000.0, half=0.01, r=0.04, base=None):
    """A chain of American quotes from the binomial tree at vol(k, T) (a flat curve r, no dividends): expiries
    `days` after `base` (default now; those past left out), strikes from half the stock to 1.6 times it, each
    half a spread `half` either side of its price (a bid only from a cent up)."""
    import datetime as dt
    from hestonfpga import equity as eq
    from lsvfpga import alpaca as ap
    cr = eq.Carry(now, S, eq.RateCurve.flat(r), [])
    qs = []
    for d in days:
        e = eq.expiry_time(((base or now).astimezone(eq.NY) + dt.timedelta(days=d)).date())
        if e <= now + dt.timedelta(minutes=10):
            continue
        T = eq.years(now, e)
        F = float(cr.F(T))
        Ks = np.arange(step * math.ceil(0.5 * S / step), 1.6 * S + 1e-9, step)
        for call in (False, True):
            sig = np.array([vol(math.log(K / F), T) for K in Ks])
            A, _ = eq.tree(Ks / F, sig, np.full(len(Ks), call), T, cr, 200)
            for K, p in zip(Ks, A * float(cr.D(T)) * F):
                bid, ask = round(p - half, 2), round(p + half, 2)
                qs.append(eq.EqQuote(ap.occ(sym, e.astimezone(eq.NY).date(), call, float(K)), e, float(K), call,
                                     bid if bid >= 0.01 else None, max(ask, 0.01), 10.0, 10.0, oi, 100.0))
    return eq.EqChain(sym, S, now, qs, "made up")


def strategy_checks(cl) -> bool:
    """lsvfpga/strategy.py on made-up chains (the desk's prices, a made-up market and Alpaca server): the candidates
    (the sold strikes in the band, the bought one the next out, a condor = its two spreads); the desk's chances =
    Black's on a flat smile; an earnings-like jump in the at-the-money variance found between the two expiries it
    lies between, the later expiries kept out; the open interest and realized-vol filters; the sizing within the
    caps; a dry run (an order not filled by a chain older than it, filled by a later one; half the credit made, the
    position closed; an expired one settled at its most loss; the expiry day's close near a sold strike; STOP); the
    paper orders' words (one order of legs, a credit as a negative limit, the intents) and fills; and on the
    simulated device the American pricer's European prices of a forward march (price_with) = its options'."""
    import datetime as dt
    import tempfile
    from hestonfpga import equity as eq
    from lsvfpga import alpaca as ap
    from lsvfpga import strategy as sg
    from lsvfpga.strategy import cents_down, cents_up
    from scipy.special import ndtr
    t0 = time.time()
    fails = []

    def check(cond, what):
        if not cond:
            fails.append(what)
    UTC = dt.timezone.utc
    t_a = dt.datetime(2026, 10, 21, 15, 0, tzinfo=UTC)                     # Wednesday 11:00 New York
    smile = lambda k, T: 0.6 + 0.25 * k * k - 0.15 * k                      # noqa: E731
    days = (7, 14, 35, 70)

    class Fake(sg.Market):
        def __init__(self):
            super().__init__(None, None, None)
            self.chains, self.rv_closes, self.closes_on = {}, [], {}

        def chain(self, symbol):
            return self.chains[symbol]

        def stock_now(self, symbol):
            return self.chains[symbol].spot

        def closes(self, symbol, day):
            return self.rv_closes

        def close_on(self, symbol, day):
            return self.closes_on.get(day)

        def curve(self, now):
            return eq.RateCurve.flat(0.04)

        def divs(self, symbol, now):
            return []

        def events(self):
            return {}
    mk = Fake()
    rng = np.random.default_rng(7)
    mk.rv_closes = list(10.0 * np.exp(np.cumsum(rng.normal(0.0, 0.4 / math.sqrt(252.0), 30))))
    d = tempfile.mkdtemp(prefix="lsv_strategy_")
    cfg = sg.Config(symbols=["TEST"], capital=2000.0, edge_min=-0.05)        # (the made-up mids: no edge to find)
    st = sg.Strategy(cfg, d, mk, sg.DryBroker(), log=lambda m: None)
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a - dt.timedelta(minutes=15), days, smile, base=t_a)
    b = st.scan(None, t_a, True)["TEST"]
    # ---- the candidates ----
    lo, hi = cfg.short_delta
    verts = [c for c in b.cands if c.kind != "condor"]
    condors = [c for c in b.cands if c.kind == "condor"]
    check(len(b.window) == 2 and verts and condors, "candidates in the two expiries of the window")
    for c in verts:
        s, l = c.legs[0][1], c.legs[1][1]
        out = sorted((x.K for x in b.legs.values() if x.expiry == c.expiry and x.call == s.call and
                      (x.K < s.K if not s.call else x.K > s.K)), reverse=not s.call)
        check(lo <= abs(s.delta) <= hi and out and l.K == out[0], f"{c.key}: the band and the next strike out")
        check(abs(c.fair0 - c.mid0) < 0.02 and abs(c.width - abs(s.K - l.K)) < 1e-9, f"{c.key}: fair and width")
    for c in condors[:4]:
        p = next(v for v in verts if v.legs == c.legs[:2])
        q = next(v for v in verts if v.legs == c.legs[2:])
        check(abs(c.credit - p.credit - q.credit) < 1e-9 and abs(c.p_max - p.p_max - q.p_max) < 1e-9
              and c.width == max(p.width, q.width) and c.p_full + c.p_loss <= 1.0 + 1e-9, f"{c.key}: = its spreads")
    # ---- the desk's chances on a flat smile ----
    mk.chains["FLAT"] = made_up_chain("FLAT", 10.0, t_a - dt.timedelta(minutes=15), days, lambda k, T: 0.6, base=t_a)
    st.cfg.symbols = ["FLAT"]
    bf = st.scan(None, t_a, True)["FLAT"]
    e = bf.window[1]
    T = bf.em.expiry_T(e)
    F = float(bf.em.carry.F(T))
    errs = [abs(sg.desk_above(bf.em, T, K) - float(ndtr((math.log(F / K) - 0.18 * T) / (0.6 * math.sqrt(T)))))
            for K in (8.5, 10.0, 11.5)]
    check(max(errs) < 0.01, f"the desk's chances on a flat smile ({max(errs):.4f} from Black's)")
    # ---- an event between the 7- and the 14-day expiries (a jump of 8 % in the variance there) ----
    J = 0.08 ** 2
    t7 = eq.years(t_a, eq.expiry_time((t_a.astimezone(eq.NY) + dt.timedelta(days=7)).date()))
    bump = lambda k, T: math.sqrt(smile(k, T) ** 2 + (J / T if T > t7 + 1e-3 else 0.0))   # noqa: E731
    mk.chains["JUMP"] = made_up_chain("JUMP", 10.0, t_a - dt.timedelta(minutes=15), days, bump, base=t_a)
    st.cfg.symbols = ["JUMP"]
    bj = st.scan(None, t_a, True)["JUMP"]
    ev = bj.events[0] if bj.events else None
    w1 = [c for c in bj.cands if c.expiry == bj.window[0]]
    w2 = [c for c in bj.cands if c.expiry == bj.window[1]]
    check(ev is not None and ev["expiry"] == bj.window[1] and abs(ev["move"] - 0.08) < 0.02 and not b.events,
          f"the event found between the expiries ({ev and ev['move']:.3f}), none on the smooth chain")
    check(all(any(w.startswith("event") for w in c.why) for c in w2)
          and not any(any(w.startswith("event") for w in c.why) for c in w1), "the expiries after it kept out")
    # ---- the filters ----
    mk.chains["THIN"] = made_up_chain("THIN", 10.0, t_a - dt.timedelta(minutes=15), days, smile, oi=50.0, base=t_a)
    st.cfg.symbols = ["THIN"]
    bt = st.scan(None, t_a, True)["THIN"]
    check(all(any(w.startswith("open interest") for w in c.why) for c in bt.cands), "open interest kept out")
    mk.rv_closes, keep_rv = list(10.0 * np.exp(np.cumsum(rng.normal(0.0, 1.2 / math.sqrt(252.0), 30)))), mk.rv_closes
    bt = st.scan(None, t_a, True)["THIN"]
    check(all(any(w.startswith("implied to realized") for w in c.why) for c in bt.cands), "a realized vol above")
    mk.rv_closes = keep_rv
    # ---- the events' baseline: neighbours with no forward variance (a flat stretch) left out ----
    Tn = np.array([7.0, 14.0, 21.0, 28.0, 35.0]) / 365.0
    wn = np.cumsum(np.array([0.36, 0.36, 0.0, 0.0, 0.36]) * np.diff(np.concatenate([[0.0], Tn])))
    with np.errstate(all="raise"):
        flat = sg.implied_events(Tn, wn, 0.03, 1.5)
        jumped = sg.implied_events(Tn, wn + np.where(Tn > 10.0 / 365.0, 0.08 ** 2, 0.0), 0.03, 1.5)
    check(not flat and len(jumped) == 1 and abs(jumped[0]["move"] - 0.08) < 0.01 and jumped[0]["after"] > 0.0,
          f"a flat stretch of the term structure: no event ({flat}), a jump beside it found ({jumped})")
    # ---- a chain still of the last session (the open's first minutes): no book in the session, one after it ----
    mk.chains["OLD"] = made_up_chain("OLD", 10.0, t_a - dt.timedelta(days=1), days, smile, base=t_a)
    st.cfg.symbols = ["OLD"]
    log_path = os.path.join(d, "log.txt")
    seen = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    stale_in, stale_out = "OLD" in st.scan(None, t_a, True), "OLD" in st.scan(None, t_a, False)
    with open(log_path, "rb") as f:
        logged = f.read()[seen:].decode()
    check(not stale_in and stale_out and "OLD: no book: Cboe's chain shows" in logged
          and "before today's open" in logged and "Traceback" not in logged, "a chain of the last session: no book "
          "in the session (a line in log.txt, no traceback), one after it")
    # ---- the engine failing an underlying: the desk's prices, the reason in log.txt once, and its end ----
    st.cfg.symbols = ["TEST"]
    real = st._price_lsv

    def failing(b, cl):
        raise lf.StepError("made up")
    st._price_lsv = failing
    seen = os.path.getsize(log_path)
    b1, b2 = st.scan(object(), t_a, True)["TEST"], st.scan(object(), t_a, True)["TEST"]
    st._price_lsv = lambda b, cl: None                  # (an engine that prices nothing: the desk's fill the legs in)
    b3 = st.scan(object(), t_a, True)["TEST"]
    st._price_lsv = real
    with open(log_path, "rb") as f:
        logged = f.read()[seen:].decode()
    check(not b1.board and not b2.board and b3.board and all(l.source.startswith("desk") for l in b1.legs.values())
          and logged.count("TEST: the desk's prices (the engine: StepError: made up)") == 1
          and logged.count("lsv_float.StepError: made up") == 1 and logged.count("TEST: priced on the board again") == 1,
          "the engine failing an underlying: the desk's prices, logged once with its traceback, and its end")
    # ---- sizing: per trade 2.5 % of 2,000 = 50 USD; per underlying 100 ----
    c0 = next(c for c in condors if not c.why)
    per = (c0.width - round(c0.credit, 2)) * 100
    q, _ = st.size(c0, round(c0.credit, 2))
    check(q == int(50 // per), f"the size within the trade's cap ({q} at {per:.0f} USD)")
    st.cfg.capital = 500.0
    q2, why2 = st.size(c0, round(c0.credit, 2))
    check(q2 == 0 and "above the room" in why2, "too small a capital: none")
    st.cfg.capital = 2000.0
    # ---- a dry run ----
    st.cfg.symbols = ["TEST"]
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a - dt.timedelta(minutes=15), days, smile, base=t_a)
    st.cycle(None, t_a)
    opened = [o for o in st.state["orders"] if o["action"] == "open"]
    check(len(opened) == 1 and opened[0]["status"] == "open", "one order to open (one an underlying)")
    o = opened[0] if opened else {}
    rich = lambda k, T: smile(k, T) + 0.10                                  # noqa: E731
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a - dt.timedelta(minutes=1), days, rich, half=0.0, base=t_a)
    st.cycle(None, t_a + dt.timedelta(minutes=15))
    check(o.get("status") == "open" and not st.open_positions(), "not filled by a chain older than the order")
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a + dt.timedelta(minutes=14), days, rich, half=0.0, base=t_a)
    st.cycle(None, t_a + dt.timedelta(minutes=30))
    pos = st.open_positions()
    check(o.get("status") == "filled" and len(pos) == 1 and abs(pos[0]["credit"] - o["limit"]) < 1e-9,
          "filled at its limit by a later chain")
    # the next day the vol down 30 points: half the credit made, an order to close it; filled at no spread
    t_b = t_a + dt.timedelta(days=1)
    calm = lambda k, T: max(smile(k, T) - 0.3, 0.05)                         # noqa: E731
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_b - dt.timedelta(minutes=15), days, calm, half=0.0, base=t_a)
    st.cycle(None, t_b)
    closing = [x for x in st.open_orders() if x["action"] == "close"]
    check(len(closing) == 1 and "of the credit made" in closing[0]["reason"], "half the credit made: an order to close")
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_b + dt.timedelta(minutes=5), days, calm, half=0.0, base=t_a)
    st.cycle(None, t_b + dt.timedelta(minutes=15))
    done = [p for p in st.state["positions"] if p["status"] == "closed"]
    if done:
        p = done[0]
        want = (p["credit"] - p["debit"]) * 100 * p["qty"]
        check(abs(st.state["realized"] - want) < 1e-6 and p["debit"] <= 0.5 * p["credit"] + 0.011
              and abs(st.state["fees"] - 2 * len(p["legs"]) * p["qty"] * cfg.fee) < 1e-9, "closed: the P&L and fees")
    else:
        check(False, "closed by a later chain")
    # an expired put spread settled at the close, below its bought strike: its most loss
    e7 = eq.expiry_time((t_a.astimezone(eq.NY) + dt.timedelta(days=7)).date())
    put = dict(id=99, symbol="TEST", expiry=e7.isoformat(), kind="put", key="TEST put", qty=2, credit=0.12, width=0.5,
               legs=[[-1, ap.occ("TEST", e7.astimezone(eq.NY).date(), False, 9.0), 9.0, False],
                     [1, ap.occ("TEST", e7.astimezone(eq.NY).date(), False, 8.5), 8.5, False]],
               opened_utc=t_a.isoformat(), status="open", fees=0.0, reason="")
    st.state["positions"].append(put)
    mk.closes_on[e7.astimezone(eq.NY).date()] = 8.2
    r0 = st.state["realized"]
    st._settle({}, e7 + dt.timedelta(minutes=30))
    check(put["status"] == "closed" and abs(put["debit"] - 0.5) < 1e-9
          and abs(st.state["realized"] - r0 - (0.12 - 0.5) * 200) < 1e-6, "expired below both strikes: the most loss")
    # the expiry day at 15:40 with the stock at a sold put's strike: an order to close at the natural price
    e14 = eq.expiry_time((t_a.astimezone(eq.NY) + dt.timedelta(days=14)).date())
    t_c = e14 - dt.timedelta(minutes=20)
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_c - dt.timedelta(minutes=15), days, smile, base=t_a)
    near, far = 10.0, 9.5                                                    # (the stock at 10: within 3 %)
    pin = dict(put, id=100, expiry=e14.isoformat(), key="TEST pin", status="open", qty=1,
               legs=[[-1, ap.occ("TEST", e14.astimezone(eq.NY).date(), False, near), near, False],
                     [1, ap.occ("TEST", e14.astimezone(eq.NY).date(), False, far), far, False]])
    st.state["positions"].append(pin)
    st.state["orders"] = [x for x in st.state["orders"] if x["status"] != "open"]
    st.cycle(None, t_c)
    pin_orders = [x for x in st.open_orders() if x["action"] == "close" and x["position"] == 100]
    check(pin_orders and pin_orders[0]["reason"].startswith("the expiry day"), "the expiry day near a sold strike: closed")
    # STOP: no new orders
    open(os.path.join(d, "STOP"), "w").close()
    st.state["positions"] = [x for x in st.state["positions"] if x["id"] != 100]
    st.state["orders"] = [x for x in st.state["orders"] if x["status"] != "open"]
    before = len(st.state["orders"])
    mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a + dt.timedelta(days=2, minutes=-15), days, smile, base=t_a)
    st.cycle(None, t_a + dt.timedelta(days=2))
    check(not [x for x in st.state["orders"][before:] if x["action"] == "open"], "STOP: no new positions")
    for name in ("candidates.csv", "trades.csv", "equity.csv", "log.txt", "state.json"):
        check(os.path.exists(os.path.join(d, name)), f"{name} written")
    # ---- the dry fill by trades: the quotes never reach the limit, the legs trade at their shares of it ----
    fills = {}
    for rule, worse in (("trades", False), ("trades", True), ("natural", False)):
        dd = tempfile.mkdtemp(prefix="lsv_strategy_fill_")
        sx = sg.Strategy(sg.Config(symbols=["TEST"], capital=2000.0, edge_min=-0.05), dd, mk, sg.DryBroker(rule),
                         log=lambda m: None)
        mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a - dt.timedelta(minutes=15), days, smile, base=t_a)
        sx.cycle(None, t_a)
        o = next(x for x in sx.state["orders"] if x["action"] == "open")
        later = made_up_chain("TEST", 10.0, t_a + dt.timedelta(minutes=10), days, smile, base=t_a)
        q = {x.symbol: x for x in later.quotes}
        for i, ((side, sym, _, _), tgt) in enumerate(zip(o["legs"], o["targets"])):
            px = cents_down(tgt) if side > 0 else cents_up(tgt)        # (at the target or better, in cents)
            if worse and i == 0:
                px -= 0.01 if side < 0 else -0.01                       # (the first leg a cent worse)
            q[sym].last, q[sym].last_time = px, t_a + dt.timedelta(minutes=5)
        nat = sg.natural_price(o, later)
        mk.chains["TEST"] = later
        sx.cycle(None, t_a + dt.timedelta(minutes=20))
        mk.chains["TEST"] = made_up_chain("TEST", 10.0, t_a + dt.timedelta(minutes=20), days, smile, base=t_a)
        sx.cycle(None, t_a + dt.timedelta(minutes=35))                 # (past the order's life)
        fills[(rule, worse)] = (o["status"], o.get("fill_how", ""), nat < o["limit"])
    check(fills[("trades", False)][0] == "filled" and "traded" in fills[("trades", False)][1]
          and fills[("trades", False)][2], f"filled by the legs' trades, the quotes short of it ({fills})")
    check(fills[("trades", True)][0] == "cancelled" and fills[("natural", False)][0] == "cancelled",
          "a leg's trade a cent worse, or the natural rule: not filled, cancelled at its life's end")
    # ---- paper: the order words and fills, on a made-up Alpaca server ----
    sent = []

    def transport(method, url, body):
        sent.append((method, url, body))
        if method == "POST":
            return 200, dict(id="o1", status="accepted")
        if method == "GET" and url.split("?")[0].endswith("/v2/orders/o1"):
            return 200, dict(id="o1", status="filled", filled_qty="2", filled_avg_price="-0.21")
        return 200, {}
    api = ap.Alpaca(cfg={"ALPACA_KEY_ID": "k", "ALPACA_SECRET_KEY": "s"}, transport=transport)
    pb = sg.PaperBroker(api)
    order = dict(action="open", legs=[[-1, "TEST261028P00009000", 9.0, False], [1, "TEST261028P00008500", 8.5, False]],
                 qty=2, limit=0.20)
    pb.submit(order)
    body = sent[0][2]
    check(body["order_class"] == "mleg" and body["limit_price"] == "-0.20" and body["qty"] == "2"
          and [(x["side"], x["position_intent"]) for x in body["legs"]] == [("sell", "sell_to_open"),
                                                                            ("buy", "buy_to_open")],
          "paper: one order of legs, the credit a negative limit, the intents to open")
    check(pb.poll(order, None) == (0.21, 2), "paper: the fill as Alpaca reports it")
    pb.submit(dict(order, action="close", limit=0.06))
    body = sent[-1][2]
    check(body["limit_price"] == "0.06" and [(x["side"], x["position_intent"]) for x in body["legs"]]
          == [("buy", "buy_to_close"), ("sell", "sell_to_close")], "paper: the closing order's legs")
    # ---- the American pricer's European prices (price_with) = its options' own ----------------------------
    from lsvfpga.american import AmericanPricer, FlatCarry
    surf = smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json"))
    s3 = smiles.Surface(now=surf.now, smiles=surf.smiles[:3], quotes=[q for q in surf.quotes if q.n < 3],
                        source=surf.source)
    carry = FlatCarry(spot=1.0, r=0.05, q=0.01)
    pr = AmericanPricer(cl, s3, lf.SURFACES["surface_btc_2026-10-11.json"], carry, steps=40, fine_steps=50)
    T2 = float(s3.T[2])
    F2 = float(carry.F(T2))
    rs, eu = pr.price_with([(T2, F2, True)], [(T2, F2, True), (T2, 1.05 * F2, True),
                                              (0.5 * (T2 + float(s3.T[1])), F2, True)])
    check(eu[0] == rs[0].european_forward and eu[1] is not None and 0.0 < eu[1] < eu[0] and eu[2] is None,
          "price_with: the forward march's European prices")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] the strategy (lsvfpga/strategy.py) on made-up chains: candidates in the band, "
          f"the next strike out, condors = their spreads; the desk's chances = Black's on a flat smile (within "
          f"{max(errs):.4f}); an 8 % jump in the variance found between its expiries ({ev and ev['move'] * 100:.1f} %), "
          f"the later ones kept out, a flat stretch of the term structure no event; open interest and realized vol "
          f"filters; a chain of the last session refused in the session; the engine failing an underlying logged once "
          f"with its traceback, and its end; the size within the caps; a dry run "
          f"(not filled by an older chain, filled by a later one, closed at half the credit, settled at expiry, closed "
          f"on the expiry day near a sold strike, STOP); filled by the legs' trades at their shares of the limit, not "
          f"by one a cent worse nor by the natural rule; paper orders' words and fills; price_with's European prices "
          f"({time.time() - t0:.0f} s)" + (f"; failed: {', '.join(fails)}" if fails else ""), flush=True)
    return good


def main():
    t0 = time.time()
    ok = True
    L, info = session.connect(None)
    cl = LsvClient(L, info)
    dev = info["device"]
    surf = smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json"))
    sv = lf.SURFACES["surface_btc_2026-10-11.json"]
    # ---- program words -----------------------------------------------------------------------------------
    cases = [("fine, leverage, HV", short(surf, sv, "fine", True, 10, 2)),
             ("coarse, no leverage", short(surf, lf.SvParams(2.0, 0.3, 1.1, -0.5, 0.3), "coarse", False, 8, 1, E=3)),
             ("fine, leverage, Douglas", short(surf, sv, "fine", True, 8, 2, mode="douglas")),
             ("second density, moving barriers", short2(surf, sv, 0.00995))]
    for name, prog in cases:
        res = cl.run(prog)
        want = fx.run_program(prog)
        sat = want.sat
        status = (pg.ST_DONE | (pg.ST_SAT if sat.data + sat.coef + sat.piv + sat.prod else 0)
                  | (pg.ST_BERR if want.builder_err else 0) | (pg.ST_LEV if sat.lev else 0)
                  | (pg.ST_PSAT if want.price_sat else 0))
        good = (res.prices == want.prices and np.array_equal(res.S0, want.S0_end) and res.status == status
                and res.cycles == engine_cycles(prog) and res.steps == sum(sp.hs.nsteps for sp in prog.segs))
        ok &= good
        print(f"[{'ok  ' if good else 'FAIL'}] program words, {name}: {sum(map(len, res.prices))} prices and the "
              f"marginal as the model's, {res.cycles} clocks, {res.words} words in {len(runs_of(pg.program_words(prog)[0]))} "
              f"writes; flags: {res.flags}", flush=True)
    # the device decodes what the host meant (the device keeps the last march's words)
    prog = cases[-1][1]
    dec = dev.program()
    good = (dec.profile == prog.profile and dec.leverage == prog.leverage and dec.j0 == prog.j0
            and list(dec.m4) == [int(m) for m in prog.m4] and len(dec.segs) == len(prog.segs)
            and all(a.hs == b.hs and a.k == b.k and a.price == b.price and a.down == b.down and a.up == b.up
                    for a, b in zip(dec.segs, prog.segs))
            and dec.second is not None and (dec.second.i0, dec.second.j0) == (prog.second.i0, prog.second.j0)
            and [int(m) for m in dec.second.m4] == [int(m) for m in prog.second.m4]
            and [q.mass for qq in dec.quotes for q in qq] == [q.mass for qq in prog.quotes for q in qq])
    print(f"[{'ok  ' if good else 'FAIL'}] the simulated device decodes the words of the last march as written")
    ok &= good
    # ---- a chain -------------------------------------------------------------------------------------------
    surf = smiles.load(os.path.join(DATA, "surface_eth_2026-10-11.json"))
    sv = lf.SURFACES["surface_eth_2026-10-11.json"]
    res = price_surface(cl, surf, sv)
    ks, cs, _, _ = quotes_of(surf)
    want, _ = fx.price_chain(surf, sv, ks, cs)
    good = all(np.array_equal(a, b) for a, b in zip(res.price, want))
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] ETH 11 Oct through the client = the model's chain: {res.summary()}",
          flush=True)
    ok &= reference_free_checks(res)
    # ---- the fit's plumbing --------------------------------------------------------------------------------
    from lsvfpga.calib import fit_heston
    fs, fi = fit_heston(cl, surf, start=sv, steps=30, max_nfev=6, tol=1e-8)
    good = fi["marches"] >= 6 and np.isfinite(fi["rms"]) and all(np.isfinite([fs.kappa, fs.theta, fs.xi, fs.rho, fs.v0]))
    ok &= good
    print(f"[{'ok  ' if good else 'FAIL'}] Heston fit on the engine runs: {fi['marches']} marches of 30 steps, rms "
          f"{fi['rms']:.2f} vol pts over {fi['nquotes']} quotes ({fi['seconds']:.0f} s on the simulated link)")
    # ---- products ----------------------------------------------------------------------------------------
    ok &= products_checks(cl, smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json")),
                          lf.SURFACES["surface_btc_2026-10-11.json"])
    ok &= dynamics_checks(cl, smiles.load(os.path.join(DATA, "surface_btc_2026-10-11.json")),
                          lf.SURFACES["surface_btc_2026-10-11.json"])
    ok &= short_checks(cl)
    ok &= step_floor_checks(cl)
    ok &= bidless_expiry_checks(cl)
    ok &= lock_checks()
    ok &= tcp_checks()
    ok &= mail_checks()
    ok &= zigzag_checks()
    ok &= fixing_and_check_checks()
    ok &= policy_checks(cl)
    ok &= paper_checks()
    ok &= alpaca_checks()
    ok &= american_checks(cl)
    ok &= equity_checks(cl)
    ok &= equity_service_checks()
    ok &= quotes_checks()
    ok &= strategy_checks(cl)
    print(f"({time.time() - t0:.0f} s)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
