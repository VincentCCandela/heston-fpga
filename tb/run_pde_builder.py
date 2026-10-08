#!/usr/bin/env python3
"""Bit-exact check of rtl/pde/pde_builder.v against model/builder_fixed.py:
every word of every table, for every segment of a schedule.

    python3 tb/run_pde_builder.py --set all
    python3 tb/run_pde_builder.py --set all --grid short    # the fine x grid (rows with their own binary point)
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "model"))

import adi_float as af            # noqa: E402
import builder_fixed as bf        # noqa: E402
import fixed as fx                # noqa: E402
from grid import PROFILE_NAMES, Grid   # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
       "rtl/common/rnd_sat.v", "rtl/common/div3_pipe.v", "rtl/pde/pde_roms.v", "rtl/pde/pde_builder.v",
       "tb/tb_pde_builder.v"]

SETS = {
    "btc-mid": dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20),
    "btc-wild": dict(kappa=6.0, theta=0.80, sigma=3.0, rho=0.15),
    "equity": dict(kappa=1.5, theta=0.04, sigma=0.4, rho=-0.70),
    "upwind": dict(kappa=9.0, theta=0.30, sigma=0.25, rho=-0.50),   # drift-dominated rows
    "mkt-fit": dict(kappa=18.3, theta=0.183, sigma=4.85, rho=-0.12),  # what the real BTC chain calibrates to
    "clamp": dict(kappa=31.0, theta=1.0, sigma=5.6, rho=0.99),      # the corner of the host's parameter box
    # raw register words at the limits of their formats plus a one-year time step: no model would ask for
    # this, the point is that table words, divider quotients and denominators really saturate and the
    # sticky error flag comes up - and that the RTL clamps exactly like the model
    "raw-sat": bf.HostParams(s2=(1 << 26) - 1, kth=(1 << 26) - 1, kap=0, rs=-(1 << 26)),
}
EXTRA_SEGMENTS = {
    "raw-sat": [bf.HostSegment(nsteps=1, hv=True, e=0, mdt=int(0.99 * 2 ** 25), thm=int(0.99 * 2 ** 25)),
                bf.HostSegment(nsteps=1, hv=True, e=1, mdt=(1 << 25) - 1, thm=(1 << 25) - 1)],
}


def sx(v: int, w: int) -> int:
    return v - (1 << w) if v >> (w - 1) else v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="btc-mid", choices=list(SETS) + ["all"])
    ap.add_argument("--full", action="store_true", help="all 12 segments of the default schedule")
    ap.add_argument("--grid", choices=PROFILE_NAMES, default="wide")
    args = ap.parse_args()
    names = list(SETS) if args.set == "all" else [args.set]

    g = Grid.profile(args.grid)
    # the same chain for both grids: on the short grid its long steps drive the
    # x-direction operands into their clamp, which is part of what is checked
    T = np.array([1, 2, 3, 7, 14, 28, 56, 91, 182, 273, 364]) / 365.0
    sched = af.schedule_for(T)
    if not args.full:
        sched = [sched[0], sched[1], sched[6], sched[11]]
    hs = bf.host_schedule(sched)

    out = os.path.join(ROOT, "build", "tv_builder")
    os.makedirs(out, exist_ok=True)
    exe = os.path.join(ROOT, "build", "tb_pde_builder.vvp")
    subprocess.run(["iverilog", "-g2005", "-o", exe, f"-I{ROOT}/rtl/pde/gen"] + [os.path.join(ROOT, s) for s in RTL],
                   check=True, cwd=ROOT)
    all_ok = True
    sat_seen = False
    for name in names:
        hp = SETS[name] if isinstance(SETS[name], bf.HostParams) else bf.HostParams.from_model(**SETS[name])
        hsn = hs + EXTRA_SEGMENTS.get(name, [])
        with open(f"{out}/bplan.txt", "w") as f:
            f.write(f"{hp.s2} {hp.kth} {hp.kap} {hp.rs}\n{len(hsn)}\n")
            for h in hsn:
                f.write(f"{h.e} {h.mdt} {h.thm}\n")
        b = bf.Builder(g)
        b.phase_v(hp)
        ref = [b.segment(h) for h in hsn]

        res = subprocess.run(["vvp", "-n", exe, f"+dir={os.path.relpath(out, ROOT)}", f"+grid={g.index}"], cwd=ROOT,
                             capture_output=True, text=True)
        if "TB_DONE" not in res.stdout:
            print(res.stdout, res.stderr)
            sys.exit("simulation did not finish")
        info = [l for l in res.stdout.splitlines() if "clocks" in l or "err flag" in l]
        rtl_err = int([l for l in info if "err flag" in l][0].split()[-1])

        # phase V store
        TW, CW, KW = fx.TW, fx.CW, fx.KW
        bad = 0
        nwords = 0
        with open(f"{out}/vop.hex") as f:
            rows = [int(l, 16) for l in f if l.strip() and not l.startswith("//")]
        for j, w in enumerate(rows):
            got = (sx((w >> 108) & (2**36 - 1), 36), sx((w >> 72) & (2**36 - 1), 36),
                   sx((w >> 36) & (2**36 - 1), 36), sx(w & (2**36 - 1), 36))
            exp = (b.a2[j], b.c2[j], b.rsvm[j], b.rsvp[j])
            nwords += 4
            if got != exp:
                bad += 1
                if bad <= 3:
                    print(f"  V mismatch row {j}: rtl {got} model {exp}")
        seen = {}
        with open(f"{out}/blog.txt") as f:
            for line in f:
                seg, tab, addr, hexw = line.split()
                seen[(int(seg), tab, int(addr))] = int(hexw, 16)
        for k, t in enumerate(ref):
            exp = {}
            for i in range(g.NX):
                for j in range(g.NV):
                    exp[(k, "X", i * g.NV + j)] = (int(t.P[i, j]), int(t.Q[i, j]), int(t.CP[i, j]))
            for j in range(g.NV):
                exp[(k, "E", j)] = tuple(int(x[j]) for x in (t.vdt, t.Ea, t.Ec, t.Mm, t.Mp))
                exp[(k, "N", j)] = (int(t.N0[j]),)
                for lev in range(t.KC.shape[0]):
                    exp[(k, f"K{lev}", j)] = (int(t.KC[lev, j]), int(t.K1[lev, j]), int(t.K2[lev, j]))
            for key, ev in exp.items():
                w = seen.get(key)
                nwords += len(ev)
                if w is None:
                    bad += 1
                    if bad <= 6:
                        print(f"  missing write {key}")
                    continue
                fw = TW if key[1] == "X" else CW if key[1] == "E" else KW
                gv = tuple(sx((w >> (fw * (len(ev) - 1 - n))) & ((1 << fw) - 1), fw) for n in range(len(ev)))
                if gv != ev:
                    bad += 1
                    if bad <= 6:
                        print(f"  mismatch {key}: rtl {gv} model {ev}")
        extra = [k for k in seen if k[0] >= len(ref)]
        ok = (bad == 0) and (rtl_err == b.err) and not extra
        all_ok &= ok
        if name == "raw-sat":
            sat_seen = bool(b.err) and bool(rtl_err)
        print(f"{name:9s} {args.grid} grid, {len(ref)} segments, {nwords} table words: {'identical' if bad == 0 else str(bad) + ' MISMATCHES'}"
              f"; err flag rtl={rtl_err} model={b.err}; {info[0]}; {info[1]}")
    if args.set == "all" and "raw-sat" in names:
        # the saturation paths must actually have been exercised
        all_ok &= sat_seen
        print(f"saturating set raised the error flag: {'yes' if sat_seen else 'NO'}")
    print("PASS" if all_ok else "FAIL")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
