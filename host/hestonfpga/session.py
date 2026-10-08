"""Open a link to the board on USB, or to the bit-accurate simulator.

    link, info = connect("auto")            # the board if one is attached, else the simulator
    link, info = connect("/dev/ttyUSB0")    # this port
    link, info = connect(None)              # the simulator ("sim" does the same)

The board's data link is its UART-to-USB socket (an FT232R, 1 Mbaud); on
Linux it appears as /dev/ttyUSB<n>.  "auto" looks for such bridges by their
USB id and takes the first one that answers as this design.
"""
from __future__ import annotations

from typing import Optional, Tuple

from . import link as lk

find_ports = lk.find_ports                  # (a test can put its own finder here)

PERMISSION_HINT = ("no permission to open {port}: serial ports belong to the group 'dialout'.  Run "
                   "host/setup_ubuntu.sh once, or: sudo usermod -aG dialout $USER  (then log out and in)")
SILENT_HINT = ("{port} is there but nothing on it answers as this design.  Is the bitstream loaded "
               "(quartus/README.txt) and is this the board's UART-to-USB socket?  --port sim runs on the simulator")


def _open_serial(port: str, baud: int, timeout: float) -> Tuple[lk.Link, dict]:
    try:
        transport = lk.SerialTransport(port, baud, timeout)
    except Exception as e:                      # serial.SerialException and friends
        text = str(e)
        if "ermission" in text or "Errno 13" in text:
            raise IOError(PERMISSION_HINT.format(port=port)) from None
        if "xclusive" in text or "Errno 11" in text or "temporarily unavailable" in text:
            raise IOError(f"{port} is in use by another program (one at a time can talk to the board)") from None
        raise IOError(f"cannot open {port}: {text}") from None
    L = lk.Link(transport)
    try:
        info = L.ident()
    except (IOError, TimeoutError) as e:
        transport.close()
        raise IOError(SILENT_HINT.format(port=port) + f"  [{e}]") from None
    info["low_latency"] = transport.low_latency
    return L, info


def connect(port: Optional[str] = None, baud: int = 1000000, timeout: float = 5.0,
            **sim_kwargs) -> Tuple[lk.Link, dict]:
    """Returns (link, info).  info: clk_hz, grid, jump-unit and filter
    configuration as the device reports them, plus 'simulated', 'port' and
    'note' (why the simulator was chosen, or what it took to get in step).
    `timeout` is the longest wait for a reply; the board answers within a
    fraction of a second, the virtual board (host/virtual_board.py) can need
    many seconds for a large burst.  sim_kwargs go to simdev.SimDevice
    (build="heston" or "bates", ...) when the simulator is used."""
    note = ""
    L = None
    if port == "auto":
        try:
            import serial  # noqa: F401
            candidates = find_ports()
            if not candidates:
                note = "no board found on USB"
                others = lk.other_ports()
                if others:                      # a bridge with other ids?  Then the user has to say so.
                    note += f"; other serial ports are not tried unless named with --port: {', '.join(others)}"
        except ImportError:
            candidates = []
            note = "pyserial is missing, so no board can be reached: sudo apt install python3-serial"
        errors = []
        for cand in candidates:
            try:
                L, info = _open_serial(cand, baud, timeout)
                port = cand
                break
            except IOError as e:
                errors.append(str(e))
        if L is None and errors:
            raise IOError("\n".join(errors))
        if L is None:
            port = None
    elif port and port != "sim":
        L, info = _open_serial(port, baud, timeout)
    if L is None:
        from .simdev import SimDevice
        L = lk.Link(lk.SimTransport(SimDevice(**sim_kwargs)))
        info = L.ident()
        port = None
    if info["id"] != 0x48535431:
        raise IOError(f"unexpected device id 0x{info['id']:08x}")
    info["simulated"] = port is None
    info["port"] = port
    if L.resync:
        note = (f"the board was waiting for the rest of an interrupted transfer; {L.resync} filler bytes "
                f"brought it back in step")
    info["note"] = note
    return L, info


def add_port_argument(ap, default: str = "auto"):
    """The --port option every tool has."""
    ap.add_argument("--port", default=default, metavar="PORT",
                    help="auto: the board on USB if one is attached, else the bit-accurate simulator (default); "
                         "sim: the simulator; or a serial port such as /dev/ttyUSB0")
    ap.add_argument("--serial-timeout", type=float, default=5.0,
                    help="seconds to wait for a reply (raise it for host/virtual_board.py, which is slow)")


def build_name(info: dict) -> str:
    """"Bates" if the device prices Bates (PDE engine with the jump unit), else "Heston"."""
    return "Bates" if info["jump_lanes"] else "Heston"


def describe(info: dict) -> str:
    if info["simulated"]:
        where = "bit-accurate SIMULATOR" + (f" ({info['note']})" if info.get("note") else "")
    else:
        where = f"board on {info['port']}" if info.get("port") else "board"
    pde = (f"PDE grid {1 << info['lnx']} x {1 << info['lnv']}"
           + (f" ({info['grids']} x profiles)" if info["grids"] > 1 else "")
           + (f", jump unit with {info['jump_lanes']} lanes" if info["jump_lanes"] else ", no jump unit"))
    text = (f"{where}, {build_name(info)} build: clock {info['clk_hz'] / 1e6:.0f} MHz, {pde}, "
            f"particle filter {info['pf_p']} x {1 << info['pf_lnp']} particles"
            f"{' with jumps' if info['pf_jumps'] else ''} (exchange {1 << info['pf_lnm']}, "
            f"bursts of up to {1 << info['pf_lnb']} observations)")
    if not info["simulated"]:
        if info.get("note"):
            text += f"\n  note: {info['note']}"
        if not info.get("low_latency", True):
            text += ("\n  note: could not switch the USB bridge to low-latency mode; every reply waits up to 16 ms "
                     "(see quartus/README.txt)")
        if info.get("rx_overflow"):
            text += ("\n  note: the board's receive-overflow flag is set (bytes were lost at some point since its "
                     "last reset; LEDR0).  Press CPU_RESET to clear it")
    return text
