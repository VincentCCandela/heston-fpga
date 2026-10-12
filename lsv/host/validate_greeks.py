#!/usr/bin/env python3
"""Greeks with the leverage refitted (lsvfpga/products.py: greeks, barrier_greeks, barrier_vega) on the board,
written to lsv/docs/greeks_validation.txt.

    python3 tools/spread.py -- python3 -s lsv/host/validate_greeks.py [--port auto] [--surface ...]

1. The chain: every quote's delta and gamma under sticky strike and sticky moneyness, against the desk surface's
   own greeks by the same bumps (products.desk_greeks): the refitted LSV reprices the surface, so for the vanillas
   they differ by its repricing error only; and the model's own (the leverage frozen) against Black.
2. Barrier options under both dynamics, the spot bumped by barrier_greeks' default (products.barrier_bump), half
   and twice it (exactly: what moves the barriers by whole grid rows): the knock-outs' and the no-touch's delta and
   gamma should not depend on the bump; the vanilla's (priced by the same marches) against the desk surface's own
   by the same bumps.
3. Vega per expiry: the vanilla's against the desk surface's own (only the expiries around the maturity move it),
   and the expiries' sum against all of them bumped at once.
"""
from __future__ import annotations

import argparse
import datetime
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import products as prd, session  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402

import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402

OUT = os.path.normpath(os.path.join(HERE, "..", "docs", "greeks_validation.txt"))
SURF = os.path.normpath(os.path.join(HERE, "..", "data", "surface_btc_2026-10-12.json"))
BARRIERS = [
    ("28 d down-and-out puts, H 0.90", dict(T=28, lo=0.90, strikes=[1.05, 1.0, 0.95], calls=[False] * 3)),
    ("28 d up-and-out calls, H 1.10", dict(T=28, hi=1.10, strikes=[0.95, 1.0, 1.05], calls=[True] * 3)),
    ("28 d double 0.88 / 1.12, call and put at the money", dict(T=28, lo=0.88, hi=1.12, strikes=[1.0, 1.0],
                                                               calls=[True, False])),
    ("7 d double no-touch 0.95 / 1.05, daily", dict(T=7, lo=0.95, hi=1.05, strikes=[1.0], calls=[True],
                                                    monitor="daily")),
    ("90 d down-and-out calls, H 0.80", dict(T=90, lo=0.80, strikes=[0.9, 1.0, 1.1], calls=[True] * 3)),
]
FACTORS = (0.5, 1.0, 2.0)        # the bump: barrier_bump()'s default, half and twice it


