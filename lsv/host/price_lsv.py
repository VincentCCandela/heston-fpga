#!/usr/bin/env python3
"""Price a chain with the LSV engine and compare with the desk surface's marks and the quotes' bid and ask.

    python3 -s lsv/host/price_lsv.py --surface lsv/data/surface_btc_2026-10-11.json [--port auto]
    python3 -s lsv/host/price_lsv.py --chain host/data/deribit_eth_options_2026-10-11.csv --fit [--port auto]
    python3 -s lsv/host/price_lsv.py --live BTC --port auto [--save btc_now.csv] [--heston 6,0.2,2.8,-0.2,0.14]
    python3 -s lsv/host/price_lsv.py --live ETH --watch 10 --port auto [--save-dir snapshots/]

--surface   a saved desk surface (lsv/host/export_surface.py); its stochastic part is lsv_float.SURFACES'
--chain     a saved Deribit chain: the desk surface is fitted to it here, the stochastic part on the engine
--live      the chain of BTC or ETH options from Deribit now (one public request), then as --chain
--heston    kappa,theta,xi,rho,v0: the stochastic part as given (no fit); --fit fits it on the engine again
--heston-state FILE  the stochastic part held in FILE (lsv_service.py keeps <dir>/<CUR>_heston.json)
--watch     with --live: again every so many minutes, one line each; the stochastic part held between them
            (lsvfpga/calib.py update_heston: --heston-policy hold, refitted when that fits --heston-threshold vol
            points better or after --heston-refit-at UTC; refit: every time)
--port      auto: the board if it runs the LSV build, else the simulator (the bit-accurate model: minutes)
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import session  # noqa: E402
from lsvfpga.chain import price_surface  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from lsvfpga.calib import HOLD_THRESHOLD, POLICIES, REFIT_AT, HestonState, update_heston  # noqa: E402

import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402


def watch(a):
    """Fetch, fit and price again every a.watch minutes, one line each; the Heston fit warm-starts."""
    import export_surface
    from hestonfpga import feeds, market
    cur = a.live.upper()
    L, info = session.connect(a.port)
    where = "the simulator" if info["simulated"] else f"the board on {info['port']}"
    print(f"LSV engine: {where} ({info['note'] or 'ID ' + hex(info['id'])}); {cur} every {a.watch:g} min")
    cl = LsvClient(L, info)
    sv = lf.SvParams(*[float(v) for v in a.heston.split(",")]) if a.heston else None
    fixed = bool(a.heston)
    state = HestonState.load(a.heston_state) if a.heston_state else None
    k = 0
    while True:
        t0 = time.time()
        try:
            rows, now = feeds.fetch_deribit_chain(cur)
        except (OSError, ValueError) as e:
            print(f"{time.strftime('%H:%M:%S')}  could not fetch the chain: {e}", flush=True)
        else:
            if a.save_dir:
                os.makedirs(a.save_dir, exist_ok=True)
                market.save_snapshot(os.path.join(a.save_dir, f"deribit_{cur.lower()}_{now:%Y-%m-%d_%H%M}.csv"), rows,
                                     now, note=f"Deribit {cur} options, lsv/host/price_lsv.py --watch")
            t1 = time.time()
            surf = export_surface.from_rows(rows, now, f"Deribit {cur} {now:%Y-%m-%d %H:%M}", verbose=False)
            t2 = time.time()
            fit = ""
            if not fixed:
                state, fi = update_heston(cl, surf, state, policy=a.heston_policy, threshold=a.heston_threshold,
                                          refit_at=a.heston_refit_at)
                sv = state.params
                if a.heston_state and fi["action"] != "held":
                    state.save(a.heston_state)
                fit = (f"Heston {sv.kappa:.3g}/{sv.theta:.3g}/{sv.xi:.3g}/{sv.rho:+.3f}/{sv.v0:.3g} {fi['action']} "
                       f"({fi['marches']} marches, {fi['wall']:.1f} s)  ")
            res = price_surface(cl, surf, sv)
            med, rms, mx, ins, dins, n = res.stats()
            print(f"{now:%Y-%m-%d %H:%M} UTC  {len(surf.T)} expiries, {n} quotes  fetch {t1 - t0:.1f} s, surface "
                  f"{t2 - t1:.1f} s  {fit}marks: rms {rms:.3f} max {mx:.2f} vol pts, inside {ins}/{n} (desk {dins}); "
                  f"{res.reference_free_brief()}  {time.time() - t0:.1f} s", flush=True)
        k += 1
        if a.cycles and k >= a.cycles:
            return
        time.sleep(max(0.0, a.watch * 60.0 - (time.time() - t0)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--surface")
    ap.add_argument("--chain")
    ap.add_argument("--live", metavar="CUR", help="BTC or ETH: the chain from Deribit now")
    ap.add_argument("--save", default="", help="with --live: keep the fetched chain in this file")
    ap.add_argument("--heston", default="", help="kappa,theta,xi,rho,v0 (no fit)")
    ap.add_argument("--heston-state", default="", help="the stochastic part held in this file (lsv_service.py's)")
    ap.add_argument("--heston-policy", default="hold", choices=POLICIES, help="--watch: hold (default) or refit")
    ap.add_argument("--heston-threshold", type=float, default=HOLD_THRESHOLD, help="hold: refit when it fits this "
                                                                                   "many vol points better")
    ap.add_argument("--heston-refit-at", default=REFIT_AT, help="hold: and once a day after this UTC time")
    ap.add_argument("--fit-steps", type=int, default=0, help="steps of the fit's marches (default calib.FIT_STEPS)")
    ap.add_argument("--fit-tol", type=float, default=0.0, help="the fit's tolerance (default calib.FIT_TOL)")
    ap.add_argument("--fit", action="store_true", help="fit the Heston part on the engine")
    ap.add_argument("--eta", type=float, default=1.0, help="mixing fraction: xi times this")
    ap.add_argument("--port", default="auto")
    ap.add_argument("--table", action="store_true", help="every quote")
    ap.add_argument("--watch", type=float, default=0.0, metavar="MIN", help="with --live: price again every MIN minutes")
    ap.add_argument("--cycles", type=int, default=0, help="with --watch: stop after this many (0: never)")
    ap.add_argument("--save-dir", default="", help="with --watch: keep every fetched chain in this directory")
    a = ap.parse_args()
    if a.watch:
        if not a.live:
            ap.error("--watch needs --live")
        return watch(a)
    if not (a.surface or a.chain or a.live):
        ap.error("--surface, --chain or --live")
    t0 = time.time()
    if a.live:
        import export_surface
        from hestonfpga import feeds, market
        try:
            rows, now = feeds.fetch_deribit_chain(a.live.upper())
        except (OSError, ValueError) as e:
            sys.exit(f"could not fetch the {a.live.upper()} chain from Deribit: {e}")
        if a.save:
            market.save_snapshot(a.save, rows, now, note=f"Deribit {a.live.upper()} options, lsv/host/price_lsv.py")
        print(f"Deribit {a.live.upper()} options at {now:%Y-%m-%d %H:%M} UTC: {len(rows)} rows "
              f"({time.time() - t0:.1f} s)")
        surf = export_surface.from_rows(rows, now, f"Deribit {a.live.upper()} {now:%Y-%m-%d %H:%M}")
    elif a.chain:
        import export_surface
        surf = export_surface.export(a.chain, out=None, verbose=True)
    else:
        surf = smiles.load(a.surface)
    L, info = session.connect(a.port)
    where = "the simulator" if info["simulated"] else f"the board on {info['port']}"
    print(f"LSV engine: {where} ({info['note'] or 'ID ' + hex(info['id'])}), {info['clk_hz'] / 1e6:.0f} MHz")
    cl = LsvClient(L, info)
    name = os.path.basename(a.surface) if a.surface else None
    sv = lf.SURFACES.get(name) if name else None
    if a.heston_state:
        st = HestonState.load(a.heston_state)
        if st is None:
            sys.exit(f"{a.heston_state}: no stochastic part there")
        sv = st.params
        print(f"the stochastic part held in {a.heston_state}: fitted {st.fitted_utc} ({st.reason})")
    if a.heston:
        sv = lf.SvParams(*[float(v) for v in a.heston.split(",")])
    if a.fit or sv is None:
        from lsvfpga.calib import fit_heston
        kw = dict(steps=a.fit_steps) if a.fit_steps else {}
        if a.fit_tol:
            kw["tol"] = a.fit_tol
        sv, fi = fit_heston(cl, surf, start=sv, verbose=True, **kw)
        print(f"Heston (expiries >= 30 days, on the engine): kappa {sv.kappa:.4g} theta {sv.theta:.4g} xi {sv.xi:.4g} "
              f"rho {sv.rho:.4g} v0 {sv.v0:.4g}; rms {fi['rms']:.3f} vol pts over {fi['nquotes']} quotes, "
              f"{fi['marches']} marches, {fi['wall']:.0f} s")
    if a.eta != 1.0:
        sv = lf.SvParams(sv.kappa, sv.theta, sv.xi * a.eta, sv.rho, sv.v0)
    res = price_surface(cl, surf, sv)
    print(res.summary())
    for r in res.runs:
        print(f"  march: {r.steps} steps, {r.cycles} clocks ({r.cycles / info['clk_hz'] * 1e3:.0f} ms), "
              f"{r.words} words, {r.seconds:.2f} s on the link; flags: {r.flags}")
    print("reference-free (no closed form, no Black-Scholes, no market):")
    print("  " + res.reference_free_summary().replace("\n", "\n  "))
    if a.table:
        for n in range(len(res.T)):
            for j in range(len(res.k[n])):
                print(f"  {res.T[n] * 365:8.2f} d  k {res.k[n][j]:+.4f} {'C' if res.call[n][j] else 'P'}  "
                      f"model {res.iv[n][j] * 100:7.3f}  desk {res.desk[n][j] * 100:7.3f}  "
                      f"bid {res.bid[n][j] * 100:7.3f}  ask {res.ask[n][j] * 100:7.3f}")
    print(f"({time.time() - t0:.1f} s)")


if __name__ == "__main__":
    main()
