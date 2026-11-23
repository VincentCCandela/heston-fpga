#!/usr/bin/env python3
"""Whole design at the serial pins: rtl/top/heston_top.v against the host
software running on the bit-accurate simulator.

The host library (host/hestonfpga) talks to `SimDevice` and the session is
recorded byte for byte.  The same bytes are then played into the RTL through
a behavioural UART, and every reply byte is compared.  That covers the UART,
the command interpreter, the address decode and both engines, with the very
byte streams the real host produces.

    python3 tb/run_top.py                    # the Heston build
    python3 tb/run_top.py --build bates      # the Bates build: jump unit as on the board (32 lanes)
    python3 tb/run_top.py --link esp         # the same sessions through the ESP-01S side of the board

--link esp puts rtl/top/esp_link.v in front, as on the board with SW0 up, and
a behavioural ESP-01S at its pins (tb/tb_esp_top.v): before each session the
module sends junk at the link's own baud rate while it has no client (its
boot messages, command letters included), then a client connects; the module
asks for pauses at random throughout, and every reset of the third scenario
is a client going away.  The replies must still be identical.

Both builds are simulated with a small particle filter (2 x 64 particles):
the filter at its board size is covered by tb/run_pf_engine.py --full.
"""
from __future__ import annotations

import argparse
import os
import struct
import subprocess
import sys
import time
import warnings

import numpy as np

warnings.filterwarnings("ignore")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))

from hestonfpga import link as lk, pde, pf as pfc, simdev   # noqa: E402
import esp_session                                           # noqa: E402
import pf_fixed as pf                                        # noqa: E402
from pf_float import simulate_bates, simulate_heston         # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/sat.v",
       "rtl/common/rnd_sat.v", "rtl/common/div3_pipe.v", "rtl/common/div_seq.v", "rtl/common/uart.v",
       "rtl/pde/pde_roms.v", "rtl/pde/pde_stencil.v", "rtl/pde/pde_thomas.v", "rtl/pde/pde_pcr.v",
       "rtl/pde/pde_jump.v", "rtl/pde/pde_core.v", "rtl/pde/pde_builder.v", "rtl/pde/pde_sampler.v",
       "rtl/pde/pde_engine.v", "rtl/pf/pf_roms.v", "rtl/pf/pf_pe.v", "rtl/pf/pf_engine.v",
       "rtl/top/bus_bridge.v", "rtl/top/heston_top.v", "rtl/top/esp_link.v"]
TB = {"uart": "tb_heston_top", "esp": "tb_esp_top"}     # testbench (tb/<name>.v) for each link
DIV = 8
START = b"W\x00\x00\x01\x00\x01\x00\x00\x00"       # write 1 to the PDE engine's CTRL: start a solve
WAIT = b"X\x01"                                     # wait while the PDE engine is busy
PAR = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)
JP = dict(lam=10.0, mu_j=-0.03, delta=0.06)
DT = 60.0 / (365 * 86400)


class Recorder(lk.Link):
    """Link that keeps the bytes of the session, both ways."""
    def __init__(self, transport):
        super().__init__(transport)
        self.tx = bytearray()
        self.rx = bytearray()
        self.marks = []                   # (bytes sent so far, bytes expected so far), one per transfer
        self.on_transfer = self._keep

    def _keep(self, tx: bytes, rx: bytes):
        self.tx += tx
        self.rx += rx
        self.marks.append((len(self.tx), len(self.rx)))


def chain(days, v0, moneyness=(-1.0, -0.4, 0.0, 0.3, 0.9)):
    T = np.array(days) / 365.0
    x, ei = [], []
    for k, tau in enumerate(T):
        for m in moneyness:
            x.append(m * np.sqrt(v0 * tau)); ei.append(k)
    return T, x, ei


def device(bates: bool, lnl: int):
    cfg = pf.PfConfig(P=2, LNP=6, LNM=3, JUMPS=bates)
    return cfg, Recorder(lk.SimTransport(simdev.SimDevice(jump_lnl=lnl if bates else 0, pf_cfg=cfg, pf_lnb=5,
                                                          clk_hz=DIV * 1000000)))


