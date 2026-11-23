"""Serial protocol of rtl/top/bus_bridge.v and the transports that carry it.

    'W' addr[2] count[2] data[4*count]   write words
    'R' addr[2] count[2]                 read words  -> 4*count bytes
    'X' mask[1]                          wait until (busy & mask) == 0 -> 'K'
    '?'                                  -> "HST1"

Commands can be queued: a `Batch` collects any number of them, `Link.run`
sends them in one transfer and returns the replies of the reads in order.
A complete solve (parameters, start, wait, results) is one batch, i.e. one
USB round trip.

Transports
    SerialTransport   the board: its UART-to-USB port (pyserial)
    TcpTransport      the board through the ESP-01S Wi-Fi module (esp01s/):
                      the same bytes over TCP, "--port tcp:HOST[:PORT]"
    SimTransport      the bit-accurate Python models behind the same byte
                      protocol - everything above this file runs unchanged
                      without hardware

Getting back in step.  The protocol has no framing: a host that is killed in
the middle of a write leaves the FPGA waiting for the rest of it, and the
next program's first bytes would be taken as data.  `Link.sync()` therefore
runs before anything else on a serial port: it asks for the identification
and, if the answer does not come, sends as many zero bytes as the longest
command can still be waiting for (zeros are ignored between commands and
harmless as data: every program loads all it uses before it starts an
engine).
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import List, Optional, Sequence, Tuple

BUSY_PDE = 0x01
BUSY_PF = 0x02
MAX_WORDS = 0xFFFF            # what one 'W' or 'R' can carry (16-bit count)
CHUNK_WORDS = 4096            # the longest write this library sends: bounds what sync() has to flush
FT232R = (0x0403, 0x6001)     # USB vendor and product id of the board's UART-to-USB bridge
ESP_PORT = 8266               # TCP port of the ESP-01S's link (esp01s/)


def u32(v: int) -> int:
    return int(v) & 0xFFFFFFFF


def s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v >> 31 else v


def cmd_write(addr: int, words: Sequence[int]) -> bytes:
    assert 0 < len(words) <= MAX_WORDS
    return b"W" + struct.pack("<HH", addr, len(words)) + struct.pack(f"<{len(words)}I", *[u32(w) for w in words])


def cmd_read(addr: int, count: int) -> bytes:
    assert 0 < count <= MAX_WORDS
    return b"R" + struct.pack("<HH", addr, count)


def cmd_wait(mask: int) -> bytes:
    return b"X" + bytes([mask & 0xFF])


class Batch:
    """Commands queued for one transfer - or, with Link.run(piece=...), for
    a row of short ones.  max_words is the most one command carries; longer
    writes and reads are cut into several commands (a read still comes back
    as one list)."""
    def __init__(self, max_words: int = CHUNK_WORDS):
        self.max_words = max_words
        self.cmds: List[tuple] = []           # (bytes to send, reply bytes expected), one per command
        self.replies: List[tuple] = []        # ("words", n) | ("ack",) | ("id",), one per reply the caller sees

    @property
    def tx(self) -> bytes:
        return b"".join(c for c, _ in self.cmds)

    def write(self, addr: int, words: Sequence[int]) -> "Batch":
        words = list(words)
        while words:
            chunk, words = words[:self.max_words], words[self.max_words:]
            self.cmds.append((cmd_write(addr, chunk), 0))
            addr += len(chunk)
        return self

    def read(self, addr: int, count: int) -> "Batch":
        assert count > 0
        self.replies.append(("words", count))
        while count:
            n = min(count, self.max_words)
            self.cmds.append((cmd_read(addr, n), 4 * n))
            addr += n
            count -= n
        return self

    def wait(self, mask: int) -> "Batch":
        self.cmds.append((cmd_wait(mask), 1))
        self.replies.append(("ack",))
        return self

    def ident(self) -> "Batch":
        self.cmds.append((b"?", 4))
        self.replies.append(("id",))
        return self

    def reply_bytes(self) -> int:
        return sum(n for _, n in self.cmds)

    def transfers(self, piece: int = 0) -> List[tuple]:
        """[(bytes to send, reply bytes expected)]: everything at once, or -
        piece > 0 - whole commands grouped so that no transfer sends or
        expects more than `piece` bytes (a single longer command goes alone)."""
        if piece <= 0:
            return [(self.tx, self.reply_bytes())]
        out: List[tuple] = []
        tx, rx = bytearray(), 0
        for c, n in self.cmds:
            if tx and (len(tx) + len(c) > piece or rx + n > piece):
                out.append((bytes(tx), rx))
                tx, rx = bytearray(), 0
            tx += c
            rx += n
        if tx:
            out.append((bytes(tx), rx))
        return out


class _Turns:
    """Whose turn it is on the link.  One transfer at a time; a caller
    marked urgent goes before any that is not, however long that one has
    been waiting.  (The filter's bursts are urgent; a calibration, which
    runs in another thread and is cut into short transfers, is not.)"""
    def __init__(self):
        self.cv = threading.Condition()
        self.taken = False
        self.urgent_waiting = 0

    def acquire(self, urgent: bool = False):
        with self.cv:
            if urgent:
                self.urgent_waiting += 1
            try:
                while self.taken or (not urgent and self.urgent_waiting):
                    self.cv.wait()
            finally:
                if urgent:
                    self.urgent_waiting -= 1
            self.taken = True

    def release(self):
        with self.cv:
            self.taken = False
            self.cv.notify_all()

    def __enter__(self):
        self.acquire()

    def __exit__(self, *exc):
        self.release()


class Link:
    def __init__(self, transport):
        self.t = transport
        self.bytes_tx = 0
        self.bytes_rx = 0
        self.resync = 0                       # filler bytes the last sync() needed
        self.lock = _Turns()                  # one transfer at a time (a calibration may run in a thread)
        self.on_transfer = None               # called with (bytes sent, bytes received) after each transfer

    def run(self, b: Batch, urgent: bool = False, piece: int = 0) -> List[List[int]]:
        """Send a batch; returns one list of words per read, in order.
        piece > 0 sends it as several transfers of at most that many bytes
        each way and lets other callers in between; urgent callers go first."""
        raw = bytearray()
        for tx, nrx in b.transfers(piece):
            self.lock.acquire(urgent)
            try:
                self.t.send(tx)
                got = self.t.recv(nrx) if nrx else b""
            finally:
                self.lock.release()
            self.bytes_tx += len(tx)
            self.bytes_rx += len(got)
            raw += got
            if self.on_transfer is not None:
                self.on_transfer(tx, got)
        out: List[List[int]] = []
        pos = 0
        for r in b.replies:
            if r[0] == "words":
                n = r[1]
                out.append(list(struct.unpack_from(f"<{n}I", raw, pos)))
                pos += 4 * n
            elif r[0] == "ack":
                if raw[pos:pos + 1] != b"K":
                    raise IOError(f"expected 'K' after a wait, got {bytes(raw[pos:pos + 1])!r}: link out of sync")
                pos += 1
            else:
                if raw[pos:pos + 4] != b"HST1":
                    raise IOError(f"bad identification {bytes(raw[pos:pos + 4])!r}")
                pos += 4
        return out

    # convenience single-command helpers
    def write(self, addr: int, words: Sequence[int]):
        self.run(Batch().write(addr, words))

    def read(self, addr: int, count: int = 1) -> List[int]:
        return self.run(Batch().read(addr, count))[0]

    def sync(self, first_wait: float = 1.0) -> int:
        """Bring the device's command interpreter to its idle state and check
        that it answers.  Returns the number of filler bytes it took beyond
        the first few (0 if the device was idle or between the bytes of a
        command header); raises IOError if nothing that answers like this
        design is on the other end."""
        t = self.t
        first = 8                                       # enough to finish a command header (count becomes 0)
        with self.lock:
            for fill in (first, 4 * CHUNK_WORDS + 16, 4 * MAX_WORDS + 16):
                for pos in range(0, fill, 4096):
                    t.send(bytes(min(4096, fill - pos)))
                self.bytes_tx += fill + 1
                t.settle()                              # whatever the device was still sending
                t.send(b"?")
                # an idle device answers at once; one that was still busy answers when it is done
                # (an engine's 'K' first), so: everything until the line is quiet, and judge the end
                got = t.recv_until_quiet(first_wait)
                self.bytes_rx += len(got)
                if got.endswith(b"HST1"):
                    return 0 if fill == first else fill
        raise IOError("no answer to the identification request (not this design, or no bitstream loaded)")

    def ident(self) -> dict:
        self.resync = self.sync()
        idw, clk, cfg, flags = self.read(0xC000, 4)
        lnl = (cfg >> 8) & 0xF
        return dict(id=idw, clk_hz=clk, lnx=cfg & 0xF, lnv=(cfg >> 4) & 0xF, pf_p=(cfg >> 12) & 0xF,
                    pf_lnp=(cfg >> 16) & 0xF, pf_lnm=(cfg >> 20) & 0xF, pf_lnb=(cfg >> 24) & 0xF,
                    jump_lnl=lnl, jump_lanes=(1 << lnl) if lnl else 0, pf_jumps=(cfg >> 28) & 1,
                    grids=((cfg >> 29) & 7) + 1, rx_overflow=flags & 1)


class SerialTransport:
    """The board's FT232R.  Needs pyserial.

    There is no flow control.  The FPGA's command interpreter stops reading
    while it executes a wait command or sends a long reply, and bytes that
    arrive meanwhile sit in a 512-byte FIFO.  The batches this library builds
    put at most 15 bytes behind a wait and nothing behind the last read, so
    that is ample - but keep it in mind when building your own batches
    (register 0xC003 bit 0 reports an overflow)."""
    def __init__(self, port: str, baud: int = 1000000, timeout: float = 5.0):
        import serial                     # imported here so the simulator path has no dependency
        kw = dict(baudrate=baud, bytesize=8, parity="N", stopbits=1, timeout=timeout,
                  write_timeout=max(timeout, 10.0))      # an error rather than a hang if the port stops taking bytes
        try:                              # one program at a time: two would garble each other's commands
            self.s = serial.Serial(port, exclusive=True, **kw)
        except (TypeError, ValueError):   # a pyserial or a platform without exclusive access
            self.s = serial.Serial(port, **kw)
        self.port = port
        self.timeout = timeout
        # The FT232R hands received bytes to the computer when 62 have arrived or its latency
        # timer expires, 16 ms by default - half a Heston solve.  Low-latency mode sets the timer
        # to 1 ms; the kernel lets the port's user do that, so no root is needed.
        self.low_latency = False
        try:
            self.s.set_low_latency_mode(True)
            self.low_latency = True
        except Exception:                 # not an FTDI port (a pseudo-terminal), or not Linux
            pass
        self.s.reset_input_buffer()

    def send(self, data: bytes):
        self.s.write(data)
        self.s.flush()

    def recv(self, n: int) -> bytes:
        data = self.s.read(n)
        if len(data) != n:
            raise TimeoutError(f"expected {n} bytes from the board, got {len(data)}")
        return data

    def recv_until_quiet(self, first_wait: float, quiet: float = 0.15, limit: float = 8.0) -> bytes:
        """Everything that arrives until the line has been silent for `quiet`
        seconds; gives up after `first_wait` if nothing arrives at all."""
        out = bytearray()
        t0 = time.monotonic()
        last = t0
        self.s.timeout = 0.02
        try:
            while True:
                data = self.s.read(4096)
                now = time.monotonic()
                if data:
                    out += data
                    last = now
                elif now - last > (quiet if out else first_wait) or now - t0 > limit:
                    return bytes(out)
        finally:
            self.s.timeout = self.timeout

    def settle(self):
        """Discard what the device is still sending (the tail of a reply nobody read)."""
        self.recv_until_quiet(0.05)
        self.s.reset_input_buffer()

    def close(self):
        self.s.close()


class LinkBusy(IOError):
    """The ESP-01S serves one client at a time and turned this one away."""


def parse_tcp(spec: str) -> Tuple[str, int]:
    """"tcp:HOST", "tcp:HOST:PORT", "tcp:[IPv6]:PORT" -> (host, port)."""
    rest = spec[4:] if spec.startswith("tcp:") else spec
    port = ESP_PORT
    if rest.startswith("["):                                    # [IPv6 address], optionally :PORT
        host, _, tail = rest[1:].partition("]")
        if tail.startswith(":") and tail[1:].isdigit():
            port = int(tail[1:])
        elif tail:
            raise ValueError(f"cannot read {spec!r}: expected tcp:[ADDRESS]:PORT")
    elif rest.count(":") == 1:
        host, _, p = rest.partition(":")
        if not p.isdigit():
            raise ValueError(f"cannot read {spec!r}: the port must be a number")
        port = int(p)
    else:
        host = rest
    if not host or not 0 < port < 65536:
        raise ValueError(f"cannot read {spec!r}: expected tcp:HOST or tcp:HOST:PORT")
    return host, port


class TcpTransport:
    """The board through the ESP-01S Wi-Fi module (esp01s/README.md): the
    module passes the bytes of a TCP connection to the FPGA's UART and back,
    so this is SerialTransport with a socket in place of the port.

    What the module adds to the link, and what that means here:
    - One client at a time.  A second gets "BUSY <address of the first>"
      and is closed; that surfaces as LinkBusy at its first read.
    - The engines are held in reset while no client is connected, and are
      reset when a client leaves: every connection starts with a device in
      its idle state, and sync() normally needs no filler at all.
    - Flow control towards the module only (it pauses the FPGA when its
      buffer fills).  Towards the FPGA there is none, as on USB: the same
      512-byte rule holds (SerialTransport).
    - If the module loses bytes from the FPGA (it should not, see the
      flow control) it closes the connection rather than pass on a stream
      with a hole in it.  That surfaces as ConnectionError.
    - Wi-Fi: a round trip takes a few milliseconds and now and then tens,
      so the silence that recv_until_quiet() waits for is longer than on
      USB."""
    QUIET = 0.4                           # seconds of silence that mean "nothing more is coming"

    def __init__(self, host: str, port: int = ESP_PORT, timeout: float = 5.0, connect_timeout: float = 5.0):
        self.host, self.tcp_port = host, port
        self.port = f"tcp:{host}:{port}"
        self.timeout = timeout
        self.low_latency = True           # (nothing to switch, unlike the FT232R)
        self.s = socket.create_connection((host, port), timeout=connect_timeout)
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)        # every transfer at once
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)        # notice a module that vanished
        for opt, val in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, opt):
                self.s.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
        self.s.settimeout(timeout)
        self.head = bytearray()           # the first bytes of the connection (to recognise BUSY)
        self.closed_by_peer = False

    def _got(self, data: bytes) -> bytes:
        if len(self.head) < 64:
            self.head += data[:64 - len(self.head)]
        return data

    def _eof(self):
        self.closed_by_peer = True
        if self.head.startswith(b"BUSY"):
            who = bytes(self.head[4:]).split(b"\n")[0].decode("ascii", "replace").strip()
            raise LinkBusy(f"{self.port} is serving another program" + (f" (at {who})" if who else ""))
        raise ConnectionError(f"the ESP-01S at {self.port} closed the connection (it does that when it has lost "
                              f"bytes from the board, or when it restarts; its page http://{self.host}/ says which)")

    def send(self, data: bytes):
        try:
            self.s.sendall(data)
        except (BrokenPipeError, ConnectionResetError):
            self._read_rest()             # a BUSY that came before the close explains it
            self._eof()
        except socket.timeout:
            raise TimeoutError(f"{self.port} took no data for {self.timeout:.0f} s") from None

    def _read_rest(self):
        try:
            self.s.settimeout(0.2)
            while True:
                data = self.s.recv(4096)
                if not data:
                    return
                self._got(data)
        except OSError:
            pass
        finally:
            self.s.settimeout(self.timeout)

    def recv(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            try:
                data = self.s.recv(n - len(out))
            except socket.timeout:
                raise TimeoutError(f"expected {n} bytes from the board, got {len(out)}") from None
            except ConnectionResetError:
                self._eof()
            if not data:
                self._eof()
            out += self._got(data)
        return bytes(out)

    def recv_until_quiet(self, first_wait: float, quiet: float = QUIET, limit: float = 8.0) -> bytes:
        """Everything that arrives until the line has been silent for `quiet`
        seconds; gives up after `first_wait` if nothing arrives at all."""
        out = bytearray()
        t0 = time.monotonic()
        last = t0
        try:
            while True:
                now = time.monotonic()
                wait = (quiet if out else first_wait) - (now - last)
                if wait <= 0 or now - t0 > limit:
                    return bytes(out)
                self.s.settimeout(min(wait, 0.05))
                try:
                    data = self.s.recv(65536)
                except socket.timeout:
                    continue
                except ConnectionResetError:
                    self._eof()
                if not data:
                    self._eof()
                out += self._got(data)
                last = time.monotonic()
        finally:
            self.s.settimeout(self.timeout)

    def settle(self):
        """Discard what the device is still sending (the tail of a reply nobody read)."""
        self.recv_until_quiet(0.05)

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def find_ports() -> List[str]:
    """Serial ports that could be the board: FT232R bridges on USB."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return sorted(p.device for p in list_ports.comports() if (p.vid, p.pid) == FT232R)


