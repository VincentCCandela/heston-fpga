# The strategy on the board's processor

Branch `all-on-board` (docs/all_on_board.md). The board's processor (rtl/soc/: PicoRV32 with a floating-point
unit, a cache and a fast RAM) runs the whole strategy: the data the ESP-01S fetches in, the orders out to the
computer. The pipeline is C, one source for two targets:

- **the board**: `sw/build.py` (Quartus' RISC-V GCC), the engines on the processor's register bus
  (`sw/plat_board.c`), the floating-point unit behind the compiler's soft-float calls (`sw/fpu.c`);
- **this computer**: plain GCC, the engines over the USB link or the bit-accurate simulators
  (`sw/host/bus_host.c`, `tools/bus_sim.py`), to develop the pipeline and check it against the Python.

Both builds use the same math library (`sw/lib/m`, FreeBSD's msun) and IEEE 754 doubles rounded to nearest even
(the board's unit, this computer's SSE2 with `-ffp-contract=off`), so they compute the same bits from the same
inputs; the engines' clients write exactly the words the Python's clients write.

| | | checked by |
|---|---|---|
| `sw/lib/bus.h` | the engines' register bus: writes, reads, waits (queued into one transfer on this computer) | |
| `sw/lib/mlib.h`, `sw/lib/m/` | exp, log, expm1, log1p, erf, erfc, pow; rint (numpy's), the normal distribution | glibc to 1 ulp |
| `sw/lib/pde.c` | the PDE engine (Heston, Bates): `host/hestonfpga/pde.py`'s PdeClient, on the calendar clock, one jump law | `tools/check_pde_c.py`: every device word, the prices to 1e-16 |
| `sw/lib/gen/` | constant tables generated from the Python (`tools/gen_sw_tables.py`): the PDE grids | |

Lighter than the computer's (decided 23 November: "it is ok if the model is slightly less strong"): no
business-time clock and one jump law for Heston and Bates, the early-exercise premiums from a tree of 50 steps
instead of 300, implied vols by Newton's method, a desk surface of one SVI smile per expiry, fits with fewer
evaluations. The strategy's own logic as it is.