def session_heston(L):
    """Both grids, parameters changed between solves, the filter in three
    bursts, the PDE engine again afterwards."""
    notes = []
    L.run(lk.Batch().ident())
    L.read(0xC000, 4)
    cl = pde.PdeClient(L, grid="wide", total_steps=10)
    cl.load_chain(*chain([7, 28], 0.36))
    p1, _ = cl.solve(v0=0.36, **PAR)
    p2, _ = cl.solve(v0=0.50, kappa=2.0, theta=0.6, sigma=2.2, rho=0.1)     # second solve, new parameters
    fc = pfc.PfClient(L, burst=16)
    fc.set_model(**PAR)
    fc.init(0.45, seed=0xBEEF1234)
    r, _ = simulate_heston(40, DT, 0.36, seed=8, **PAR)
    fc.run(r, DT)                                                           # three bursts
    p3, _ = cl.solve(v0=0.36, **PAR)                                        # PDE again after the filter ran
    assert np.array_equal(p1, p3) and not np.array_equal(p1, p2)
    cs = pde.PdeClient(L, total_steps=10)                                   # a short-dated chain: the other grid
    cs.load_chain(*chain([1, 3], 0.36))
    assert cs.g.name == "short"
    s1, _ = cs.solve(v0=0.36, **PAR)
    L.write(0x13, [0x155555, 0x2AAAAA, 0x0F0F0F, 5])                        # jump registers: absent in this build
    L.write(0x12, [3])                                                      # ... and the jump enable with them
    assert L.read(0x12, 6) == [1, 0, 0, 0, 0, 0x20]
    s2, _ = cs.solve(v0=0.36, **PAR)
    assert np.array_equal(s1, s2)
    notes.append(f"3 solves on the wide grid ({cl.last_cycles} clocks), 2 on the short grid ({cs.last_cycles} clocks), "
                 f"40 observations")
    return notes


def session_bates(L):
    """Heston and Bates solves on both grids in every order the host produces
    different register traffic for, the filter with and without jumps."""
    notes = []
    L.run(lk.Batch().ident())
    L.read(0xC000, 4)
    cs = pde.PdeClient(L, total_steps=10)
    cs.load_chain(*chain([1, 3], 0.36), lam_max=40.0)
    assert cs.g.name == "short"
    h1, _ = cs.solve(v0=0.36, **PAR)                                        # Heston
    ch = cs.last_cycles
    b1, _ = cs.solve(v0=0.36, **PAR, **JP)                                  # Bates: kernel, lam*dt words, quotes
    cb = cs.last_cycles
    b2, _ = cs.solve(v0=0.36, **PAR, lam=25.0, mu_j=-0.03, delta=0.06)      # lam only
    b3, _ = cs.solve(v0=0.30, **PAR, lam=25.0, mu_j=0.05, delta=0.15)       # jump sizes only
    b4, _ = cs.solve(v0=0.36, **PAR, **JP)                                  # back to the first
    h2, _ = cs.solve(v0=0.36, **PAR)                                        # Heston after Bates
    assert np.array_equal(b1, b4) and np.array_equal(h1, h2) and cs.last_cycles == ch
    assert not np.array_equal(b1, b2) and not np.array_equal(b1, h1)
    L.read(0x12, 6)
    cw = pde.PdeClient(L, grid="wide", total_steps=10)
    cw.load_chain(*chain([7, 28], 0.36), lam_max=40.0)
    w1, _ = cw.solve(v0=0.36, **PAR, lam=40.0, mu_j=-0.05, delta=0.10)      # the wide grid, lam at its limit
    fc = pfc.PfClient(L, burst=16)
    jumps = (50000.0, -0.002, 0.012)                                        # a jump every ten minutes
    r, _, hit = simulate_bates(40, DT, 0.36, seed=8, lam=jumps[0], mu=jumps[1], delta=jumps[2], **PAR)
    fc.set_model(**PAR, jumps=jumps)
    fc.init(0.45, seed=0xBEEF1234)
    va, _ = fc.run(r, DT)                                                   # with jumps, three bursts
    fc.set_model(**PAR)
    fc.init(0.45, seed=0xBEEF1234)
    vb, _ = fc.run(r[:24], DT)                                              # the same filter, jumps off
    assert not np.array_equal(va[:24], vb)
    w2, _ = cw.solve(v0=0.36, **PAR, lam=40.0, mu_j=-0.05, delta=0.10)      # PDE again after the filter ran
    assert np.array_equal(w1, w2)
    notes.append(f"6 solves on the short grid (Heston {ch}, Bates {cb} clocks), 2 on the wide grid "
                 f"({cw.last_cycles} clocks, {cw.steps} steps), 40 + 24 observations ({int(hit.sum())} with a jump)")
    return notes


def prologue(f, link: str):
    """The start of every stream through the ESP-01S: junk while nobody is connected, then a client
    (tb/esp_session.py)."""
    if link == "esp":
        f.write("\n".join(esp_session.prologue()) + "\n")


def play(marks, tx, f, pos=0):
    for ntx, nrx in marks:
        for b in tx[pos:ntx]:
            f.write(f"T {b:02x}\n")
        f.write(f"E {nrx}\n")
        pos = ntx


