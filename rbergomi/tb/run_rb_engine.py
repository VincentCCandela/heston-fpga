#!/usr/bin/env python3
"""Bit-exact check of rbergomi/rtl/rb_engine.v against rbergomi/model/rb_fixed.py.

Builds the engine's words for a parameter set (rb_fixed.make_words), runs
the model, plays the same words into the RTL through its register bus, and
compares
  * every histogram entry of every segment (path counts and sums of 2^X,
    after the running-sum pass), from a dump of the RAM and through bus reads,
  * the final state of every path slot of every lane (X, Yh and all history
    factors of the last batch - this pins down the random number streams,
    the Gaussian and xi^2 - 1 tables, antithetic pairs and the whole datapath),
    and its path statistics (window start, running max and min, Asian sum),
  * the status flags and the cycle counter.

    python3 rbergomi/tb/run_rb_engine.py                       # 2 lanes, 8 factors, M = 16, a BTC-like set
    python3 rbergomi/tb/run_rb_engine.py --set spx --P 3       # three lanes, an SPX-like set out to a year
    python3 rbergomi/tb/run_rb_engine.py --set sat             # parameters that saturate (flags and values)
    python3 rbergomi/tb/run_rb_engine.py --set overrun         # a segment shorter than P steps: the flag
    python3 rbergomi/tb/run_rb_engine.py --set paths           # every statistic, windows, barriers, knock-ins
"""
from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
RB = os.path.dirname(HERE)
ROOT = os.path.dirname(RB)
sys.path.insert(0, os.path.join(RB, "model"))

import rb_fixed as rf                                     # noqa: E402
from kernel import Schedule, make_schedule                # noqa: E402
from rb_float import RbParams                             # noqa: E402

PS = rf.PathSpec

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v",
       "rbergomi/rtl/rb_roms.v", "rbergomi/rtl/rb_lane.v", "rbergomi/rtl/rb_acc.v", "rbergomi/rtl/rb_engine.v",
       "rbergomi/tb/tb_rb_engine.v"]

# parameter sets: (params, expiries in days, schedule options, engine options)
SETS = {
    "btc": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=[0.30, 0.25, 0.20]), [2, 7, 30], {}, {}),
    "spx": (RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=[0.03, 0.04, 0.05]), [7, 91, 365], {}, {}),
    "h05": (RbParams(H=0.5, eta=1.0, rho=-0.5, xi0=0.09), [14, 60], {}, {}),
    "eta0": (RbParams(H=0.1, eta=0.0, rho=0.3, xi0=[0.2, 0.3]), [1, 10], {}, {}),
    "left": (RbParams(H=0.15, eta=1.2, rho=0.2, xi0=0.36), [3, 21], {}, dict(lev=0.0)),
    "one": (RbParams(H=0.05, eta=2.5, rho=-0.95, xi0=0.5), [0.25], {}, {}),
    "many": (RbParams(H=0.12, eta=1.4, rho=-0.6, xi0=0.16),
             [0.5, 1, 2, 3, 5, 7, 10, 14, 21, 30, 45, 60, 91, 120, 182, 365], dict(per_expiry=8), {}),
    # every path into the two end bins (a histogram range far from the paths)
    "clamp": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), [7, 30], {}, dict(hist=[(15, 1.0), (15, -2.0)])),
    # huge variance: Yh, L, g and X saturate, and paths end above 2^8 F_0
    "sat": (RbParams(H=0.45, eta=5.5, rho=-1.0, xi0=40.0), [365, 730], dict(per_expiry=12), {}),
    # register words no parameter set would produce (see raw_words): every saturation, f above 2^8 F_0
    "raw": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), [7, 30], {}, dict(raw=True)),
    # the second segment has fewer steps than there are lanes: the histogram unit is overrun
    "overrun": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), [7, 7.2, 30], dict(min_steps=1, per_expiry=16), {}),
    # path statistics: every key, windows, up and down barriers, knocked paths in histograms 4 .. 7
    "paths": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=[0.3, 0.25, 0.2, 0.22]), [3, 10, 30, 60], {},
              dict(path=[PS("max", up=1.08), PS("min", down=0.9), PS("avg", window=True, up=1.2),
                         PS("fwd", window=True, up=1.15, down=0.85)], ki=True)),
    # knocked paths left out (no ki); a window on the first segment is the batch's own
    "drop": (RbParams(H=0.07, eta=1.9, rho=-0.9, xi0=[0.03, 0.04, 0.05]), [7, 91, 365], {},
             dict(path=[PS("fwd", window=True, up=1.05, down=0.97), PS("avg", down=0.9), PS("max", window=True)])),
    # one step per segment (one lane): every step is a segment's first and last, the words change every
    # M + 3 clocks - the path words must reach the lanes in time (their delay one clock longer fails; up to
    # three clocks shorter is equivalent, as the words hold still for the GAP clocks after a segment)
    "tight": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), [1, 2, 3, 4, 5, 6, 7, 8], dict(per_expiry=1, min_steps=1),
              dict(path=[PS("max", up=1.02), PS("avg", window=True), PS("min", window=True, down=0.99),
                         PS("fwd", up=1.01, down=0.985), PS("avg"), PS("max", window=True, up=1.015),
                         PS("fwd", window=True), PS("min", down=0.97)], ki=True)),
    # register words that drive every clamp, with path statistics: keys saturate (status bit 5)
    "psat": (RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=0.25), [7, 30, 60], {},
             dict(raw=True, ms0=True, path=[PS("min"), PS("max", window=True), PS("avg", window=True)])),
}