def other_ports() -> List[str]:
    """USB serial ports that are not FT232R bridges, as 'device (vid:pid)' -
    for the message that says why none was tried."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return sorted(f"{p.device} ({p.vid:04x}:{p.pid:04x})" for p in list_ports.comports()
                  if p.vid is not None and (p.vid, p.pid) != FT232R)


class StreamInterpreter:
    """The command interpreter of rtl/top/bus_bridge.v as a byte-stream
    machine: feed it whatever arrives, in pieces of any size, and it returns
    the reply bytes produced so far."""
    def __init__(self, device):
        self.dev = device
        self.buf = bytearray()

    def feed(self, data: bytes) -> bytes:
        self.buf += data
        out = bytearray()
        buf = self.buf
        i = 0
        n = len(buf)
        while i < n:
            c = buf[i]
            if c == 0x57:                                   # 'W' addr count data...
                if n - i < 5:
                    break
                addr, count = struct.unpack_from("<HH", buf, i + 1)
                if n - i < 5 + 4 * count:
                    break
                for k in range(count):
                    self.dev.bus_write((addr + k) & 0xFFFF, struct.unpack_from("<I", buf, i + 5 + 4 * k)[0])
                i += 5 + 4 * count
            elif c == 0x52:                                 # 'R' addr count
                if n - i < 5:
                    break
                addr, count = struct.unpack_from("<HH", buf, i + 1)
                for k in range(count):
                    out += struct.pack("<I", u32(self.dev.bus_read((addr + k) & 0xFFFF)))
                i += 5
            elif c == 0x58:                                 # 'X' mask: the simulated device is never busy
                if n - i < 2:
                    break
                out += b"K"
                i += 2
            elif c == 0x3F:                                 # '?'
                out += b"HST1"
                i += 1
            else:
                i += 1                                      # anything else is ignored
        del buf[:i]
        return bytes(out)


class SimTransport:
    """Byte-level stand-in for the board: the same command stream, executed
    on a `SimDevice` (the bit-accurate models)."""
    def __init__(self, device, record: Optional[list] = None):
        self.dev = device
        self.interp = StreamInterpreter(device)
        self.out = bytearray()
        self.record = record               # list of ("tx", bytes) / ("rx", bytes) if not None

    def send(self, data: bytes):
        if self.record is not None:
            self.record.append(("tx", bytes(data)))
        self.out += self.interp.feed(data)

    def recv(self, n: int) -> bytes:
        data = bytes(self.out[:n])
        del self.out[:n]
        if self.record is not None:
            self.record.append(("rx", data))
        return data

    def recv_until_quiet(self, first_wait: float = 0.0) -> bytes:
        return self.recv(len(self.out))

    def settle(self):
        del self.out[:]
