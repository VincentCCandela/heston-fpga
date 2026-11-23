#!/usr/bin/env python3
"""First contact with the board: run one session on the board and on the
bit-accurate simulator and compare every word.

    python3 host/board_check.py                       # finds the board on USB
    python3 host/board_check.py --port /dev/ttyUSB0
    python3 host/board_check.py --port tcp:hft-c5g.local   # through its ESP-01S, over Wi-Fi (SW0 up)

The RTL and the simulator agree bit for bit in simulation, so on a correctly
built board every result word, every status word and even the cycle
counters must be identical.  A difference is a build problem - timing,
memory inference, a pin - never rounding.

What is compared
    PDE engine      three Heston solves on the sample option chain (43 quotes, 8 segments, 50 steps,
                    wide grid) with three very different parameter sets, and two on the short-dated
                    chain (short grid): prices, v0-derivatives, status, cycles
                    Bates build: three Bates solves on the short-dated chain, one with an intensity per
                    expiry interval, one with a jump law per interval (bitstreams with CAPS bit 8) and one
                    law again after it, and a Heston solve after them (the jump unit must leave no trace)
    particle filter prior draw and 300 observations in bursts: both result words per observation,
                    cycle counts, the degenerate-step counter
                    Bates build: the same returns again with jumps switched on
    both at once    solves in one thread, single observations in another, sharing the link the way
                    host/live.py does: the results must be those of each engine on its own

The session adapts to the bitstream it finds (Heston or Bates build); the
simulator is configured like the board before the two are compared.

After the comparison the fast path is timed: one observation to the filter
and its answer back, 300 times.  On the board that is the real delay of the
USB link - the number host/live.py's tick path lives with.
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import warnings

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
warnings.filterwarnings("ignore")

from hestonfpga import bars, market, pde, pf, session   # noqa: E402

import pf_fixed                                          # noqa: E402
from pf_float import simulate_heston                     # noqa: E402

CHAIN = os.path.join(HERE, "data", "deribit_btc_options_2026-10-04.csv")
CHAIN_SHORT = os.path.join(HERE, "data", "deribit_btc_options_2026-10-06_short.csv")
SETS = [dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20, v0=0.36),
        dict(kappa=18.1, theta=0.183, sigma=4.80, rho=-0.12, v0=0.09),
        dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70, v0=0.04)]
JUMPS = [dict(lam=6.4, mu_j=-0.013, delta=0.086),        # what the short-dated chain calibrates to
         dict(lam=80.0, mu_j=0.01, delta=0.02),
         dict(lam=0.5, mu_j=-0.30, delta=0.25)]
TERM_LAM = [60.0, 4.0, 0.0, 20.0, 1.5]                 # per expiry interval, repeated over the chain's intervals
TERM_MU = [0.01, -0.12, 0.0, -0.02, -0.08]
TERM_DELTA = [0.03, 0.15, 0.05, 0.05, 0.25]


def session_words(link, info: dict):
    """Everything one session returns, as a list of (name, array)."""
    out = []

    def solve(cl, tag, **par):
        p, dp = cl.solve(**par)
        out.append((f"{tag}: prices", p))
        out.append((f"{tag}: v0-derivatives", dp))
        out.append((f"{tag}: status, cycles", np.array([cl.last_status, cl.last_cycles])))

    rows, now = market.read_snapshot(CHAIN)
    cs = market.build_calib_set(rows, now)
    cl = pde.PdeClient(link, grid="wide")
    cl.load_chain(cs.expiries, cs.x, cs.expiry_index)
    for n, par in enumerate(SETS):
        solve(cl, f"Heston solve {n + 1}, wide grid", **par)
    if info["grids"] > 1:
        rows, now = market.read_snapshot(CHAIN_SHORT)
        cs = market.build_calib_set(rows, now, min_days=0.5)
        cl = pde.PdeClient(link)                         # picks the short grid for this chain
        cl.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=100.0 if info["jump_lanes"] else 0.0)
        for n, par in enumerate(SETS[:2]):
            solve(cl, f"Heston solve {n + 1}, {cl.g.name} grid", **par)
        if info["jump_lanes"]:
            for n, jp in enumerate(JUMPS):
                solve(cl, f"Bates solve {n + 1}, {cl.g.name} grid", **SETS[n], **jp)
            lam = np.resize(TERM_LAM, len(cs.expiries))
            solve(cl, f"Bates solve, an intensity per expiry interval, {cl.g.name} grid", **SETS[0], lam=lam,
                  mu_j=JUMPS[0]["mu_j"], delta=JUMPS[0]["delta"])
            if info.get("seg_laws"):
                solve(cl, f"Bates solve, a jump law per expiry interval, {cl.g.name} grid", **SETS[1], lam=lam,
                      mu_j=np.resize(TERM_MU, lam.size), delta=np.resize(TERM_DELTA, lam.size))
                solve(cl, f"Bates solve, one law after it, {cl.g.name} grid", **SETS[2], **JUMPS[2])
            solve(cl, f"Heston solve after Bates, {cl.g.name} grid", **SETS[0])
    par = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    dt = 60.0 / bars.YEAR_SECONDS
    r, _ = simulate_heston(300, dt, 0.3, seed=2, **par)
    r[40] *= 30.0                                        # an outlier, to exercise the weight normalisation
    r[41] = 0.0
    f = pf.PfClient(link, burst=128)
    for jumps in [None] + ([(2000.0, -0.002, 0.012)] if info["pf_jumps"] else []):
        tag = "filter" if jumps is None else "filter with jumps"
        f.set_model(**par, jumps=jumps)
        f.init(0.4, seed=0x51CADA5)
        v, sd = f.run(r, dt)
        out.append((f"{tag}: variance estimates", v))
        out.append((f"{tag}: posterior spread", sd))
        out.append((f"{tag}: cycles, degenerate steps", np.array([f.last_cycles, f.degenerate])))

    # both engines at once: three solves in a second thread, 120 single observations meanwhile
    rows, now = market.read_snapshot(CHAIN)
    cs = market.build_calib_set(rows, now)
    cp = pde.PdeClient(link, grid="wide", polite=True)
    cp.load_chain(cs.expiries, cs.x, cs.expiry_index)
    solved = []
    failure = []

    def solves():
        try:
            for par2 in SETS:
                p, dp = cp.solve(**par2)
                solved.append((p, dp, cp.last_status, cp.last_cycles))
        except Exception as e:                           # reported by the comparison: the list stays short
            failure.append(e)

    th = threading.Thread(target=solves)
    f.set_model(**par)
    f.init(0.4, seed=0xB07A7ACE)
    th.start()
    v1 = []
    for k in range(120):
        v, _ = f.run(r[k:k + 1], dt)
        v1.append(v[0])
    th.join(120.0)
    if failure:
        raise failure[0]
    out.append(("both at once: variance estimates, one observation at a time", np.array(v1)))
    for n, (p, dp, st, cyc) in enumerate(solved):
        out.append((f"both at once: solve {n + 1}, prices and v0-derivatives", np.concatenate([p, dp])))
        out.append((f"both at once: solve {n + 1}, status, cycles", np.array([st, cyc])))
    return out


def round_trip(link, info: dict, n: int = 300):
    """Seconds for one observation to reach the filter and its answer to come
    back, n times: the delay of the fast path on this device."""
    f = pf.PfClient(link)
    f.set_model(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
    f.init(0.4, seed=1)
    dt = 0.3 / bars.YEAR_SECONDS
    rng = np.random.default_rng(4)
    rs = rng.standard_normal(n + 20) * 0.6 * np.sqrt(dt)
    took = []
    for x in rs:
        t0 = time.perf_counter()
        f.run([x], [dt])
        took.append(time.perf_counter() - t0)
    return np.array(took[20:]), f.last_cycles


def compare(link_dev, info: dict, say=print) -> bool:
    """Run the session on `link_dev` and on a simulator configured like it."""
    cfg = pf_fixed.PfConfig(P=info["pf_p"], LNP=info["pf_lnp"], LNM=info["pf_lnm"], JUMPS=bool(info["pf_jumps"]))
    link_sim, info_sim = session.connect(None, jump_lnl=info["jump_lnl"], pf_cfg=cfg, pf_lnb=info["pf_lnb"],
                                         clk_hz=info["clk_hz"])
    seg = bool(info["jump_lanes"]) and bool((link_dev.read(pde.REG_CAPS, 1)[0] >> 8) & 1)
    info, info_sim = dict(info, seg_laws=seg), dict(info_sim, seg_laws=seg)   # the simulator always has it
    t0 = time.time()
    dev = session_words(link_dev, info)
    t_dev = time.time() - t0
    sim = session_words(link_sim, info_sim)
    ok = True
    for (name, a), (_, b) in zip(dev, sim):
        same = a.shape == b.shape and np.array_equal(a, b)
        ok &= same
        detail = f"{a.size} values identical" if same else \
            f"DIFFERENT ({int(np.count_nonzero(a != b)) if a.shape == b.shape else 'shape'}); first: device {a.ravel()[:3]}, simulator {b.ravel()[:3]}"
        say(f"  {'ok  ' if same else 'FAIL'} {name}: {detail}")
    flags = link_dev.read(0xC003, 1)[0]
    if flags & 1:
        ok = False
        say("  FAIL the device reports a receive FIFO overflow")
    say(f"  session on the device took {t_dev:.2f} s ({link_dev.bytes_tx} bytes sent, {link_dev.bytes_rx} received)")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    session.add_port_argument(ap)
    args = ap.parse_args()
    try:
        link, info = session.connect(args.port, timeout=args.serial_timeout)
    except IOError as e:
        sys.exit(str(e))
    print(session.describe(info))
    if info["simulated"] and args.port != "sim":
        sys.exit("nothing to check: no board was found.  Plug the board's UART-to-USB socket into the computer "
                 "(lsusb should list 0403:6001) and load a bitstream; host/setup_ubuntu.sh --check shows what is missing")
    ok = compare(link, info)
    print("the board and the simulator agree word for word" if ok else
          "MISMATCH: see quartus/README.txt, 'First compilation'")
    took, cyc = round_trip(link, info)
    ms = took * 1e3
    print(f"fast path, one observation there and back: median {np.median(ms):.2f} ms, 99 % within "
          f"{np.percentile(ms, 99):.2f} ms, longest {ms.max():.2f} ms ({len(ms)} round trips; the filter itself "
          f"takes {cyc / info['clk_hz'] * 1e3:.3f} ms of that)"
          + ("  [simulator: this is the model's speed, not a board's]" if info["simulated"] else ""))
    over_wifi = str(info.get("port", "")).startswith("tcp:")
    if over_wifi:
        print("  over Wi-Fi most of that is the network's own round trip (compare: ping the module); the module, "
              "the UART and the filter add about 1 ms (esp01s/README.md)")
    elif not info["simulated"] and np.median(ms) > 8.0:
        print("  that is slow for this link: the USB bridge is probably not in low-latency mode (quartus/README.txt)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
