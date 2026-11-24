#!/usr/bin/env python3
"""The board's desk surface (sw/lib/surface.c: one SVI smile per expiry) against the computer's (export_surface:
SSVI, eSSVI and splines) on recorded Cboe chains: per chain the two-sided quotes inside their bid-ask in vol, the rms
vol error to their mids, and the board's arbitrage: how far a smile's total variance falls under the expiry before's
at worst, and Durrleman's g at its least.  Before that sw/host/test_surface.c, with the sanitizers.

    python3 -s tools/check_sw_surface.py
"""
import ctypes as C
import glob
import math
import os
import subprocess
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


def arbitrage(out, m):
    """The smallest step in total variance from one expiry to the next (a fraction of it) and the smallest g, within
    six at-the-money standard deviations (and |k| <= 1.5)."""
    step, gmin, prev = 0.0, 9.0, None
    for i in range(m):
        a, b, rho, mm, sig = (out[9 * i + j] for j in range(1, 6))

        def w(k, a=a, b=b, rho=rho, mm=mm, sig=sig):
            return a + b * (rho * (k - mm) + np.sqrt((k - mm) ** 2 + sig * sig))
        R = min(6.0 * math.sqrt(max(float(w(0.0)), 1e-9)), 1.5)
        k = np.linspace(-R, R, 401)
        y = k - mm
        d = np.sqrt(y * y + sig * sig)
        W, W1, W2 = w(k), b * (rho + y / d), b * sig * sig / d ** 3
        g = (1 - k * W1 / (2 * W)) ** 2 - W1 ** 2 / 4 * (1 / W + 0.25) + W2 / 2
        gmin = min(gmin, float(g.min()))
        if prev is not None:
            step = min(step, float(((W - prev(k)) / W).min()))
        prev = w
    return step, gmin


def test_c():
    """sw/host/test_surface.c under the sanitizers (its own math library, as the board's)."""
    sw = os.path.join(ROOT, "sw")
    exe = os.path.join(ROOT, "build", "test_surface")
    src = [os.path.join(sw, "host", "test_surface.c")]
    src += [os.path.join(sw, "lib", f) for f in ("lm.c", "black.c", "carry.c", "american.c", "marks.c", "chain.c", "tm.c")]
    src += sorted(glob.glob(os.path.join(sw, "lib", "m", "*.c")))
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    subprocess.run(["gcc", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined", "-w",
                    "-ffp-contract=off", "-DHOST_BUILD", "-I", sw, "-I", os.path.join(sw, "lib"),
                    "-I", os.path.join(sw, "lib", "m"), *src, "-lm", "-o", exe], check=True)
    subprocess.run([exe, "3000"], check=True)


def main():
    test_c()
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
        step, gmin = arbitrage(out, m)
        d_in, d_n, d_rms = desk_stats(ch, cr, eq.select_expiries(ch))
        print(f"{sym:5s} board SVI: {m:2d} smiles, {ins:4d} of {nq:4d} quotes inside ({ins / max(nq, 1):5.1%}), rms "
              f"{rms * 100:.2f} vol points, steps {100 * step:+.2f} % at least, g {gmin:+.2f} | computer's desk: "
              f"{d_in:4d} of {d_n:4d} inside ({d_in / max(d_n, 1):5.1%}), rms {d_rms * 100:.2f}")


if __name__ == "__main__":
    main()
