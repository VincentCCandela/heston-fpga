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
from lsvfpga.simdev import engine_cycles, engine_cycles_backward  # noqa: E402

RTL = [os.path.join(ROOT, "rtl", "common", n) for n in ("mul_pipe.v", "delay_line.v", "ram_sdp.v")]
RTL += [os.path.join(LSV, "rtl", n) for n in ("lf_units.v", "lsv_roms.v", "lsv_stencil.v", "lsv_xsolve.v",
                                              "lsv_vsolve.v", "lsv_lfp.v", "lsv_gather.v", "lsv_builder.v",
                                              "lsv_rowsum.v", "lsv_pricer.v", "lsv_engine.v")]


def build(sim: str, fwd_only: bool = False):
    inc = os.path.join(LSV, "rtl", "gen")
    srcs = RTL + [os.path.join(HERE, "tb_engine.v")]
    if sim == "iverilog":
        exe = os.path.join(LSV, "build", "tb_engine_fwd.vvp" if fwd_only else "tb_engine.vvp")
        subprocess.run(["iverilog", "-g2012", "-o", exe, "-I", inc] + (["-Ptb_engine.FWD_ONLY=1"] if fwd_only else [])
                       + srcs, check=True, cwd=LSV)
        return ["vvp", "-n", exe]
    mdir = os.path.join(LSV, "build", "vl_engine_fwd" if fwd_only else "vl_engine")
    exe = os.path.join(mdir, "sim")
    deps = srcs + [os.path.join(inc, n) for n in os.listdir(inc)]
    if os.path.exists(exe) and os.path.getmtime(exe) > max(os.path.getmtime(d) for d in deps):
        return [exe]                             # up to date
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--unroll-count", "1024", "--top-module", "tb_engine", "--Mdir", mdir,
                    "-o", "sim", "-I" + inc] + (["-GFWD_ONLY=1"] if fwd_only else []) + srcs, check=True, cwd=LSV,
                   stdout=subprocess.DEVNULL)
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


