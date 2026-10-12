#!/usr/bin/env python3
"""Model greeks and barrier options on the LSV engine (lsvfpga/products.py): the second density.

    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json greeks [--table]
    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json barrier --days 28 \\
        --lo 0.9 --strikes 1.0,0.95 --put [--hi 1.12] [--on forward] [--monitor daily] [--steps 400]
    python3 -s lsv/host/products_lsv.py --live BTC --port auto barrier --days 30 --hi 95000 --strikes 85000
    python3 -s lsv/host/products_lsv.py --chain host/data/deribit_btc_options_2026-10-11.csv greeks --out g.csv
    python3 -s host/risk.py --book host/data/sample_book.csv --prices g.csv     # the book with LSV deltas

greeks    every quote of the chain: forward delta and gamma (F d2V/dF2) under --dynamics (comma separated; default
          all three): strike (each strike keeps its implied vol; the leverage refitted to the moved surface on the
          engine), moneyness (the surface the same in ln(K / F)), model (the leverage frozen as a function of the
          level: the model's own dynamics).  The sticky ones against the desk surface's own greeks by the same
          bumps (the refitted LSV reprices the surface, so for vanillas they agree but for its repricing error),
          the model's against Black at the marks.  --out FILE (with --chain or --live): every option of the chain
          at the surface's expiries in host/price.py's table, the LSV price, vol, delta and gamma (the first
          dynamics') in its model columns and the LSV delta as desk_delta_smile, which host/risk.py --prices FILE
          reads: the book's deltas
barrier   knock-outs, knock-ins and the no-touch / one-touch (paid at maturity) of one maturity (any time up to
          the last expiry: --days); levels and strikes relative to the spot (below 10) or in the underlying's
          units (10 and above); barriers on the spot (default, moving with the carry in the forward's frame) or
          on the expiry's forward; continuous (default), daily (--first-look: hours to the first fixing) or the
          march's own monitoring; --greeks adds delta and gamma, the leverage refitted at the moved spot, under
          --dynamics moneyness (default), strike or both (three pricings each, two more for the second); --vega
          the vega of every expiry the option sees (its vols up one point, the leverage refitted) and of all of
          them at once, the vanilla's next to the desk surface's own; --model-risk the prices with each parameter
          of the stochastic part moved (xi +-10 %, rho +-0.1, kappa +-25 %; the leverage refitted, so the vanillas
          stay on the marks)

--surface/--chain/--live/--heston/--heston-state/--port: as lsv/host/price_lsv.py.  Prices are in units of the forward to the
maturity (undiscounted), and in the underlying's currency (times that forward).
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import session  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from lsvfpga import products as prd  # noqa: E402

import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402


def load(a):
    """The desk surface, the stochastic part (as price_lsv.py: saved, fitted to a chain, or live) and the chain's
    rows (None for a saved surface)."""
    rows = None
    if a.live:
        import export_surface
        from hestonfpga import feeds
        rows, now = feeds.fetch_deribit_chain(a.live.upper())
        surf = export_surface.from_rows(rows, now, f"Deribit {a.live.upper()} {now:%Y-%m-%d %H:%M}", verbose=False)
        name = None
    elif a.chain:
        import export_surface
        from hestonfpga import market
        rows, now = market.read_snapshot(a.chain)
        surf = export_surface.from_rows(rows, now, os.path.basename(a.chain), verbose=False)
        name = None
    else:
        surf = smiles.load(a.surface)
        name = os.path.basename(a.surface)
    sv = lf.SURFACES.get(name) if name else None
    if a.heston_state:
        from lsvfpga.calib import HestonState
        st = HestonState.load(a.heston_state)
        if st is None:
            sys.exit(f"{a.heston_state}: no stochastic part there")
        sv = st.params
    if a.heston:
        sv = lf.SvParams(*[float(v) for v in a.heston.split(",")])
    return surf, sv, rows


def level(v: float, S0: float) -> float:
    """A level or strike: relative to the spot below 10, else in the underlying's units."""
    return v if v < 10.0 else v / S0


