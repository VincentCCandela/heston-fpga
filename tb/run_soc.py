#!/usr/bin/env python3
"""The board's processor (rtl/soc/soc.v) in the Heston build, in simulation (tb/soc/tb_soc.v, the SRAM model):

  smoke    sw/smoke.c from the SRAM: its address map, the M extension, soft float, the ring, the module's line
           (looped back: what it sends comes back)
  replay   a Heston solve recorded on the simulator (tb/soc/session_to_c.py), replayed by the processor on the
           PDE engine's RTL, every word read compared with the simulator's
  loader   sw/smoke.c again, but loaded, checked, started and read out over the USB pins with the host's own
           code (host/hestonfpga/cpu.py), as host/cpu.py does on the board

    python3 tb/run_soc.py [--test smoke|replay|loader|all] [--sim verilator|iverilog]
"""
import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tb"))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.join(ROOT, "tb", "soc"))
from run_top import RTL  # noqa: E402
from hestonfpga import cpu as cp  # noqa: E402
from hestonfpga import link as lk  # noqa: E402

HARDFLOAT = ["rtl/third_party/hardfloat/" + f for f in (
    "HardFloat_primitives.v", "HardFloat_rawFN.v", "isSigNaNRecFN.v", "RISCV/HardFloat_specialize.v", "addRecFN.v",
    "mulRecFN.v", "divSqrtRecFN_small.v", "compareRecFN.v", "fNToRecFN.v", "recFNToFN.v", "iNToRecFN.v",
    "recFNToIN.v", "recFNToRecFN.v")]
FPU = HARDFLOAT + ["rtl/soc/fpu.v"]
SOC = ["rtl/third_party/picorv32/picorv32.v"] + FPU + ["rtl/soc/soc.v", "rtl/soc/sram_ctrl.v", "rtl/soc/sram_cache.v",
       "rtl/soc/scratch.v", "rtl/soc/bus_arb.v", "tb/soc/sram_model.v", "tb/soc/tb_soc.v"]
HF_INC = [f"-I{ROOT}/rtl/third_party/hardfloat", f"-I{ROOT}/rtl/third_party/hardfloat/RISCV"]
BUILD = os.path.join(ROOT, "build", "soc")


def build_sw(src, out, incs=()):
    subprocess.run([sys.executable, os.path.join(ROOT, "sw", "build.py"), src, "--out", out] +
                   [f"-I{i}" for i in incs], check=True, cwd=ROOT, stdout=subprocess.DEVNULL)


_built = {}


def simulate(sim, plusargs):
    srcs = [os.path.join(ROOT, s) for s in RTL + SOC]
    incs = [f"-I{ROOT}/rtl/pde/gen", f"-I{ROOT}/rtl/pf/gen"] + HF_INC
    defs = ["-DWITH_SOC"]
    os.makedirs(BUILD, exist_ok=True)
    if sim == "iverilog":
        exe = os.path.join(BUILD, "tb_soc.vvp")
        if sim not in _built:
            subprocess.run(["iverilog", "-g2005", "-s", "tb_soc", "-o", exe] + incs + defs + srcs, check=True,
                           cwd=ROOT)
        cmd = ["vvp", "-n", exe]
    else:
        mdir = os.path.join(BUILD, "obj_soc")
        if sim not in _built:
            subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                            "-Wno-STMTDLY", "-Wno-INITIALDLY", "-Wno-MULTIDRIVEN", "-O3", "--top-module", "tb_soc",
                            "--Mdir", mdir, "-o", "tb_soc"] + incs + defs + srcs, check=True, cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cmd = [os.path.join(mdir, "tb_soc")]
    _built[sim] = True
    return subprocess.run(cmd + plusargs, capture_output=True, text=True, cwd=ROOT).stdout


def ring_of(log):
    return [int(w, 16) for w in re.findall(r"^W ([0-9a-f]{8})$", log, re.M)]