def u32(v: int) -> int:
    return v & 0xFFFFFFFF


def sx(v: int, w: int) -> int:
    v &= (1 << w) - 1
    return v - (1 << w) if v >> (w - 1) else v


def read_hex(path: str):
    out = []
    with open(path) as f:
        for line in f:
            line = line.split("//")[0].strip()
            if line and not line.startswith("@"):
                out.append(int(line, 16))
    return out


def raw_words(inp: rf.EngineInput):
    """Words chosen to drive every clamp: V h = 16 per step (B = 4), a compensator 2^-3.9 times too
    small (so X random-walks to both ends of its range and ends above 8 = log2 256), decays of 1 and
    the largest injections (the history factors and Yh saturate)."""
    top = (1 << (rf.CW - 1)) - 1
    for sw in inp.segs:
        sw.d = [1 << rf.DF] * len(sw.d)
        sw.a = [top] * len(sw.a)
        sw.c1 = sw.c2 = top
        sw.mb = (1 << (rf.MBW - 1)) - 1
        sw.cqs = int(3.9 * (1 << rf.YF))
        sw.sh, sw.x0 = 2, -32 << rf.X0F
    inp.B = [4 << rf.YF] * len(inp.B)


def build(cfg: rf.RbConfig):
    srcs = [os.path.join(ROOT, s) for s in RTL]
    inc = os.path.join(RB, "rtl", "gen")
    exe = os.path.join(ROOT, "build", f"tb_rb_p{cfg.P}_f{cfg.NF}_m{cfg.LNM}.vvp")
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    defs = [f"-DRB_TB_P={cfg.P}", f"-DRB_TB_NF={cfg.NF}", f"-DRB_TB_LNM={cfg.LNM}"]
    subprocess.run(["iverilog", "-g2005", "-o", exe, f"-I{inc}"] + defs + srcs, check=True, cwd=ROOT)
    return ["vvp", "-n", exe]


def mode_word(inp: rf.EngineInput) -> int:
    return int(inp.anti) | (int(inp.ki) << 1)


