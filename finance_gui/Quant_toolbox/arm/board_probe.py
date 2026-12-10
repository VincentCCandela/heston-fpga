"""
Work out what Zynq board this is and where its UART is.

    python board_probe.py            # USB devices + chip + UART pins (needs xsdb)
    python board_probe.py --no-jtag  # USB devices only

Run it right after a power cycle, BEFORE programming anything from Vivado/Vitis:
the pin settings it reads are the ones the board's own boot firmware (from its
flash or SD card) set up. After you load your own design they are yours instead.

Needs xsdb (comes with Vitis: source .../Vitis/settings64.sh first).
"""

import re
import shutil
import subprocess
import sys
import tempfile

from serial.tools import list_ports

# USB vendor:product -> what it usually is on a Zynq board
KNOWN_USB = {
    (0x0403, 0x6010): "FTDI FT2232 (2 ports: usually JTAG + UART on the same cable)",
    (0x0403, 0x6011): "FTDI FT4232H (4 ports: on LibreSDR/HamGeek 7020, port 0 = JTAG, port 2 = UART)",
    (0x0403, 0x6014):"FTDI FT232H (single port: usually JTAG only)",
    (0x0403, 0x6001): "FTDI FT232R USB-UART adapter",
    (0x0403, 0x6015): "FTDI FT231X USB-UART adapter",
    (0x1A86, 0x7523): "CH340 USB-UART adapter",
    (0x1A86, 0x55D4): "CH9102 USB-UART adapter",
    (0x10C4, 0xEA60): "CP210x USB-UART adapter",
    (0x067B, 0x2303): "PL2303 USB-UART adapter",
    (0x03FD, 0x0008): "Xilinx Platform Cable USB II (JTAG only)",
}

# Zynq registers (UG585)
MIO_PIN_0 = 0xF8000700        # 54 registers, one per MIO pin
APER_CLK_CTRL = 0xF800012C    # bit 20 = UART0 clock on, bit 21 = UART1
UART_CLK_CTRL = 0xF8000154    # bit 0 = UART0 reference clock on, bit 1 = UART1
IO_TYPE = {1: "1.8 V", 2: "2.5 V", 3: "3.3 V", 4: "HSTL"}


def usb_devices():
    print("== Serial ports ==")
    # /dev/ttyS* without a USB id are the PC's built-in serial placeholders: skip them
    ports = sorted((p for p in list_ports.comports() if p.vid is not None),
                   key=lambda p: p.device)
    if not ports:
        print("  none. With no USB-UART on the board, plug in a 3.3 V USB-UART adapter.")
    for p in ports:
        kind = KNOWN_USB.get((p.vid, p.pid), "unknown")
        ids = f"{p.vid:04x}:{p.pid:04x}" if p.vid is not None else "----:----"
        print(f"  {p.device:16s} {ids}  {kind}  ({p.description})")
    print()


def decode_mio(values):
    """values[n] = MIO_PIN_n register. Returns [(pin, uart, 'TX'/'RX', voltage)]."""
    found = []
    for n, v in enumerate(values):
        # UART function: L0_SEL = L1_SEL = L2_SEL = 0 and L3_SEL = 0b111 (bits 7:1 = 1110000)
        if v & 0xFE != 0xE0:
            continue
        uart = 1 if n % 4 in (0, 1) else 0       # UART1 on MIO 8,9 / 12,13 / ...; UART0 on 10,11 / 14,15 / ...
        even = n % 2 == 0
        direction = ("TX" if even else "RX") if uart == 1 else ("RX" if even else "TX")
        found.append((n, uart, direction, IO_TYPE.get((v >> 9) & 7, "?")))
    return found


def parse_mrd(text):
    """xsdb 'mrd' output lines 'F8000700:   000016E1' -> {address: value}"""
    return {int(a, 16): int(v, 16)
            for a, v in re.findall(r"^\s*([0-9A-Fa-f]{8}):\s+([0-9A-Fa-f]{8})", text, re.M)}


def jtag_probe():
    xsdb = shutil.which("xsdb")
    if not xsdb:
        print("xsdb not found: run `source <Vitis install>/settings64.sh` first, or use --no-jtag.")
        return
    tcl = f"""
connect
# a freshly started hw_server needs a moment to find the cable
for {{set i 0}} {{$i < 20 && [llength [targets -target-properties]] == 0}} {{incr i}} {{ after 500 }}
puts "@@TARGETS"
puts [targets]
targets -set -nocase -filter {{name =~ "*Cortex-A9*#0"}}
puts "@@REGS"
mrd -force 0x{MIO_PIN_0:08X} 54
mrd -force 0x{APER_CLK_CTRL:08X}
mrd -force 0x{UART_CLK_CTRL:08X}
exit
"""
    with tempfile.NamedTemporaryFile("w", suffix=".tcl", delete=False) as f:
        f.write(tcl)
    out = subprocess.run([xsdb, f.name], capture_output=True, text=True, timeout=120)
    text = out.stdout + out.stderr
    if "@@REGS" not in text:
        print("xsdb couldn't reach the board:\n" + text)
        return

    print("== JTAG chain (chip name is the line with xc7z...) ==")
    print(text.split("@@TARGETS")[1].split("@@REGS")[0].strip())
    print()

    regs = parse_mrd(text.split("@@REGS")[1])
    mio = [regs.get(MIO_PIN_0 + 4 * n, 0) for n in range(54)]
    report(mio, regs.get(APER_CLK_CTRL, 0), regs.get(UART_CLK_CTRL, 0))


def report(mio, aper, uclk):
    print("== UART pins set up by the board's boot firmware ==")
    pins = decode_mio(mio)
    if not pins:
        if not (aper >> 20 & 3):
            print("  none, and the UARTs are switched off: nothing booted on the ARM. The board\n"
                  "  is in JTAG boot mode, or its flash/SD has no boot image, so there is no\n"
                  "  factory pin setup to read. Use the schematic / a photo of the board instead.")
        else:
            print("  none on MIO, but a UART is switched on: it is probably routed through the\n"
                  "  FPGA fabric (EMIO). Look at the pin constraints of the design that booted.")
    for n, uart, d, volts in pins:
        print(f"  MIO {n:2d}  UART{uart} {d}  ({volts})")
    for u in (0, 1):
        on = bool(aper >> (20 + u) & 1) and bool(uclk >> u & 1)
        print(f"  UART{u} clock: {'on' if on else 'off'}")
    eth = sum(1 for n in range(16, 28) if mio[n] & 0x2)
    print(f"  Ethernet (GEM0 on MIO 16-27): {'yes' if eth >= 12 else 'no'}")
    print("\nIn Vivado: Zynq block -> MIO Configuration -> I/O Peripherals -> enable that\n"
          "UART on those MIO pins. In Vitis, stdin/stdout must point at the same UART.")


if __name__ == "__main__":
    usb_devices()
    if "--no-jtag" not in sys.argv:
        jtag_probe()
