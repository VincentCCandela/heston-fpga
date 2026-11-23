"""The ESP-01S side of a session played into the RTL (tb/tb_esp_top.v), shared by every build's
serial-pin test with --link esp: tb/run_top.py (Heston, Bates), rbergomi/tb/run_rb_top.py and
lsv/tb/run_lsv_top.py.

Before the host's bytes come the module's boot messages, sent while it has no client and at the
link's own rate (the worst case: at its ROM's 74 880 baud the FPGA's receiver rejects them anyway),
with every command letter of the protocol in them.  Then a client connects (RUN_n low) and the module
asks for pauses at random for the rest of the session.  The replies must be exactly those of the
session without the module.
"""
from __future__ import annotations

BOOT_JUNK = b"\x00 ets Jan  8 2013,rst cause:2, boot mode:(3,6)\r\n?W\xff\xffR\x00\x10\x00\x01X\x01?\r\n"


def prologue() -> list:
    """The stream lines (tb/tb_esp_top.v's language) that start every session through the ESP-01S."""
    return [f"T {b:02x}" for b in BOOT_JUNK] + ["D 200", "R 0", "P 1"]


def paused(stdout: str) -> bool:
    """Did the module's pauses happen, and did they hold back at least one reply?  If not, they
    tested nothing."""
    return any(l.startswith("pauses: ") and not l.startswith("pauses: 0,") and ", 0 of them held" not in l
               for l in stdout.splitlines())
