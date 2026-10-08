"""Host-side software for the Heston FPGA engines.

    session   open a link: the board on USB (found by itself) or the bit-accurate simulator
    link      serial protocol, command batches, turn-taking, getting back in step, transports
    simdev    the simulator: the FPGA's address map executed by the integer models
    pde       PDE engine client: schedule, quotes, Heston and Bates solves
    pf        particle-filter client: prior, observations, with or without jumps
    market    option chains -> calibration quotes
    calib     bounded least squares on top of a pricer: Heston, Bates, both
    pricing   a price for every option of a chain, set against the market
    bars      trades -> observations for the filter (every trade, or bars)
    feeds     live trades (websockets), option chain (HTTPS), recorded files
    saver     disk writes on a background thread
    itch      Nasdaq ITCH 5.0 day files
"""
import os
import sys

_MODEL = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "model"))
if _MODEL not in sys.path:
    sys.path.insert(0, _MODEL)
