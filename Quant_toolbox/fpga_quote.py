"""
pyserial side of the live quote engine (see fw/main.c for the packet format).

    from fpga_quote import FpgaQuoter, greeks
    q = FpgaQuoter("/dev/ttyUSB1")              # opens the port, checks the board answers
    # or over Ethernet:  q = FpgaQuoter(transport=UdpTransport("192.168.1.10:5005"))
    C, delta, gamma = greeks(S=230, K=230, sigma=0.015, T=252, r=0.0001)
    q.set_reference(230.0, C, delta, gamma)     # every second or so
    quote = q.quote(231.25)                      # every new price
    print(quote.call, quote.board_ns, quote.round_trip_s)

Units match option_gui.py: sigma and r are per trading day, T is in trading days.
"""

import math
import struct
import threading
import time
from dataclasses import dataclass

import serial                      # pip install pyserial
from serial.tools import list_ports

BAUD_RATE = 921600                 # must match BAUD_RATE in fw/main.c

SYNC_IN, SYNC_OUT = 0xA5, 0x5A
PRICE, S_REF, C_REF, DELTA, GAMMA, PING, ERROR = 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x7F
BOARD_ID = 0x51554F54              # "QUOT"


class QuoteError(Exception):
    pass


@dataclass
class Quote:
    price: float          # stock price sent
    call: float           # call price computed by the FPGA
    board_ns: int         # time spent on the board
    round_trip_s: float   # laptop -> board -> laptop


# --------------------------------------------------------------------------- #
# Fixed point and packets
# --------------------------------------------------------------------------- #
def to_q(value, frac):
    raw = int(round(value * (1 << frac)))
    if not -(1 << 31) <= raw < (1 << 31):
        raise QuoteError(f"{value} doesn't fit in Q{32 - frac}.{frac}")
    return raw


def from_q(raw, frac):
    return raw / (1 << frac)


def make_packet(ptype, raw):
    """0xA5 | type | int32 LE | XOR checksum"""
    body = struct.pack("<Bi", ptype, raw)
    chk = 0
    for b in body:
        chk ^= b
    return bytes([SYNC_IN]) + body + bytes([chk])


def parse_reply(pkt):
    """11 bytes -> (type, int32 value, board_ns)"""
    if len(pkt) != 11 or pkt[0] != SYNC_OUT:
        raise QuoteError(f"bad reply {pkt.hex()}")
    chk = 0
    for b in pkt[1:10]:
        chk ^= b
    if chk != pkt[10]:
        raise QuoteError(f"reply checksum mismatch {pkt.hex()}")
    ptype, value, ns = struct.unpack("<BiI", pkt[1:10])
    return ptype & 0x7F, value, ns


# --------------------------------------------------------------------------- #
# Greeks from Black-Scholes (per-step units, like option_gui.py)
# --------------------------------------------------------------------------- #
def _N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def greeks(S, K, sigma, T, r):
    """Black-Scholes call price, delta and gamma."""
    vol = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma ** 2 / 2) * T) / vol
    d2 = d1 - vol
    call = S * _N(d1) - K * math.exp(-r * T) * _N(d2)
    delta = _N(d1)
    gamma = math.exp(-d1 ** 2 / 2) / math.sqrt(2 * math.pi) / (S * vol)
    return call, delta, gamma


# --------------------------------------------------------------------------- #
# The serial link
# --------------------------------------------------------------------------- #
def find_port():
    """Guess the board's UART.
    1. A plug-in USB-UART adapter (CH340, CP210x, PL2303, FT232R/FT231X): boards
       without a USB-UART of their own (EBAZ4205-style) are wired to one of these.
    2. Boards with a dual-port FTDI chip: the first port is JTAG, the second the UART.
    A single-port FTDI is not used: on these boards it's usually the JTAG cable."""
    ports = sorted(list_ports.comports(), key=lambda p: p.device)
    adapters = [p for p in ports if (p.vid, p.pid) in {
        (0x1A86, 0x7523), (0x1A86, 0x55D4), (0x10C4, 0xEA60), (0x067B, 0x2303),
        (0x0403, 0x6001), (0x0403, 0x6015)}]
    if len(adapters) == 1:
        return adapters[0].device
    if len(adapters) > 1:
        raise QuoteError("Several USB-UART adapters found: type the port in the GUI ("
                         + ", ".join(p.device for p in adapters) + ")")
    ftdi = [p for p in ports if (p.vid == 0x0403) or "FTDI" in (p.manufacturer or "")]
    # 4-channel FTDI (FT4232H, e.g. the HamGeek 7020 / LibreSDR debug port):
    # channel 0 is JTAG, the Zynq UART is channel 2 (/dev/ttyUSB2 on its own)
    quad = [p for p in ftdi if p.pid == 0x6011]
    if quad:
        by_iface = [p for p in quad if (p.location or "").endswith(".2")]
        return (by_iface or quad[2:3] or quad[-1:])[0].device
    if len(ftdi) >= 2:
        return ftdi[1].device
    usb = [p for p in ports if "USB" in p.device or "ACM" in p.device]
    if usb:
        return usb[-1].device
    raise QuoteError("No serial port found. Is the board plugged in and powered?")


