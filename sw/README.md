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
| `sw/lib/outq.c`, `outq.h` | the records on their way to the computer: two ring buffers in the FPGA (orders; the rest) that the processor writes without ever waiting for a reader, at a pace a reader can follow | `tools/check_outq.py`: against the reader (`tools/board_listen.c`) on a simulated board, word by word |
| `sw/lib/mlib.h`, `sw/lib/m/` | exp, log, expm1, log1p, erf, erfc, pow; rint (numpy's), the normal distribution | glibc to 1 ulp |
| `sw/lib/pde.c` | the PDE engine (Heston, Bates): `host/hestonfpga/pde.py`'s PdeClient, on the calendar clock, one jump law | `tools/check_pde_c.py`: every device word, the prices to 1e-16 |
| `sw/lib/gen/` | constant tables generated from the Python (`tools/gen_sw_tables.py`): the PDE grids | |
| `sw/lib/tm.c` | UTC and New York time (its daylight saving), expiries at 16:00, ex-dates at 09:30 | `tools/check_sw_numerics.py`: zoneinfo, 2024-2031 |
| `sw/lib/black.c` | Black's formula, implied variance (safeguarded Newton) | the same, against equity.black and implied_w |
| `sw/lib/carry.c` | the Treasury curve, projected dividends, the forwards the options imply (Carry.fit) | the same: forwards to 1e-15 on recorded chains |
| `sw/lib/american.c` | the binomial tree with discrete dividends, the early-exercise premiums | the same: premiums to 1e-11 USD at the same steps |
| `sw/lib/marks.c` | select_expiries, thin, european_rows | the same: every row, prices to 1e-12 USD |
| `sw/lib/surface.c`, `lm.c` | the desk surface: an SVI smile per expiry, the smiles kept from crossing (calendar) and their densities positive (butterfly); least squares in a box | `tools/check_sw_surface.py` (quotes inside the bid-ask, the arbitrage), `sw/host/test_surface.c` (its Jacobian; random and degenerate quotes under the sanitizers) |
| `sw/lib/desk.c` | the desk's marks: vols, American prices, deltas, chances, ATM variances, realized vol, events | |
| `sw/lib/model_pde.c` | Heston and Bates on the PDE engine: the calibration set, the fit, the legs' prices, the strategy's pricer | `sw/host/test_pde_fit.c` on the board's engine (AMC: as the Python's fit without the clock) |
| `sw/lib/lsv.c` | the LSV engine's forward marches: plan, schedule, damping cap, words, a run (the board-only build's engine: no backward march) | `tools/check_lsv_c.py`: every march's segments and words the Python's |
| `sw/lib/model_lsv.c` | LSV for the strategy: the stochastic part's fit on the engine, the surface priced, the legs (European plus the desk's premium), deltas, chances | `tools/run_cycle.py --model lsv`: the board's cycle the computer's |
| `sw/intdiv.c` | 64-bit integer division for the LSV build's processor, which has no divider (`sw/build.py --lite`) | |
| `sw/lib/rb.c` | the rough Bergomi engine: schedule, the kernel's exponentials (a lighter fit), the scheme's words, a solve, prices from the histograms | `tools/check_rb_c.py`: given the board's exponentials, every word the Python's |
| `sw/lib/model_rb.c` | rough Bergomi for the strategy (a path the computer's strategy does not have): the shape fitted with the variance curve bootstrapped, the legs from one solve | |
| `sw/lib/strategy.h` | the strategy's structures (strategy.c: next) | |

**Building it**: `python3 sw/build_strategies.py` builds the strategy for the four models, for the board
(`build/soc/strategy_<model>.words`) and for this computer (`build/sw_host/strategy...`), with the flags that fit each
in the board's 512 KB (1.8 to 5.8 KB left). `tools/run_cycle.py` runs a cycle of either on recorded inputs or on a file
of the module's records (`--records`); `tools/board_live.py` loads the board's program, starts it and becomes the reader,
`tools/board_listen.c`: C, a real-time thread that only reads the board's ring buffers, about a thousand times a second,
and another that prints the orders as they come and writes every record to `build/live/`. The board does not wait for it:
stopped and started again, or with the cable out for a while, it goes on where it was and says what it missed.

**Timing**: `sw/timing.c` runs the README's timing jobs (a filter observation, a Heston, Bates and rough Bergomi solve,
the two LSV marches) on the board alone; `tools/jitter_alone.py` builds it with the jobs' inputs, loads it and takes the
samples (docs/timing.md *The board alone*; `--check`: its results from the bit-accurate simulators).

The board's program and this computer's builds: `sw/test_marks.c` (carry, equivalents, surface) gives the same hash
on both (23.1 s on the board, 3.7 ms here, for AMC's chain).

Lighter than the computer's (decided 23 November: "it is ok if the model is slightly less strong"): no
business-time clock and one jump law for Heston and Bates, the early-exercise premiums from a tree of 50 steps
instead of 300 (the desk's American marks 50 instead of 600), implied vols by Newton's method, a desk surface of
one SVI smile per expiry, fits with fewer evaluations. The strategy's own logic as it is, but for how long an order
stands (live prices, not 15 minutes old: docs/all_on_board.md). What that costs, measured
so far: the European equivalents move by up to a third of a cent on the strategy's names; the SVI surface puts 92 %
of their quotes inside the bid-ask (87-98 % by name; the computer's surface 99 %, 96-100 % by name), and of a liquid,
dear name's like NVDA 68 % (the computer's 99 %: one SVI smile per expiry can't follow its tight short-dated
quotes; 95 and 76 % until the smiles were kept from crossing, 24 November); Heston on AMC fits to 16 vol points rms without the clock (the computer's fit: 12 with it, 16 without).
