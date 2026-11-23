#!/usr/bin/env python3
"""A rough Bergomi solve's words in C (sw/lib/rb.c) against the Python's (rbergomi/model/kernel.py
make_schedule, rbergomi/model/rb_fixed.py make_words, rbergomi/host/rbfpga/client.py plan_hist, engine_words).
The board fits the kernel's exponentials on fewer samples (sw/lib/rb.h), so the Python is given the C's
exponentials: every other word - the schedule, the histogram plan, the near field, the decays and injections, the
variance recursion's compensator per step, the correlation and leverage words - must be the same.  Also prints the
C's kernel fit against the Python's own (their worst relative errors).

    python3 -s tools/check_rb_c.py
"""
import math
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in ("host", os.path.join("rbergomi", "model"), os.path.join("rbergomi", "host")):
    sys.path.insert(0, os.path.join(ROOT, p))
import kernel as kn  # noqa: E402
import rb_fixed as rf  # noqa: E402
import rb_float as rfl  # noqa: E402
from rbfpga import client as rcl  # noqa: E402

BUILD = os.path.join(ROOT, "build", "sw_host")
LN2 = math.log(2.0)


def build_solve():
    exe = os.path.join(BUILD, "test_rb_solve")
    m = [os.path.join(ROOT, "sw", "lib", "m", f) for f in sorted(os.listdir(os.path.join(ROOT, "sw", "lib", "m")))
         if f.endswith(".c")]
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-Wall", "-Wextra", "-Wno-unused-parameter",
                    "-Wno-sign-compare", "-I", os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"), "-I",
                    os.path.join(ROOT, "sw", "lib", "m"), "-o", exe, os.path.join(ROOT, "sw", "host", "test_rb_solve.c"),
                    os.path.join(ROOT, "sw", "lib", "rb.c"), os.path.join(ROOT, "sw", "lib", "black.c"),
                    os.path.join(ROOT, "sw", "host", "bus_host.c")] + m + ["-lm"], check=True)
    return exe


def solve_check(cfg, T, xi0, H, eta, rho, quotes, npaths, seed):
    """The same solve by the C (sw/host/test_rb_solve.c) and by the Python client, each on the bit-accurate
    simulator, the Python given the C's exponentials: the prices the same to the implied vols' inversion."""
    exe = build_solve()
    lines = [f"CFG {cfg.P} {cfg.NF} {cfg.LNM}", f"P {H.hex()} {eta.hex()} {rho.hex()}"]
    lines += [f"E {float(t).hex()} {float(x).hex()}" for t, x in zip(T, xi0)]
    lines += [f"Q {s} {float(k).hex()} {int(c)}" for s, k, c in quotes]
    lines.append(f"RUN 32 {npaths} {seed}")
    out = subprocess.run([exe, "sim:rb"], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True,
                         env=dict(os.environ, HESTON_FPGA_ROOT=ROOT)).stdout
    px, lam, w = [], None, None
    for ln in out.splitlines():
        f = ln.split()
        if f[0] == "RC":
            rc = int(f[1])
        elif f[0] == "SOE":
            nf = int(f[1])
            v = [float.fromhex(x) for x in f[3:]]
            lam, w = np.array(v[0::2][:nf]), np.array(v[1::2][:nf])
        elif f[0] == "PX":
            px.append((float.fromhex(f[1]), float.fromhex(f[2])))
    from rbfpga import session
    L, info = session.connect("sim")
    cl = rcl.RbClient(L, info)
    sch = kn.make_schedule(T, per_expiry=32, min_steps=max(cfg.P, 4))
    k = np.array([q[1] for q in quotes]); sg = np.array([q[0] for q in quotes]); cs = np.array([q[2] for q in quotes])
    hist = rcl.plan_hist(sch, np.array(xi0), k, sg)
    hmin = float(sch.h.min())
    tau_max, tau_min = float(sch.expiries[-1]), hmin
    soe = kn.Soe(H=H, lam=lam, w=w, tau_min=tau_min if tau_min < tau_max else 0.5 * tau_max, tau_max=tau_max,
                 max_rel_err=0.0)
    orig = rf.scheme_coefs
    rf.scheme_coefs = lambda s_, h_, nf_, soe_=None, lg=0.0: orig(s_, h_, nf_, soe=soe, lg=lg)
    try:
        res = cl.solve(sch, rfl.RbParams(H=H, eta=eta, rho=rho, xi0=np.array(xi0, dtype=float)), npaths, k=k, seg=sg,
                       call=cs, seed=seed, anti=True, lev=1.0, hist=hist)
    finally:
        rf.scheme_coefs = orig
    dp = max(abs(a - b * math.exp(kk)) for (a, _), b, kk in zip(px, res.price, k))   # the client's: per unit of K
    div = [abs(a - b) for (_, a), b in zip(px, res.iv) if math.isfinite(a) and math.isfinite(b)]
    ok = rc == 0 and dp < 1e-7 and max(div) < 1e-6
    print(f"[{'ok  ' if ok else 'FAIL'}] a solve of {len(quotes)} quotes on the simulator, the C's against the Python "
          f"client's: prices to {dp:.1e} (units of the forward), vols to {max(div):.1e}; the C's status {rc}")
    return ok