# --------------------------------------------------------------------------- #
# Transports: they only move bytes. The packet format above is the same on all
# of them, so the ARM program can feed UART bytes and UDP payloads into the
# same handler.
# --------------------------------------------------------------------------- #
class SerialTransport:
    """The board's USB-UART (PS UART on the ARM, through the FTDI chip)."""

    def __init__(self, port=None, baud=BAUD_RATE, timeout=0.5):
        self.label = port or find_port()
        try:
            self.ser = serial.Serial(self.label, baudrate=baud, bytesize=8, parity="N",
                                     stopbits=1, timeout=timeout)
        except serial.SerialException as e:
            raise QuoteError(f"Can't open {self.label}: {e}") from e
        # FTDI chips hold a short reply for up to 16 ms (the "latency timer")
        # before sending it over USB. Low-latency mode sets that to 1 ms
        # (Linux only; on Windows set it in Device Manager -> Port Settings ->
        # Advanced -> Latency Timer).
        try:
            self.ser.set_low_latency_mode(True)
        except (AttributeError, NotImplementedError, OSError, ValueError):
            pass
        time.sleep(0.05)
        self.ser.reset_input_buffer()      # drop anything printed before we connected

    def exchange(self, pkt, nreply):
        self.ser.write(pkt)
        return self.ser.read(nreply)

    def flush(self):
        self.ser.reset_input_buffer()

    def close(self):
        self.ser.close()


class UdpTransport:
    """Ethernet: one request per datagram to the ARM program (lwIP), one reply back."""

    def __init__(self, address, timeout=0.5):
        import socket
        host, _, port = address.partition(":")
        self.label = f"udp://{host}:{port or UDP_PORT}"
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.connect((host, int(port or UDP_PORT)))
        self.timeout = timeout

    def exchange(self, pkt, nreply):
        import socket
        self.flush()                       # a late reply must not answer this request
        self.sock.settimeout(self.timeout)
        self.sock.send(pkt)
        try:
            return self.sock.recv(64)
        except (socket.timeout, ConnectionRefusedError):
            return b""

    def flush(self):
        self.sock.setblocking(False)
        try:
            while self.sock.recv(64):
                pass
        except (BlockingIOError, ConnectionRefusedError):
            pass

    def close(self):
        self.sock.close()


UDP_PORT = 5005                    # must match the port in the ARM program


class FpgaQuoter:
    """FpgaQuoter("/dev/ttyUSB1") for UART, FpgaQuoter(transport=UdpTransport("192.168.1.10"))
    for Ethernet. Same methods either way."""

    def __init__(self, port=None, baud=BAUD_RATE, timeout=0.5, transport=None):
        self.link = transport or SerialTransport(port, baud, timeout)
        self.port = self.link.label
        self.lock = threading.Lock()       # one request at a time, from any thread
        try:
            ident = self._request(PING, 0)[0]
        except Exception:
            self.link.close()
            raise
        if ident != BOARD_ID:
            self.link.close()
            raise QuoteError(f"Board answered with ID {ident:#x}, expected {BOARD_ID:#x}. "
                             "Is the right bitstream loaded?")

    def _request(self, ptype, raw):
        with self.lock:
            reply = self.link.exchange(make_packet(ptype, raw), 11)
            if len(reply) < 11:
                self.link.flush()
                raise QuoteError(f"No answer from the board on {self.port} "
                                 "(is the ARM program running? right baud rate / address?)")
            rtype, value, ns = parse_reply(reply)
            if rtype == ERROR:
                raise QuoteError("Board rejected the packet (checksum error)")
            if rtype != ptype:
                self.link.flush()
                raise QuoteError(f"Reply type {rtype:#x} for request {ptype:#x}")
            return value, ns

    def set_reference(self, S_ref, C_ref, delta, gamma):
        """New Taylor expansion point from the laptop's model."""
        for ptype, v, frac in ((S_REF, S_ref, 16), (C_REF, C_ref, 16),
                               (DELTA, delta, 24), (GAMMA, gamma, 24)):
            raw = to_q(v, frac)
            back, _ = self._request(ptype, raw)
            if back != raw:
                raise QuoteError(f"Register {ptype:#x} read back {back}, wrote {raw}")

    def quote(self, S):
        t0 = time.perf_counter()
        raw, ns = self._request(PRICE, to_q(S, 16))
        return Quote(S, from_q(raw, 16), ns, time.perf_counter() - t0)

    def close(self):
        self.link.close()
