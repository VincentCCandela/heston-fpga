#!/usr/bin/env python3
"""The LSV marches in C (sw/lib/lsv.c) against the Python's (lsv/model/lsv_float.py plan and schedule,
lsv_fixed.py make_program, lsv/host/lsvfpga/calib.py heston_program, program.py program_words): on recorded chains'
desk surfaces, their raw SVI smiles without the correction (the board's surface has none), every march of the
plan and the fit's march, segment for segment and word for word.

    python3 -s tools/check_lsv_c.py
"""
import glob
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in ("host", os.path.join("lsv", "host"), os.path.join("lsv", "model"), "tools"):
    sys.path.insert(0, os.path.join(ROOT, p))
from hestonfpga import equity as eq  # noqa: E402
from lsvfpga import calib  # noqa: E402
from lsvfpga import program as pg  # noqa: E402
from lsvfpga.chain import quotes_of  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402

CHAINS = os.path.expanduser("~/lsv_runs/equities")
BUILD = os.path.join(ROOT, "build", "sw_host")
QPE = 36                                   # quotes per expiry in a case (13 expiries: 468 of the 512 a march holds)


class SviSmile(smiles.Smile):
    """A raw SVI smile with no correction (what sw/lib/lsv.c sends: lfp.smile_words with no pieces)."""

    def __post_init__(self):
        self.svi = np.asarray(self.svi, dtype=float)
        self.knots = np.zeros(0)
        self.coef = np.zeros(0)

    def w_derivs(self, k):
        k = np.atleast_1d(np.asarray(k, dtype=float))
        return smiles._rawsvi(*self.svi, k)

    def pieces(self, lo, hi):
        return np.zeros((0, 5))


def build():
    exe = os.path.join(BUILD, "test_lsv")
    os.makedirs(BUILD, exist_ok=True)
    m = sorted(glob.glob(os.path.join(ROOT, "sw", "lib", "m", "*.c")))
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-Wall", "-Wextra", "-Wno-unused-parameter",
                    "-Wno-sign-compare", "-I", os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"),
                    "-I", os.path.join(ROOT, "sw", "lib", "m"), "-o", exe,
                    os.path.join(ROOT, "sw", "host", "test_lsv.c"), os.path.join(ROOT, "sw", "lib", "lsv.c")] + m
                   + ["-lm"], check=True)
    return exe


def surface_of(path):
    """The recorded chain's desk surface (as the Python's strategy builds it), its smiles' SVI alone."""
    import export_surface
    ch = eq.read_chain(path)
    cr = eq.Carry.fit(ch, eq.RateCurve.flat(0.04), [])
    rows, _ = eq.european_rows(ch, cr, eq.select_expiries(ch))
    surf = export_surface.from_rows(rows, ch.now, "check", verbose=False)
    sm = [SviSmile(T=s.T, forward=s.forward, svi=s.svi, knots=[], coef=[], expiry=s.expiry) for s in surf.smiles]
    return smiles.Surface(now=surf.now, smiles=sm, quotes=surf.quotes, source="check")


def python_marches(surf, sv, ks, cs, scale):
    out = []
    for mr in lf.plan(surf.T, p=sv, surf=surf, fine_steps=300, cut_days=1000.0):
        g = lf.make_grid(mr.profile)
        quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[n], cs[n])] for n in mr.expiries]
        prog = fx.march_program(mr, sv, surf, quotes)
        out.append((mr.name, mr.profile, mr.first, list(mr.expiries), mr.sched, dict(pg.program_words(prog)[0])))
    T = surf.T
    idx = [n for n in range(len(T)) if T[n] * 365.0 >= calib.FIT_DAYS]
    prog = calib.heston_program(surf, sv, idx, ks, cs, calib.FIT_STEPS, scale)
    f0 = int(np.sum(T * 365.0 < lf.SHORT_DAYS))
    steps = max(calib.FIT_STEPS, max(idx) + 1 - f0 + lf.DAMPING)
    sched = lf.schedule(T[f0:max(idx) + 1], steps, min_steps=1,
                        damp_dt_max=lf.damping_cap(lf.make_grid("coarse"), sv, None))
    out.append(("fit", "coarse", f0, idx, sched, dict(pg.program_words(prog)[0])))
    return out, idx


