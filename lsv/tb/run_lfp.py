#!/usr/bin/env python3
"""lsv/rtl/lsv_lfp.v against the model (lsv_fixed.dupire, Leverage.combine and unit; lsv/model/lfp.py's
programs), bit for bit: every store of every program, the flag and the clock count.

    python3 lsv/tb/run_lfp.py

Jobs on both grids: the Dupire program at several points of several intervals (the first interval's lower slices
are zero), the combiner without and with the trend (and its snapshot store, Em), once with sigma^2 that drives the
leverage to its bounds in rows with mass (the flag), the backward march's combiner (E between two snapshots) and
exercise value (PAY), the smile of the first and the last expiry (each row's piece as the engine's walk picks it),
and the unit coefficients.
"""
from __future__ import annotations

import os
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LSV = os.path.dirname(HERE)
ROOT = os.path.dirname(LSV)
sys.path.insert(0, os.path.join(LSV, "model"))
import lfloat as lfl  # noqa: E402
import lfp  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import smiles  # noqa: E402

I64 = np.int64


def tw(v: int, w: int) -> int:
    return int(v) & ((1 << w) - 1)


def lfw(m, e) -> int:
    return (tw(m, 27) << 10) | tw(e, 10)


def jobs(prof):
    rom = fx.Rom.build(prof)
    g = rom.g
    surf = smiles.load(os.path.join(LSV, "data", "surface_btc_2026-10-11.json"))
    sll = fx.SlicesLF.from_slices(surf.slices(g.x))
    H = lfl.from_float_host
    z = (np.zeros(256, dtype=I64), np.full(256, lfl.EZ, dtype=I64))
    out = []
    for k, frac, n in ((0, 0.3, 0), (0, 0.6, 7), (3, 0.1, 2), (len(surf.T) - 1, 0.9, 150)):
        Tlo = surf.T[k - 1] if k else 0.0
        a0, da, invdT = H(frac * 0.5), H(0.003), H(1.0 / (surf.T[k] - Tlo))
        aa = lfl.add(a0, lfl.mul(lfl.from_fix(I64(n), 0), da))
        want = {"SG": fx.dupire(rom, sll, k, aa, invdT)}
        ports = dict(WLO=sll.W[k - 1] if k else z, WHI=sll.W[k], W1LO=sll.W1[k - 1] if k else z, W1HI=sll.W1[k],
                     W2LO=sll.W2[k - 1] if k else z, W2HI=sll.W2[k], XH=rom.xh, NFIX=n)
        out.append((f"DUPIRE {prof} k={k} n={n}", "DUPIRE", ports, [a0, da, invdT, fx.LF_ZERO], want, False))
    X, V = np.meshgrid(g.x, g.v, indexing="ij")
    rng = np.random.default_rng(5)
    for wd, f, boost in ((0.1, 0.0, 0), (0.12, 0.25, 0), (0.05, 0.5, 0), (0.1, 0.3, 30)):
        d = np.exp(-0.5 * (X / (wd * np.sqrt(0.2 + V))) ** 2 - 0.5 * ((V - 0.25) / 0.2) ** 2)
        d[np.abs(X) > 1.2] = 0.0
        m = np.floor(d / d.sum() * 2.0 ** fx.DF + 0.5).astype(I64)
        S0, S1 = fx.Datapath(rom).row_sums(m)
        Eb = lfl.from_float(0.2 + 0.05 * rng.random(256))
        sig2 = fx.dupire(rom, sll, 2, H(0.4), H(365.0))
        if boost:                                            # far beyond LAM_MAX in some rows, below LAM_MIN in others
            sig2 = (sig2[0], np.where(np.arange(256) % 3 == 0, sig2[1] + boost, sig2[1] - boost))
        fw = H(f) if f else fx.LF_ZERO
        sc = fx.Sat()
        co, E, Em = fx.Leverage(rom, 0).combine(S0, S1, sig2, [Eb, Eb], fw, sc)
        want = {"E": E, "LR": co.lr, "LL": co.ll, "GP": co.gpL, "GM": co.gmL, "SN": Em}
        ports = dict(S0=S0, S1=S1, TOT0=int(S0.sum()), TOT1=int(S1.sum()), EB=Eb, SG=sig2, R=rom.r, L=rom.l,
                     GP=rom.gp, GM=rom.gm)
        out.append((f"{'CMB_F' if f else 'CMB'} {prof} f={f}{' clamped' if boost else ''}", "CMB_F" if f else "CMB",
                    ports, [fw, fx.LF_ZERO, fx.LF_ZERO, fx.LF_ZERO], want, sc.lev > 0))
    # the backward march's combiner (E between two snapshots, the leverage clamped without a flag) and the
    # exercise value A_n + B_n e^x (the PAY program's LF result; lfp.check takes it to lsv_fixed.payoff_row)
    Ea = lfl.from_float(0.2 + 0.05 * rng.random(256))
    Ez = lfl.from_float(0.2 + 0.05 * rng.random(256))
    sig2 = fx.dupire(rom, sll, 3, H(0.7), H(52.0))
    for n, w0, dw in ((0, 0.9, -0.1), (5, 0.95, -0.17)):
        ww = lfl.add(H(w0), lfl.mul(lfl.from_fix(I64(n), 0), H(dw)))
        co = fx.Leverage(rom, 0).combine_B(Ea, Ez, ww, sig2)
        ports = dict(NFIX=n, SA=Ea, SB=Ez, SG=sig2, R=rom.r, L=rom.l, GP=rom.gp, GM=rom.gm)
        out.append((f"CMB_B {prof} n={n}", "CMB_B", ports, [H(w0), H(dw), fx.LF_ZERO, fx.LF_ZERO],
                    {"LR": co.lr, "LL": co.ll, "GP": co.gpL, "GM": co.gmL}, False))
    for n, A0, dA, B0, dB in ((0, 0.06, 0.0, -0.0625, 0.0), (7, 0.0631, -1e-6, -0.0626, 2e-7),
                              (3, -0.0625, 1e-6, 0.0624, -3e-7)):
        ins = [H(A0), H(dA), H(B0), H(dB)]
        ports = dict(NFIX=n, EX=rom.ex)
        want, _ = lfp.run(lfp.PAY, ports, ins)
        out.append((f"PAY {prof} n={n}", "PAY", ports, ins, want, False))
    for n in (0, len(surf.T) - 1):                          # a smile: the first and the last expiry
        words = lfp.smile_words(surf.smiles[n], g.x[0], g.x[-1])
        ports = lfp.gather(words, rom.xh)
        ports.update(XH=rom.xh)
        for kk, nm in enumerate(("SVA", "SVB", "SVR", "SVM", "SVS")):
            m_, e_ = lfl.from_host_word(words[kk])
            ports[nm] = (np.full(256, m_, dtype=I64), np.full(256, e_, dtype=I64))
        want, _ = lfp.run(lfp.SMILE, ports, [fx.LF_ZERO] * 4)
        out.append((f"SMILE {prof} expiry {n}", "SMILE", ports, [fx.LF_ZERO] * 4, want, False))
    for lu in (1.0, 0.125):                                 # lam in0: 1, or 1/c with the variance scaled by c
        lam_u = H(lu)
        un = fx.Leverage(rom, 0).unit(lam_u)
        out.append((f"UNIT {prof} lam {lu:g}", "UNIT", dict(R=rom.r, L=rom.l, GP=rom.gp, GM=rom.gm),
                    [lam_u] + [fx.LF_ZERO] * 3, {"LR": un.lr, "LL": un.ll, "GP": un.gpL, "GM": un.gmL}, False))
    return out


