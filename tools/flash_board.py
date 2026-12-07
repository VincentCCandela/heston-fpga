#!/usr/bin/env python3
"""The board on its own from power-up: a board-alone bitstream built with the flash boot (WITH_FLASH_BOOT,
rtl/top/flash_boot.v) and its model's strategy program, written together to the C5G's configuration flash
(EPCQ256).  At power-up the FPGA loads the bitstream from the flash; the flash boot then copies the program into
the SRAM and starts it.  No computer is needed after this.

    python3 tools/flash_board.py                  # Bates for stocks: build/flash/bates_soc_c5g_boot.jic
    python3 tools/flash_board.py --program        # ...and write it to the flash over the USB-Blaster
    python3 tools/flash_board.py --model heston --program build/soc/strategy_heston.words ...

The flash: the bitstream from address 0 (about 4.2 MB), then at 0xC00000 the program's image, in the order
flash_boot.v reads it: "HBT1", the number of words N, their sum, the N words, each word's low byte first.
Writing the flash keeps the FPGA running the flash loader afterwards: this then loads the bitstream again over
JTAG, which starts the program from the flash as a power-up would.  RUN/PROG (SW11) stays at RUN.
"""
import argparse
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOT_ADDR = 0x00C0_0000                        # rtl/top/flash_boot.v BOOT_ADDR
MAGIC = 0x3154_4248                            # "HBT1"
MAX_WORDS = 131072                             # the SRAM's 512 KB
FLASH = "EPCQ256"                              # the C5G's configuration flash
SFL = "5CGXFC5C6"                              # the device that runs the serial flash loader
SOF = {"bates": "quartus/output_files/bates_soc_c5g.sof", "heston": "quartus/output_files/heston_soc_c5g.sof",
       "lsv": "lsv/quartus/output_files/lsv_soc_c5g.sof", "rb": "rbergomi/quartus/output_files/rbergomi_soc_c5g.sof"}
QUARTUS = os.path.expanduser("~/intelFPGA_lite/24.1std/quartus/bin")


def read_words(path):
    """sw/build.py's OUT.words: one 32-bit word per line, in hex."""
    with open(path) as f:
        return [int(line, 16) for line in f if line.strip()]


def image(words):
    """The bytes flash_boot.v reads at BOOT_ADDR."""
    if not 0 < len(words) <= MAX_WORDS:
        raise ValueError(f"{len(words)} words: the SRAM holds 1 to {MAX_WORDS}")
    head = [MAGIC, len(words), sum(words) & 0xFFFF_FFFF]
    return b"".join(w.to_bytes(4, "little") for w in head + list(words))


def intel_hex(data, base):
    """Intel HEX records of data at byte address base."""
    lines = []

    def rec(kind, addr, payload):
        b = [len(payload), (addr >> 8) & 0xFF, addr & 0xFF, kind] + list(payload)
        lines.append(":" + "".join(f"{x:02X}" for x in b) + f"{(-sum(b)) & 0xFF:02X}")
    upper = None
    for off in range(0, len(data), 16):
        a = base + off
        if a >> 16 != upper:
            upper = a >> 16
            rec(4, 0, [(upper >> 8) & 0xFF, upper & 0xFF])
        rec(0, a & 0xFFFF, data[off:off + 16])
    rec(1, 0, [])
    return "\n".join(lines) + "\n"


