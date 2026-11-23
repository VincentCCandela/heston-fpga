"""Open a link to the rough Bergomi build on USB or over Wi-Fi, or to its simulator.

    link, info = connect("auto")            # the board if it runs this build, else the simulator
    link, info = connect("/dev/ttyUSB0")    # this port (an error if the board runs another build)
    link, info = connect("tcp:hft-c5g.local")   # the board through its ESP-01S (SW0 up, esp01s/README.md)
    link, info = connect(None)              # the simulator ("sim" does the same)

The serial protocol, the transports and getting back in step are
host/hestonfpga/link.py's; only the identification differs: this build
answers 0x52424732 ("RBG2") at 0xC000, the first rough Bergomi build
(European payoffs only) 0x52424731 ("RBG1"), the Heston and Bates builds
0x48535431 ("HST1").  Through the ESP-01S every build answers (the module
talks 1 Mbaud, this build's rate), so the identification tells them apart;
"auto" never looks on the network.
"""
from __future__ import annotations

from typing import Optional, Tuple

from . import simdev
from hestonfpga import link as lk, session as hs

OTHER_BUILD = ("{port}: the board answers, but runs another bitstream (ID {id:#010x}; the Heston and Bates builds "
               "answer 0x48535431).  Program rbergomi/quartus/output_files/rbergomi_c5g.sof (rbergomi/README.md), "
               "or use --port sim")
OLD_BUILD = ("{port}: the board runs the first rough Bergomi build (ID 0x52424731, European payoffs only), which "
             "ignores the path words and has other latencies.  Program rbergomi/quartus/output_files/rbergomi_c5g.sof "
             "(rbergomi/README.md), or use --port sim")


def ident(L: lk.Link) -> dict:
    """The build's identification and configuration (0xC000..0xC003)."""
    idw, clk, conf, flags = L.read(0xC000, 4)
    return dict(id=idw, clk_hz=clk, P=conf & 0xFF, NF=(conf >> 8) & 0xFF, LNM=(conf >> 16) & 0xF,
                LNB=(conf >> 20) & 0xF, LNSEG=(conf >> 24) & 0xF, LNSTEP=(conf >> 28) & 0xF, rx_overflow=flags & 1)


def _serial(port: str, baud: int, timeout: float) -> Tuple[lk.Link, dict]:
    t = lk.SerialTransport(port, baud, timeout)
    L = lk.Link(t)
    try:
        L.sync()
        info = ident(L)
    except (IOError, TimeoutError):
        t.close()
        raise
    if info["id"] != simdev.ID_TOP:
        t.close()
        raise IOError((OLD_BUILD if info["id"] == simdev.ID_TOP_V1 else OTHER_BUILD).format(port=port, id=info["id"]))
    info.update(simulated=False, port=port, low_latency=t.low_latency)
    return L, info


def _tcp(spec: str, timeout: float) -> Tuple[lk.Link, dict]:
    """The board through its ESP-01S over Wi-Fi: hestonfpga/session.py's connection and its messages."""
    t = hs.open_tcp(spec, timeout)
    L = lk.Link(t)
    try:
        L.sync()
        info = ident(L)
    except (IOError, TimeoutError) as e:
        raise hs.tcp_failed(t, e) from None
    if info["id"] != simdev.ID_TOP:
        t.close()
        raise IOError((OLD_BUILD if info["id"] == simdev.ID_TOP_V1 else OTHER_BUILD).format(port=t.port, id=info["id"]))
    info.update(simulated=False, port=t.port, low_latency=True)
    return L, info


def connect(port: Optional[str] = None, baud: int = 1000000, timeout: float = 20.0, **sim_kwargs) -> Tuple[lk.Link, dict]:
    """Returns (link, info); info has P, NF, LNM, clk_hz as the device reports
    them, plus 'simulated', 'port' and 'note'.  sim_kwargs go to
    simdev.RbSimDevice (cfg=..., clk_hz=...) when the simulator is used."""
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
        L, info = _tcp(port, timeout) if port.startswith("tcp:") else _serial(port, baud, timeout)
        info["note"] = ""
        return L, info
    dev = simdev.RbSimDevice(**sim_kwargs)
    L = lk.Link(lk.SimTransport(dev))
    info = ident(L)
    info.update(simulated=True, port=None, note=note or "simulator", device=dev)
    return L, info
