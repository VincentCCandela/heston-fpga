# Berkeley HardFloat, Release 1 (the parts the board's floating-point unit uses)

From `HardFloat-1.zip` (http://www.jhauser.us/arithmetic/HardFloat.html), John R. Hauser, Copyright 2019 The
Regents of the University of California, under the BSD licence in `COPYING.txt`. The files here are its
`source/` files the unit (rtl/soc/fpu.v) needs, and `source/RISCV/` for RISC-V's NaNs and conversion limits.

One change: `divSqrtRecFN_small.v` declared its output `sqrtOpOut` a second time as a wire; that line is gone
(Icarus Verilog rejects the repetition; nothing else changes).