def desk_vanilla_greeks(surf, opt, bg):
    """The desk surface's own delta and gamma of the option's vanillas by barrier_greeks' bumps (bg's)."""
    v0 = prd.desk_vanilla_price(surf, opt)
    v = {}
    for key, f in (("up", 1.0 + bg.h_up), ("down", 1.0 - bg.h_down)):
        sf = surf if bg.dynamics == "sticky_moneyness" else surf.shifted(math.log(f))
        v[key] = f * prd.desk_vanilla_price(sf, prd.bumped_option(opt, f))
    return prd.uneven_derivatives(-bg.h_down, bg.h_up, v["down"], v0, v["up"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default="auto")
    ap.add_argument("--surface", default=SURF)
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()
    surf = smiles.load(a.surface)
    sv = lf.SURFACES[os.path.basename(a.surface)]
    L, info = session.connect(a.port)
    if info["simulated"]:
        sys.exit("no board runs the LSV build: this check runs on the board")
    cl = LsvClient(L, info)
    lines = []

    def out(s=""):
        print(s, flush=True)
        lines.append(s)
    t00 = time.time()
    out(f"lsv/host/validate_greeks.py, {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC, the board "
        f"({info['port']}, ID {info['id']:#010x}); surface {os.path.basename(a.surface)}, Heston {sv}")
    out()
    # ---- 1. the chain ------------------------------------------------------------------------------------------
    t0 = time.time()
    gk = prd.greeks(cl, surf, sv, dynamics=("sticky_strike", "sticky_moneyness", "model"))
    out(f"1. The chain, the forward bumped by 1 +- {gk.h:g} ({len(gk.runs)} marches, "
        f"{sum(r.seconds for r in gk.runs):.2f} s on the link, {time.time() - t0:.1f} s)")
    out("   per expiry: delta - the desk's own, largest |.|; gamma - the desk's own, largest |.| over the ATM gamma")
    out(f"   {'expiry':>10s}  {'sticky strike':>24s}  {'sticky moneyness':>24s}  {'model (frozen) / Black':>26s}")
    for n in range(len(gk.T)):
        j = int(np.argmin(np.abs(gk.k[n])))
        cells = []
        for dy in ("sticky_strike", "sticky_moneyness"):
            dl, gm = gk.by_dynamics[dy]
            rd, rg = gk.desk[dy]
            cells.append(f"{np.abs(dl[n] - rd[n]).max():.4f} {np.abs(gm[n] - rg[n]).max() / abs(rg[n][j]) * 100:6.2f} %")
        dl, gm = gk.by_dynamics["model"]
        cells.append(f"{np.abs(dl[n] - gk.bs_delta[n]).max():.4f}  ATM gamma x{gm[n][j] / gk.bs_gamma[n][j]:.2f}")
        out(f"   {gk.T[n] * 365:8.2f} d  {cells[0]:>24s}  {cells[1]:>24s}  {cells[2]:>26s}")
    out()
    # ---- 2. barrier greeks ---------------------------------------------------------------------------------------
    S0, fwd = prd.forward_curve(surf)
    out("2. Barrier options: delta dV/dF and gamma F d2V/dF2 (prices in units of the maturity's forward), the leverage "
        "refitted at the bumped spot")
    vegas = []
    for name, kw in BARRIERS:
        kw = dict(kw)
        T = kw.pop("T") / 365.0
        opt = prd.BarrierOption(T=T, **kw)
        out(f"   {name}")
        for dy in ("sticky_moneyness", "sticky_strike"):
            rows = []
            h0 = prd.barrier_bump(prd.barrier_plan(surf, sv, opt), dy)
            for h in (h0 * f for f in FACTORS):
                t0 = time.time()
                try:
                    bg = prd.barrier_greeks(cl, surf, sv, opt, h=h, dynamics=dy)
                except prd.ProductError as e:
                    rows.append((h, None, str(e), time.time() - t0))
                    continue
                dd, dg = desk_vanilla_greeks(surf, opt, bg)
                rows.append((h, bg, (dd, dg), time.time() - t0))
            for h, bg, extra, sec in rows:
                if bg is None:
                    out(f"     {dy:16s} h {h:.3f}: {extra}")
                    continue
                dd, dg = extra
                tag = format("default" if abs(h - h0) < 1e-12 else f"x{h / h0:g}", "8s")
                out(f"     {dy:16s} {tag} {bg.rows} row{'s' if bg.rows > 1 else ' '} (+{bg.h_up * 100:.2f} / "
                    f"-{bg.h_down * 100:.2f} %): "
                    f"no-touch delta {bg.nt_delta:+.4f} gamma {bg.nt_gamma:+8.3f}; knock-outs "
                    + "  ".join(f"{d:+.4f} {g:+7.3f}" for d, g in zip(bg.ko_delta, bg.ko_gamma))
                    + f"; vanilla - desk's: delta {np.abs(bg.vanilla_delta - dd).max():.4f}, gamma "
                    f"{np.abs(bg.vanilla_gamma - dg).max():.3f} ({sec:.0f} s)")
        t0 = time.time()
        vg = prd.barrier_vega(cl, surf, sv, opt)
        vegas.append((name, vg, time.time() - t0))
        out()
    # ---- 3. vega -------------------------------------------------------------------------------------------------
    out("3. Vega per expiry, per vol point (each expiry's implied vols up one point, the leverage refitted, the Heston "
        "part held), in units of the maturity's forward")
    for name, vg, sec in vegas:
        nm = sum(len(r.runs) for r in [vg.base] + vg.bumped + [vg.parallel])
        out(f"   {name} ({len(vg.expiries)} expiries and all at once: {nm} marches, {sec:.0f} s)")
        out(f"     {'expiry':>10s}  {'no-touch':>9s}  knock-outs; vanilla (the desk's own)")
        for i in range(len(vg.expiries) + 1):
            lab = f"{vg.T[i] * 365:8.2f} d" if i < len(vg.expiries) else "     all  "
            out(f"     {lab}  {vg.no_touch[i]:+.5f}  " + " ".join(f"{v:+.6f}" for v in vg.ko[i]) + ";  "
                + " ".join(f"{v:+.6f} ({d:+.6f})" for v, d in zip(vg.vanilla[i], vg.desk_vanilla[i])))
        dv = np.abs(vg.vanilla - vg.desk_vanilla).max()
        ref = max(np.abs(vg.desk_vanilla).max(), 1e-12)
        out(f"     vanilla against the desk's own: largest difference {dv:.6f} ({dv / ref * 100:.1f} % of the largest "
            f"vanilla vega); the expiries' sum against all at once: no-touch {vg.no_touch[:-1].sum():+.5f} / "
            f"{vg.no_touch[-1]:+.5f}, knock-outs "
            + ", ".join(f"{vg.ko[:-1, j].sum():+.6f} / {vg.ko[-1, j]:+.6f}" for j in range(vg.ko.shape[1])))
    out()
    out(f"({time.time() - t00:.0f} s)")
    with open(a.out, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"-> {a.out}")


if __name__ == "__main__":
    main()
