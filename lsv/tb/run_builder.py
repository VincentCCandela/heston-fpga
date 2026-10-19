#!/usr/bin/env python3
"""lsv/rtl/lsv_builder.v against the integer model's builder (lsv_builder.Builder), bit for bit.

    python3 lsv/tb/run_builder.py

Cases: the Heston parts of the three surfaces (mixing fraction 1 and 0.5) with the segments of both marches
of their chains, stiff parameter sets with long steps, one of which clamps table words (the err flag).  Every
table word (the stencil's, the x solve's s, the v solve's al, be, N0, KC, K1, K2) and the err flag after
phase V and after every segment must equal the model's.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lsv_builder as bl  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def segments_of(surf, p: lf.SvParams):
    """Every segment of the chain's marches (lf.plan), as the host sends them."""
    out = []
    for mc in lf.plan(surf.T, p=p, surf=surf):
        for seg in mc.sched:
            out.append(bl.HostSegment.from_float(seg.dt, seg.theta, seg.nsteps, seg.mode == "hv"))
    return out


def run_case(name: str, p: lf.SvParams, segs, simv: str, bwd=None) -> bool:
    """bwd: per segment, the backward march's tables (the node system's v solve) instead of the forward's."""
    g = lf.make_grid("coarse")
    hp = bl.HostParams.from_model(p)
    b = bl.Builder(g)
    b.phase_v(hp)
    bwd = [False] * len(segs) if bwd is None else list(bwd)
    want_err = [b.err]
    want = []
    for hs, bk in zip(segs, bwd):
        want.append(b.segment(hs, backward=bk))
        want_err.append(b.err)
    build = os.path.join(LSV, "build")
    with open(os.path.join(build, "bd_par.hex"), "w") as f:
        for v in (hp.s2, hp.kth, hp.kap, hp.rx):
            f.write(f"{tw(v, 27):07x}\n")
    with open(os.path.join(build, "bd_seg.hex"), "w") as f:
        for hs, bk in zip(segs, bwd):
            f.write(f"{(int(bk) << 63) | (hs.e << 54) | (tw(hs.mdt, 27) << 27) | tw(hs.thm, 27):016x}\n")
    with open(os.path.join(build, "bd_n.hex"), "w") as f:
        f.write(f"{len(segs):08x}\n")
    subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
    got = {}
    got_err, cycles = {}, {}
    with open(os.path.join(build, "bd_out.txt")) as f:
        for line in f:
            q = line.split()
            if q[0] == "err":
                got_err[int(q[1])] = int(q[2])
                cycles[int(q[1])] = int(q[3])
            elif q[0] == "vt":
                got[("vt", int(q[1]), int(q[2]), int(q[3]))] = int(q[4], 16)
            else:
                got[(q[0], int(q[1]), int(q[2]))] = int(q[3], 16)
    bad = 0
    nwords = 0

    def chk(key, w):
        nonlocal bad, nwords
        nwords += 1
        if got.get(key) != w:
            if bad < 5:
                print(f"  {name}: {key} got {got.get(key, 0):x} want {w:x}")
            bad += 1

    for s, t in enumerate(want):
        for j in range(g.NV):
            chk(("ct", s, j), (lfw(t.vdt[0][j], t.vdt[1][j]) << 108) | (tw(t.Ec[j], 27) << 81) | (tw(t.Ea[j], 27) << 54)
                | (tw(t.Kp[j], 27) << 27) | tw(t.Km[j], 27))
            chk(("st", s, j), lfw(t.s[0][j], t.s[1][j]))
            chk(("vt", s, 0, j), (lfw(t.al[0][j], t.al[1][j]) << 37) | lfw(t.be[0][j], t.be[1][j]))
            chk(("vt", s, 1, j), tw(t.N0[j], 27))
            for lev in range(5):
                chk(("vt", s, 2 + lev, j), (tw(t.KC[lev, j], 27) << 54) | (tw(t.K1[lev, j], 27) << 27)
                    | tw(t.K2[lev, j], 27))
    nexp = len(want) * g.NV * 9
    extra = len(got) - nexp
    err_ok = all(got_err.get(s - 1) == want_err[s] for s in range(len(want_err)))
    seg_cyc = [cycles[s] for s in range(len(want))]
    print(f"{name}: {len(want)} segments, {nwords - bad}/{nwords} table words equal the model's"
          f"{'' if extra == 0 else f', {extra} unexpected writes'}; err flags {'equal' if err_ok else 'DIFFER'} "
          f"(model {want_err[0]} after V, {want_err[-1]} at the end); clocks: V {cycles[-1]}, a segment "
          f"{min(seg_cyc)}..{max(seg_cyc)}")
    if not err_ok:
        print("  err got", [got_err.get(s - 1) for s in range(len(want_err))], "want", want_err)
    return bad == 0 and extra == 0 and err_ok


