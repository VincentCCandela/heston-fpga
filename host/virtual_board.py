#!/usr/bin/env python3
"""A stand-in for the board on a pseudo-terminal (Linux, macOS).

    python3 host/virtual_board.py                 # prints a device name such as /dev/pts/3 and keeps running
    python3 host/calibrate.py --port /dev/pts/3   # in another terminal

The host tools then go through pyserial and a tty exactly as they do with
the real board; behind the tty sits the bit-accurate simulator of the FPGA
instead of the FPGA.  Useful for trying the serial code path before the
board is on the desk.  What it cannot show: USB latency, UART framing and
anything else that is physical.
"""
from __future__ import annotations

import argparse
import os
import select
import sys
import threading
import tty

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hestonfpga import link as lk          # noqa: E402
from hestonfpga.simdev import SimDevice    # noqa: E402


class VirtualBoard:
    def __init__(self, device=None, interp=None):
        """device: the SimDevice behind the port (default: the Heston build).
        interp: anything with feed(bytes) -> bytes instead of the command
        interpreter, e.g. a stand-in for a board without a bitstream."""
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)                     # bytes pass unchanged in both directions
        os.set_blocking(self.master, False)
        self.port = os.ttyname(self.slave)
        self.interp = interp if interp is not None else lk.StreamInterpreter(device if device is not None else SimDevice())
        self.bytes_in = 0
        self.bytes_out = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "VirtualBoard":
        self.thread.start()
        return self

    def stop(self):
        self._stop.set()
        self.thread.join(timeout=2.0)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def _run(self):
        out = bytearray()
        while not self._stop.is_set():
            r, w, _ = select.select([self.master], [self.master] if out else [], [], 0.1)
            if w:
                try:
                    n = os.write(self.master, out[:4096])
                    del out[:n]
                    self.bytes_out += n
                except BlockingIOError:
                    pass
            if r:
                try:
                    data = os.read(self.master, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                self.bytes_in += len(data)
                out += self.interp.feed(data)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clk-hz", type=int, default=50_000_000, help="clock the simulated device reports")
    ap.add_argument("--build", choices=["heston", "bates"], default="heston", help="which bitstream to simulate")
    args = ap.parse_args()
    vb = VirtualBoard(SimDevice(build=args.build, clk_hz=args.clk_hz)).start()
    print(f"virtual board on {vb.port}   (use it as --port; Ctrl-C to stop)", flush=True)
    try:
        while True:
            vb.thread.join(1.0)
            if not vb.thread.is_alive():
                break
    except KeyboardInterrupt:
        pass
    vb.stop()
    print(f"{vb.bytes_in} bytes received, {vb.bytes_out} sent")


if __name__ == "__main__":
    main()