def main():
    build = os.path.join(LSV, "build")
    os.makedirs(build, exist_ok=True)
    src = [os.path.join(ROOT, "rtl", "common", n) for n in ("mul_pipe.v", "ram_sdp.v")]
    src += [os.path.join(LSV, "rtl", n) for n in ("lf_units.v", "lsv_lfp.v")]
    simv = os.path.join(build, "tb_lfp.vvp")
    subprocess.run(["iverilog", "-g2012", "-I", os.path.join(LSV, "rtl", "gen"), "-o", simv, *src,
                    os.path.join(HERE, "tb_lfp.v")], check=True, cwd=LSV)
    _, entry = lfp.layout()
    ok = True
    for prof in ("fine", "coarse"):
        for name, prog, ports, ins, want, wflag in jobs(prof):
            words = np.zeros(32 * 256, dtype=object)
            for pname, v in ports.items():
                sel = lfp.LD[pname]
                for r in range(256):
                    if isinstance(v, (int, np.integer)):
                        words[sel * 256 + r] = tw(int(v), 64)
                    elif isinstance(v, tuple):
                        words[sel * 256 + r] = lfw(v[0][r], v[1][r])
                    else:
                        words[sel * 256 + r] = tw(int(v[r]), 64)
            with open(os.path.join(build, "lp_ports.hex"), "w") as f:
                for w in words:
                    f.write(f"{int(w):016x}\n")
            jw = entry[prog] << 148
            for i, x in enumerate(ins):
                jw |= lfw(x[0], x[1]) << (111 - 37 * i)
            with open(os.path.join(build, "lp_job.hex"), "w") as f:
                f.write(f"{jw:039x}\n")
            subprocess.run(["vvp", "-n", simv], check=True, cwd=LSV, stdout=subprocess.DEVNULL)
            got = {}
            flag = clk = None
            with open(os.path.join(build, "lp_out.txt")) as f:
                for line in f:
                    q = line.split()
                    if q[0] == "st":
                        got[(lfp.STORES[int(q[1])], int(q[2]))] = int(q[3], 16)
                    else:
                        flag, clk = int(q[1]), int(q[2])
            bad = 0
            for sname, w in want.items():
                for r in range(256):
                    if got.get((sname, r)) != lfw(w[0][r], w[1][r]):
                        bad += 1
            n = sum(len(w[0]) for w in want.values())
            good = bad == 0 and len(got) == n and flag == int(wflag) and clk == lfp.clocks(prog)
            ok &= good
            print(f"{name:28s} {n - bad}/{n} stores equal the model's, flag {flag} (model {int(wflag)}), "
                  f"{clk} clocks (lfp.clocks {lfp.clocks(prog)})  {'ok' if good else 'FAIL'}", flush=True)
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
