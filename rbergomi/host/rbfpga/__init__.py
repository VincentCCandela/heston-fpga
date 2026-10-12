"""Host-side software for the rough Bergomi engine (rbergomi/rtl/rb_top.v).

    session   open a link: the board on USB, or the bit-accurate simulator of this build
    simdev    the simulator: rb_top's address map executed by rbergomi/model/rb_fixed.py
    client    one solve: schedule and parameters -> engine words -> histograms -> prices, implied vols
    chain     saved Deribit option chains -> quotes (numpy only, no scipy)
    calib     least squares for H, eta, rho and the forward variance curve

The serial protocol and its transports are the Heston/Bates host's
(host/hestonfpga/link.py), used as they are: the board speaks the same
protocol through the same command interpreter.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_RB = os.path.normpath(os.path.join(_HERE, "..", ".."))
_HOST = os.path.normpath(os.path.join(_RB, "..", "host"))
if _HOST not in sys.path:
    sys.path.append(_HOST)
import hestonfpga.link  # noqa: E402,F401  (puts the PDE model directory on the path as well)

_MODEL = os.path.join(_RB, "model")
if _MODEL in sys.path:
    sys.path.remove(_MODEL)
sys.path.insert(0, _MODEL)                 # ahead of the PDE model: rbergomi/model wins any name clash