def received(d, res):
    return bytes(int(l, 16) for l in open(f"{d}/rx.txt") if l.strip()) if "TB_DONE" in res.stdout else b""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="verilator")
    ap.add_argument("--build", choices=["heston", "bates"], default="heston")
    ap.add_argument("--lanes", type=int, default=32, help="Bates build: lanes of the jump unit (default 32, the board)")
    ap.add_argument("--link", choices=sorted(TB), default="uart",
                    help="uart: in at heston_top's serial pins (default); esp: through rtl/top/esp_link.v from a "
                         "behavioural ESP-01S, with boot junk, random pauses and client drops")
    args = ap.parse_args()
    esp = args.link == "esp"
    bates = args.build == "bates"
    if args.lanes < 2 or args.lanes & (args.lanes - 1):
        sys.exit("--lanes must be a power of two, 2 or more")
    lnl = args.lanes.bit_length() - 1 if bates else 0
    tag = (args.build if not bates or lnl == 5 else f"bates_l{lnl}") + ("_esp" if esp else "")
    out = os.path.join(ROOT, "build", f"tv_top_{tag}")
    os.makedirs(out, exist_ok=True)

    cfg, L = device(bates, lnl)
    notes = (session_bates if bates else session_heston)(L)

    # ---- play it into the RTL -------------------------------------------
    with open(f"{out}/stream.txt", "w") as f:
        prologue(f, args.link)
        play(L.marks, L.tx, f)
    top = TB[args.link]
    srcs = [os.path.join(ROOT, s) for s in RTL + [f"tb/{top}.v"]]
    incs = [f"-I{ROOT}/rtl/pde/gen", f"-I{ROOT}/rtl/pf/gen"]
    defs = [f"-DTOP_TB_DIV={DIV}", f"-DPF_TB_P={cfg.P}", f"-DPF_TB_LNP={cfg.LNP}", f"-DPF_TB_LNM={cfg.LNM}",
            "-DPF_TB_LNB=5", f"-DPF_TB_JUMPS={int(bates)}", f"-DTOP_TB_JLNL={lnl}"] + (["-DTOP_TB_HAS_JUMP"] if lnl else [])
    t0 = time.time()
    if args.sim == "iverilog":
        exe = os.path.join(ROOT, "build", f"{top}_{tag}.vvp")
        subprocess.run(["iverilog", "-g2005", "-s", top, "-o", exe] + incs + defs + srcs, check=True, cwd=ROOT)
        run = ["vvp", "-n", exe]
    else:
        mdir = os.path.join(ROOT, "build", f"vl_top_{tag}")
        subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                        "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--top-module", top, "--Mdir", mdir,
                        "-o", "sim"] + incs + defs + srcs, check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
        run = [os.path.join(mdir, "sim")]
    tc = time.time() - t0
    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    print("\n".join(l for l in res.stdout.splitlines() if "received" in l or "ERROR" in l or l.startswith("pauses")))
    if "TB_DONE" not in res.stdout:
        print(res.stdout[-2000:], res.stderr[-2000:])
        sys.exit("simulation did not finish")
    got = received(out, res)
    exp = bytes(L.rx)
    bad = [i for i in range(min(len(got), len(exp))) if got[i] != exp[i]]
    ok = (len(got) == len(exp)) and not bad and "ERROR" not in res.stdout and "overflow 0" in res.stdout
    if esp:                                           # the pauses must have happened, or they tested nothing
        ok = ok and esp_session.paused(res.stdout)
    print(f"{args.build} build" + (f", jump unit with {1 << lnl} lanes" if bates else "")
          + (", through the ESP-01S link" if esp else "") + f": {notes[0]}")
    print(f"host session: {len(L.tx)} bytes sent, {len(exp)} reply bytes expected, {len(got)} received, "
          f"{len(bad)} mismatches (cycle counters included)")
    if bad:
        print("  first mismatches at reply offsets", bad[:8])
    print(f"simulator: compiled in {tc:.0f} s, session in {el:.1f} s ({args.sim})")

    # ---- second scenario: the host floods the link behind a wait -----------
    # 600 filler bytes follow the wait command while the PDE engine is busy.  The receive FIFO
    # (512 bytes) must overflow, the flag at 0xC003 must come up, and - because only filler
    # was lost - the solve must still return the right words afterwards.
    T, x, ei = chain([7, 28], 0.36)
    jp = JP if bates else {}
    out2 = out + "_ovf"
    os.makedirs(out2, exist_ok=True)
    _, L2 = device(bates, lnl)
    cl2 = pde.PdeClient(L2, grid="wide", total_steps=10)
    cl2.load_chain(T, x, ei, lam_max=40.0 if bates else 0.0)
    n0, r0 = len(L2.tx), len(L2.rx)
    cl2.solve(v0=0.36, **PAR, **jp)
    solve_tx = bytes(L2.tx[n0:])
    k = solve_tx.index(START + WAIT) + len(START + WAIT)                          # just behind the wait command
    exp2 = bytes(L2.rx) + struct.pack("<I", 1)                                    # ... plus FLAGS = 1
    with open(f"{out2}/stream.txt", "w") as f:
        prologue(f, args.link)
        for b in bytes(L2.tx[:n0]) + solve_tx[:k] + bytes(600):
            f.write(f"T {b:02x}\n")
        f.write(f"E {r0 + 1}\n")                                                  # the 'K' of the wait
        for b in solve_tx[k:]:
            f.write(f"T {b:02x}\n")
        f.write(f"E {len(L2.rx)}\n")
        for b in lk.cmd_read(0xC003, 1):
            f.write(f"T {b:02x}\n")
        f.write(f"E {len(exp2)}\n")
    res2 = subprocess.run(run + [f"+dir={os.path.relpath(out2, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    got2 = received(out2, res2)
    ok2 = got2 == exp2 and "overflow 1" in res2.stdout and "ERROR" not in res2.stdout
    print(f"flooded link: {len(solve_tx) + n0 + 605} bytes sent, receive FIFO overflow flag "
          f"{'raised' if 'overflow 1' in res2.stdout else 'NOT raised'}, replies "
          f"{'as expected' if got2 == exp2 else 'WRONG'} ({len(got2)} of {len(exp2)} bytes)")
    ok = ok and ok2

    # ---- third scenario: reset in the middle of a solve and of a filter run --
    # Both engines are started, left running for a while and reset; afterwards a complete session
    # must give exactly what a device that was never disturbed gives.  In the Bates build the
    # aborted solve is a Bates solve and it is started and reset twice more: once while the jump
    # unit builds its kernel, once while it sweeps the field.
    out3 = out + "_rst"
    os.makedirs(out3, exist_ok=True)
    _, L3 = device(bates, lnl)
    cl3 = pde.PdeClient(L3, grid="wide", total_steps=10)
    n_ctor = len(L3.tx)                                                           # (the client has read CAPS)
    cl3.load_chain(T, x, ei, lam_max=40.0 if bates else 0.0)
    n_load = len(L3.tx)
    cl3.solve(v0=0.36, **PAR, **jp)
    solve3 = bytes(L3.tx[n_load:])
    k3 = solve3.index(START + WAIT) + len(START)                                  # up to and including the start write
    fc3 = pfc.PfClient(L3, burst=16)
    r, _ = simulate_heston(40, DT, 0.36, seed=8, **PAR)
    jumps = (50000.0, -0.002, 0.012) if bates else None
    fc3.set_model(**PAR, jumps=jumps)
    fc3.init(0.45, seed=0x0BADC0DE)
    fc3.run(r[:16], DT)
    obs_words, jump_words = [], []
    for xr in r[16:32]:
        o = pf.make_obs(float(xr), DT, jumps=jumps, **PAR)
        obs_words += [o.ly, o.b, o.c0, o.c3]
        jump_words += [o.lj, o.bj, o.c3j, 0]
    start_pde = bytes(L3.tx[n_ctor:n_load]) + solve3[:k3]                         # chain, parameters, start: writes only
    start_pf = lk.cmd_write(0x6000, obs_words)
    if bates:
        start_pf += lk.cmd_write(0x7000, jump_words) + lk.cmd_write(0x4008, [1])
    start_pf += lk.cmd_write(0x4003, [16]) + lk.cmd_write(0x4000, [2])            # filter run
    with open(f"{out3}/stream.txt", "w") as f:
        prologue(f, args.link)
        for b in start_pde + start_pf:
            f.write(f"T {b:02x}\n")
        f.write("D 2000\nZ 300\nD 50\n")              # the filter run takes about 5200 clocks, the solve 340 000 or more
        if bates:
            # after the start: set-up 9 157 clocks, kernel build 33 050, segment tables 16 307, then the
            # first jump sweep, 32 820 with 32 lanes
            for wait in (20000, 75000):
                for b in start_pde:
                    f.write(f"T {b:02x}\n")
                f.write(f"D {wait}\nZ 300\nD 50\n")
        play(L3.marks, L3.tx, f)
    res3 = subprocess.run(run + [f"+dir={os.path.relpath(out3, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    got3 = received(out3, res3)
    busy = [l for l in res3.stdout.splitlines() if l.startswith("reset asserted")]
    want = ["reset asserted while pde_busy=1 pf_busy=1"]
    if bates:                                         # the testbench also reports what the jump unit was doing
        want = ["reset asserted while pde_busy=1 pf_busy=1 kernel=0 sweep=0",
                "reset asserted while pde_busy=1 pf_busy=0 kernel=1 sweep=0",
                "reset asserted while pde_busy=1 pf_busy=0 kernel=0 sweep=1"]
    ok3 = got3 == bytes(L3.rx) and "ERROR" not in res3.stdout and "overflow 0" in res3.stdout and busy == want
    print(("resets with both engines busy, during the kernel build and during a jump sweep" if bates else
           "reset with both engines busy") + (" (each a client going away)" if esp else "")
          + ("" if busy == want else f" - NOT as intended: {busy}") +
          f", then a full session: replies {'identical to an undisturbed device' if got3 == bytes(L3.rx) else 'WRONG'} "
          f"({len(got3)} of {len(L3.rx)} bytes)")
    ok = ok and ok3

    # ---- fourth scenario: both engines at once ------------------------------
    # How host/live.py shares the link: a solve is started and left to itself, filter bursts go
    # through while it runs, the host looks at the status word, and the results are collected
    # afterwards.  The replies do not depend on the timing, so they are what the simulator gives
    # for the same bytes - except the status word read in mid-solve, which must say "busy, not
    # done" (the simulator's solves take no time).  The testbench reports that the bursts were
    # indeed answered while the PDE engine was busy.
    out4 = out + "_both"
    os.makedirs(out4, exist_ok=True)
    _, L4 = device(bates, lnl)
    cl4 = pde.PdeClient(L4, grid="wide", total_steps=10)
    cl4.load_chain(T, x, ei, lam_max=40.0 if bates else 0.0)
    fc4 = pfc.PfClient(L4, burst=16)
    fc4.set_model(**PAR, jumps=jumps)
    fc4.init(0.45, seed=0xFACE0FF)
    n_a = len(L4.tx)
    cl4.solve(v0=0.36, **PAR, **jp)
    solve4 = bytes(L4.tx[n_a:])
    k4 = solve4.index(START + WAIT) + len(START)
    n_b = len(L4.tx)
    fc4.run(r[:16], DT)
    n_c = len(L4.tx)
    fc4.run(r[16:32], DT)
    n_d = len(L4.tx)
    cl4.solve(v0=0.50, kappa=2.0, theta=0.6, sigma=2.2, rho=0.1)                  # and an ordinary solve afterwards
    BUSY = struct.pack("<I", 1)                                                   # STATUS in mid-solve: busy only
    pieces = [bytes(L4.tx[:n_a]) + solve4[:k4],                                   # set-up; parameters and start, no wait
              bytes(L4.tx[n_b:n_c]), None,                                        # a filter burst; who is busy now?
              (lk.cmd_read(0x0000, 1), BUSY),                                     # the host's look at the PDE status
              bytes(L4.tx[n_c:n_d]), None,                                        # another burst; and now?
              solve4[k4:],                                                        # wait for the solve, read its results
              bytes(L4.tx[n_d:])]
    interp = lk.StreamInterpreter(device(bates, lnl)[1].t.dev)                    # a fresh device for the expected replies
    exp4 = bytearray()
    with open(f"{out4}/stream.txt", "w") as f:
        prologue(f, args.link)
        for piece in pieces:
            if piece is None:
                f.write("B\n")
                continue
            piece, want = piece if isinstance(piece, tuple) else (piece, None)
            for b in piece:
                f.write(f"T {b:02x}\n")
            reply = interp.feed(piece)
            exp4 += reply if want is None else want
            f.write(f"E {len(exp4)}\n")
    res4 = subprocess.run(run + [f"+dir={os.path.relpath(out4, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    got4 = received(out4, res4)
    busy4 = [l for l in res4.stdout.splitlines() if l.startswith("busy now")]
    both = len(busy4) == 2 and all(l.startswith("busy now: pde=1 pf=0") for l in busy4)
    ok4 = got4 == bytes(exp4) and "ERROR" not in res4.stdout and "overflow 0" in res4.stdout and both
    print(f"both engines at once: two filter bursts and a status read answered during a {'Bates' if bates else 'Heston'} solve"
          + ("" if both else f" - NOT as intended: {busy4}")
          + f", replies {'as expected' if got4 == bytes(exp4) else 'WRONG'} ({len(got4)} of {len(exp4)} bytes)")
    ok = ok and ok4
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
