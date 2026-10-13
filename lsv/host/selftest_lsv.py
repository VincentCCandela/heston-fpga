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
  - greeks with the leverage refitted: the surface moved in k exactly and a vol bump to 3 % of itself; the chain's
    sticky-strike and sticky-moneyness greeks through the client = float64's marches of the same plan, and = the
    desk surface's own greeks by the same bumps but for the LSV's repricing error; a barrier's bumped pricings
    pinned to its rows moved by whole rows; the uneven differences exact on a parabola
  - taking turns at the board: a program holding the lock (session.connect's) makes another wait, BoardBusy past
    its wait, and lets it in once closed
  - the service's e-mail (lsv_service.Mailer, messages written to files): a notice at start with the time down,
    one message for a new alert and none while it stays on, a reminder after --alert-repeat hours, the cleared
    ones, a daily summary
  - a chain whose mids zig-zag near the money (BTC, 12 Oct 17:17 UTC): with the desk surface's floor on g there
    (surface.G_NEAR) the 28-day barrier option's march (400 fine steps) stays stable in float64; without it, it
    left the leverage's bounds and saturated the datapath on the board
  - fixings: every step of a fixing schedule at least the engine's shortest, every fixing on a step end (54
    awkward cases); the product checks (lsvfpga/checks.py sanity) on made-up results; the stochastic part's
    policy (hold, refit, the day's refit) on the simulated device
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
    line, ev = ap.look(d, api, dt.datetime(2026, 10, 13, 14, 0, tzinfo=dt.timezone.utc))
    check(not ev and "equity 100,000.00" in line, "the first look")
    line, ev = ap.look(d, api, dt.datetime(2026, 10, 13, 14, 35, tzinfo=dt.timezone.utc))
    check(len(ev) == 1 and "AAPL261023C00260000" in ev[0], "the fills since the last look")
    check(len(list(csv_rows(os.path.join(d, "paper", "alpaca_equity.csv")))) == 2 and
          len(list(csv_rows(os.path.join(d, "paper", "alpaca_positions.csv")))) == 2, "the look's records")
    good = not fails
    print(f"[{'ok  ' if good else 'FAIL'}] paper trading on Alpaca, made-up server: the key file, live refused, OCC "
          f"symbols, the orders sent, a look's records and fills" + (f"; failed: {', '.join(fails)}" if fails else ""),
          flush=True)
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
    ok &= lock_checks()
    ok &= mail_checks()
    ok &= zigzag_checks()
    ok &= fixing_and_check_checks()
    ok &= policy_checks(cl)
    ok &= paper_checks()
    ok &= alpaca_checks()
    print(f"({time.time() - t0:.0f} s)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