def esp_of(log):
    return bytes(int(b, 16) for b in re.findall(r"^ESP ([0-9a-f]{2})$", log, re.M))


def trapped(log):
    m = re.search(r"^TRAP (\d)", log, re.M)
    return m is None or m.group(1) != "0"


def smoke_ok(w):
    """sw/smoke.c's ring, with the module's line looped back."""
    return (len(w) == 10 and w[0] == 0x534F4321 and w[1] == w[2] == 0x48535431 and w[3] == 50_000_000
            and w[4] == 1414213562 and w[6] == 0 and w[7] == 3 and w[8] == 0x4F4B0A and w[9] & 4 == 0)


def smoke(a):
    out = os.path.join(BUILD, "smoke")
    build_sw(os.path.join(ROOT, "sw", "smoke.c"), out)
    log = simulate(a.sim, [f"+sram={out}.sram.hex", "+loop", f"+cycles={a.cycles}"])
    w = ring_of(log)
    prog = re.search(r"^PROGRESS ([0-9a-f]{8})", log, re.M)
    ok = (not trapped(log) and prog and int(prog.group(1), 16) == 0x80000000 and smoke_ok(w)
          and esp_of(log) == b"OK\n")
    print(f"[{'ok  ' if ok else 'FAIL'}] smoke: the processor boots from the SRAM, reads the build's ID through its "
          f"own register and the engines' bus, the M extension, soft float, the cycle counter "
          f"({w[5] if len(w) > 5 else '?'} cycles for an empty loop of 100), the orders ring, the module's line "
          f"both ways ({esp_of(log)!r} out, {w[7] if len(w) > 7 else '?'} bytes back)")
    if not ok:
        print(log.strip()[-1500:])
    return ok


def replay(a):
    subprocess.run([sys.executable, "-s", os.path.join(ROOT, "tb", "soc", "session_to_c.py"), "--out",
                    os.path.join(BUILD, "session.h")], check=True, cwd=ROOT, stdout=subprocess.DEVNULL)
    out = os.path.join(BUILD, "replay")
    build_sw(os.path.join(ROOT, "sw", "replay.c"), out, incs=[BUILD])
    log = simulate(a.sim, [f"+sram={out}.sram.hex", f"+cycles={max(a.cycles, 20_000_000)}"])
    w = ring_of(log)
    ok = (not trapped(log) and len(w) == 5 and w[0] == 0x52504C59 and w[1] == 22 and w[2] == 0
          and esp_of(log) == b"OK\n")
    print(f"[{'ok  ' if ok else 'FAIL'}] replay: the processor drives the PDE engine as the host does, a Heston "
          f"solve recorded on the simulator replayed on the register bus: "
          + (f"{w[1]} words read, {w[2]} differ from the simulator's, {w[4]:,} cycles" if len(w) == 5
             else log.strip()[-800:]))
    return ok


class _Replies:
    """A transport that hands back the bytes the testbench recorded, for Link.run to parse."""
    def __init__(self, rx: bytes):
        self.rx = bytearray(rx)

    def send(self, data: bytes):
        pass

    def recv(self, n: int) -> bytes:
        d = bytes(self.rx[:n])
        del self.rx[:n]
        return d


