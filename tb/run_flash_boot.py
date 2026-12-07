#!/usr/bin/env python3
"""The flash boot (rtl/top/flash_boot.v) in simulation: heston_top with the board's processor and WITH_FLASH_BOOT,
the SRAM model, and a model of the EPCQ256 behind the FPGA's active-serial block (tb/soc/epcq_model.v):

  smoke      sw/smoke.c's image in the flash, the SRAM empty: copied, started without the host, and it runs as
             tb/run_soc.py's smoke test expects
  reversed   the same, its bytes bit-reversed (as a .jic stores them) and the flash left in 4-byte address mode
  bad_sum    one word of the image changed: nothing started
  blank      a blank flash: nothing written, and the host's loader over USB (host/hestonfpga/cpu.py) works as before
  bates      the Bates stock program (build/soc/strategy_bates.words) from the flash: the SRAM then holds it word
             for word (the boot's time, at 50 MHz, printed)

    python3 tb/run_flash_boot.py [--test smoke|reversed|bad_sum|blank|bates|all]
"""
import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tb"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import run_soc as rs  # noqa: E402
import flash_board as fb  # noqa: E402

BUILD = os.path.join(ROOT, "build", "soc", "flash_boot")
MDIR = os.path.join(BUILD, "obj")


def build():
    srcs = [os.path.join(ROOT, s) for s in rs.RTL + rs.SOC + ["rtl/top/flash_boot.v", "tb/soc/epcq_model.v"]]
    incs = [f"-I{ROOT}/rtl/pde/gen", f"-I{ROOT}/rtl/pf/gen"] + rs.HF_INC
    os.makedirs(BUILD, exist_ok=True)
    subprocess.run(["verilator", "--binary", "--timing", "-Wno-fatal", "-Wno-WIDTH", "-Wno-TIMESCALEMOD",
                    "-Wno-STMTDLY", "-Wno-INITIALDLY", "-Wno-MULTIDRIVEN", "-O3", "--top-module", "tb_soc",
                    "--Mdir", MDIR, "-o", "tb_soc", "-DWITH_SOC", "-DWITH_FLASH_BOOT"] + incs + srcs,
                   check=True, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run(plusargs):
    return subprocess.run([os.path.join(MDIR, "tb_soc")] + plusargs, capture_output=True, text=True,
                          cwd=ROOT).stdout


def flash_file(name, data, reverse=False):
    """The model's +flash file: the image's bytes, one per line, from the model's window (BOOT_ADDR)."""
    path = os.path.join(BUILD, name + ".hex")
    with open(path, "w") as f:
        for b in data:
            f.write(f"{int(f'{b:08b}'[::-1], 2) if reverse else b:02x}\n")
    return path


def boot_state(log):
    m = re.search(r"^BOOT (\d) RUN (\d)", log, re.M)
    e = re.search(r"^EPCQ errors (\d+) addr4 (\d) wel (\d) cmds (\d+) reads (\d+)", log, re.M)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None), tuple(int(x) for x in e.groups()) if e else None


def smoke_words():
    out = os.path.join(rs.BUILD, "smoke")
    rs.build_sw(os.path.join(ROOT, "sw", "smoke.c"), out)
    return rs.cp.read_words(out + ".words")


def from_flash(name, reverse, extra, what):
    words = smoke_words()
    log = run([f"+flash={flash_file(name, fb.image(words), reverse)}", "+nostart", "+loop", "+cycles=4000000"]
              + extra)
    (res, run_bit), ep = boot_state(log)
    w = rs.ring_of(log)
    prog = re.search(r"^PROGRESS ([0-9a-f]{8})", log, re.M)
    ok = (res == 1 and ep is not None and ep[0] == 0 and ep[1] == 0 and ep[2] == 0 and ep[4] == 1
          and not rs.trapped(log) and prog and int(prog.group(1), 16) == 0x80000000 and rs.smoke_ok(w)
          and rs.esp_of(log) == b"OK\n")
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}: {what}; {len(words)} words copied and started with no host, "
          f"smoke ring {'as expected' if rs.smoke_ok(w) else w}, the flash left in 3-byte mode with writes "
          f"disabled ({ep})")
    if not ok:
        print(log.strip()[-1500:])
    return ok


