#!/usr/bin/env python3
"""The engines' bit-accurate simulators behind the USB link's byte protocol (rtl/top/bus_bridge.v), on stdin and
stdout: the board as the pipeline's build for this computer sees it (sw/host/bus_host.c, bus_open("sim:BUILD")).

    python3 -s tools/bus_sim.py heston|bates|lsv|rb

The simulated engines are never busy: a solve runs within the write that starts it.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def device(build: str):
    if build in ("heston", "bates"):
        sys.path.insert(0, os.path.join(ROOT, "host"))
        from hestonfpga.simdev import SimDevice
        return SimDevice(build=build)
    if build == "lsv":
        sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
        from lsvfpga.simdev import LsvSimDevice
        return LsvSimDevice()
    if build == "rb":
        sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
        from rbfpga.simdev import RbSimDevice
        return RbSimDevice()
    raise SystemExit(f"bus_sim: unknown build {build!r}")


def main():
    dev = device(sys.argv[1] if len(sys.argv) > 1 else "heston")
    sys.path.insert(0, os.path.join(ROOT, "host"))
    from hestonfpga.link import StreamInterpreter
    interp = StreamInterpreter(dev)
    while True:
        data = os.read(0, 1 << 16)
        if not data:
            break
        out = interp.feed(data)
        while out:
            k = os.write(1, out)
            out = out[k:]


if __name__ == "__main__":
    main()
