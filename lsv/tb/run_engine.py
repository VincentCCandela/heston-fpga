#!/usr/bin/env python3
"""lsv/rtl/lsv_engine.v against the integer model's march (lsv_fixed.run_program), bit for bit: the price of
every quote at every priced expiry, the final marginal (row sums S0) and the status flags.

    python3 lsv/tb/run_engine.py [--chain btc_2026-10-11] [--profile fine] [--expiries 2] [--steps 6]
                                 [--damping 2] [--lev 1] [--mode hv] [--sim verilator]
                                 [--second X0 [--down XD] [--up XU] [--moving] [--absorb F,P]]

A short march over the chain's first expiries (the full ones: --full, with the march of lf.plan()); with
--second, the second density started at x = X0 and absorbed at the barriers x = XD, XU is priced (with a mass
quote at every priced expiry); --moving steps the barrier rows one row inwards per segment (each segment's word
11 differs); --absorb F,P absorbs only at the steps F, F + P, ... of each segment (word 12).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
sys.path.insert(0, os.path.join(LSV, "host"))
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402
from lsvfpga import program as pg  # noqa: E402
from lsvfpga.simdev import engine_cycles  # noqa: E402

RTL = [os.path.join(ROOT, "rtl", "common", n) for n in ("mul_pipe.v", "delay_line.v", "ram_sdp.v")]
RTL += [os.path.join(LSV, "rtl", n) for n in ("lf_units.v", "lsv_roms.v", "lsv_stencil.v", "lsv_xsolve.v",
                                              "lsv_vsolve.v", "lsv_lfp.v", "lsv_gather.v", "lsv_builder.v",
                                              "lsv_rowsum.v", "lsv_pricer.v", "lsv_engine.v")]


def build(sim: str):
    inc = os.path.join(LSV, "rtl", "gen")
    srcs = RTL + [os.path.join(HERE, "tb_engine.v")]
    if sim == "iverilog":
        exe = os.path.join(LSV, "build", "tb_engine.vvp")
        subprocess.run(["iverilog", "-g2012", "-o", exe, "-I", inc] + srcs, check=True, cwd=LSV)
        return ["vvp", "-n", exe]
    mdir = os.path.join(LSV, "build", "vl_engine")
    exe = os.path.join(mdir, "sim")
    deps = srcs + [os.path.join(inc, n) for n in os.listdir(inc)]
    if os.path.exists(exe) and os.path.getmtime(exe) > max(os.path.getmtime(d) for d in deps):
        return [exe]                             # up to date
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--unroll-count", "1024", "--top-module", "tb_engine", "--Mdir", mdir,
                    "-o", "sim", "-I" + inc] + srcs, check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    return [exe]


def make_case(a):
    path = os.path.join(LSV, "data", f"surface_{a.chain}.json")
    surf = smiles.load(path)
    sv = lf.SURFACES[os.path.basename(path)]
    g = lf.make_grid(a.profile)
    lev = bool(a.lev)
    sl = surf.slices(g.x)
    x0s = (0.0,) if a.second is None else (0.0, a.second)
    if a.full:
        mr = [m for m in lf.plan(surf.T, p=sv, surf=surf if lev else None, x0s=x0s)
              if m.name == (a.march or a.profile)][0]
        surf = surf.after(mr.first)
        sched, expiries = mr.sched, [n - mr.first for n in mr.expiries]
    else:
        E = a.expiries
        cap = lf.damping_cap(g, sv, sl if lev else None, x0s)
        sched = lf.schedule(surf.T[:E], a.steps, damping_steps=a.damping, min_steps=1, mode=a.mode, damp_dt_max=cap)
        expiries = list(range(E))
    quotes = [[fx.make_quote(g, q.k, q.call) for q in surf.quotes if q.n == n] for n in expiries]
    if a.second is not None:
        quotes = [qq + [fx.make_mass_quote()] for qq in quotes]
    prog = fx.make_program(a.profile, sv, sched, surf.T, surf=surf if lev else None, quotes=quotes, extrapolate=2,
                           price_at=expiries, second_x0=a.second, down=a.down, up=a.up)
    if a.moving:
        for s, sp in enumerate(prog.segs):
            sp.down = None if sp.down is None else sp.down + s
            sp.up = None if sp.up is None else sp.up - s
    if a.absorb:
        f, e = (int(v) for v in a.absorb.split(","))
        for sp in prog.segs:
            sp.absorb_first, sp.absorb_every = f, e
    return prog


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--chain", default="btc_2026-10-11")
    ap.add_argument("--profile", default="fine", choices=lf.PROFILE_NAMES)
    ap.add_argument("--expiries", type=int, default=2)
    ap.add_argument("--steps", type=int, default=6)
    ap.add_argument("--damping", type=int, default=2)
    ap.add_argument("--lev", type=int, default=1)
    ap.add_argument("--mode", default="hv", choices=["hv", "douglas"])
    ap.add_argument("--full", action="store_true", help="the chain's whole march of this profile")
    ap.add_argument("--march", default="", help="with --full: short, fine or coarse (default: --profile's)")
    ap.add_argument("--second", type=float, default=None, help="the second density's start x (priced instead)")
    ap.add_argument("--down", type=float, default=None, help="its lower barrier x")
    ap.add_argument("--up", type=float, default=None, help="its upper barrier x")
    ap.add_argument("--moving", action="store_true", help="the barrier rows move one row inwards per segment")
    ap.add_argument("--absorb", default="", help="F,P: absorb only at the steps F, F + P, ... of each segment")
    ap.add_argument("--sim", default="verilator", choices=["iverilog", "verilator"])
    a = ap.parse_args()
    prog = make_case(a)
    nsteps = sum(sp.hs.nsteps for sp in prog.segs)
    t0 = time.time()
    res = fx.run_program(prog)
    tm = time.time() - t0
    words, ranges = pg.program_words(prog)
    nq = sum(qn for _, qn in ranges)
    build_dir = os.path.join(LSV, "build")
    os.makedirs(build_dir, exist_ok=True)
    with open(os.path.join(build_dir, "en_wr.hex"), "w") as f:
        for ad, d in words:
            f.write(f"{(ad << 32) | d:012x}\n")
    with open(os.path.join(build_dir, "en_n.hex"), "w") as f:
        f.write(f"{len(words):08x}\n{nq:08x}\n")
    cmd = build(a.sim)
    t0 = time.time()
    subprocess.run(cmd, check=True, cwd=LSV, stdout=subprocess.DEVNULL if a.full else None)
    ts = time.time() - t0
    got_p, got_s = {}, {}
    st = {}
    with open(os.path.join(build_dir, "en_out.txt")) as f:
        for line in f:
            q = line.split()
            if q[0] == "p":
                got_p[int(q[1])] = int(q[2], 16)
            elif q[0] == "s":
                got_s[int(q[1])] = int(q[2], 16)
            elif q[0] in ("status", "id"):
                st[q[0]] = int(q[1], 16)
            else:
                st[q[0]] = int(q[1])
    want_p = [v for r in res.prices for v in r]
    bad_p = [k for k, v in enumerate(want_p) if got_p.get(k) != v]
    S0 = res.S0_end
    bad_s = [i for i in range(256) if pg.s0_of(got_s.get(2 * i, 0), got_s.get(2 * i + 1, 0)) != int(S0[i])]
    status = st.get("status", 0)
    m_sat = int(res.sat.total() > 0)
    flags_ok = (bool(status & pg.ST_SAT) == bool(m_sat) and bool(status & pg.ST_PSAT) == bool(res.price_sat)
                and bool(status & pg.ST_LEV) == bool(res.sat.lev) and bool(status & pg.ST_BERR) == bool(res.builder_err)
                and bool(status & pg.ST_DONE))
    for k in bad_p[:3]:
        print(f"  quote {k}: got {got_p.get(k)} want {want_p[k]}")
    for i in bad_s[:3]:
        print(f"  row {i}: S0 got {pg.s0_of(got_s.get(2 * i, 0), got_s.get(2 * i + 1, 0))} want {int(S0[i])}")
    cyc = st.get("cycles", 0)
    want_cyc = engine_cycles(prog)
    sec = "" if prog.second is None else (f", second density from row {prog.second.i0} (barrier rows "
                                          f"{prog.segs[0].down}, {prog.segs[0].up}"
                                          f"{' .. ' + str((prog.segs[-1].down, prog.segs[-1].up)) if a.moving else ''})")
    print(f"engine ({a.chain}, {a.profile}, leverage {'on' if a.lev else 'off'}{sec}, {len(prog.segs)} segments, "
          f"{nsteps} steps): {len(want_p) - len(bad_p)}/{len(want_p)} prices and {256 - len(bad_s)}/256 rows of the "
          f"final marginal equal the model's; status {status:#04x} (model: sat {m_sat}, lev {int(res.sat.lev > 0)}, "
          f"builder err {res.builder_err}) {'ok' if flags_ok else 'DIFFERS'}; id {st.get('id', 0):08x}")
    print(f"  {cyc} clocks ({cyc / max(nsteps, 1):.0f} a step, {cyc / 50e6 * 1e3:.1f} ms at 50 MHz; the simulated "
          f"device's count {'agrees' if cyc == want_cyc else f'is {want_cyc}: DIFFERS'}); simulated in {ts:.0f} s, "
          f"model {tm:.0f} s")
    ok = (not bad_p and not bad_s and flags_ok and st.get("steps") == nsteps and st.get("id") == pg.ENGINE_ID
          and cyc == want_cyc)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