def backward_case(a) -> int:
    """The march of make_case with its snapshots, then a backward march on its last expiry, on the engine and the
    model: the forward prices, the snapshot count, every node of the value at t = 0, the flags, the clock count."""
    import math
    import american as am
    path = os.path.join(LSV, "data", f"surface_{a.chain}.json")
    surf0 = smiles.load(path)
    if a.sv:
        lf.SURFACES[os.path.basename(path)] = lf.SvParams(*[float(v) for v in a.sv.split(",")])
    prog = make_case(a)
    prog.snap = True
    plan = am.snapshot_plan([__import__("adi_float").Segment(dt=sp.hs.mdt / float(1 << 25) / (1 << sp.hs.e),
                                                               nsteps=sp.hs.nsteps) for sp in prog.segs])
    for sp, f in zip(prog.segs, plan.first):
        sp.absorb_first, sp.absorb_every = f, plan.every
    sv = lf.SURFACES[os.path.basename(path)]
    g = lf.make_grid(a.profile)
    res = fx.run_program(prog)
    # the march's own schedule (times) and the option
    if a.full:
        mr = [m for m in lf.plan(surf0.T, p=sv, surf=surf0 if a.lev else None) if m.name == (a.march or a.profile)][0]
        surf, sched = surf0.after(mr.first), mr.sched
    else:
        surf = surf0
        cap = lf.damping_cap(g, sv, surf.slices(g.x) if a.lev else None, (0.0,))
        sched = lf.schedule(surf.T[:a.expiries], a.steps, damping_steps=a.damping, min_steps=1, mode=a.mode,
                            damp_dt_max=cap)
    times = am.snapshot_plan(sched).times
    T_end = sum(sg.dt * sg.nsteps for sg in sched)
    n_exp = len(sched) - 2
    sd = math.sqrt(float(surf.w(n_exp, np.array([0.0]))[0]))
    k = a.backward * sd
    steps = a.bsteps or sum(sg.nsteps for sg in sched)
    bs = am.backward_schedule(T_end, surf.T, times, (), steps)
    am.set_exercise(bs, math.exp(k), a.call, am.flat_factors(0.05, 0.01, T_end), scale=am.SCALE)
    bp = fx.make_backward_program(a.profile, sv, bs, surf if a.lev else None, k, a.call, exercise=not a.european,
                                  scale=am.SCALE)
    bo = fx.run_backward(bp, res.snaps)
    words, ranges = pg.program_words(prog)
    nq = sum(qn for _, qn in ranges)
    words2 = pg.backward_words(bp)
    build_dir = os.path.join(LSV, "build")
    os.makedirs(build_dir, exist_ok=True)
    for name, ws in (("en_wr.hex", words), ("en_wr2.hex", words2)):
        with open(os.path.join(build_dir, name), "w") as f:
            for ad, d in ws:
                f.write(f"{(ad << 32) | d:012x}\n")
    with open(os.path.join(build_dir, "en_n.hex"), "w") as f:
        f.write(f"{len(words):08x}\n{nq:08x}\n{len(words2):08x}\n{1:08x}\n")
    cmd = build(a.sim, getattr(a, "fwd_only", False))
    t0 = time.time()
    subprocess.run(cmd, check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    ts = time.time() - t0
    got_p, got_m, st = {}, {}, {}
    with open(os.path.join(build_dir, "en_out.txt")) as f:
        for line in f:
            q = line.split()
            if q[0] == "p":
                got_p[int(q[1])] = int(q[2], 16)
            elif q[0] == "m":
                got_m[int(q[1])] = int(q[2], 16)
            elif q[0] in ("status", "status1", "id"):
                st[q[0]] = int(q[1], 16)
            elif q[0] != "s":
                st[q[0]] = int(q[1])
    want_p = [v for r in res.prices for v in r]
    bad_p = [kq for kq, v in enumerate(want_p) if got_p.get(kq) != v]
    U = np.array([[pg.node_of(got_m.get(2 * (32 * i + j), 0), got_m.get(2 * (32 * i + j) + 1, 0)) for j in range(32)]
                  for i in range(256)], dtype=np.int64)
    bad_u = np.argwhere(U != bo.u)
    status = st.get("status", 0)
    flags_ok = (bool(status & pg.ST_SAT) == bool(bo.sat.total() > 0) and bool(status & pg.ST_BERR) == bool(bo.builder_err)
                and bool(status & pg.ST_DONE) and not status & pg.ST_LEV)
    cyc, want_cyc = st.get("cycles", 0), engine_cycles_backward(bp)
    cyc1, want_cyc1 = st.get("cycles1", 0), engine_cycles(prog)
    for i, j in bad_u[:4]:
        print(f"  node ({i}, {j}): got {U[i, j]} want {bo.u[i, j]}")
    price = bo.price / float(1 << (2 * fx.DF)) / am.SCALE
    nb = sum(sp.hs.nsteps for sp in bp.segs)
    print(f"engine, the forward march with its snapshots ({a.chain}, {a.profile}, {len(prog.segs)} segments): "
          f"{len(want_p) - len(bad_p)}/{len(want_p)} prices; {st.get('nsnap')} snapshots (model {len(res.snaps)}); "
          f"{cyc1} clocks ({'agrees' if cyc1 == want_cyc1 else f'formula {want_cyc1}: DIFFERS'})")
    print(f"engine, then the backward march ({'call' if a.call else 'put'} at z {a.backward:+.2f}, "
          f"{'European' if a.european else 'American'}, {len(bp.segs)} segments, {nb} steps): "
          f"{8192 - len(bad_u)}/8192 nodes of the value equal the model's; price {price:.8f}; status {status:#04x} "
          f"(model sat {int(bo.sat.total() > 0)}, builder err {bo.builder_err}) {'ok' if flags_ok else 'DIFFERS'}; "
          f"{cyc} clocks ({cyc / max(nb, 1):.0f} a step; {'agrees' if cyc == want_cyc else f'formula {want_cyc}: DIFFERS'})"
          f"; id {st.get('id', 0):08x}; simulated in {ts:.0f} s")
    ok = (not bad_p and len(bad_u) == 0 and flags_ok and st.get("nsnap") == len(res.snaps) and cyc == want_cyc
          and cyc1 == want_cyc1 and st.get("steps") == nb and st.get("id") == (pg.ENGINE_ID_FWD if getattr(a, "fwd_only", False) else pg.ENGINE_ID))
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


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
    ap.add_argument("--fwd-only", action="store_true", help="the board-only build's engine (FWD_ONLY: forward "
                    "marches alone, no M2)")
    ap.add_argument("--backward", type=float, default=None,
                    help="z: after the march (with its snapshots) a backward march of an option at z ATM sd, on the "
                         "march's last expiry; every node of the value compared")
    ap.add_argument("--call", action="store_true", help="with --backward: a call (else a put)")
    ap.add_argument("--european", action="store_true", help="with --backward: no exercise")
    ap.add_argument("--bsteps", type=int, default=0, help="with --backward: its steps (0: those of the march)")
    ap.add_argument("--sv", default="", help="kappa,theta,xi,rho,v0: the stochastic part (default: the chain's)")
    a = ap.parse_args()
    if a.backward is not None:
        sys.exit(backward_case(a))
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
        f.write(f"{len(words):08x}\n{nq:08x}\n{0:08x}\n{0:08x}\n")
    cmd = build(a.sim, getattr(a, "fwd_only", False))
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
    ok = (not bad_p and not bad_s and flags_ok and st.get("steps") == nsteps and st.get("id") == (pg.ENGINE_ID_FWD if getattr(a, "fwd_only", False) else pg.ENGINE_ID)
          and cyc == want_cyc)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
