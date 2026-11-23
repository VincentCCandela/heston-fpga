#!/usr/bin/env python3
"""The board's desk surface (sw/lib/surface.c: one SVI smile per expiry) against the computer's (export_surface:
SSVI, eSSVI and splines) on recorded Cboe chains: per chain the two-sided quotes inside their bid-ask in vol, and the
rms vol error to their mids.

    python3 -s tools/check_sw_surface.py
"""
import ctypes as C
import glob
import math
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
import check_sw_numerics as cn  # noqa: E402
from hestonfpga import equity as eq  # noqa: E402


def desk_stats(ch, cr, sel):
    import export_surface
    rows, info = eq.european_rows(ch, cr, sel)
    surf = export_surface.from_rows(rows, ch.now, "check", verbose=False)
    Ts = surf.T
    inside = n = 0
    ss = 0.0
    for r in rows:
        a = info[r.name]
        if not (math.isfinite(a.iv_mid) and a.bid_e):
            continue
        hit = np.where(np.abs(Ts - a.T) < 1e-9)[0]
        if not len(hit):
            continue
        k = math.log(r.strike / a.forward)
        iv = math.sqrt(max(float(surf.w(int(hit[0]), np.array([k]))[0]), 0.0) / a.T)
        wb = float(eq.implied_w(np.array([a.bid_e / a.unit]), np.array([r.strike / a.forward]), np.array([r.is_call]))[0])
        wa = float(eq.implied_w(np.array([a.ask_e / a.unit]), np.array([r.strike / a.forward]), np.array([r.is_call]))[0])
        lo = math.sqrt(wb / a.T) if math.isfinite(wb) else 0.0
        hi = math.sqrt(wa / a.T) if math.isfinite(wa) else 9.0
        n += 1
        inside += lo - 1e-9 <= iv <= hi + 1e-9
        ss += (iv - a.iv_mid) ** 2
    return inside, n, math.sqrt(ss / max(n, 1))


def main():
    lib = cn.build()
    D = C.c_double
    lib.t_surface.restype = C.c_int
    lib.t_surface.argtypes = [C.c_int, C.POINTER(D)]
    curve, _ = cn.check_curve(lib)
    for path in sorted(glob.glob(os.path.join(cn.CHAINS, "cboe_*_options_*.csv"))):
        sym = os.path.basename(path).split("_")[1].upper()
        if sym not in ("AMC", "F", "SOFI", "AAPL", "INTC", "T", "PFE", "BAC", "NVDA", "GME"):
            continue
        ch = eq.read_chain(path)
        cn.chain_to_c(lib, ch)
        cn.set_divs(lib, [])
        cr = eq.Carry.fit(ch, curve, [])
        lib.t_carry_fit(50, C.byref(C.c_double()), (C.c_int64 * 64)(), (C.c_double * 64)())
        out = (D * (9 * 16))()
        m = lib.t_surface(50, out)
        nq = sum(int(out[9 * i + 7]) for i in range(m))
        ins = sum(int(out[9 * i + 8]) for i in range(m))
        rms = math.sqrt(sum(out[9 * i + 6] ** 2 * out[9 * i + 7] for i in range(m)) / max(nq, 1))
        d_in, d_n, d_rms = desk_stats(ch, cr, eq.select_expiries(ch))
        print(f"{sym:5s} board SVI: {m:2d} smiles, {ins:4d} of {nq:4d} quotes inside ({ins / max(nq, 1):5.1%}), rms "
              f"{rms * 100:.2f} vol points | computer's desk: {d_in:4d} of {d_n:4d} inside ({d_in / max(d_n, 1):5.1%}), "
              f"rms {d_rms * 100:.2f}")


if __name__ == "__main__":
    main()