def chain_strikes(surf, rows):
    """Per expiry of the surface: the chain's strikes there (ln(K / F), as calls) and the rows."""
    by = {sm.expiry: n for n, sm in enumerate(surf.smiles)}
    ks = [set() for _ in surf.smiles]
    keep = []
    for r in rows:
        n = by.get(r.expiry.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if n is None:
            continue
        ks[n].add(round(math.log(r.strike / surf.smiles[n].forward), 12))
        keep.append((n, r))
    ks = [np.array(sorted(k)) for k in ks]
    return ks, [np.ones(len(k), dtype=bool) for k in ks], keep


def write_table(path, surf, gk, keep):
    """host/price.py's table (hestonfpga/pricing.write_csv's columns) with the LSV numbers."""
    import csv
    from hestonfpga import pricing
    stamp = surf.now
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        f.write(f"# lsv/host/products_lsv.py greeks: {surf.source}; model = the LSV engine, desk_delta_smile = its "
                f"delta ({gk.dynamics[0]}, bump {gk.h:g})\n")
        w = csv.writer(f)
        w.writerow(pricing.FIELDS)
        num = (lambda v, fmt: "" if v is None or not math.isfinite(v) else format(v, fmt))
        for n, r in keep:
            F = surf.smiles[n].forward
            k = math.log(r.strike / F)
            j = int(np.argmin(np.abs(gk.k[n] - k)))
            c = float(gk.price[n][j])
            model = c if r.is_call else c - 1.0 + math.exp(k)
            iv = float(smiles.implied_vol(np.array([c]), np.array([k]), float(gk.T[n]), np.array([True]))[0])
            dl = float(gk.delta[n][j]) - (0.0 if r.is_call else 1.0)
            div = float(surf.iv(n, np.array([k]))[0])
            bd, bg, bv, bt = pricing.black_greeks(F, r.strike, float(gk.T[n]), div, r.is_call)
            desk = float(smiles.black(np.array([k]), np.array([div * div * gk.T[n]]), np.array([r.is_call]))[0])
            row = {f: "" for f in pricing.FIELDS}
            row.update(snapshot_utc=stamp, instrument=r.name, type="call" if r.is_call else "put",
                       expiry_utc=r.expiry.strftime("%Y-%m-%dT%H:%M:%SZ"), days=f"{gk.T[n] * 365:.4f}",
                       strike=f"{r.strike:.10g}", forward=f"{F:.10g}", ln_F_over_K=f"{-k:.6f}", bid=num(r.bid, ".6g"),
                       ask=num(r.ask, ".6g"), mark=num(r.mark, ".6g"), mark_iv_pct=num(r.mark_iv * 100.0, ".3f"),
                       model=num(model, ".6g"), model_iv_pct=num(iv * 100.0, ".3f"), model_usd=num(model * F, ".4f"),
                       mark_usd=num(r.mark * F, ".4f"), desk=num(desk, ".6g"), desk_iv_pct=num(div * 100.0, ".3f"),
                       model_minus_desk_vol_pts=num((iv - div) * 100.0, ".3f"), model_delta=num(dl, ".6g"),
                       model_gamma=num(float(gk.gamma[n][j]) / F, ".6g"), desk_delta=num(bd, ".6g"),
                       desk_gamma=num(bg, ".6g"), desk_vega_usd_per_vol_pt=num(bv / 100.0, ".6g"),
                       desk_theta_usd_per_day=num(bt / 365.0, ".6g"), desk_delta_smile=num(dl, ".6g"),
                       desk_mark_source="LSV engine")
            w.writerow([row[f] for f in pricing.FIELDS])
    os.replace(tmp, path)


def dynamics_list(text: str):
    names = [prd.dynamics_name(d.strip()) for d in text.split(",") if d.strip()]
    if not names:
        sys.exit("--dynamics: model, strike, moneyness (comma separated)")
    return names


def do_greeks(a, cl, surf, sv, rows=None):
    t0 = time.time()
    kw = {}
    keep = None
    dyn = dynamics_list(a.dynamics)
    if a.out:
        if rows is None:
            sys.exit("--out needs the chain's options: --chain or --live")
        ks, cs, keep = chain_strikes(surf, rows)
        kw = dict(ks=ks, cs=cs)
    gk = prd.greeks(cl, surf, sv, h=a.bump, dynamics=dyn, **kw)
    sec = sum(r.seconds for r in gk.runs)
    cyc = sum(r.cycles for r in gk.runs)
    print(f"greeks ({', '.join(dyn)}; the forward bumped by 1 +- {a.bump:g}): {len(gk.runs)} marches, {cyc} clocks, "
          f"{sec:.2f} s on the link, {time.time() - t0:.1f} s")
    if keep is not None:
        write_table(a.out, surf, gk, keep)
        print(f"  {len(keep)} options of the chain at {len(gk.T)} expiries ({sum(map(len, gk.k))} strikes), "
              f"{dyn[0]} greeks -> {a.out}")
    for dy in dyn:
        dl, gm = gk.by_dynamics[dy]
        if dy == "model":
            ref_d, ref_g, what = gk.bs_delta, gk.bs_gamma, "Black at the marks (sticky strike)"
            print(f"  {dy}: the leverage frozen as a function of the level, against {what}")
        else:
            ref_d, ref_g = gk.desk[dy]
            print(f"  {dy}: the leverage refitted, against the desk surface's own greeks (the same bumps)")
        print("    expiry      quotes   delta - ref: median  max |.|   gamma - ref: max |.| / ATM gamma   "
              "ATM: delta (ref), gamma (ref)")
        for n in range(len(gk.T)):
            if not np.isfinite(gk.price[n]).any():
                print(f"    {gk.T[n] * 365:8.2f} d  not priced (lsv_float.unpriced)")
                continue
            dd = dl[n] - ref_d[n]
            j = int(np.argmin(np.abs(gk.k[n])))
            ge = float(np.abs(gm[n] - ref_g[n]).max() / abs(ref_g[n][j]))     # gammas vanish in the far wings
            print(f"    {gk.T[n] * 365:8.2f} d  {len(dd):5d}          {np.median(dd):+.4f}  {np.abs(dd).max():.4f}"
                  f"          {ge * 100:6.2f} %             k {gk.k[n][j]:+.3f} {'C' if gk.call[n][j] else 'P'}: "
                  f"{dl[n][j]:+.4f} ({ref_d[n][j]:+.4f}), {gm[n][j]:.3f} ({ref_g[n][j]:.3f})")
            if a.table:
                for q in range(len(gk.k[n])):
                    print(f"        k {gk.k[n][q]:+.4f} {'C' if gk.call[n][q] else 'P'}  price {gk.price[n][q]:.6f}  "
                          f"delta {dl[n][q]:+.4f} ({ref_d[n][q]:+.4f})  gamma {gm[n][q]:.4f} ({ref_g[n][q]:.4f})")


def do_barrier(a, cl, surf, sv):
    S0, fwd = prd.forward_curve(surf)
    strikes = [level(float(v), S0) for v in a.strikes.split(",")]
    calls = [not a.put] * len(strikes)
    opt = prd.BarrierOption(T=a.days / 365.0, lo=None if a.lo is None else level(a.lo, S0),
                            hi=None if a.hi is None else level(a.hi, S0), strikes=strikes, calls=calls, on=a.on,
                            monitor=a.monitor, first_look=None if a.first_look is None else a.first_look / 24 / 365)
    t0 = time.time()
    bgs = []
    if a.greeks:
        dyn = ["sticky_moneyness", "sticky_strike"] if a.dynamics == "both" else dynamics_list(a.dynamics)
        for dy in dyn:
            bgs.append(prd.barrier_greeks(cl, surf, sv, opt, h=a.bump, steps=a.steps, control=not a.no_control,
                                          dynamics=dy))
        br = bgs[0].base
        br.runs = br.runs + [r for bg in bgs for r in bg.up.runs + bg.down.runs]
    else:
        br = prd.price_barrier(cl, surf, sv, opt, steps=a.steps, control=not a.no_control)
    sec = sum(r.seconds for r in br.runs)
    cyc = sum(r.cycles for r in br.runs)
    bars = " and ".join(f"{nm} {v:.4g} ({v * S0:,.0f})" for nm, v in (("lower", opt.lo), ("upper", opt.hi))
                        if v is not None)
    print(f"barrier option, {a.days:g} d: {bars} on the {opt.on}, {opt.monitor} monitoring; spot {S0:,.2f}, "
          f"forward {br.F:,.2f} (carry {br.carry * 100:.2f} %/y)")
    print(f"  {len(br.runs)} marches ({br.profile} grid, {br.steps} steps; rows "
          + ", ".join(f"{s} {r[0][0]}..{r[0][-1]} w {r[1]:.2f}" for s, r in br.rows.items())
          + (f"; control variate at vol {br.cv_vol:.4f}" if br.cv_vol else "; no control variate")
          + f"), {cyc} clocks, {sec:.2f} s on the link, {time.time() - t0:.1f} s")
    print(f"  no-touch {br.survival:.5f}   one-touch {br.touch:.5f}   (the march at its steps: no-touch "
          f"{br.raw_survival:.5f})")
    print(f"  {'strike':>12s}       vanilla          knock-out        knock-in       (knock-out at the march's steps)")
    for j, K in enumerate(strikes):
        print(f"  {K * S0:12,.2f} {'C' if calls[j] else 'P'}  {br.vanilla[j]:.6f} {br.vanilla[j] * br.F:9,.2f}  "
              f"{br.ko[j]:.6f} {br.ko[j] * br.F:9,.2f}  {br.ki[j]:.6f} {br.ki[j] * br.F:9,.2f}   ({br.raw_ko[j]:.6f})")
    if a.model_risk:
        _, risk = prd.parameter_risk(cl, surf, sv, opt, steps=a.steps, base=br)
        print("  the stochastic part moved (the vanillas stay on the marks): no-touch and knock-outs, down / up")
        for name, size, kind, rd, ru in risk:
            lab = f"{name} {'+-' + format(100 * size, 'g') + ' %' if kind == 'rel' else '+-' + format(size, 'g')}"
            print(f"    {lab:14s} no-touch {rd.survival:.4f} / {ru.survival:.4f} ({ru.survival - rd.survival:+.4f})   "
                  "knock-outs " + "  ".join(f"{d:.6f} / {u:.6f}" for d, u in zip(rd.ko, ru.ko))
                  + f"   vanillas moved {max(abs(rd.vanilla - br.vanilla).max(), abs(ru.vanilla - br.vanilla).max()):.1e}")
    for bg in bgs:
        print(f"  greeks, {bg.dynamics} (the leverage refitted at the spot moved +{bg.h_up * 100:.2f} / "
              f"-{bg.h_down * 100:.2f} %, which moves the barriers by {bg.rows} grid row{'s' if bg.rows > 1 else ''}): "
              "delta dV/dF, gamma F d2V/dF2 (per unit of the underlying; the gamma of a 1 % move is gamma / 100)")
        print(f"  {'strike':>12s}     vanilla delta gamma     knock-out delta gamma     knock-in delta gamma")
        for j, K in enumerate(strikes):
            print(f"  {K * S0:12,.2f} {'C' if calls[j] else 'P'}   {bg.vanilla_delta[j]:+8.4f} {bg.vanilla_gamma[j]:7.3f}"
                  f"          {bg.ko_delta[j]:+8.4f} {bg.ko_gamma[j]:7.3f}          {bg.ki_delta[j]:+8.4f} "
                  f"{bg.ki_gamma[j]:7.3f}")
        print(f"  no-touch: {bg.nt_delta:+.4f} per unit relative move of the spot ({bg.nt_delta / 100:+.5f} for 1 %), "
              f"second derivative {bg.nt_gamma:+.3f}")
    if a.vega:
        t1 = time.time()
        vg = prd.barrier_vega(cl, surf, sv, opt, steps=a.steps, control=not a.no_control)
        nm = sum(len(r.runs) for r in [vg.base] + vg.bumped + [vg.parallel])
        print(f"  vega per vol point (each expiry's implied vols up {vg.eps * 100:g} point, the leverage refitted, the "
              f"Heston part held): {nm} marches, {time.time() - t1:.1f} s; in units of the forward")
        print(f"  {'expiry':>10s}   no-touch   " + "   ".join(f"{'K ' + format(K * S0, ',.0f'):>11s} vanilla (desk's)  "
                                                          "knock-out  knock-in" for K in strikes))
        labels = [f"{t * 365:8.2f} d" for t in vg.T] + ["  all     "]
        for i, lab in enumerate(labels):
            print(f"  {lab}  {vg.no_touch[i]:+.5f}   " + "   ".join(
                f"{vg.vanilla[i][j]:+.6f} ({vg.desk_vanilla[i][j]:+.6f})  {vg.ko[i][j]:+.6f}  {vg.ki[i][j]:+.6f}"
                for j in range(len(strikes))))
        tot = vg.no_touch[:-1].sum()
        print(f"  the expiries' sum against all at once: no-touch {tot:+.5f} / {vg.no_touch[-1]:+.5f}; knock-outs "
              + ", ".join(f"{vg.ko[:-1, j].sum():+.6f} / {vg.ko[-1, j]:+.6f}" for j in range(len(strikes))))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--surface")
    ap.add_argument("--chain")
    ap.add_argument("--live", metavar="CUR")
    ap.add_argument("--heston", default="", help="kappa,theta,xi,rho,v0 (default: the saved surface's, or a fit)")
    ap.add_argument("--heston-state", default="", help="the stochastic part held in this file (lsv_service.py's)")
    ap.add_argument("--port", default="auto")
    sub = ap.add_subparsers(dest="what", required=True)
    g = sub.add_parser("greeks", help="the chain's model delta and gamma")
    g.add_argument("--bump", type=float, default=prd.BUMP, help="relative bump of the forward")
    g.add_argument("--dynamics", default="strike,moneyness,model",
                   help="comma separated: strike, moneyness, model (the first goes to --out)")
    g.add_argument("--table", action="store_true", help="every quote")
    g.add_argument("--out", default="", help="the chain's options with the LSV greeks, as host/price.py's table "
                                             "(needs --chain or --live)")
    b = sub.add_parser("barrier", help="knock-outs, knock-ins, touches")
    b.add_argument("--days", type=float, required=True, help="maturity in days")
    b.add_argument("--lo", type=float, default=None, help="lower barrier (/ spot below 10, else the level)")
    b.add_argument("--hi", type=float, default=None, help="upper barrier")
    b.add_argument("--strikes", default="1.0", help="comma-separated (/ spot below 10, else the level)")
    b.add_argument("--put", action="store_true", help="puts (default calls)")
    b.add_argument("--on", default="spot", choices=["spot", "forward"])
    b.add_argument("--monitor", default="continuous", choices=["continuous", "daily", "steps"])
    b.add_argument("--first-look", type=float, default=None, help="daily: hours to the first fixing (default 24)")
    b.add_argument("--greeks", action="store_true", help="delta and gamma, the leverage refitted at the moved spot")
    b.add_argument("--dynamics", default="moneyness", help="--greeks: moneyness (default), strike, or both")
    b.add_argument("--bump", type=float, default=None, help="--greeks: the spot bump to aim at (default: 1 %%, at "
                   "most a tenth of the way to the nearest barrier; sticky strike on the coarse grid at least 2 %%)")
    b.add_argument("--vega", action="store_true", help="vega per expiry and parallel, the leverage refitted")
    b.add_argument("--model-risk", action="store_true", help="the prices with the stochastic part's parameters moved")
    b.add_argument("--steps", type=int, default=prd.BARRIER_STEPS)
    b.add_argument("--no-control", action="store_true", help="no control variate (the march's monitoring)")
    a = ap.parse_args()
    if not (a.surface or a.chain or a.live):
        ap.error("--surface, --chain or --live")
    surf, sv, rows = load(a)
    L, info = session.connect(a.port)
    where = "the simulator" if info["simulated"] else f"the board on {info['port']}"
    print(f"LSV engine: {where} ({info['note'] or 'ID ' + hex(info['id'])}), {info['clk_hz'] / 1e6:.0f} MHz")
    cl = LsvClient(L, info)
    if sv is None:
        from lsvfpga.calib import fit_heston
        sv, fi = fit_heston(cl, surf)
        print(f"Heston fitted on the engine: {sv}")
    try:
        if a.what == "greeks":
            do_greeks(a, cl, surf, sv, rows)
        else:
            do_barrier(a, cl, surf, sv)
    except prd.ProductError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