def bad_sum(a):
    words = smoke_words()
    data = bytearray(fb.image(words))
    data[12 + 4 * 20] ^= 0x01                       # one bit of program word 20
    log = run([f"+flash={flash_file('bad_sum', bytes(data))}", "+nostart", "+cycles=300000"])
    (res, run_bit), ep = boot_state(log)
    prog = re.search(r"^PROGRESS ([0-9a-f]{8})", log, re.M)
    ok = res == 3 and run_bit == 0 and prog and int(prog.group(1), 16) == 0 and ep is not None and ep[0] == 0
    print(f"[{'ok  ' if ok else 'FAIL'}] bad_sum: one bit of the image changed: result {res} (3: wrong sum), "
          f"processor {'held in reset' if run_bit == 0 else 'RUNNING'}")
    if not ok:
        print(log.strip()[-1500:])
    return ok


def blank(a):
    """A blank flash: the host's loader test of tb/run_soc.py, on this build."""
    saved = rs.simulate
    rs.simulate = lambda sim, plusargs: run(plusargs)
    try:
        ok = rs.loader(a)
    finally:
        rs.simulate = saved
    # and the boot found nothing
    log = run(["+nostart", "+cycles=200000"])
    (res, run_bit), ep = boot_state(log)
    ok2 = res == 2 and run_bit == 0 and ep is not None and ep[0] == 0 and ep[1] == 0
    print(f"[{'ok  ' if ok2 else 'FAIL'}] blank: no image: result {res} (2: none), nothing written, processor "
          f"held in reset ({ep})")
    return ok and ok2


def bates(a):
    path = os.path.join(ROOT, "build", "soc", "strategy_bates.words")
    words = fb.read_words(path)
    dump = os.path.join(BUILD, "bates.sram")
    log = run([f"+flash={flash_file('bates', fb.image(words), True)}", "+nostart", f"+dump={dump}",
               "+cycles=8000000"])
    (res, run_bit), ep = boot_state(log)
    m = re.search(r"^BOOTED (\d+) clocks", log, re.M)
    halves = [int(x, 16) for x in open(dump).read().split() if not x.startswith("//")]
    got = [halves[2 * i] | (halves[2 * i + 1] << 16) for i in range(len(words))]
    bad = sum(1 for x, y in zip(words, got) if x != y)
    ok = res == 1 and run_bit == 1 and bad == 0 and ep is not None and ep[0] == 0
    clocks = int(m.group(1)) if m else 0
    print(f"[{'ok  ' if ok else 'FAIL'}] bates: {len(words)} words of {os.path.relpath(path, ROOT)} from the flash "
          f"(bit-reversed, as the .jic stores them): {bad} differ in the SRAM; started; "
          f"{clocks:,} clocks = {clocks / 50e6 * 1000:.0f} ms at 50 MHz")
    if not ok:
        print(log.strip()[-1500:])
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", choices=["smoke", "reversed", "bad_sum", "blank", "bates", "all"], default="all")
    ap.add_argument("--cycles", type=int, default=4_000_000)
    ap.add_argument("--sim", default="verilator")
    a = ap.parse_args()
    build()
    tests = {"smoke": lambda a: from_flash("smoke", False, [], "the image as written"),
             "reversed": lambda a: from_flash("reversed", True, ["+addr4"], "bit-reversed, flash in 4-byte mode"),
             "bad_sum": bad_sum, "blank": blank, "bates": bates}
    names = list(tests) if a.test == "all" else [a.test]
    results = [tests[n](a) for n in names]
    print(f"{sum(results)} of {len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