def main():
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    src = [os.path.join(ROOT, "rtl", "common", n) for n in ("mul_pipe.v", "ram_sdp.v")]
    src += [os.path.join(LSV, "rtl", n) for n in ("lf_units.v", "lsv_roms.v", "lsv_builder.v")]
    simv = os.path.join(build, "tb_builder.vvp")
    subprocess.run(["iverilog", "-g2012", "-Wall", "-Wno-timescale", "-I", os.path.join(LSV, "rtl", "gen"),
                    "-o", simv, *src, os.path.join(HERE, "tb_builder.v")], check=True, cwd=LSV)
    ok = True
    for fname, sv in lf.SURFACES.items():
        path = os.path.join(LSV, "data", fname)
        if not os.path.exists(path):
            continue
        surf = smiles.load(path)
        segs = segments_of(surf, sv)
        tag = fname.replace("surface_", "").replace(".json", "")
        ok &= run_case(f"{tag} eta 1", sv, segs, simv)
        ok &= run_case(f"{tag} eta 0.5", replace(sv, xi=0.5 * sv.xi), segs[:8], simv)
        ok &= run_case(f"{tag} backward, alternating", sv, segs[:12], simv, bwd=[k % 2 == 0 for k in range(12)])
    # stiff: large xi, kappa, long steps (clamped table words); both block exponents' extremes
    stiff = lf.SvParams(kappa=20.0, theta=1.5, xi=5.5, rho=-0.9, v0=0.5)
    th = lf.THETA_HV
    segs = [bl.HostSegment.from_float(dt, th, 1, True) for dt in (0.9, 0.3, 0.05, 1e-3, 2e-5)]
    segs.append(bl.HostSegment.from_float(0.4, 1.0, 1, False))
    ok &= run_case("stiff", stiff, segs, simv)
    big = lf.SvParams(kappa=5.0, theta=1.0, xi=5.6, rho=-0.99, v0=0.5)      # a year-long step clamps words
    ok &= run_case("clamped", big, [bl.HostSegment.from_float(dt, th, 1, True) for dt in (1e-3, 0.9, 1e-5)], simv)
    pos = lf.SvParams(kappa=0.5, theta=0.04, xi=0.3, rho=0.7, v0=0.04)
    ok &= run_case("calm, rho > 0", pos, [bl.HostSegment.from_float(dt, th, 1, True) for dt in (0.5, 0.01, 3e-5)], simv)
    ok &= run_case("stiff, backward", stiff, segs, simv, bwd=[True] * len(segs))
    spy = lf.SvParams(kappa=4.0, theta=0.4, xi=2.85, rho=-0.3, v0=0.2)     # SPY's, with the variance scaled by 10
    ok &= run_case("SPY scaled, backward", spy, [bl.HostSegment.from_float(dt, th, 1, True) for dt in
                                                 (0.2, 0.01, 1e-4, 4e-6)], simv, bwd=[True] * 4)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