COF = """<?xml version="1.0" encoding="US-ASCII" standalone="yes"?>
<cof>
	<eprom_name>{flash}</eprom_name>
	<flash_loader_device>{sfl}</flash_loader_device>
	<output_filename>{jic}</output_filename>
	<n_pages>1</n_pages>
	<width>1</width>
	<mode>7</mode>
	<hex_block>
		<hex_filename>{hex}</hex_filename>
		<hex_addressing>absolute</hex_addressing>
		<hex_offset>0</hex_offset>
	</hex_block>
	<sof_data>
		<user_name>Page_0</user_name>
		<page_flags>1</page_flags>
		<bit0>
			<sof_filename>{sof}</sof_filename>
		</bit0>
	</sof_data>
	<version>10</version>
	<create_cvp_file>0</create_cvp_file>
	<create_hps_iocsr>0</create_hps_iocsr>
	<auto_create_rpd>0</auto_create_rpd>
	<rpd_little_endian>1</rpd_little_endian>
	<options>
		<map_file>1</map_file>
	</options>
	<advanced_options>
		<ignore_epcs_id_check>0</ignore_epcs_id_check>
	</advanced_options>
</cof>
"""


def make_jic(sof, words, out_dir, name):
    """The .jic: the bitstream as page 0 (active serial x1), the program's image at BOOT_ADDR.  Returns its path."""
    os.makedirs(out_dir, exist_ok=True)
    data = image(words)
    hexf, jic, cof = (os.path.join(out_dir, name + ext) for ext in (".hex", ".jic", ".cof"))
    with open(hexf, "w") as f:
        f.write(intel_hex(data, BOOT_ADDR))
    with open(os.path.join(out_dir, name + ".bin"), "wb") as f:
        f.write(data)
    with open(cof, "w") as f:
        f.write(COF.format(flash=FLASH, sfl=SFL, jic=os.path.abspath(jic), hex=os.path.abspath(hexf),
                           sof=os.path.abspath(sof)))
    r = subprocess.run([os.path.join(QUARTUS, "quartus_cpf"), "-c", cof], capture_output=True, text=True,
                       cwd=out_dir)
    if r.returncode != 0:
        sys.exit(r.stdout[-3000:] + r.stderr[-2000:])
    # the bitstream must end before the program begins
    with open(os.path.join(out_dir, name + ".map")) as f:
        for line in f:
            parts = line.split()
            if len(parts) == 3 and parts[0] == "Page_0":
                end = int(parts[2], 16)
                if end >= BOOT_ADDR:
                    sys.exit(f"the bitstream ends at 0x{end:X}, past the program's 0x{BOOT_ADDR:X}")
                print(f"flash: bitstream 0x0 to 0x{end:X}; program {len(words)} words ({len(data)} bytes with "
                      f"its header) from 0x{BOOT_ADDR:X}; sum 0x{sum(words) & 0xFFFFFFFF:08X}")
    return jic


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", choices=sorted(SOF), default="bates")
    ap.add_argument("--sof", help="the bitstream (default: the model's board-alone build)")
    ap.add_argument("--words", help="the program (default: build/soc/strategy_<model>.words, the stock one)")
    ap.add_argument("--program", action="store_true",
                    help="write the flash over the USB-Blaster, then load the bitstream again over JTAG")
    ap.add_argument("--cable", default="1")
    a = ap.parse_args()
    sof = os.path.join(ROOT, a.sof or SOF[a.model])
    words_path = a.words or os.path.join(ROOT, "build", "soc", f"strategy_{a.model}.words")
    name = os.path.splitext(os.path.basename(sof))[0] + "_boot"
    jic = make_jic(sof, read_words(words_path), os.path.join(ROOT, "build", "flash"), name)
    print(f"made {os.path.relpath(jic, ROOT)} from {os.path.relpath(sof, ROOT)} and "
          f"{os.path.relpath(words_path, ROOT)}")
    if not a.program:
        return
    pgm = os.path.join(QUARTUS, "quartus_pgm")
    for what, op in (("the flash", f"ipv;{jic}"), ("the bitstream over JTAG", f"p;{sof}")):
        print(f"writing {what} ...", flush=True)
        r = subprocess.run([pgm, "-c", a.cable, "-m", "jtag", "-o", op], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(r.stdout[-3000:] + r.stderr[-2000:])
    print("done: the flash holds the bitstream and the program; the board runs them now and at every power-up")


if __name__ == "__main__":
    main()
