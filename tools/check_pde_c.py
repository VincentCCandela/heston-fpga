#!/usr/bin/env python3
"""The PDE engine's client in C (sw/lib/pde.c) against the Python one (host/hestonfpga/pde.py) on the bit-accurate
simulator: the same chains and solves through both, every word each writes to the device (in order) and every
price compared.

    python3 -s tools/check_pde_c.py [--n 6]

The chains are random (expiries from hours to two years, strikes across the grid), the solves Heston and Bates,
on both grids, with the mirrored solve for the calls (otm, as the strategy runs it).
"""
import argparse
import os
import random
import struct
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
from hestonfpga import link as lk, pde  # noqa: E402
from hestonfpga.simdev import SimDevice  # noqa: E402

BUILD = os.path.join(ROOT, "build", "sw_host")


def build_c():
    os.makedirs(BUILD, exist_ok=True)
    exe = os.path.join(BUILD, "pde_test")
    srcs = [os.path.join(ROOT, "sw", "host", f) for f in ("pde_test.c", "bus_host.c")] + \
           [os.path.join(ROOT, "sw", "lib", "pde.c")]
    objs = []
    for f in sorted(os.listdir(os.path.join(ROOT, "sw", "lib", "m"))):
        if f.endswith(".c"):
            o = os.path.join(BUILD, f[:-2] + ".o")
            subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-I", os.path.join(ROOT, "sw", "lib", "m"),
                            "-c", os.path.join(ROOT, "sw", "lib", "m", f), "-o", o], check=True)
            objs.append(o)
    subprocess.run(["gcc", "-O2", "-ffp-contract=off", "-fno-fast-math", "-Wall", "-Wextra", "-Wno-unused-parameter",
                    "-I", os.path.join(ROOT, "sw"), "-I", os.path.join(ROOT, "sw", "lib"), "-o", exe] + srcs + objs
                   + ["-lm"], check=True)
    return exe


def ops(data: bytes):
    """The device operations in a byte stream: ('W', addr, word) per word, ('R', addr, n), ('X', mask)."""
    out, i = [], 0
    while i < len(data):
        c = data[i]
        if c == 0x57:
            addr, n = struct.unpack_from("<HH", data, i + 1)
            for k in range(n):
                out.append(("W", (addr + k) & 0xFFFF, struct.unpack_from("<I", data, i + 5 + 4 * k)[0]))
            i += 5 + 4 * n
        elif c == 0x52:
            addr, n = struct.unpack_from("<HH", data, i + 1)
            out.append(("R", addr, n))
            i += 5
        elif c == 0x58:
            out.append(("X", data[i + 1]))
            i += 2
        else:
            i += 1                                      # fillers, '?'
    return out


def case(rng: random.Random, build: str):
    nT = rng.randint(1, 8)
    first = rng.choice([0.4, 2.0, 6.0, 15.0, 40.0]) / 365.0
    T = np.cumsum([first] + [rng.uniform(1.0, 60.0) / 365.0 for _ in range(nT - 1)])
    x, idx = [], []
    for k, t in enumerate(T):
        for _ in range(rng.randint(2, 9)):
            x.append(rng.uniform(-1.0, 1.0) * min(0.7, 2.5 * 0.6 * np.sqrt(t)))
            idx.append(k)
    lam_max = rng.choice([4.0, 12.0]) if build == "bates" else 0.0
    solves = []
    for _ in range(3):
        p = dict(kappa=rng.uniform(0.5, 6.0), theta=rng.uniform(0.04, 0.6), sigma=rng.uniform(0.2, 2.0),
                 rho=rng.uniform(-0.9, 0.3), v0=rng.uniform(0.04, 0.8), lam=0.0, mu_j=0.0, delta=0.1)
        if build == "bates" and rng.random() < 0.7:
            p.update(lam=rng.uniform(0.0, lam_max), mu_j=rng.uniform(-0.15, 0.05), delta=rng.uniform(0.02, 0.2))
        solves.append(p)
    return T, np.array(x), idx, lam_max, solves