def build():
    exe = os.path.join(BUILD, "test_rb")
    os.makedirs(BUILD, exist_ok=True)
    m = [os.path.join(ROOT, "sw", "lib", "m", f) for f in sorted(os.listdir(os.path.join(ROOT, "sw", "lib", "m")))
         if f.endswith(".c")]
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-Wall", "-Wextra", "-Wno-unused-parameter",
                    "-Wno-sign-compare", "-I", os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"), "-I",
                    os.path.join(ROOT, "sw", "lib", "m"), "-o", exe, os.path.join(ROOT, "sw", "host", "test_rb.c"),
                    os.path.join(ROOT, "sw", "lib", "rb.c"), os.path.join(ROOT, "sw", "lib", "black.c")] + m + ["-lm"],
                   check=True)
    return exe


def run_c(exe, cfg, T, xi0, H, eta, rho, quotes, npaths, seed):
    lines = [f"CFG {cfg.P} {cfg.NF} {cfg.LNM}", f"P {H.hex()} {eta.hex()} {rho.hex()}"]
    lines += [f"E {float(t).hex()} {float(x).hex()}" for t, x in zip(T, xi0)]
    lines += [f"Q {s} {float(k).hex()} {int(c)}" for s, k, c in quotes]
    lines.append(f"RUN 32 {npaths} {seed}")
    out = subprocess.run([exe], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout
    res = dict(hist=[], words={})
    for ln in out.splitlines():
        f = ln.split()
        if f[0] == "SCHED":
            res["nsteps"] = [int(v) for v in f[1:]]
        elif f[0] == "HIST":
            res["hist"].append((int(f[1]), float.fromhex(f[2])))
        elif f[0] == "RC":
            res["rc"] = int(f[1])
        elif f[0] == "SOE":
            nf = int(f[1])
            res["soe_err"] = float.fromhex(f[2])
            v = [float.fromhex(x) for x in f[3:]]
            res["lam"], res["w"] = np.array(v[0::2][:nf]), np.array(v[1::2][:nf])
        elif f[0] == "W":
            res["words"][int(f[1])] = int(f[2])
    return res


def python_words(cfg, T, xi0, H, eta, rho, hist, lam, w, npaths, seed):
    sch = kn.make_schedule(T, per_expiry=32, min_steps=max(cfg.P, 4))
    hmin = float(sch.h.min())
    tau_max, tau_min = float(sch.expiries[-1]), hmin
    if tau_min >= tau_max:
        tau_min = 0.5 * tau_max
    soe = kn.Soe(H=H, lam=lam, w=w, tau_min=tau_min, tau_max=tau_max, max_rel_err=0.0)
    orig = rf.scheme_coefs
    rf.scheme_coefs = lambda s, h, nf, soe_=None, lg=0.0: orig(s, h, nf, soe=soe, lg=lg)
    try:
        p = rfl.RbParams(H=H, eta=eta, rho=rho, xi0=np.array(xi0, dtype=float))
        nbatch = max(1, -(-npaths // cfg.batch))
        inp, plan = rf.make_words(sch, p, cfg, nbatch=nbatch, seed=seed, anti=True, hist=hist, lev=1.0)
    finally:
        rf.scheme_coefs = orig
    u = lambda v: int(v) & 0xFFFFFFFF
    words = {}
    for i, v in enumerate([len(inp.segs), inp.nbatch, inp.seed, int(inp.anti) | (int(inp.ki) << 1), u(inp.r1),
                           u(inp.r3)]):
        words[0x0001 + i] = v
    for s_, sw in enumerate(inp.segs):
        base = 0x400 + 64 * s_
        for i, v in enumerate(((sw.sh << 16) | sw.nsteps, sw.x0, sw.c1, sw.c2, sw.mb, sw.cqs, sw.path_word, sw.bu,
                               sw.bd)):
            words[base + i] = u(v)
        for i, v in enumerate(sw.d):
            words[base + 16 + i] = u(v)
        for i, v in enumerate(sw.a):
            words[base + 32 + i] = u(v)
    for i, v in enumerate(inp.B):
        words[0x800 + i] = u(v)
    return sch, words, (tau_min, tau_max)


def main():
    exe = build()
    cfg = rf.RbConfig(P=6, NF=8, LNM=5)
    cases = [
        ("an equity's: 10 expiries, 7 days to 8 months", [7, 14, 21, 28, 35, 42, 63, 91, 154, 244],
         [0.9, 0.8, 0.75, 0.7, 0.7, 0.65, 0.6, 0.55, 0.5, 0.45], 0.1, 1.5, -0.6),
        ("a short chain: 3 expiries, 1 to 9 days", [1, 3, 9], [0.4, 0.35, 0.3], 0.05, 2.5, -0.8),
        ("smooth: H 0.4", [14, 30, 60, 120], [0.09, 0.08, 0.08, 0.07], 0.4, 1.0, -0.3),
    ]
    ok_all = True
    for name, days, xi0, H, eta, rho in cases:
        T = [d / 365.0 for d in days]
        quotes = []
        for s, (t, x) in enumerate(zip(T, xi0)):
            sd = math.sqrt(x * t)
            for z in (-2.5, -1.5, -0.7, -0.2, 0.2, 0.7, 1.5, 2.5):
                quotes.append((s, z * sd, z > 0))
        npaths, seed = 1 << 14, 0x5EED1234
        c = run_c(exe, cfg, T, xi0, H, eta, rho, quotes, npaths, seed)
        sch_py = kn.make_schedule(T, per_expiry=32, min_steps=max(cfg.P, 4))
        hist_py = rcl.plan_hist(sch_py, np.array(xi0), np.array([q[1] for q in quotes]),
                                np.array([q[0] for q in quotes]))
        bad = []
        if c["nsteps"] != list(sch_py.nsteps):
            bad.append(f"steps {c['nsteps']} against {list(sch_py.nsteps)}")
        if [(int(a), float(b)) for a, b in hist_py] != c["hist"]:
            bad.append(f"histogram plans differ: {c['hist'][:3]} against {hist_py[:3]}")
        if c.get("rc") != 0:
            bad.append(f"the C's solve returned {c.get('rc')}")
        sch, words, (tmin, tmax) = python_words(cfg, T, xi0, H, eta, rho, c["hist"], c["lam"], c["w"], npaths, seed)
        cw = {a: v for a, v in c["words"].items() if a != 0x0000}
        missing = sorted(set(words) - set(cw))
        extra = sorted(set(cw) - set(words))
        differ = [(a, words[a], cw[a]) for a in sorted(set(words) & set(cw)) if words[a] != cw[a]]
        if missing or extra or differ:
            bad.append(f"{len(missing)} words only the Python's, {len(extra)} only C's, {len(differ)} different, "
                       f"e.g. {[(hex(a), x, y) for a, x, y in differ[:3]]}")
        py_soe = kn.soe_fit(H, tmin, tmax, cfg.NF)
        ok = not bad
        ok_all &= ok
        print(f"[{'ok  ' if ok else 'FAIL'}] {name}: {len(words)} words the same (the kernel's 8 exponentials: worst "
              f"relative error {c['soe_err']:.1e} on the board's fit, {py_soe.max_rel_err:.1e} on the computer's)"
              + ("" if ok else ":\n         " + "\n         ".join(bad)))
        if name.startswith("an equity"):
            ok_all &= solve_check(cfg, T, xi0, H, eta, rho, quotes, npaths, seed)
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
