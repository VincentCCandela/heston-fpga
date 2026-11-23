"""Open a link to the LSV build on USB or over Wi-Fi, or to its simulator.

    link, info = connect("auto")            # the board if it runs this build, else the simulator
    link, info = connect("/dev/ttyUSB0")    # this port (an error if the board runs another build)
    link, info = connect("tcp:hft-c5g.local")   # the board through its ESP-01S (SW0 up, esp01s/README.md)
    link, info = connect(None)              # the simulator ("sim" does the same)
    close(link)                             # let go of the board (the port and the lock)

The serial protocol, the transports and getting back in step are host/hestonfpga/link.py's; the identification
differs (this build answers 0x4C535633, "LSV3", at 0xC000; the builds before the backward march answered "LSV2"
and, before the second density, "LSV1", and are refused) and so does the rate: 2 Mbaud, where the other builds
run at 1 Mbaud.  A board running another build does not answer at 2 Mbaud; connect() then says so after trying
1 Mbaud.  Over Wi-Fi the module talks 1 Mbaud to every build, and this build's converter (lsv/rtl/esp_rate.v) the
engines' 2 Mbaud, so every build answers and the identification tells them apart; "auto" never looks on the
network.

Taking turns.  The programs that use the board (the service, the tools, the checks) hold a lock on its port (a
file in LOCK_DIR) from connect() to close() or their exit, and connect() waits up to `wait` seconds for another
one to let go; then BoardBusy names the holder.  The service takes the board for each cycle only, so a tool started
meanwhile runs between two cycles.  Over Wi-Fi the lock is the module's address; a module that serves another
program (on another computer, or one that takes no lock, such as the Heston tools) turns this one away, and
connect() tries again until `wait` is up.
"""
from __future__ import annotations

import fcntl
import os
import sys
import tempfile
import time
from typing import Optional, Tuple

from . import simdev
from hestonfpga import link as lk, session as hs

OTHER_BUILD = ("{port}: the board answers, but runs another bitstream (ID {id:#010x}).  Program "
               "lsv/quartus/output_files/lsv_c5g.sof (lsv/README.md), or use --port sim")


def ident(L: lk.Link) -> dict:
    """The build's identification and configuration (0xC000..0xC003)."""
    idw, clk, conf, flags = L.read(0xC000, 4)
    return dict(id=idw, clk_hz=clk, LNV=conf & 0xFF, LNX=(conf >> 8) & 0xFF, LNSL=(conf >> 16) & 0xF,
                LNSEG=(conf >> 20) & 0xF, LNQ=(conf >> 24) & 0xF, rx_overflow=flags & 1)


LOCK_DIR = "/run/lock" if os.access("/run/lock", os.W_OK) else tempfile.gettempdir()
BOARD_WAIT = 300.0                   # seconds connect() waits for another program to let go of the board


class BoardBusy(IOError):
    pass


def _lock_name(port: str) -> str:
    """The lock file's name for a port: the device's name, or for the board on the network tcp_HOST_PORT."""
    if port.startswith("tcp:"):
        try:
            host, tport = lk.parse_tcp(port)
        except ValueError as e:
            raise IOError(str(e)) from None
        return "tcp_" + "".join(c if c.isalnum() or c in ".-" else "_" for c in host) + f"_{tport}"
    return os.path.basename(port)


def _lock(port: str, wait: float) -> int:
    """An exclusive lock on the board's port, held as long as the returned descriptor is open (or the process
    lives); waits up to `wait` seconds for its holder, whose PID and command line the lock file keeps."""
    path = os.path.join(LOCK_DIR, f"lsv-{_lock_name(port)}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    t0 = time.monotonic()
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() - t0 >= wait:
                holder = os.pread(fd, 200, 0).decode(errors="replace").strip()
                os.close(fd)
                raise BoardBusy(f"{port}: the board is busy (held by {holder or 'another program'})")
            time.sleep(0.2)
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"PID {os.getpid()}, {os.path.basename(sys.argv[0]) or 'python'}".encode(), 0)
    return fd


