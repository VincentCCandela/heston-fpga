#!/usr/bin/env python3
"""The LSV build at the serial pins: lsv/rtl/lsv_top.v against the host software running on the simulated device.

The host library (lsv/host/lsvfpga) talks to LsvSimDevice and the session is recorded byte for byte; the same
bytes are then played into the RTL through a behavioural UART and every reply byte is compared.  That covers the
UART, the command interpreter (the Heston design's, unchanged), the address decode, the top registers and the
engine, with the byte streams the real host produces.  The session:

  * identification and the top registers
  * a march with the leverage (fine grid, the first expiry of the 11 Oct BTC chain: slices, quotes, prices)
  * a march with the leverage off on the coarse grid, other parameters (the stores keep the first one's words)
  * every engine register read back
  * the first march started again and interrupted by a reset, then the first march again: it must match

    python3 lsv/tb/run_lsv_top.py
    python3 lsv/tb/run_lsv_top.py --link esp     # the same session through the ESP-01S side

--link esp puts rtl/top/esp_link.v and the rate converter lsv/rtl/esp_rate.v in front, as on the board with
SW0 up, and a behavioural ESP-01S at its pins (tb/tb_esp_top.v) talking half the engines' rate, as the module's
1 Mbaud is half this build's 2 Mbaud: boot junk while it has no client, random pauses throughout, and the reset
is a client going away (tb/esp_session.py).  The replies must still be identical.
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
sys.path.insert(0, os.path.join(LSV, "host"))
sys.path.append(os.path.join(ROOT, "tb"))                # tb/esp_session.py

from lsvfpga import program as pg, simdev  # noqa: E402
from lsvfpga.client import LsvClient  # noqa: E402
from hestonfpga import link as lk  # noqa: E402
import lsv_fixed as fx  # noqa: E402
import lsv_float as lf  # noqa: E402
import smiles  # noqa: E402
import esp_session  # noqa: E402

RTL = ["rtl/common/mul_pipe.v", "rtl/common/delay_line.v", "rtl/common/ram_sdp.v",
       "rtl/common/uart.v", "rtl/top/bus_bridge.v", "rtl/top/esp_link.v"] + \
      [f"lsv/rtl/{n}" for n in ("lf_units.v", "lsv_roms.v", "lsv_stencil.v", "lsv_xsolve.v", "lsv_vsolve.v",
                                "lsv_lfp.v", "lsv_gather.v", "lsv_builder.v", "lsv_rowsum.v", "lsv_pricer.v",
                                "lsv_engine.v", "lsv_top.v", "esp_rate.v")]
TB = {"uart": "lsv/tb/tb_lsv_top.v", "esp": "tb/tb_esp_top.v"}     # the testbench for each link
DIV = 8


class Recorder(lk.Link):
    """Link that keeps the bytes of the session, both ways, transfer by transfer."""
    def __init__(self, transport):
        super().__init__(transport)
        self.events = []                  # ("tx", bytes, reply bytes) | ("raw", stream line)
        self.on_transfer = lambda tx, rx: self.events.append(("tx", bytes(tx), bytes(rx)))


def short_program(profile: str, lev: bool, sv: lf.SvParams, steps: int, damping: int):
    surf = smiles.load(os.path.join(LSV, "data", "surface_btc_2026-10-11.json"))
    g = lf.make_grid(profile)
    sl = surf.slices(g.x)
    sched = lf.schedule(surf.T[:1], steps, damping_steps=damping, min_steps=1,
                        damp_dt_max=lf.damping_cap(g, sv, sl if lev else None))
    quotes = [[fx.make_quote(g, q.k, q.call) for q in surf.quotes if q.n == 0]]
    return fx.make_program(profile, sv, sched, surf.T, surf=surf if lev else None, quotes=quotes, extrapolate=2,
                           price_at=[0])


def session(L: Recorder, dev: simdev.LsvSimDevice):
    notes = []
    L.run(lk.Batch().ident())
    top = L.read(0xC000, 4)
    assert top[0] == simdev.ID_TOP and top[1] == DIV * 1_000_000 and top[2] == simdev.CONFIG, top
    cl = LsvClient(L, dict(clk_hz=DIV * 1_000_000))
    sv = lf.SURFACES["surface_btc_2026-10-11.json"]
    p1 = short_program("fine", True, sv, 2, 1)
    r1 = cl.run(p1)
    p2 = short_program("coarse", False, lf.SvParams(kappa=2.5, theta=0.3, xi=1.2, rho=-0.4, v0=0.25), 3, 1)
    r2 = cl.run(p2)
    regs = L.read(0x0000, 19)
    assert regs[18] == pg.ENGINE_ID and regs[17] == r2.steps
    # the first march's words again, started, and interrupted by a reset; then the first march again
    words, _ = pg.program_words(p1)
    b = lk.Batch()
    for a, ws in __import__("lsvfpga.client", fromlist=["runs_of"]).runs_of(words):
        b.write(a, ws)
    b.write(pg.REG_CTRL, [1])
    L.run(b)
    L.events.append(("raw", "D 20000"))
    L.events.append(("raw", "B"))
    L.events.append(("raw", "Z 20"))
    r3 = cl.run(p1)
    assert r3.prices == r1.prices and np.array_equal(r3.S0, r1.S0)
    want = fx.run_program(p1)
    assert r1.prices == want.prices
    notes.append(f"3 marches ({r1.cycles}, {r2.cycles}, {r3.cycles} clocks; {r1.steps}, {r2.steps}, {r3.steps} steps; "
                 f"{r1.words}, {r2.words} words), a reset while busy")
    return notes


def build(link: str = "uart"):
    top = os.path.splitext(os.path.basename(TB[link]))[0]
    srcs = [os.path.join(ROOT, s) for s in RTL + [TB[link]]]
    inc = os.path.join(LSV, "rtl", "gen")
    mdir = os.path.join(LSV, "build", "vl_top" if link == "uart" else "vl_top_esp")
    exe = os.path.join(mdir, "sim")
    deps = srcs + [os.path.join(inc, n) for n in os.listdir(inc)]
    if not (os.path.exists(exe) and os.path.getmtime(exe) > max(os.path.getmtime(d) for d in deps)):
        subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                        "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--unroll-count", "1024", f"-DTOP_TB_DIV={DIV}",
                        "--top-module", top, "--Mdir", mdir, "-o", "sim", "-I" + inc]
                       + (["-DESP_TB_LSV"] if link == "esp" else []) + srcs,
                       check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    return [exe]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--link", choices=sorted(TB), default="uart",
                    help="uart: in at lsv_top's serial pins (default); esp: through rtl/top/esp_link.v and "
                         "lsv/rtl/esp_rate.v from a behavioural ESP-01S, with boot junk, random pauses and a client "
                         "that leaves")
    args = ap.parse_args()
    esp = args.link == "esp"
    dev = simdev.LsvSimDevice(clk_hz=DIV * 1_000_000)
    L = Recorder(lk.SimTransport(dev))
    notes = session(L, dev)
    out = os.path.join(LSV, "build", "tv_lsv_top" + ("_esp" if esp else ""))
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
    print(f"session{' through the ESP-01S link and the rate converter' if esp else ''}: "
          f"{sum(len(e[1]) for e in L.events if e[0] == 'tx')} bytes to the device, {len(want)} back; "
          + "; ".join(notes))
    print(f"  reply bytes     : {'identical' if got == bytes(want) else 'DIFFERENT'} ({len(got)} received, "
          f"{len(want)} expected" + (f", first difference at byte {first_bad}" if first_bad is not None else "") + ")")
    print("  " + " / ".join(busy_line) + (" (a client going away)" if esp else ""))
    for l in res.stdout.splitlines():
        if l.startswith(("received", "pauses", "rate converter")) or "ERROR" in l:
            print(f"  {l}")
    print(f"  simulator {el:.1f}s (verilator)")
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