def run_python(build, T, x, idx, lam_max, solves):
    rec = []
    L = lk.Link(lk.SimTransport(SimDevice(build=build), record=rec))
    cl = pde.PdeClient(L, grid="auto", total_steps=50, otm=True)
    cl.load_chain(T, x, idx, lam_max=lam_max)
    out = []
    for p in solves:
        try:
            pr, dpr = cl.solve(p["kappa"], p["theta"], p["sigma"], p["rho"], p["v0"], lam=p["lam"], mu_j=p["mu_j"],
                               delta=p["delta"])
            out.append((pr, dpr))
        except (ValueError, OverflowError):
            out.append(None)
    tx = b"".join(d for kind, d in rec if kind == "tx")
    return out, tx


def run_c(exe, build, T, x, idx, lam_max, solves):
    spec = os.path.join(BUILD, "pde_spec.txt")
    with open(spec, "w") as f:
        f.write("grid -1 steps 50 otm 1\n")
        f.write(f"chain {len(T)} " + " ".join(repr(float(t)) for t in T) + f" {len(x)} "
                + " ".join(f"{float(a)!r} {k}" for a, k in zip(x, idx)) + f" lam_max {lam_max!r}\n")
        for p in solves:
            f.write("solve " + " ".join(repr(float(p[k])) for k in ("kappa", "theta", "sigma", "rho", "v0", "lam",
                                                                    "mu_j", "delta")) + "\n")
    log = os.path.join(BUILD, "pde_tx.bin")
    env = dict(os.environ, HESTON_FPGA_ROOT=ROOT, BUS_TX_LOG=log)
    res = subprocess.run([exe, f"sim:{build}", spec], capture_output=True, text=True, env=env, check=True).stdout
    lines = res.splitlines()
    out, i = [], 0
    while i < len(lines) and not lines[i].startswith("solve"):
        i += 1
    for _ in solves:
        head = lines[i].split()
        i += 1
        if head[1] != "0":
            out.append(None)
            continue
        vals = np.array([[float(v) for v in lines[i + n].split()] for n in range(len(x))])
        i += len(x)
        out.append((vals[:, 0], vals[:, 1]))
    return out, open(log, "rb").read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=6, help="random chains per build")
    a = ap.parse_args()
    exe = build_c()
    rng = random.Random(7)
    worst, nsolve, bad = 0.0, 0, 0
    for build in ("heston", "bates"):
        for _ in range(a.n):
            T, x, idx, lam_max, solves = case(rng, build)
            py, tx_py = run_python(build, T, x, idx, lam_max, solves)
            c, tx_c = run_c(exe, build, T, x, idx, lam_max, solves)
            o_py, o_c = ops(tx_py), ops(tx_c)
            same_ops = o_py == o_c
            for a_, b_ in zip(py, c):
                if (a_ is None) != (b_ is None):
                    same_ops = False
                    continue
                if a_ is None:
                    continue
                nsolve += 1
                worst = max(worst, float(np.max(np.abs(a_[0] - b_[0]))), float(np.max(np.abs(a_[1] - b_[1]))) * 1e-3)
            if not same_ops:
                bad += 1
                k = next((j for j, (u, v) in enumerate(zip(o_py, o_c)) if u != v), min(len(o_py), len(o_c)))
                print(f"  {build}: {len(T)} expiries, {len(x)} quotes: the operations differ at {k} of "
                      f"{len(o_py)}/{len(o_c)}: python {o_py[k:k + 3]}, C {o_c[k:k + 3]}")
    ok = bad == 0 and worst < 1e-14
    print(f"[{'ok  ' if ok else 'FAIL'}] the PDE client in C against the Python's on the simulator: {2 * a.n} chains, "
          f"{nsolve} solves; the device operations {'identical' if not bad else f'different in {bad} chains'}; "
          f"prices at most {worst:.1e} apart")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