def loader(a):
    out = os.path.join(BUILD, "smoke")
    build_sw(os.path.join(ROOT, "sw", "smoke.c"), out)
    words = cp.read_words(out + ".words")
    words += [0] * (cp.WINDOW_WORDS + 64 - len(words))     # two windows: past the program, .bss and free space
    loads = cp.load_batches(words, verify=True)
    batches = loads + [cp.start_batch(), None, cp.report_batch(n_ring=10)]
    d = os.path.join(BUILD, "tv_loader")
    os.makedirs(d, exist_ok=True)
    nrx = 0
    with open(os.path.join(d, "stream.txt"), "w") as f:
        for b in batches:
            if b is None:
                f.write("P\n")
                continue
            for tx, n in b.transfers():
                f.write("".join(f"T {x:02x}\n" for x in tx))
                nrx += n
                f.write(f"E {nrx}\n")
    log = simulate(a.sim, [f"+dir={d}", "+loop", f"+cycles={max(a.cycles, 40_000_000)}"])
    rx = bytes(int(line, 16) for line in open(os.path.join(d, "rx.txt")) if line.strip())
    L = lk.Link(_Replies(rx))
    try:
        bad = cp.check_load(words, [L.run(b) for b in loads])
        L.run(batches[len(loads)])
        st, prog, (rw, rr), ring = L.run(batches[-1])
    except Exception as e:                                  # short of replies
        print(f"[FAIL] loader: {e}; {len(rx)} reply bytes of {nrx}")
        print(log.strip()[-800:])
        return False
    ok = (not bad and len(rx) == nrx and st[0] & 3 == 1 and prog[0] == 0x80000000 and rw == 10 and rr == 0
          and smoke_ok(ring) and not trapped(log))
    print(f"[{'ok  ' if ok else 'FAIL'}] loader: over the USB pins with host/hestonfpga/cpu.py, {len(words)} words "
          f"in {len(loads)} windows loaded into the SRAM and read back ({len(bad)} differ), the processor "
          f"started, main returned "
          f"{prog[0] & 0x7FFFFFFF}, its 10 ring words read out as host/cpu.py does: "
          f"{'as the smoke test expects' if smoke_ok(ring) else [hex(x) for x in ring]}")
    if not ok:
        print(log.strip()[-800:])
    return ok


def fpu(a):
    """The floating-point unit alone (tb/soc/tb_fpu.v), every vector of tb/soc/fpu_vectors.py against this
    computer's IEEE arithmetic."""
    os.makedirs(BUILD, exist_ok=True)
    vec = os.path.join(BUILD, "fpu_vectors.txt")
    subprocess.run([sys.executable, os.path.join(ROOT, "tb", "soc", "fpu_vectors.py"), "--out", vec, "--n",
                    str(a.fpu_n)] + (["--narrow"] if a.narrow else []), check=True, cwd=ROOT,
                   stdout=subprocess.DEVNULL)
    mdir = os.path.join(BUILD, "obj_fpu_narrow" if a.narrow else "obj_fpu")
    srcs = [os.path.join(ROOT, f) for f in FPU + ["tb/soc/tb_fpu.v"]]
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-O3", "--top-module", "tb_fpu", "--Mdir", mdir, "-o",
                    "tb_fpu"] + HF_INC + (["-GNARROW=1"] if a.narrow else []) + srcs, check=True, cwd=ROOT,
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    log = subprocess.run([os.path.join(mdir, "tb_fpu"), f"+vec={vec}"], capture_output=True, text=True,
                         cwd=ROOT).stdout
    import fpu_vectors as fv
    rows = re.findall(r"^OP (\d+) vectors (\d+) differ (\d+) clocks (-?\d+)$", log, re.M)
    if a.narrow:                                         # the operations it has
        rows = [r for r in rows if r[1] != "0"]
    tot = re.search(r"^TOTAL (\d+) (\d+)$", log, re.M)
    ok = bool(tot) and tot.group(2) == "0" and len(rows) == (10 if a.narrow else 16)
    print(f"[{'ok  ' if ok else 'FAIL'}] fpu{' (narrow)' if a.narrow else ''}: the floating-point unit against this computer's IEEE 754 arithmetic, "
          f"{tot.group(1) if tot else '?'} vectors, {tot.group(2) if tot else '?'} different:")
    for op, nv, nb, clk in rows:
        print(f"         {fv.NAMES[int(op)]:18s} {int(nv):6d} vectors, {int(nb):3d} different, at most {clk:>3s} clocks")
    if not ok:
        print("\n".join(l for l in log.splitlines() if l.startswith("DIFF"))[:3000])
    return ok


