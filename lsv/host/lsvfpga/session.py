"""Open a link to the LSV build on USB, or to its simulator.

    link, info = connect("auto")            # the board if it runs this build, else the simulator
    link, info = connect("/dev/ttyUSB0")    # this port (an error if the board runs another build)
    link, info = connect(None)              # the simulator ("sim" does the same)
    close(link)                             # let go of the board (the port and the lock)

The serial protocol, the transports and getting back in step are host/hestonfpga/link.py's; the identification
differs (this build answers 0x4C535633, "LSV3", at 0xC000; the builds before the backward march answered "LSV2"
and, before the second density, "LSV1", and are refused) and so does the rate: 2 Mbaud, where the other builds
run at 1 Mbaud.  A board running another build does not answer at 2 Mbaud; connect() then says so after trying
1 Mbaud.

Taking turns.  The programs that use the board (the service, the tools, the checks) hold a lock on its port (a
file in LOCK_DIR) from connect() to close() or their exit, and connect() waits up to `wait` seconds for another
one to let go; then BoardBusy names the holder.  The service takes the board for each cycle only, so a tool started
meanwhile runs between two cycles.
"""
from __future__ import annotations

import fcntl
import os
import sys
import tempfile
import time
from typing import Optional, Tuple

from . import simdev
from hestonfpga import link as lk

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


def _lock(port: str, wait: float) -> int:
    """An exclusive lock on the board's port, held as long as the returned descriptor is open (or the process
    lives); waits up to `wait` seconds for its holder, whose PID and command line the lock file keeps."""
    path = os.path.join(LOCK_DIR, f"lsv-{os.path.basename(port)}.lock")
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
        L, info = _serial(port, baud, timeout, wait)
        info["note"] = ""
        return L, info
    dev = simdev.LsvSimDevice(**sim_kwargs)
    L = lk.Link(lk.SimTransport(dev))
    info = ident(L)
    info.update(simulated=True, port=None, note=note or "simulator", device=dev)
    return L, info
