#!/usr/bin/env python3
"""Fit the desk surface to a saved chain and write it where the LSV engine's models read it.

    python3 -s lsv/host/export_surface.py --chain host/data/deribit_btc_options_2026-10-11.csv \\
        --out lsv/data/surface_btc_2026-10-11.json

The file holds every expiry's smile as host/hestonfpga/surface.py fitted it
(raw SVI plus the B-spline correction), and the chain's two-sided
out-of-the-money quotes with the implied vols of their bid and ask, which is
what the LSV engine's prices are measured against.  lsv/model/smiles.py
evaluates the smiles with numpy alone; this program checks that it gives the
fitted surface's numbers.
"""
from __future__ import annotations

import argparse
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "lsv", "model"))

from hestonfpga import market, surface  # noqa: E402
import smiles  # noqa: E402


MIN_DAYS = surface.MIN_DAYS  # expiries closer than this are left out (15 minutes: lsv_float.MIN_EXPIRY_DAYS)


def export(chain: str, out: str | None, verbose: bool = True, min_days: float | None = None) -> smiles.Surface:
    rows, now = market.read_snapshot(chain)
    return from_rows(rows, now, os.path.basename(chain), out, verbose, min_days=min_days)


def from_rows(rows, now, source: str, out: str | None = None, verbose: bool = True,
              min_days: float | None = None) -> smiles.Surface:
    """The desk surface fitted to a chain's rows (market.OptionRow), as the LSV engine's models read it; expiries
    at least min_days away (default MIN_DAYS)."""
    chain = source
    md = MIN_DAYS if min_days is None else float(min_days)
    surf = surface.fit(rows, now, min_days=md)
    sm = [smiles.Smile(T=s.T, forward=s.forward, svi=np.array(s.svi, dtype=float), knots=np.array(s.knots),
                       coef=np.array(s.coef), expiry=s.expiry.strftime("%Y-%m-%dT%H:%M:%SZ")) for s in surf.smiles]
    index = {s.expiry: n for n, s in enumerate(surf.smiles)}
    quotes = []
    for q in surface._quotes(rows, now, min_days=md):
        n = index.get(q["expiry"])
        if n is None:
            continue
        for k, b, a, name in zip(q["k"], q["bid"], q["ask"], q["names"]):
            quotes.append(smiles.Quote(n=n, k=float(k), call=bool(k > 0), bid_iv=float(b) if b > 0 else math.nan,
                                       ask_iv=float(a), name=name))
    ss = smiles.Surface(now=now.strftime("%Y-%m-%dT%H:%M:%SZ"), smiles=sm, quotes=quotes, source=source)
    # numpy evaluation = the fitted surface
    k = np.linspace(-3.0, 3.0, 2001)
    worst = 0.0
    for a, b in zip(surf.smiles, ss.smiles):
        for u, v in zip(a.w_derivs(k), b.w_derivs(k)):
            worst = max(worst, float(np.abs(u - v).max()))
    if worst > 1e-9:
        raise RuntimeError(f"numpy smiles differ from the fitted surface by {worst:.2e}")
    if out:
        smiles.dump(ss, out)
    if verbose:
        print(f"{chain}: {len(sm)} expiries ({sm[0].T * 365:.2f} to {sm[-1].T * 365:.0f} days), {len(quotes)} "
              f"quotes, fit {surf.seconds:.1f} s; numpy smiles = fitted surface to {worst:.1e}"
              + (f"; wrote {out}" if out else ""))
    return ss


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--chain", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    export(a.chain, a.out)


if __name__ == "__main__":
    main()