BENCH = {1: "double add", 2: "double multiply", 3: "double divide", 4: "sqrt", 5: "exp", 6: "log", 7: "erfc",
         8: "a Black-Scholes call", 9: "float add", 10: "float multiply", 11: "expf", 12: "an engine register read"}


def bench(a):
    """Not a check: the processor's cycles per operation (sw/bench.c), from the RTL."""
    out = os.path.join(BUILD, "bench")
    build_sw(os.path.join(ROOT, "sw", "bench.c"), out)
    log = simulate(a.sim, [f"+sram={out}.sram.hex", f"+cycles={max(a.cycles, 40_000_000)}"])
    w = ring_of(log)
    if trapped(log) or len(w) < 2 or w[0] != 0x424E4348:
        print("[FAIL] bench: " + log.strip()[-800:])
        return False
    print(f"bench: the processor at 50 MHz, from the RTL (the empty loop's {w[1]} cycles taken off):")
    for code, cyc in zip(w[2::2], w[3::2]):
        print(f"  {BENCH.get(code, code):24s} {cyc:8,d} cycles  {cyc / 50:10.1f} us")
    return True


def inject(a):
    """Bytes fed into the module's receive buffer over the USB pins (cpu.feed_batches) and read by the processor."""
    out = os.path.join(BUILD, "inject")
    build_sw(os.path.join(ROOT, "sw", "inject_test.c"), out)
    words = cp.read_words(out + ".words")
    data = bytes((i * 37 + 11) & 0xFF for i in range(256))
    loads = cp.load_batches(words, verify=False)
    batches = loads + [cp.start_batch()] + cp.feed_batches(data, 256) + [None, cp.report_batch(n_ring=5)]
    d = os.path.join(BUILD, "tv_inject")
    os.makedirs(d, exist_ok=True)
    nrx = 0
    with open(os.path.join(d, "stream.txt"), "w") as f:
        for b in batches:
            if b is None:
                f.write("P\n")
                continue
            for tx, n in b.transfers():
                f.write("".join(f"T {x:02x}\n" for x in tx))
                nrx += n
                f.write(f"E {nrx}\n")
    log = simulate(a.sim, [f"+dir={d}", f"+cycles={max(a.cycles, 40_000_000)}"])
    rx = bytes(int(line, 16) for line in open(os.path.join(d, "rx.txt")) if line.strip())
    L = lk.Link(_Replies(rx))
    for b in batches:
        if b is not None and b is not batches[-1]:
            L.run(b)
    st, prog, (rw, rr), ring = L.run(batches[-1])
    h = 2166136261
    for x in data:
        h = ((h ^ x) * 16777619) & 0xFFFFFFFF
    ok = (len(ring) == 5 and ring[0] == 0x214A4E49 and ring[1] == 256 and ring[2] == h
          and ring[3] == int.from_bytes(data[:4], "little") and not trapped(log))
    print(f"[{'ok  ' if ok else 'FAIL'}] inject: 256 bytes fed into the module's receive buffer over the USB pins "
          f"(0xB000), read by the processor as the module's: {ring[1] if len(ring) > 1 else '?'} bytes, hash "
          f"{'as sent' if ok else 'DIFFERENT'}")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["iverilog", "verilator"], default="verilator")
    ap.add_argument("--cycles", type=int, default=2_000_000)
    ap.add_argument("--test", choices=["fpu", "smoke", "replay", "loader", "inject", "bench", "all"], default="all")
    ap.add_argument("--fpu-n", type=int, default=4000, help="random vectors per operation (fpu)")
    ap.add_argument("--narrow", action="store_true", help="fpu: the unit built NARROW (the LSV build's)")
    a = ap.parse_args()
    ok = True
    for name, fn in (("fpu", fpu), ("smoke", smoke), ("replay", replay), ("loader", loader), ("inject", inject)):
        if a.test in (name, "all"):
            ok &= fn(a)
    if a.test == "bench":
        ok &= bench(a)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