def close(L: lk.Link):
    """Let go of the board: the port and the lock (connect()'s).  The simulator's link has neither."""
    try:
        t = getattr(L, "t", None)
        if t is not None and hasattr(t, "close"):
            t.close()
    finally:
        fd = getattr(L, "board_lock", None)
        if fd is not None:
            os.close(fd)
            L.board_lock = None


def _serial(port: str, baud: int, timeout: float, wait: float = BOARD_WAIT) -> Tuple[lk.Link, dict]:
    fd = _lock(port, wait)
    try:
        L, info = _serial_open(port, baud, timeout)
    except BaseException:
        os.close(fd)
        raise
    L.board_lock = fd
    return L, info


def _serial_open(port: str, baud: int, timeout: float) -> Tuple[lk.Link, dict]:
    t = lk.SerialTransport(port, baud, timeout)
    L = lk.Link(t)
    try:
        L.sync()
        info = ident(L)
    except (IOError, TimeoutError):
        t.close()
        if baud != 1000000:                 # another build, at the other builds' rate?
            try:
                t1 = lk.SerialTransport(port, 1000000, timeout)
                L1 = lk.Link(t1)
                L1.sync()
                idw = ident(L1)["id"]
                t1.close()
                raise IOError(OTHER_BUILD.format(port=port, id=idw))
            except (TimeoutError, OSError) as e:
                if isinstance(e, IOError) and "another bitstream" in str(e):
                    raise
        raise
    if info["id"] != simdev.ID_TOP:
        t.close()
        raise IOError(OTHER_BUILD.format(port=port, id=info["id"]))
    info.update(simulated=False, port=port, low_latency=t.low_latency)
    return L, info


def _tcp(spec: str, timeout: float, wait: float = BOARD_WAIT) -> Tuple[lk.Link, dict]:
    """The board through its ESP-01S: the lock on its address, then the module (waiting, as for the lock, while it
    serves another program)."""
    fd = _lock(spec, wait)
    try:
        t0 = time.monotonic()
        while True:
            try:
                L, info = _tcp_open(spec, timeout)
                break
            except lk.LinkBusy as e:
                if time.monotonic() - t0 >= wait:
                    raise BoardBusy(str(e)) from None
                time.sleep(1.0)
    except BaseException:
        os.close(fd)
        raise
    L.board_lock = fd
    return L, info


def _tcp_open(spec: str, timeout: float) -> Tuple[lk.Link, dict]:
    t = hs.open_tcp(spec, timeout)
    L = lk.Link(t)
    try:
        L.sync()
        info = ident(L)
    except (IOError, TimeoutError) as e:
        raise hs.tcp_failed(t, e) from None
    if info["id"] != simdev.ID_TOP:
        t.close()
        raise IOError(OTHER_BUILD.format(port=t.port, id=info["id"]))
    info.update(simulated=False, port=t.port, low_latency=True)
    return L, info


BAUD = 2000000                       # lsv/rtl/lsv_c5g_top.v (the other builds: 1 Mbaud)


def connect(port: Optional[str] = None, baud: int = BAUD, timeout: float = 20.0, wait: float = BOARD_WAIT,
            **sim_kwargs) -> Tuple[lk.Link, dict]:
    """Returns (link, info); info has the configuration as the device reports it, plus 'simulated', 'port' and
    'note'.  A board is locked for this program until close(link) or its exit (waiting up to `wait` seconds for
    another program to let go: BoardBusy).  sim_kwargs go to simdev.LsvSimDevice when the simulator is used."""
    note = ""
    if port == "auto":
        errors = []
        for cand in lk.find_ports():
            try:
                L, info = _serial(cand, baud, timeout, wait)
                info["note"] = ""
                return L, info
            except IOError as e:
                errors.append(str(e))
        note = "; ".join(errors) if errors else "no board found on USB"
    elif port not in (None, "sim"):
        L, info = _tcp(port, timeout, wait) if port.startswith("tcp:") else _serial(port, baud, timeout, wait)
        info["note"] = ""
        return L, info
    dev = simdev.LsvSimDevice(**sim_kwargs)
    L = lk.Link(lk.SimTransport(dev))
    info = ident(L)
    info.update(simulated=True, port=None, note=note or "simulator", device=dev)
    return L, info
