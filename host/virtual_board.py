#!/usr/bin/env python3
"""A stand-in for the board on a pseudo-terminal (Linux, macOS), or on the
network the way the board is reached through its ESP-01S.

    python3 host/virtual_board.py                 # prints a device name such as /dev/pts/3 and keeps running
    python3 host/calibrate.py --port /dev/pts/3   # in another terminal

    python3 host/virtual_board.py --tcp 8266      # the board behind an ESP-01S, on this computer
    python3 host/board_check.py --port tcp:localhost

The host tools then go through pyserial and a tty, or a TCP socket, exactly
as they do with the real board; behind it sits the bit-accurate simulator of
the FPGA instead of the FPGA.  Useful for trying a code path before the
board is on the desk.  With --tcp it also behaves as the ESP-01S firmware
does (esp01s/): one client at a time, "BUSY <address>" and a closed
connection for any other, and a freshly reset device for every client.
What it cannot show: USB or Wi-Fi latency, UART framing and anything else
that is physical.
"""
from __future__ import annotations

import argparse
import os
import select
import socket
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


class TcpBoard:
    """The board behind its ESP-01S, as a TCP server on this computer.  Like
    the module: one client at a time; another gets b"BUSY <address>\\n" and is
    closed; each client starts with a fresh device, as the module's RUN line
    resets the FPGA's engines (new_interp() makes one per client).

    drop_after: close each connection after that many bytes have come in -
    a module that lost bytes and gave up on the client, for the tests."""
    def __init__(self, new_interp, host: str = "127.0.0.1", port: int = 0, drop_after: int = 0):
        self.new_interp = new_interp
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.drop_after = drop_after
        self.clients = 0
        self.turned_away = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "TcpBoard":
        self.thread.start()
        return self

    def stop(self):
        self._stop.set()
        self.thread.join(timeout=2.0)
        self.srv.close()

    def _run(self):
        conn, who, interp, got = None, "", None, 0
        while not self._stop.is_set():
            r, _, _ = select.select([self.srv] + ([conn] if conn else []), [], [], 0.1)
            if self.srv in r:
                c, addr = self.srv.accept()
                if conn is not None:                      # as the module does: the message, a FIN, then close
                    self.turned_away += 1
                    try:
                        c.sendall(f"BUSY {who}\n".encode())
                        c.shutdown(socket.SHUT_WR)
                        c.settimeout(0.2)
                        while c.recv(4096):
                            pass
                    except OSError:
                        pass
                    c.close()
                else:
                    c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn, who, interp, got = c, addr[0], self.new_interp(), 0
                    self.clients += 1
            if conn is not None and conn in r:
                try:
                    data = conn.recv(65536)
                except OSError:
                    data = b""
                if data and self.drop_after:
                    data = data[:max(0, self.drop_after - got)]
                if not data:                              # the client left (or this "module" gives up)
                    conn.close()
                    conn = None
                    continue
                got += len(data)
                self.bytes_in += len(data)
                out = interp.feed(data)
                if out:
                    try:
                        conn.sendall(out)
                        self.bytes_out += len(out)
                    except OSError:
                        conn.close()
                        conn = None
                        continue
                if self.drop_after and got >= self.drop_after:
                    conn.close()
                    conn = None
        if conn is not None:
            conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clk-hz", type=int, default=50_000_000, help="clock the simulated device reports")
    ap.add_argument("--build", choices=["heston", "bates"], default="heston", help="which bitstream to simulate")
    ap.add_argument("--tcp", type=int, metavar="PORT", help="serve it on this TCP port instead, as the ESP-01S does "
                    "(8266 is the module's; 0 picks a free one)")
    ap.add_argument("--listen", default="127.0.0.1", metavar="ADDRESS",
                    help="with --tcp: the address to listen on (default 127.0.0.1, this computer only)")
    args = ap.parse_args()
    if args.tcp is not None:
        tb = TcpBoard(lambda: lk.StreamInterpreter(SimDevice(build=args.build, clk_hz=args.clk_hz)),
                      args.listen, args.tcp).start()
        print(f"virtual board behind a stand-in ESP-01S on {args.listen}:{tb.port}   "
              f"(use --port tcp:{'localhost' if args.listen == '127.0.0.1' else args.listen}:{tb.port}; "
              f"Ctrl-C to stop)", flush=True)
        try:
            while tb.thread.is_alive():
                tb.thread.join(1.0)
        except KeyboardInterrupt:
            pass
        tb.stop()
        print(f"{tb.clients} clients ({tb.turned_away} turned away), {tb.bytes_in} bytes received, {tb.bytes_out} sent")
        return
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
