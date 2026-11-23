"""Host-side software for the LSV engine (lsv/rtl/lsv_top.v).

    session   open a link: the board on USB, or the bit-accurate simulator of this build
    simdev    the simulator: lsv_top's address map executed by lsv/model/lsv_fixed.py
    program   a march's words (lsv_fixed.Program -> bus writes) and the addresses read back
    client    one march on a device: words, start, wait, prices and the final marginal
    chain     a chain priced by its marches (lsv_float.plan): prices and implied vols per quote
    products  the second density: the model's spot greeks, barrier options (knock-outs, touches)
    american  American options: the forward march's snapshots, then two backward marches an option
    equity_marks  US stock options: the chain (Alpaca's or Cboe's), the carry, the desk surface; the desk's
              and the LSV's marks

The serial protocol and its transports are the Heston/Bates host's (host/hestonfpga/link.py), used as they are:
the board speaks the same protocol through the same command interpreter.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_LSV = os.path.normpath(os.path.join(_HERE, "..", ".."))
_HOST = os.path.normpath(os.path.join(_LSV, "..", "host"))
if _HOST not in sys.path:
    sys.path.append(_HOST)
import hestonfpga.link  # noqa: E402,F401  (puts the PDE model directory on the path as well)

_MODEL = os.path.join(_LSV, "model")
if _MODEL in sys.path:
    sys.path.remove(_MODEL)
sys.path.insert(0, _MODEL)                 # ahead of the PDE model: lsv/model wins any name clash