def c_marches(exe, surf, sv, ks, cs, idx, scale):
    lines = [f"SV {sv.kappa.hex()} {sv.theta.hex()} {sv.xi.hex()} {sv.rho.hex()} {sv.v0.hex()}",
             f"LAM {(1.0 / scale).hex()}", f"STEPS 300 200 {float(1000.0).hex()} {calib.FIT_STEPS}"]
    for s in surf.smiles:
        lines.append("E " + " ".join(float(v).hex() for v in [s.T] + list(s.svi)))
    for n in range(len(surf.T)):
        for k, c in zip(ks[n], cs[n]):
            lines.append(f"Q {n} {float(k).hex()} {int(c)}")
    lines.append("FIT " + " ".join(str(v) for v in [len(idx)] + idx))
    out = subprocess.run([exe], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout
    marches, cur = [], None
    for ln in out.splitlines():
        f = ln.split()
        if f[0] == "MARCH":
            cur = dict(name=f[1], rc=int(f[2]), profile=lf.PROFILE_NAMES[int(f[3])], first=int(f[4]),
                       exps=[int(v) for v in f[7:]], segs=[], words={})
        elif f[0] == "SEG":
            cur["segs"].append((float.fromhex(f[1]), int(f[2]), int(f[3]), float.fromhex(f[4])))
        elif f[0] == "W":
            cur["words"][int(f[1])] = int(f[2])
        elif f[0] == "END":
            cur["words"].pop(0, None)                    # CTRL: the start, which program_words leaves out
            marches.append(cur)
    return marches


def main():
    exe = build()
    ok_all = True
    names = ("SOFI", "AMC", "F", "PFE", "INTC", "T")
    for sym in names:
        paths = sorted(glob.glob(os.path.join(CHAINS, f"cboe_{sym.lower()}_options_*.csv")))
        if not paths:
            continue
        surf = surface_of(paths[-1])
        scale = calib.variance_scale(surf)
        sv = lf.SvParams(**calib.EQUITY_START)
        k_all, c_all, _, _ = quotes_of(surf)
        ks = [k[:QPE] for k in k_all]
        cs = [c[:QPE] for c in c_all]
        py, idx = python_marches(surf, sv, ks, cs, scale)
        cm = c_marches(exe, surf, sv, ks, cs, idx, scale)
        bad = []
        if len(py) != len(cm):
            bad.append(f"{len(py)} marches in the Python, {len(cm)} in C")
        nwords = 0
        for (name, prof, first, exps, sched, words), c in zip(py, cm):
            if c["rc"] != 0:
                bad.append(f"{name}: C's run returned {c['rc']}")
            if (prof, first, exps) != (c["profile"], c["first"], c["exps"]):
                bad.append(f"{name}: {prof} from {first} pricing {exps} in the Python, {c['profile']} from "
                           f"{c['first']} pricing {c['exps']} in C")
            ps = [(sg.dt, sg.nsteps, int(sg.mode == "hv"), sg.theta) for sg in sched]
            if ps != c["segs"]:
                diff = [(i, a, b) for i, (a, b) in enumerate(zip(ps, c["segs"])) if a != b][:2]
                bad.append(f"{name}: segments differ ({len(ps)} against {len(c['segs'])}), e.g. {diff}")
            missing = sorted(set(words) - set(c["words"]))
            extra = sorted(set(c["words"]) - set(words))
            differ = [(a, words[a], c["words"][a]) for a in sorted(set(words) & set(c["words"]))
                      if words[a] != c["words"][a]]
            nwords += len(words)
            if missing or extra or differ:
                bad.append(f"{name}: {len(missing)} words only the Python's (e.g. {[hex(a) for a in missing[:4]]}), "
                           f"{len(extra)} only C's (e.g. {[hex(a) for a in extra[:4]]}), {len(differ)} different "
                           f"(e.g. {[(hex(a), hex(x), hex(y)) for a, x, y in differ[:3]]})")
        ok = not bad
        ok_all &= ok
        print(f"[{'ok  ' if ok else 'FAIL'}] {sym:5s} {len(surf.T)} expiries: {len(py)} marches (the plan's "
              f"{', '.join(m[0] for m in py[:-1])} and the fit's), {nwords} words"
              + ("" if ok else ":\n         " + "\n         ".join(bad[:6])))
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
