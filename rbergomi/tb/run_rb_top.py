#!/usr/bin/env python3
"""The rough Bergomi build at the serial pins: rbergomi/rtl/rb_top.v against
the host software running on the simulated device.

The host library (rbergomi/host/rbfpga) talks to RbSimDevice and the session
is recorded byte for byte; the same bytes are then played into the RTL
through a behavioural UART and every reply byte is compared.  That covers
the UART, the command interpreter (the Heston design's, unchanged), the
address decode, the top registers and the engine, with the byte streams
the real host produces.  The session:

  * identification and the top registers
  * a solve with quotes (one batch: words, start, wait, status, cycles, histogram entries)
  * a second solve with other parameters, the left-point step and no antithetic pairs
  * a solve with 144 quotes in 16 expiries: more histogram reads than the receive
    FIFO holds behind the wait, so the client splits them over several transfers
    (--queue 100000 sends them in one: the FIFO overflows and the test fails)
  * a path solve: the running maximum with an up barrier, a window's Asian average
    with a down barrier, a forward-start return between two barriers, the knocked
    paths in their own histograms (MODE bit 1), entries of all six read back
  * every engine register read back
  * a reset while the engine is busy, then a solve that must match an undisturbed device

    python3 rbergomi/tb/run_rb_top.py
    python3 rbergomi/tb/run_rb_top.py --link esp     # the same session through the ESP-01S side

--link esp puts rtl/top/esp_link.v in front, as on the board with SW0 up, and a
behavioural ESP-01S at its pins (tb/tb_esp_top.v): boot junk while it has no
client, random pauses throughout, and the reset is a client going away
(tb/esp_session.py).  The replies must still be identical.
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
sys.path.insert(0, os.path.join(RB, "host"))
sys.path.append(os.path.join(ROOT, "tb"))                # tb/esp_session.py

from rbfpga import client, simdev                     # noqa: E402
from hestonfpga import link as lk                     # noqa: E402
import rb_fixed as rf                                 # noqa: E402
from kernel import make_schedule                      # noqa: E402
from rb_float import RbParams                         # noqa: E402
import esp_session                                    # noqa: E402

PS = rf.PathSpec

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v", "rtl/common/uart.v",
       "rtl/top/bus_bridge.v", "rtl/top/esp_link.v", "rbergomi/rtl/rb_roms.v", "rbergomi/rtl/rb_lane.v", "rbergomi/rtl/rb_acc.v",
       "rbergomi/rtl/rb_engine.v", "rbergomi/rtl/rb_top.v"]
TB = {"uart": "rbergomi/tb/tb_rb_top.v", "esp": "tb/tb_esp_top.v"}     # the testbench for each link
DIV = 8
CFG = rf.RbConfig(P=2, NF=8, LNM=4)


class Recorder(lk.Link):
    """Link that keeps the bytes of the session, both ways, transfer by transfer."""
    def __init__(self, transport):
        super().__init__(transport)
        self.events = []                  # ("tx", bytes, reply bytes) | ("raw", stream line)
        self.on_transfer = lambda tx, rx: self.events.append(("tx", bytes(tx), bytes(rx)))


def session(L: Recorder, dev: simdev.RbSimDevice):
    notes = []
    L.run(lk.Batch().ident())
    top = L.read(0xC000, 4)
    assert top[0] == simdev.ID_TOP and top[1] == DIV * 1_000_000
    cl = client.RbClient(L, dict(P=CFG.P, NF=CFG.NF, LNM=CFG.LNM, clk_hz=DIV * 1_000_000))
    T = np.array([1, 4, 20]) / 365.0
    sch = make_schedule(T, per_expiry=10, min_steps=CFG.P)
    k = np.array([-0.08, -0.02, 0.03, -0.12, 0.0, 0.1, -0.3, -0.1, 0.15])
    seg = np.array([0, 0, 0, 1, 1, 1, 2, 2, 2])
    p1 = RbParams(H=0.1, eta=1.6, rho=-0.7, xi0=[0.3, 0.25, 0.2])
    r1 = cl.solve(sch, p1, npaths=3 * CFG.batch, k=k, seg=seg, call=k > 0, seed=0x01234567)
    r2 = cl.solve(sch, RbParams(H=0.3, eta=0.9, rho=0.2, xi0=0.16), npaths=2 * CFG.batch, k=k, seg=seg, call=k > 0,
                  seed=0x0BADF00D, anti=False, lev=0.0)
    # 144 quotes in 16 expiries: 160 read commands, 800 bytes, more than the receive FIFO holds behind
    # the wait.  The client sends them in transfers of client.QUEUE bytes; sent at once, they overflow it.
    T16 = np.array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 18, 20, 22]) / 365.0
    sch16 = make_schedule(T16, per_expiry=4, min_steps=CFG.P)
    k16 = np.concatenate([np.linspace(-2.0, 1.5, 9) * math.sqrt(0.25 * t) for t in T16])
    seg16 = np.repeat(np.arange(len(T16)), 9)
    r4 = cl.solve(sch16, RbParams(H=0.1, eta=1.2, rho=-0.5, xi0=0.25), npaths=CFG.batch, k=k16, seg=seg16,
                  call=k16 > 0, seed=0x600D5EED)
    # path statistics through the client's words; a few entries of every histogram, the knocked ones too
    schp = make_schedule(np.array([1, 4, 10]) / 365.0, per_expiry=8, min_steps=CFG.P)
    inp, plan = rf.make_words(schp, RbParams(H=0.08, eta=1.8, rho=-0.6, xi0=0.3), CFG, nbatch=2, seed=0x9A7B5EED,
                              path=[PS("max", up=1.05), PS("avg", window=True, down=0.95),
                                    PS("fwd", window=True, up=1.04, down=0.96)], ki=True)
    b = client.engine_words(inp)
    b.write(0x0000, [1])
    b.wait(client.BUSY)
    b.read(0x0000, 1)
    b.read(0x0007, 1)
    b.read(0x0004, 1)
    for sl in range(inp.nslot):
        b.read(0x4000 + 4 * (sl * rf.NB + 120), 4 * 8 - 1)
        b.read(0x4000 + 4 * (sl * rf.NB + rf.NB - 1), 3)
    rp = L.run(b)
    knocked = [rp[4 + 2 * (len(inp.segs) + s)][0] for s in range(len(inp.segs))]
    assert rp[1][0] == rf.solve_cycles(CFG, [s.nsteps for s in inp.segs], 2, True) and rp[2][0] == 3
    assert all(n > 0 for n in knocked), knocked
    regs = L.read(0x0001, 9)
    assert regs[7] == simdev.ID_ENGINE
    # the second solve's words started again and interrupted by a reset; then the first solve again
    L.run(lk.Batch().write(0x0000, [1]))
    L.events.append(("raw", "D 1000"))
    L.events.append(("raw", "B"))
    L.events.append(("raw", "Z 20"))
    r3 = cl.solve(sch, p1, npaths=3 * CFG.batch, k=k, seg=seg, call=k > 0, seed=0x01234567)
    assert np.array_equal(r1.iv, r3.iv, equal_nan=True)
    notes.append(f"5 solves ({r1.cycles}, {r2.cycles}, {r4.cycles}, {rp[1][0]}, {r3.cycles} clocks), a reset while busy; "
                 f"{len(k)} quotes per solve, {len(k16)} in the third ({r4.transfers} transfers, at most "
                 f"{max(client.queued_bytes(e[1]) for e in L.events if e[0] == 'tx')} bytes queued in the FIFO); "
                 f"the fourth with path statistics and knocked-path histograms ({sum(knocked)} paths knocked out)")
    return notes


def build(link: str = "uart"):
    top = os.path.splitext(os.path.basename(TB[link]))[0]
    srcs = [os.path.join(ROOT, s) for s in RTL + [TB[link]]]
    exe = os.path.join(ROOT, "build", "tb_rb_top.vvp" if link == "uart" else f"{top}_rb.vvp")
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    subprocess.run(["iverilog", "-g2005", "-s", top, "-o", exe, f"-I{os.path.join(RB, 'rtl', 'gen')}",
                    f"-DTOP_TB_DIV={DIV}", f"-DRB_TB_P={CFG.P}", f"-DRB_TB_NF={CFG.NF}", f"-DRB_TB_LNM={CFG.LNM}"]
                   + (["-DESP_TB_RB"] if link == "esp" else []) + srcs, check=True, cwd=ROOT)
    return ["vvp", "-n", exe]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--queue", type=int, help="bytes the client may queue behind a wait (default client.QUEUE)")
    ap.add_argument("--link", choices=sorted(TB), default="uart",
                    help="uart: in at rb_top's serial pins (default); esp: through rtl/top/esp_link.v from a "
                         "behavioural ESP-01S, with boot junk, random pauses and a client that leaves")
    args = ap.parse_args()
    if args.queue:
        client.QUEUE = args.queue
    esp = args.link == "esp"
    dev = simdev.RbSimDevice(cfg=CFG, clk_hz=DIV * 1_000_000)
    L = Recorder(lk.SimTransport(dev))
    notes = session(L, dev)
    out = os.path.join(ROOT, "build", "tv_rb_top" + ("_esp" if esp else ""))
    os.makedirs(out, exist_ok=True)
    want = bytearray()
    lines = esp_session.prologue() if esp else []
    for ev in L.events:
        if ev[0] == "raw":
            lines.append(ev[1])
            continue
        _, tx, rx = ev
        lines += [f"T {b:02x}" for b in tx]
        want += rx
        if rx:
            lines.append(f"E {len(want)}")
    with open(os.path.join(out, "stream.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    run = build(args.link)
    t0 = time.time()
    res = subprocess.run(run + [f"+dir={os.path.relpath(out, ROOT)}"], cwd=ROOT, capture_output=True, text=True)
    el = time.time() - t0
    if "TB_DONE" not in res.stdout:
        print(res.stdout[-2000:], res.stderr[-2000:])
        sys.exit("simulation did not finish")
    got = bytes(int(l, 16) for l in open(os.path.join(out, "rx.txt")) if l.strip())
    first_bad = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), None)
    ok = got == bytes(want) and "ERROR" not in res.stdout and "overflow 0" in res.stdout
    if esp:                                           # the pauses must have happened, or they tested nothing
        ok = ok and esp_session.paused(res.stdout)
    busy_line = [l for l in res.stdout.splitlines() if l.startswith("busy now") or l.startswith("reset asserted")]
    print(f"session{' through the ESP-01S link' if esp else ''}: "
          f"{sum(len(e[1]) for e in L.events if e[0] == 'tx')} bytes to the device, {len(want)} back; "
          + "; ".join(notes))
    print(f"  reply bytes     : {'identical' if got == bytes(want) else 'DIFFERENT'} ({len(got)} received, "
          f"{len(want)} expected" + (f", first difference at byte {first_bad}" if first_bad is not None else "") + ")")
    print("  " + " / ".join(busy_line) + (" (a client going away)" if esp else ""))
    for l in res.stdout.splitlines():
        if l.startswith("received") or l.startswith("pauses") or "ERROR" in l:
            print(f"  {l}")
    print(f"  simulator {el:.1f}s (iverilog)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
