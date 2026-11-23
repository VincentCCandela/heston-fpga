#!/usr/bin/env python3
"""Build a program for the board's processor (rtl/soc/soc.v) with the RISC-V GCC that comes with Quartus.

    python3 sw/build.py sw/smoke.c [more.c ...] --out build/sw/smoke

writes OUT.elf, OUT.bin, OUT.sram.hex (16-bit words, for tb/soc/sram_model.v's +sram=) and OUT.words (32-bit
words, one per line in hex, for the USB loader).  sw/fpu.c goes into every program (the floating-point unit behind
the compiler's soft-float calls) unless --soft-float; --lib adds parts of the pipeline's library (sw/lib), each
file compiled on its own (the math library, sw/lib/m, with its own math.h).
"""
import argparse
import glob
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.environ.get("RISCV_BIN") or os.path.expanduser(
    "~/intelFPGA_lite/24.1std/riscfree/toolchain/riscv32-unknown-elf/bin")
CC = os.path.join(TOOLS, "riscv32-unknown-elf-gcc")
OBJCOPY = os.path.join(TOOLS, "riscv32-unknown-elf-objcopy")
SIZE = os.path.join(TOOLS, "riscv32-unknown-elf-size")
OBJDUMP = os.path.join(TOOLS, "riscv32-unknown-elf-objdump")
COMMON = ["-march=rv32im", "-mabi=ilp32", "-O2", "-ffunction-sections", "-fdata-sections", "-Wall", "-Wextra",
          "-Wno-unused-parameter"]
LINK = ["-nostartfiles", "-T", os.path.join(ROOT, "sw", "link.ld"), "-Wl,--gc-sections", "-Wl,--no-warn-rwx-segments",
        "-specs=nano.specs", "-specs=nosys.specs"]
MLIB = os.path.join(ROOT, "sw", "lib", "m")
LIB = os.path.join(ROOT, "sw", "lib")


def lib_sources(names):
    """--lib black,carry,...: sw/lib/<name>.c; "m": every file of the math library (sw/lib/m)."""
    out = []
    for n in names:
        if n == "m":
            out += sorted(glob.glob(os.path.join(MLIB, "*.c")))
        else:
            out.append(os.path.join(LIB, n + ".c"))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sources", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("-D", action="append", default=[], dest="defines")
    ap.add_argument("-I", action="append", default=[], dest="incs")
    ap.add_argument("--soft-float", action="store_true", help="libgcc's soft-float routines, not the board's unit")
    ap.add_argument("--lib", default="", help="the pipeline's library parts to link: black,carry,...,m (comma)")
    ap.add_argument("--small", default="", help="sources (base names, comma) compiled for size (-Os): run once a "
                    "cycle, not in the numerics' loops")
    ap.add_argument("--lite", action="store_true", help="for the LSV build's processor (rtl/soc/soc.v FPU_NARROW, "
                    "CPU_DIV 0): no divide instructions (-mno-div, sw/intdiv.c), the unit's narrow set (FPU_NARROW)")
    a = ap.parse_args()
    common = COMMON + (["-mno-div", "-DFPU_NARROW"] if a.lite else [])
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    elf = a.out + ".elf"
    fpu = [] if a.soft_float else [os.path.join(ROOT, "sw", "fpu.c")]
    srcs = [os.path.join(ROOT, "sw", "crt0.S")] + a.sources + fpu + lib_sources([n for n in a.lib.split(",") if n])
    if a.lite:
        srcs.append(os.path.join(ROOT, "sw", "intdiv.c"))
    objdir = a.out + ".obj"
    os.makedirs(objdir, exist_ok=True)
    objs = []
    for src in srcs:                                     # one object each: the math library's own include path
        obj = os.path.join(objdir, os.path.basename(src).rsplit(".", 1)[0] + ".o")
        inc = ["-I", MLIB] if os.path.dirname(os.path.abspath(src)) == MLIB else \
              [f"-I{i}" for i in a.incs] + ["-I", os.path.join(ROOT, "sw"), "-I", LIB]
        opt = ["-Os"] if os.path.basename(src).rsplit(".", 1)[0] in a.small.split(",") else []
        subprocess.run([CC] + common + opt + [f"-D{d}" for d in a.defines] + inc + ["-c", src, "-o", obj], check=True)
        objs.append(obj)
    subprocess.run([CC] + common + LINK + objs + ["-o", elf, "-lm", "-lgcc"], check=True)
    if a.lite:                                           # the processor has no divider: none may be left
        dis = subprocess.run([OBJDUMP, "-d", elf], capture_output=True, text=True, check=True).stdout
        bad = [l for l in dis.splitlines() if re.search(r"\t(div|divu|rem|remu)\s", l)]
        if bad:
            sys.exit(f"{len(bad)} divide instructions in {elf}, e.g.\n" + "\n".join(bad[:5]))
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
