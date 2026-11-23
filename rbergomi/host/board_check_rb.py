#!/usr/bin/env python3
"""The rough Bergomi build on the board: run one session on the board and on
the bit-accurate simulator of the same build, and compare every word.

    python3 rbergomi/host/board_check_rb.py                     # finds the board on USB
    python3 rbergomi/host/board_check_rb.py --port /dev/ttyUSB0
    python3 rbergomi/host/board_check_rb.py --port tcp:hft-c5g.local   # through its ESP-01S, over Wi-Fi
    python3 rbergomi/host/board_check_rb.py --fit               # and a whole calibration on both
    python3 rbergomi/host/board_check_rb.py --port sim          # the simulator against itself: checks
                                                                 # this script, not a board

The RTL and the simulator agree bit for bit in simulation (rbergomi/tb), so
on a correctly built board every histogram word, every status word and the
cycle counters must be identical.  A difference is a build problem -
timing, memory inference, a pin, the tools (quartus/README.txt has one) -
never rounding.

What is compared, solve by solve: the whole histogram of every expiry (count
and sum of 2^X in all 256 bins), the status word, the cycle counter and the
engine registers read back.  The solves:

    the two saved BTC chains with the parameters they calibrate to (6 and 8 expiries, 16 384 paths)
    an equity-like parameter set with the textbook forward step and no antithetic pairs
    16 expiries (every segment the build has) and 1024 steps (every step word)
    one batch of paths; every path in the two end bins of the histograms
    the datapath saturating (huge variance), and register words that drive every clamp
    a segment shorter than the lane count: the overrun flag (status and cycles only: the
        histograms are undefined by design)
    the first solve again: nothing an earlier solve leaves behind may matter
    path statistics: every key (the forward, the running maximum and minimum, the Asian
        average), windows, up and down barriers, the knocked paths in their own histograms;
        16 expiries with the knocked paths left out; crafted words that saturate the keys
    192 quotes in 16 expiries through the client: its reads take several transfers, because
        the board's receive FIFO cannot hold them all behind the wait (client.QUEUE)
    a path solve through the client: every histogram read back, 8 expiries and their
        knocked paths, in one transfer of 64 KB

Then the identification registers, the receive FIFO's overflow flag, and the
speed: solves of the short-dated chain as a calibration makes them (only the
histogram entries the quotes need), wall time against time in the engine.
With --fit, the short-dated chain is calibrated on both: every solve is
bit-exact, so the fits must be identical to the last bit.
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
from rbfpga import calib, chain, client, session      # noqa: E402
from hestonfpga import link as lk                     # noqa: E402
import rb_fixed as rf                                 # noqa: E402
from kernel import Schedule, make_schedule            # noqa: E402
from rb_float import RbParams                         # noqa: E402

PS = rf.PathSpec

DATA = os.path.join(os.path.dirname(os.path.dirname(HERE)), "host", "data")
SHORT = os.path.join(DATA, "deribit_btc_options_2026-10-06_short.csv")
LONG = os.path.join(DATA, "deribit_btc_options_2026-10-04.csv")


def raw_words(inp: rf.EngineInput):
    """Register words no parameter set produces (as rbergomi/tb/run_rb_engine.py's 'raw' set): V h = 16
    per step, a compensator 2^-3.9 too small, decays of 1 and the largest injections - every clamp."""
    top = (1 << (rf.CW - 1)) - 1
    for sw in inp.segs:
        sw.d = [1 << rf.DF] * len(sw.d)
        sw.a = [top] * len(sw.a)
        sw.c1 = sw.c2 = top
        sw.mb = (1 << (rf.MBW - 1)) - 1
        sw.cqs = int(3.9 * (1 << rf.YF))
        sw.sh, sw.x0 = 2, -32 << rf.X0F
    inp.B = [4 << rf.YF] * len(inp.B)


def chain_case(path, H, eta, rho, cfg):
    rows, now = chain.read_snapshot(path)
    q = chain.build_quotes(rows, now)
    sch = make_schedule(q.expiries, per_expiry=32, min_steps=max(cfg.P, 4))
    xi0 = calib.bootstrap_xi0(q)
    return sch, RbParams(H=H, eta=eta, rho=rho, xi0=xi0), client.plan_hist(sch, xi0, q.k, q.ei)


def cases(cfg: rf.RbConfig):
    """(name, EngineInput, compare the histograms)"""
    out = []

    def add(name, sch, p, npaths, hist=None, raw=False, seed=0x5EED1234, anti=True, lev=1.0, hists=True,
            path=None, ki=False, ms0=False):
        nbatch = max(1, -(-npaths // cfg.batch))
        if hist is None and path is None:
            hist = client.plan_hist(sch, p.xi0, [], [])
        inp, _ = rf.make_words(sch, p, cfg, nbatch=nbatch, seed=seed, anti=anti, hist=hist, lev=lev, path=path, ki=ki)
        if raw:
            raw_words(inp)
        if ms0:
            for sw in inp.segs:
                sw.ms = 0                                    # the Asian key out of range: it saturates
        out.append((name, inp, hists))

    sch, p, hist = chain_case(SHORT, 0.01, 2.52, 0.01, cfg)
    add("short-dated chain (6 Oct), its fit", sch, p, 1 << 14, hist)
    first = out[-1]
    sch, p, hist = chain_case(LONG, 0.077, 2.28, -0.13, cfg)
    add("4 Oct chain, its fit", sch, p, 1 << 14, hist)
    add("equity-like, textbook step, no antithetic pairs", make_schedule(np.array([7, 91, 365]) / 365.0),
        RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=[0.03, 0.04, 0.05]), 8192, anti=False, lev=0.0, seed=0x0BADF00D)
    many = np.array([0.5, 1, 2, 3, 5, 7, 10, 14, 21, 30, 45, 60, 91, 120, 182, 365]) / 365.0
    add("16 expiries", make_schedule(many, per_expiry=8, min_steps=cfg.P),
        RbParams(H=0.12, eta=1.4, rho=-0.6, xi0=0.16), 4096, seed=0x16161616)
    n2 = max(cfg.P, 4)                                       # the second expiry: as few steps as allowed
    add("1024 steps", Schedule(np.array([10, 30]) / 365.0, [rf.NSTEP_MAX - n2, n2]),
        RbParams(H=0.3, eta=0.8, rho=-0.5, xi0=0.09), 1024, seed=0x00000400)
    add("one batch", make_schedule([0.25 / 365.0], per_expiry=32, min_steps=cfg.P),
        RbParams(H=0.05, eta=2.5, rho=-0.95, xi0=0.5), 1, seed=0x00000001)
    sch = make_schedule(np.array([7, 30]) / 365.0, min_steps=cfg.P)
    add("every path in the end bins", sch, RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), 2048,
        hist=[(15, 1.0), (15, -2.0)])
    add("datapath saturated", make_schedule(np.array([365, 730]) / 365.0, per_expiry=12, min_steps=cfg.P),
        RbParams(H=0.45, eta=5.5, rho=-1.0, xi0=40.0), 2048)
    add("register words that drive every clamp", sch, RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), 2048, raw=True)
    add("overrun: a segment shorter than the lanes", make_schedule(np.array([7, 7.2, 30]) / 365.0, per_expiry=16,
                                                                    min_steps=1),
        RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), 2048, hists=False)
    add("path statistics: every key, windows, barriers, knocked paths",
        make_schedule(np.array([3, 10, 30, 60]) / 365.0, min_steps=cfg.P),
        RbParams(H=0.01, eta=2.4, rho=-0.45, xi0=[0.12, 0.13, 0.14, 0.15]), 1 << 14, seed=0x9A7B0001,
        path=[PS("max", up=1.08), PS("min", down=0.9), PS("avg", window=True, up=1.2),
              PS("fwd", window=True, up=1.15, down=0.85)], ki=True)
    keys = [PS("fwd", up=1.1), PS("max"), PS("min", down=0.9), PS("avg"), PS("fwd", window=True, up=1.05, down=0.95)]
    add("path statistics: 16 expiries, knocked paths left out", make_schedule(many, per_expiry=8, min_steps=cfg.P),
        RbParams(H=0.12, eta=1.4, rho=-0.6, xi0=0.16), 4096, seed=0x9A7B0002, path=(keys * 4)[:16])
    add("path statistics saturated", sch, RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), 2048, raw=True, ms0=True,
        path=[PS("max", window=True), PS("avg", window=True)])
    add("the kernel with a cutoff (a fit's shape, 9 Oct chain's dates)",
        make_schedule(np.array([1, 2, 3, 7, 14, 21, 49, 77, 168, 259, 350]) / 365.0, min_steps=cfg.P),
        RbParams(H=0.25, eta=3.9, rho=-0.21, xi0=[0.10, 0.012, 0.054, 0.11, 0.077, 0.10, 0.15, 0.15, 0.15, 0.17, 0.18],
                 lg=4.6), 1 << 14, seed=0x6A33A001)
    out.append(("the first solve again",) + first[1:])
    return out


def run_case(L: lk.Link, inp: rf.EngineInput, hists: bool):
    """Words, start, wait, status, cycles, registers; then every histogram entry of the solve's
    expiries, one expiry per transfer (a single read: nothing queues behind it)."""
    b = client.engine_words(inp)
    b.write(0x0000, [1])
    b.wait(client.BUSY)
    b.read(0x0000, 1)
    b.read(0x0001, 9)
    rep = L.run(b)
    status, regs = rep[0][0], np.array(rep[1])
    words = []
    if hists:
        for s in range(inp.nslot):
            words += L.read(0x4000 + 4 * rf.NB * s, 4 * rf.NB - 1)
    return status, regs, np.array(words, dtype=np.int64)


def session_words(L: lk.Link, cfg: rf.RbConfig, clk_hz: int, say=None):
    out = [("identification: top registers", np.array(L.read(0xC000, 3))),
           ("identification: engine ID, CAPS", np.array(L.read(0x0008, 2)))]
    for name, inp, hists in cases(cfg):
        t0 = time.time()
        status, regs, words = run_case(L, inp, hists)
        out.append((f"{name}: status, cycles", np.array([status, regs[6]])))
        out.append((f"{name}: registers 1..9", regs))
        if hists:
            out.append((f"{name}: histograms", words))
        if say is not None:
            say(f"    {name}: {len(inp.segs)} expiries, {inp.nstep} steps, {inp.nbatch * cfg.batch} paths, "
                f"status {status:#04x}, {regs[6]} clocks ({time.time() - t0:.2f} s)")
    # many quotes through the client: more histogram reads than fit behind the wait in the receive
    # FIFO, so the client sends them in several transfers (client.QUEUE)
    cl = client.RbClient(L, dict(P=cfg.P, NF=cfg.NF, LNM=cfg.LNM, clk_hz=clk_hz))
    T = np.arange(1, 17) / 365.0
    k = np.concatenate([np.linspace(-2.0, 1.5, 12) * math.sqrt(0.25 * t) for t in T])
    seg = np.repeat(np.arange(len(T)), 12)
    t0 = time.time()
    r = cl.solve(make_schedule(T, per_expiry=8, min_steps=max(cfg.P, 4)), RbParams(H=0.1, eta=1.2, rho=-0.5, xi0=0.25),
                 1 << 13, k=k, seg=seg, call=k > 0, seed=0x600D5EED)
    name = f"{len(k)} quotes in 16 expiries through the client"
    out.append((f"{name}: status, cycles, transfers", np.array([r.status, r.cycles, r.transfers])))
    out.append((f"{name}: implied vols", np.nan_to_num(r.iv, nan=-1.0)))
    if say is not None:
        say(f"    {name}: status {r.status:#04x}, {r.cycles} clocks, {r.transfers} transfers "
            f"({time.time() - t0:.2f} s)")
    # a path solve through the client: every histogram, 8 expiries and their knocked paths
    T8 = np.array([1, 3, 7, 14, 30, 60, 91, 182]) / 365.0
    specs = [PS("fwd", up=1.1, down=0.9), PS("max"), PS("min"), PS("avg"), PS("fwd", window=True),
             PS("avg", window=True, down=0.8), PS("max", window=True, up=1.3), PS("min", window=True, down=0.7)]
    t0 = time.time()
    ps = cl.solve_paths(make_schedule(T8, per_expiry=16, min_steps=max(cfg.P, 4)),
                        RbParams(H=0.05, eta=2.0, rho=-0.5, xi0=0.3), 1 << 14, specs, ki=True, seed=0x9A7B0003)
    name = "a path solve through the client, every histogram"
    out.append((f"{name}: status, cycles, transfers", np.array([ps.status, ps.cycles, ps.transfers])))
    out.append((f"{name}: histograms", np.concatenate([ps.cnt.ravel(), ps.s1.ravel()])))
    if say is not None:
        say(f"    {name}: {ps.inp.nslot} histograms, status {ps.status:#04x}, {ps.cycles} clocks, {ps.transfers} "
            f"transfer(s) ({time.time() - t0:.2f} s)")
    return out


def compare(L_dev, info: dict, say=print) -> bool:
    cfg = rf.RbConfig(P=info["P"], NF=info["NF"], LNM=info["LNM"])
    L_sim, _ = session.connect("sim", cfg=cfg, clk_hz=info["clk_hz"])
    say("  the session on the device:")
    t0 = time.time()
    dev = session_words(L_dev, cfg, info["clk_hz"], say)
    t_dev = time.time() - t0
    t0 = time.time()
    sim = session_words(L_sim, cfg, info["clk_hz"])
    t_sim = time.time() - t0
    ok = True
    say("  device against simulator:")
    for (name, a), (_, b) in zip(dev, sim):
        same = a.shape == b.shape and np.array_equal(a, b)
        ok &= same
        detail = f"{a.size} words identical" if same else \
            f"DIFFERENT ({int(np.count_nonzero(a != b)) if a.shape == b.shape else 'shape'}); first: device " \
            f"{a.ravel()[:3]}, simulator {b.ravel()[:3]}"
        say(f"  {'ok  ' if same else 'FAIL'} {name}: {detail}")
    hists = {name: a for name, a in dev if name.endswith(": histograms")}
    if not np.array_equal(hists["short-dated chain (6 Oct), its fit: histograms"],
                          hists["the first solve again: histograms"]):
        ok = False
        say("  FAIL the first solve, repeated, gave other histograms on the device")
    flags = L_dev.read(0xC003, 1)[0]
    if flags & 1:
        ok = False
        say("  FAIL the device reports a receive FIFO overflow")
    say(f"  session: {t_dev:.1f} s on the device, {t_sim:.1f} s on the simulator "
        f"({L_dev.bytes_tx} bytes sent, {L_dev.bytes_rx} received)")
    return ok


def speed(L, info, n=20, say=print):
    """Solves of the short-dated chain as the calibration makes them."""
    rows, now = chain.read_snapshot(SHORT)
    q = chain.build_quotes(rows, now)
    cl = client.RbClient(L, info)
    sch = cl.schedule(q.expiries)
    xi0 = calib.bootstrap_xi0(q)
    hist = client.plan_hist(sch, xi0, q.k, q.ei)
    wall, eng, tr = [], [], 0
    for i in range(n):
        p = RbParams(H=0.01 + 0.004 * i, eta=2.5, rho=0.0, xi0=xi0)
        r = cl.solve(sch, p, 1 << 14, k=q.k, seg=q.ei, call=q.is_call, hist=hist)
        wall.append(r.seconds)
        eng.append(r.cycles / info["clk_hz"])
        tr += r.transfers
    wall, eng = np.array(wall) * 1e3, np.array(eng) * 1e3
    rt = []
    for _ in range(50):
        t0 = time.perf_counter()
        L.read(0x0000, 1)
        rt.append(time.perf_counter() - t0)
    say(f"  a calibration solve of the short-dated chain ({len(q)} quotes, {sch.nstep} steps, 16 512 paths): "
        f"median {np.median(wall):.1f} ms there and back, of which {np.median(eng):.2f} ms in the engine; "
        f"{tr / n:.0f} transfer(s) per solve")
    say(f"  one register read there and back: median {np.median(rt) * 1e3:.2f} ms, longest {max(rt) * 1e3:.2f} ms"
        + ("  [simulator: the model's speed, not a board's]" if info["simulated"] else ""))


def fit_both(L_dev, info, say=print) -> bool:
    rows, now = chain.read_snapshot(SHORT)
    q = chain.build_quotes(rows, now)
    cfg = rf.RbConfig(P=info["P"], NF=info["NF"], LNM=info["LNM"])
    L_sim, info_sim = session.connect("sim", cfg=cfg, clk_hz=info["clk_hz"])
    fits = []
    for L, inf, where in ((L_dev, info, "device"), (L_sim, info_sim, "simulator")):
        f = calib.calibrate(client.RbClient(L, inf), q)
        say(f"  {where:9s}: " + f.summary())
        fits.append(f)
    a, b = fits
    same = a.params.H == b.params.H and a.params.eta == b.params.eta and a.params.rho == b.params.rho and \
        np.array_equal(a.params.xi0, b.params.xi0) and np.array_equal(a.iv, b.iv, equal_nan=True) and \
        a.solves == b.solves
    say(f"  {'ok  ' if same else 'FAIL'} the two fits are {'identical' if same else 'DIFFERENT'}"
        + (f"; {b.seconds / a.seconds:.0f} times faster on the device" if same and not info["simulated"] else ""))
    return same


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="auto", help="auto (default: the board on USB), a serial port, tcp:HOST[:PORT] "
                    "(the board through its ESP-01S over Wi-Fi, esp01s/README.md), or sim")
    ap.add_argument("--fit", action="store_true", help="also calibrate the short-dated chain on both")
    args = ap.parse_args()
    try:
        L, info = session.connect(args.port)
    except IOError as e:
        sys.exit(str(e))
    if info["simulated"] and args.port != "sim":
        sys.exit(f"nothing to check: no board with this build was found ({info['note']}).  Program "
                 "rbergomi/quartus/output_files/rbergomi_c5g.sof (rbergomi/README.md) and connect the board's "
                 "UART-to-USB socket (or name its ESP-01S: --port tcp:HOST)")
    where = "the simulator (checking this script)" if info["simulated"] else f"the board on {info['port']}"
    print(f"rough Bergomi build on {where}: {info['P']} lanes, {info['NF']} factors, {1 << info['LNM']} paths per "
          f"lane in flight, {info['clk_hz'] / 1e6:.0f} MHz")
    ok = compare(L, info)
    print("the board and the simulator agree word for word" if ok else
          "MISMATCH: a build problem (rbergomi/README.md, quartus/README.txt 'First compilation')")
    speed(L, info)
    if args.fit:
        ok &= fit_both(L, info)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
