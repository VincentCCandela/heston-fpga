"""Open a link to the LSV build on USB, or to its simulator.

    link, info = connect("auto")            # the board if it runs this build, else the simulator
    link, info = connect("/dev/ttyUSB0")    # this port (an error if the board runs another build)
    link, info = connect(None)              # the simulator ("sim" does the same)

The serial protocol, the transports and getting back in step are host/hestonfpga/link.py's; the identification
differs (this build answers 0x4C535632, "LSV2", at 0xC000; the build before the second density answered "LSV1"
and is refused) and so does the rate: 2 Mbaud, where the other builds
run at 1 Mbaud.  A board running another build does not answer at 2 Mbaud; connect() then says so after trying
1 Mbaud.
"""
from __future__ import annotations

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


def _serial(port: str, baud: int, timeout: float) -> Tuple[lk.Link, dict]:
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


def connect(port: Optional[str] = None, baud: int = BAUD, timeout: float = 20.0, **sim_kwargs) -> Tuple[lk.Link, dict]:
    """Returns (link, info); info has the configuration as the device reports it, plus 'simulated', 'port' and
    'note'.  sim_kwargs go to simdev.LsvSimDevice when the simulator is used."""
    note = ""
    if port == "auto":
        errors = []
        for cand in lk.find_ports():
            try:
                L, info = _serial(cand, baud, timeout)
                info["note"] = ""
                return L, info
            except IOError as e:
                errors.append(str(e))
        note = "; ".join(errors) if errors else "no board found on USB"
    elif port not in (None, "sim"):
        L, info = _serial(port, baud, timeout)
        info["note"] = ""
        return L, info
    dev = simdev.LsvSimDevice(**sim_kwargs)
    L = lk.Link(lk.SimTransport(dev))
    info = ident(L)
    info.update(simulated=True, port=None, note=note or "simulator", device=dev)
    return L, info