def script(inp: rf.EngineInput, cfg: rf.RbConfig, probe, before: rf.EngineInput = None):
    """The bus session: registers, segments, steps, start, then the reads.  before: another solve to
    run first (whatever it leaves in the engine must not matter)."""
    L = []
    if before is not None:
        L += script(before, cfg, [], None).splitlines()[:-1]          # its words and its start, no reads
        L = [l for l in L if not l.startswith("R ") and not l.startswith("D ")]
    nseg = len(inp.segs)
    L.append(f"W 0001 {nseg:08x}")
    L.append(f"W 0002 {inp.nbatch:08x}")
    L.append(f"W 0003 {u32(inp.seed):08x}")
    L.append(f"W 0004 {mode_word(inp):08x}")
    L.append(f"W 0005 {u32(inp.r1):08x}")
    L.append(f"W 0006 {u32(inp.r3):08x}")
    for s, sw in enumerate(inp.segs):
        base = 0x400 + 64 * s
        words = {0: (sw.sh << 16) | sw.nsteps, 1: sw.x0, 2: sw.c1, 3: sw.c2, 4: sw.mb, 5: sw.cqs,
                 6: sw.path_word, 7: sw.bu, 8: sw.bd}
        for l in range(cfg.NF):
            words[16 + l] = sw.d[l]
            words[32 + l] = sw.a[l]
        for w, v in sorted(words.items()):
            L.append(f"W {base + w:04x} {u32(v):08x}")
    for i, b in enumerate(inp.B):
        L.append(f"W {0x800 + i:04x} {u32(b):08x}")
    L.append("G")
    for a in (0x0000, 0x0007, 0x0008, 0x0009, 0x0001, 0x0002, 0x0005, 0x0006, 0x0004):
        L.append(f"R {a:04x}")
    for e in probe:
        for w in range(3):
            L.append(f"R {0x4000 + 4 * e + w:04x}")
    L.append("D final")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="btc", choices=sorted(SETS))
    ap.add_argument("--P", type=int, default=2)
    ap.add_argument("--nf", type=int, default=8)
    ap.add_argument("--lnm", type=int, default=4)
    ap.add_argument("--nbatch", type=int, default=3)
    ap.add_argument("--anti", type=int, default=1)
    ap.add_argument("--seed", type=lambda x: int(x, 0), default=0x1234ABCD)
    ap.add_argument("--per-expiry", type=int, default=0, help="steps per expiry (default: the set's or 12)")
    ap.add_argument("--twice", action="store_true",
                    help="run another solve first (the 'many' set: 16 segments, other seed and mode)")
    ap.add_argument("--before", default="many", choices=sorted(SETS), help="with --twice: the set run first")
    args = ap.parse_args()

    p, days, sopt, eopt = SETS[args.set]
    eopt = dict(eopt)
    cfg = rf.RbConfig(P=args.P, NF=args.nf, LNM=args.lnm)
    so = dict(per_expiry=12, min_steps=max(cfg.P, 2))
    so.update(sopt)
    if args.per_expiry:
        so["per_expiry"] = args.per_expiry
    sch = make_schedule(np.array(days) / 365.0, **so)
    raw = eopt.pop("raw", False) if eopt else False
    ms0 = eopt.pop("ms0", False) if eopt else False
    inp, plan = rf.make_words(sch, p, cfg, nbatch=args.nbatch, seed=args.seed, anti=bool(args.anti), **eopt)
    if raw:
        raw_words(inp)
    if ms0:
        for sw in inp.segs:
            sw.ms = 0                                   # the Asian key 2^-ms S out of range: saturates
    eng = rf.RbEngine(cfg)
    t0 = time.time()
    ref = eng.run(inp, stats=True)                      # the path statistics' final state as well
    tm = time.time() - t0

    out = os.path.join(ROOT, "build", "tv_rb")
    os.makedirs(out, exist_ok=True)
    rng = np.random.default_rng(args.seed)
    nseg = sch.nseg
    nslot = inp.nslot
    probe = sorted(set(int(x) for x in rng.integers(0, nslot * rf.NB, 24)) | {rf.NB - 1, nslot * rf.NB - 1})
    before = None
    if args.twice:
        pb, db, sb, eb = SETS[args.before]
        sob = dict(per_expiry=8, min_steps=max(cfg.P, 2))
        sob.update(sb)
        eb = {k: v for k, v in eb.items() if k in ("path", "ki", "lev", "hist")}
        before, _ = rf.make_words(make_schedule(np.array(db) / 365.0, **sob), pb, cfg, nbatch=2,
                                  seed=args.seed ^ 0x5A5A5A5A, anti=not bool(args.anti), **eb)
    with open(os.path.join(out, "script.txt"), "w") as f:
        f.write(script(inp, cfg, probe, before))
    run = build(cfg)
    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    if "TB_DONE" not in res.stdout:
        print(res.stdout[-3000:], res.stderr[-3000:])
        sys.exit("simulation did not finish")
    reads = [l.split() for l in open(os.path.join(out, "reads.txt"))]
    rd = {}
    order = []
    for a, v in reads:
        order.append((int(a, 16), int(v, 16)))
    status, cycles, idw, caps = (order[k][1] for k in range(4))
    regs_back = [order[k][1] for k in range(4, 9)]
    hist_reads = order[9:]

    ok = True
    problems = []
    # registers read back
    want_back = [nseg, inp.nbatch, u32(inp.r1), u32(inp.r3), mode_word(inp)]
    if regs_back != want_back:
        problems.append(f"registers read back {regs_back}, wrote {want_back}")
    if idw != 0x52425247:
        problems.append(f"ID {idw:08x}")
    want_caps = (rf.LNSTEP << 28) | (rf.LNSEG << 24) | (rf.LNB << 20) | (cfg.LNM << 16) | (cfg.NF << 8) | cfg.P
    if caps != want_caps:
        problems.append(f"CAPS {caps:08x}, expected {want_caps:08x}")
    # status
    if status != ref.status:
        problems.append(f"STATUS rtl {status:#x}, model {ref.status:#x}")
    cyc_ok = cycles == ref.cycles
    # histogram RAM
    hw = read_hex(os.path.join(out, "final_hist.hex"))
    H = np.array(hw[:nslot * rf.NB], dtype=object)
    cnt_rtl = np.array([int(v) >> rf.S1W for v in H], dtype=np.int64).reshape(nslot, rf.NB)
    s1_rtl = np.array([int(v) & ((1 << rf.S1W) - 1) for v in H], dtype=np.int64).reshape(nslot, rf.NB)
    check_hist = not ref.flags.overrun
    bad_h = 0
    if check_hist:
        bad_h = int(np.count_nonzero(cnt_rtl != ref.cnt) + np.count_nonzero(s1_rtl != ref.s1))
        if bad_h:
            idx = np.argwhere((cnt_rtl != ref.cnt) | (s1_rtl != ref.s1))[:4]
            for s, b in idx:
                problems.append(f"hist[{s}][{b}]: rtl ({cnt_rtl[s, b]}, {s1_rtl[s, b]}) model ({ref.cnt[s, b]}, {ref.s1[s, b]})")
    # bus reads of entries
    bad_b = 0
    for n, e in enumerate(probe):
        c, lo, hi = (hist_reads[3 * n + w][1] for w in range(3))
        if c != cnt_rtl.reshape(-1)[e] or (lo | (hi << 32)) != s1_rtl.reshape(-1)[e]:
            bad_b += 1
    # lane states and path statistics
    bad_s = bad_p = 0
    st = ref.state
    for lane in range(cfg.P):
        words = read_hex(os.path.join(out, f"final_lane{lane}.hex"))
        pwords = read_hex(os.path.join(out, f"final_pst{lane}.hex"))
        for m in range(cfg.M):
            w = words[m]
            X = sx(w, rf.XW)
            Y = sx(w >> rf.XW, rf.YW)
            G = [sx(w >> (rf.XW + rf.YW + rf.GW * l), rf.GW) for l in range(cfg.NF)]
            if X != st["X"][lane, m] or Y != st["Y"][lane, m] or G != list(st["G"][lane, m]):
                bad_s += 1
                if bad_s <= 3:
                    problems.append(f"lane {lane} slot {m}: rtl X {X} Y {Y} G0 {G[0]}, "
                                    f"model X {st['X'][lane, m]} Y {st['Y'][lane, m]} G0 {st['G'][lane, m][0]}")
            w = pwords[m]                                   # {St, S, Xw, Mn, Mx}
            got = (sx(w, rf.XW), sx(w >> rf.XW, rf.XW), sx(w >> (2 * rf.XW), rf.XW),
                   (w >> (3 * rf.XW)) & ((1 << rf.SSW) - 1), (w >> (3 * rf.XW + rf.SSW)) & 1)
            want = (st["Mx"][lane, m], st["Mn"][lane, m], st["Xw"][lane, m], st["S"][lane, m], int(st["St"][lane, m]))
            if tuple(int(v) for v in got) != tuple(int(v) for v in want):
                bad_p += 1
                if bad_p <= 3:
                    problems.append(f"lane {lane} slot {m}: rtl (Mx, Mn, Xw, S, St) {got}, model {want}")
    ok = (not problems) and bad_h == 0 and bad_b == 0 and bad_s == 0 and bad_p == 0 and cyc_ok
    if args.set == "overrun":
        ok = ok and ref.flags.overrun > 0
    if args.set == "sat":
        ok = ok and (status & 0x04) == 0x04
    if args.set == "raw":
        ok = ok and (status & 0x14) == 0x14 and ref.flags.y > 0 and ref.flags.x > 0
    if args.set == "psat":
        ok = ok and (status & 0x20) == 0x20 and ref.flags.p > 0
    if args.set in ("paths", "drop", "tight"):
        knocked = int(sum(ref.cnt[nseg + s, -1] for s in range(nseg))) if inp.ki else \
            int(nseg * inp.nbatch * cfg.batch - ref.cnt[:nseg, -1].sum())
        ok = ok and knocked > 0                         # the barriers were reached: the routing was exercised
    npaths = inp.nbatch * cfg.batch
    keys = ", ".join(f"{rf.KEYS[sw.key]}{'+win' if sw.win else ''}{'+up' if sw.up else ''}{'+dn' if sw.dn else ''}"
                     for sw in inp.segs)
    print((f"after another solve ({args.before}): " if args.twice else "") + f"set {args.set}: {cfg.P} lanes, {cfg.NF} factors, M = {cfg.M}, {inp.nbatch} batches = {npaths} paths"
          f"{' (antithetic)' if inp.anti else ''}; {nseg} segments, {sch.nstep} steps {list(sch.nsteps)}")
    if any(sw.tracks for sw in inp.segs):
        print(f"  path statistics : {keys}; knocked paths {'in histograms ' + str(nseg) + '..' + str(nslot - 1) if inp.ki else 'left out'}")
    print(f"  status          : rtl {status:#04x}, model {ref.status:#04x}  (flags: y {ref.flags.y}, x {ref.flags.x}, "
          f"f {ref.flags.f}, overrun {ref.flags.overrun}, path {ref.flags.p})")
    if check_hist:
        print(f"  histograms      : {'identical' if bad_h == 0 else str(bad_h) + ' words differ'} "
              f"({2 * nslot * rf.NB} words; {len(probe)} entries also read over the bus: "
              f"{'identical' if bad_b == 0 else str(bad_b) + ' differ'})")
    else:
        print(f"  histograms      : not compared (overrun: the contents are undefined by design)")
    print(f"  path states     : {'identical' if bad_s == 0 else str(bad_s) + ' slots differ'} "
          f"({cfg.P * cfg.M} slots x {2 + cfg.NF} words); path statistics "
          f"{'identical' if bad_p == 0 else str(bad_p) + ' slots differ'} (Mx, Mn, Xw, S, St)")
    print(f"  cycle counter   : rtl {cycles}, model {ref.cycles}  {'(equal)' if cyc_ok else 'MISMATCH'}")
    if not ref.flags.overrun and not raw and not any(sw.tracks for sw in inp.segs):
        print(f"  E[F_T/F_0] - 1  : " + ", ".join(f"{rf.mean_forward(ref, s) - 1:+.1e}" for s in range(nseg)))
    for pr in problems[:8]:
        print("  " + pr)
    print(f"  model {tm:.1f}s, simulator {el:.1f}s (iverilog)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
