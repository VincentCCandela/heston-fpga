#!/usr/bin/env python3
"""The strategy's programs, with the flags that fit each in the board's 512 KB:

    python3 sw/build_strategies.py            # build/soc/strategy_<model>.words (the board's processor) and
                                              #   build/sw_host/strategy[_<model>] (this computer, the engine over USB)
    python3 sw/build_strategies.py lsv        # one model's only

Prints each board program's size (code, data and static arrays) and what is left.
"""
import glob
import os
import subprocess
import sys

SW = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SW)
TOOLS = os.path.expanduser("~/intelFPGA_lite/24.1std/riscfree/toolchain/riscv32-unknown-elf/bin/riscv32-unknown-elf-")
RAM = 524288
BASE = "black,carry,american,chain,tm,marks,surface,lm,desk,screen"
SMALL = "strategy,cycle,main,plat_board,outq,chain,tm,surface,screen"      # for size: little of a cycle's time, or none
MODELS = {                                                     # board: defines and flags, libraries, small; computer
    "heston": (["-D", "LM_MMAX=400"], "model_pde,pde", "", []),
    "bates": (["-D", "BUILD_MODEL=MODEL_BATES", "-D", "LM_MMAX=400"], "model_pde,pde", "", ["-DBUILD_MODEL=MODEL_BATES"]),
    "lsv": (["--lite", "-D", "BUILD_LSV", "-D", "LM_MMAX=400", "-D", "J_MAX=1856"], "lsv,model_lsv", ",lsv,model_lsv",
            ["-DBUILD_LSV"]),
    "rb": (["-D", "BUILD_RB", "-D", "J_MAX=1152", "-D", "LM_MMAX=400"], "rb,model_rb", ",model_rb,rb,marks,desk,carry",
           ["-DBUILD_RB"]),
}
# the bitcoin programs, one a model, for the module's bitcoin build (esp01s/main/feeds_btc.h): the market is a
# build-time option, MARKET_BTC (sw/lib/market.h: Deribit's BTC options, European; without it US stock options,
# American) - build/soc/strategy_<model>_btc.words
BTC = ["MARKET_BTC"]
MODELS.update({f"{m}_btc": (flags + [x for d in BTC for x in ("-D", d)], libs, small, defs + [f"-D{d}" for d in BTC])
               for m, (flags, libs, small, defs) in list(MODELS.items())})


def base(m):                      # the bitcoin programs: European options only, so no American-option code
    return BASE.replace("american,", "") if m.endswith("_btc") else BASE


def board(m):
    flags, libs, small, _ = MODELS[m]
    out = os.path.join(ROOT, "build", "soc", f"strategy_{m}")
    r = subprocess.run([sys.executable, os.path.join(SW, "build.py"), os.path.join(SW, "main.c"),
                        os.path.join(SW, "plat_board.c"), "-D", "OUTQ", *flags, "--lib",
                        f"{base(m)},{libs},strategy,cycle,outq,m",
                        "--small", SMALL + small, "--out", out], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"{m}: the board's program does not build:\n{r.stderr[-2000:]}")
    size = int(subprocess.run([TOOLS + "size", out + ".elf"], capture_output=True, text=True, check=True)
               .stdout.splitlines()[1].split()[3])
    print(f"{m:7s} {out}.words: {size} bytes, {RAM - size} left")


def host(m):
    _, libs, _, defs = MODELS[m]
    d = os.path.join(ROOT, "build", "sw_host")
    os.makedirs(d, exist_ok=True)
    inc = ["-I" + SW, "-I" + os.path.join(SW, "lib")]
    opt = ["-O2", "-ffp-contract=off", "-fno-fast-math", "-DHOST_BUILD"]
    objs = []
    for f in sorted(glob.glob(os.path.join(SW, "lib", "m", "*.c"))):
        o = os.path.join(d, os.path.basename(f)[:-2] + ".o")
        subprocess.run(["gcc", *opt, "-w", *inc, "-I" + os.path.join(SW, "lib", "m"), "-c", f, "-o", o], check=True)
        objs.append(o)
    src = [os.path.join(SW, "main.c")] + [os.path.join(SW, "host", f) for f in ("main_host.c", "bus_host.c", "io_host.c")]
    src += [os.path.join(SW, "lib", f + ".c") for f in (base(m) + ",strategy,cycle," + libs).split(",")]
    out = os.path.join(d, "strategy" if m == "heston" else f"strategy_{m}")
    subprocess.run(["gcc", *opt, "-Wall", "-Wextra", "-Wno-unused-parameter", *inc, *defs, *src, *objs, "-lm", "-o", out],
                   check=True)
    print(f"{m:7s} {out}")


if __name__ == "__main__":
    for model in sys.argv[1:] or MODELS:
        board(model)
        host(model)
