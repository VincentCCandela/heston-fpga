#!/usr/bin/env python3
"""Build a program for the board's processor (rtl/soc/soc.v) with the RISC-V GCC that comes with Quartus.

    python3 sw/build.py sw/smoke.c [more.c ...] --out build/sw/smoke

writes OUT.elf, OUT.bin, OUT.sram.hex (16-bit words, for tb/soc/sram_model.v's +sram=) and OUT.words (32-bit
words, one per line in hex, for the USB loader).
"""
import argparse
import glob
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.environ.get("RISCV_BIN") or os.path.expanduser(
    "~/intelFPGA_lite/24.1std/riscfree/toolchain/riscv32-unknown-elf/bin")
CC = os.path.join(TOOLS, "riscv32-unknown-elf-gcc")
OBJCOPY = os.path.join(TOOLS, "riscv32-unknown-elf-objcopy")
SIZE = os.path.join(TOOLS, "riscv32-unknown-elf-size")
FLAGS = ["-march=rv32im", "-mabi=ilp32", "-O2", "-ffunction-sections", "-fdata-sections", "-nostartfiles",
         "-Wall", "-Wextra", "-Wno-unused-parameter", "-T", os.path.join(ROOT, "sw", "link.ld"),
         "-Wl,--gc-sections", "-Wl,--no-warn-rwx-segments", "-specs=nano.specs", "-specs=nosys.specs"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sources", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("-D", action="append", default=[], dest="defines")
    ap.add_argument("-I", action="append", default=[], dest="incs")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    elf = a.out + ".elf"
    cmd = [CC] + FLAGS + [f"-D{d}" for d in a.defines] + [f"-I{i}" for i in a.incs] + ["-I", os.path.join(ROOT, "sw"),
                                                         os.path.join(ROOT, "sw", "crt0.S")] + a.sources + \
          ["-o", elf, "-lm", "-lgcc"]
    subprocess.run(cmd, check=True)
    subprocess.run([OBJCOPY, "-O", "binary", elf, a.out + ".bin"], check=True)
    data = open(a.out + ".bin", "rb").read()
    data += b"\0" * (-len(data) % 4)
    with open(a.out + ".sram.hex", "w") as f:
        for i in range(0, len(data), 2):
            f.write(f"{data[i] | (data[i + 1] << 8):04x}\n")
    with open(a.out + ".words", "w") as f:
        for i in range(0, len(data), 4):
            f.write(f"{int.from_bytes(data[i:i + 4], 'little'):08x}\n")
    print(subprocess.run([SIZE, elf], capture_output=True, text=True).stdout.strip())
    print(f"{len(data)} bytes -> {a.out}.sram.hex, {a.out}.words")


if __name__ == "__main__":
    main()
