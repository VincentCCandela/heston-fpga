Fully pipelined versions (one row a clock) of the Dupire unit and the leverage combiner.  The engine no longer
uses them: lsv/rtl/lsv_lfp.v runs the same arithmetic, op for op, as programs on one adder, multiplier, divider
and square root (lsv/model/lfp.py), in a fifth of the area (the two pipelines took 28k of the engine's 63k
LUTs; the C5G has room for about 45k).  They still pass their tests (lsv/tb/alt/run_dupire.py,
run_combiner.py), and fit a larger FPGA where the combiner's 3.5-5.3k clocks per step matter.
