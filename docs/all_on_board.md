# Everything on the board: the experiment

Branch `all-on-board`. The goal: the board fetches its own data, prices, runs the strategy
(`lsv/docs/strategy.md`) and sends the computer only its orders, the buy and sell signals; the computer
executes them (Alpaca's paper account, or the dry simulation) and keeps the records. Then the same checks
of quality (README *Correctness*) and of time (README *Timing*) on both versions, to see how much quality
the move costs and how much time it saves. For every model: Heston and Bates (the PDE engine), rough
Bergomi and LSV.

## What runs where now, and after

| step | now | after |
|---|---|---|
| the chains (Cboe's delayed quotes), the stock now, daily closes, the Treasury's curve, dividends | computer (the internet) | ESP-01S: HTTPS from the router, the fields condensed and streamed to the FPGA |
| forwards and carry, European equivalents (early-exercise premiums) | computer (Python) | the board's processor (C) |
| the desk surface (a nonlinear least-squares fit per expiry) | computer | the board's processor |
| the model's fit (Heston, Bates; LSV's stochastic part; rough Bergomi's H, eta, rho) | the computer's optimizer, each evaluation a solve on the board | the board's processor, the solves as now |
| prices, deltas, the chances past each strike | the engines, driven over the link | the engines, driven by the processor on the register bus |
| events, vrp, candidates, filters, caps, orders | computer | the board's processor |
| executing the orders, fills, records | computer | computer, from the board's signals |

## The board's side

- **A processor in the FPGA**: PicoRV32 (RV32IM, open source, simulated with Icarus Verilog and Verilator
  like the engines), compiled for with the RISC-V GCC 13.2 that comes with Quartus
  (`riscfree/toolchain/riscv32-unknown-elf`). Every build drives its engines through the same register bus
  (`rtl/top/bus_bridge.v`: 16-bit addresses, 32-bit words, busy flags), so the processor becomes a second
  master on it, arbitrated with the USB link's interpreter: it writes the words the host's clients write now
  (`hestonfpga/pde.py`, `pf.py`, `rbfpga/client.py`, `lsvfpga/client.py`) with no link in between.
- **Its memory**: the board's 4 Mbit SRAM (256 K x 16) for the program and the data (chains, surfaces); the
  memory blocks are nearly full in every build. The pins come from Terasic's C5G manual.
- **Its inputs**: a UART from the ESP-01S (the module's line, today the Wi-Fi link).
- **Its outputs**: two ring buffers in the FPGA, one for the orders and one for the rest, which the processor writes
  without ever waiting for a reader (sw/lib/outq.h) and the computer reads over USB with the existing protocol (`R`
  commands; tools/board_listen.c), so the link to the computer stays the USB cable.

## The ESP-01S's side

New firmware beside the relay: join Wi-Fi, keep the time (SNTP), fetch over HTTPS - Cboe's delayed chains,
the stock price, daily closes, the Treasury's curve, dividends - parse the JSON as it streams in, and send
the fields the strategy uses as compact binary records over the UART. The keys it needs (Alpaca's) go into
its settings partition, as the Wi-Fi password does (`esp01s/scripts/flash.py`). The risk: TLS needs 20 to
30 KB of RAM on a module with about 80 KB (`esp01s/README.md`, *Next*); it has to be measured first.

## Room, per build (README *Size*)

| build | ALMs | M10K | DSP | to make room |
|---|---|---|---|---|
| Heston | 61 % | 93 % | 94 % | the particle filter (the strategy does not use it) |
| Bates | 62 % | 95 % | 100 % | the particle filter |
| rough Bergomi | 54 % | 71 % | 84 % | none expected |
| LSV | 91 % | 99 % | 61 % | the backward march (the strategy prices European equivalents) or the second density (deltas then from extra forward marches) or a smaller grid: each one measured |

## The comparison

The same chains through both versions:

- quality: the checks of README *Correctness* (the closed form for Heston and Bates, refinement, identities,
  static arbitrage, LSV against the desk and the market, fits carried forward), and the strategy's own
  numbers (legs inside the bid-ask, edges, the candidates passing, the orders: the same or not);
- time: from a quote arriving to an order leaving, and each part (fetch, surface, fit, pricing, logic).

### The result, 23 November 2026

Six recorded chains (SOFI, F, AMC, INTC, PFE, T of 16 October, closes, the Treasury's curve; 11:00 New York, the
market open), one cycle of the strategy per model: on the board alone (the board's processor and its engine,
tools/run_cycle.py --where board), and split as before (the Python strategy on this computer, the board's engine
over USB, tools/compare_split.py), on the same inputs.

| | board alone | split | candidates passing: board, split, both | the spreads' fair value, board against split | orders |
|---|---|---|---|---|---|
| Heston | 278.3 s | 129.5 s | 18, 15, 0 | 2.5 cents median, 9.3 at the 90th percentile | different |
| Bates | 549.4 s | 2,135.2 s | 16, 13, 0 | 2.9 cents median, 14.2 at the 90th percentile | different |
| LSV | 332.1 s | 192.0 s | 14, 10, 8 | 0.27 cents median, 2.2 at the 90th percentile | the same: SOFI's 14/13.5 put spread at 0.10 |
| rough Bergomi | 784.2 s | none (the computer's strategy has no rough Bergomi path) | 11 | | SOFI's 14/13.5/15/15.5 condor at 0.22 |

- **LSV keeps the strategy's quality on the board.** Both versions reprice their desk surface; the board's is one SVI
  smile per expiry (95 % of the six names' quotes inside the bid-ask, the computer's 99 %), and the board adds the
  desk's early-exercise premium to the LSV's European price instead of a backward march. The spreads' values
  differ by a quarter of a cent at the median, 67 of the 71 candidates both versions make get the same decision,
  and the order is the same.
- **Heston and Bates lose most of it.** The computer fits them on a business-time clock (a speed per interval
  between expiries) and Bates with a jump law per interval; the board fits calendar time and one jump law: the
  computer's Heston fits these chains to 1.9 to 11.6 vol points rms, the board's to 2.4 to 16.1; Bates 1.4 to 11.3
  against 2.2 to 10.4. The spreads' values move by 2.5 to 2.9 cents at the median - several times the edges the
  strategy trades on - so no passing candidate is the same and the orders differ. The clock is the part to bring
  over first (its 11 more parameters do not fit the board's least squares and memory as they are).
- **Time.** The board alone is slower where its processor does the computer's work - the carry, the European
  equivalents and the SVI surface take it 25 to 50 s per name, the computer milliseconds - and faster where the
  lighter numerics save the engine's time: Bates' one jump law takes a quarter of the split's 36 minutes. Every
  model's cycle fits the strategy's 15 minutes on the board; rough Bergomi's only just (13 minutes: the processor
  fits the kernel's exponentials again for every H the fit tries, 65 to 110 s a name, where the engine's solves
  take 3).
- **The same bits.** Every model's board cycle gives the same records, every number, as the same C on this
  computer driving the board's engine.

The board-alone cycle reads its inputs from the computer here (the module's receive buffer fed over USB).

**A correction, 24 November 2026.** The board's program held at most 720 quotes of a chain and took the first 720 that
came: in these chains all but SOFI's (752) and INTC's (1,976), of which it had the first 720, for INTC only its nearest
expiries. What the board's side of the table says of SOFI and INTC is therefore of a part of their chains. The program
now keeps the 696 quotes the book can use (sw/lib/cycle.c quote_rank), whatever the order they come in.

### Timing, 24 November 2026

One engine's job at a time, all on the computer, on the computer and the board, and on the board alone: README *The board
alone*, docs/timing.md (tools/jitter_alone.py, sw/timing.c). A whole cycle of each model with the current programs, on
the same six recorded chains, now whole (tools/run_cycle.py, one run each; every number of the board's cycle is the
computer's, about 7,900 in the four models):

| | board alone | of it carry, equivalents, surface | of it the model | the same C on this computer, the engine over USB | of it carry, equivalents, surface |
|---|---|---|---|---|---|
| Heston | 386.3 s | 304 s | 51.4 s | 46.1 s | 0.04 s |
| Bates | 659.6 s | 305 s | 324.7 s | 330.9 s | 0.03 s |
| LSV | 421.3 s | 315 s | 66.0 s | 34.8 s | 0.03 s |
| rough Bergomi | 882.5 s | 280 s | 572.3 s | 16.6 s | 0.03 s |

The tables of 23 November, above and below, are of the programs before: part of two chains, the smiles' fit of then. What
is left of a cycle (30 to 40 s) is the recorded inputs' feed over USB and the strategy's own logic. Live, an LSV cycle
took 705 and 709 s, of them 392 and 396 s the processor's; the other models have not run live, and Bates and rough
Bergomi, with the module's 313 s on top of their own work, would take longer than the strategy's 15 minutes.

## Phases

0. **Foundations** (done): the processor in simulation and on the board, driving an engine as the host does.
1. **A faster processor**: a double-precision floating-point unit beside PicoRV32 (custom instructions on its
   coprocessor port, behind the compiler's own soft-float calls, so the C code stays plain C), a cache in front
   of the SRAM and a fast on-chip RAM for the stack. The benchmark again.
2. **The pipeline in C**, one code for two targets: built for this computer, it reads recorded inputs and drives
   the board's engines over USB (fast to develop and to check against the Python, word for word); built for the
   board's processor, the same code drives them on the register bus. Both use the same math library (exp, log,
   erfc, ...), so the two builds compute the same bits. Lighter where the computer uses brute force (decided
   23 November: "it is ok if the model is slightly less strong"): the early-exercise premiums by a closed-form
   approximation instead of the 300-step trees, implied vols by Newton's method instead of bisection, a desk
   surface of one SVI smile per expiry, fits with fewer evaluations. The strategy's own logic (candidates,
   filters, caps, sizes, exits, orders, dry fills) as it is.
3. **The ESP-01S fetcher**: HTTPS on the module (Cboe's chains, Alpaca's stock price, closes and dividends, the
   Treasury's curve), the fields streamed to the processor as compact records. Flashing it needs SW1 up and
   KEY0 (`esp01s/README.md`).
4. **The four builds**, each with the processor, its floating-point unit and caches, stripped where needed;
   all four models run on the board, one bitstream at a time.
5. **The comparison**: the same recorded inputs through the computer's version and the board's; quality,
   the strategy's numbers and orders, and time per cycle and per stage. A report.

## The processor's speed, measured

`sw/bench.c` on the RTL (`python3 tb/run_soc.py --test bench`; the design is cycle-exact, so the board gives the
same counts): PicoRV32 at 50 MHz, running from the SRAM, with floating point in software (RV32IM has none).

| | cycles | time | this computer |
|---|---|---|---|
| double add | 1,229 | 24.6 us | |
| double multiply | 2,865 | 57.3 us | |
| double divide | 3,193 | 63.9 us | |
| sqrt | 12,921 | 258 us | |
| exp | 48,931 | 979 us | |
| log | 45,460 | 909 us | |
| erfc | 54,689 | 1,094 us | |
| a Black-Scholes call | 232,501 | 4,650 us | 18.6 ns in C, 26 ns in numpy, 271 ns in Python's math module |
| float add, multiply, expf | 819, 1,418, 28,624 | | |

A Black-Scholes price takes about 180,000 times as long as numpy's and 17,000 times as long as plain Python's.
The computer's side of a cycle is mostly such arithmetic:

- the European equivalents: per quote a 300-step tree (about 45,000 nodes) for the early-exercise premium,
  inside a root search (`host/hestonfpga/equity.py`, `TREE_STEPS`, `premium(rounds=2)`);
- the implied vols by 80 to 90 steps of bisection per quote (`implied_w`): 0.4 s per quote on the processor;
- the desk surface: several trust-region least-squares fits per chain, up to 400 evaluations each
  (`host/hestonfpga/surface.py`);
- for 6 names, about 780 quotes.

As the computer does it, that is many hours per cycle on this processor, against the strategy's 15 minutes.

## Status

**Phase 0 done, 23 November 2026**, on the Heston build (`quartus/heston_soc_c5g.qsf`):

- In simulation (`python3 tb/run_soc.py`): the processor boots from the SRAM model and checks its address map,
  the M extension, soft float, the ring and the module's line both ways (looped back); it replays a Heston solve
  recorded on the simulator on the PDE engine's RTL, every word read identical; and a program loaded over the
  USB pins by the host's own code (`host/hestonfpga/cpu.py`), in two windows, is read back identical, started
  and read out.
- The SRAM's pins: Terasic's C5G user manual, table 3-10, which agrees with every pin the board already uses
  (`tb/check_project.py` holds the table).
- The fit: 17,920 ALMs (62 %), 420 of 446 RAM blocks and 141 DSP blocks, against 17,874, 415 and 141 without
  the processor; the processor and its parts take about 2,300 ALUTs and 1,700 registers in synthesis. Timing
  met in all four corners with fitter seed 2 (worst setup slack 7.83 ns, worst hold slack 0.058 ns; no DSP
  input chain). With the default seed hold missed by 0.007 ns in the slow 0 C corner, inside the PDE engine
  (`pde_pcr` level 4 into a DSP block's input register), as `bates_c5g` once did.
- On the board: `host/board_check.py` passes word for word over USB (one filter observation there and back:
  2.00 ms median, as without the processor); `host/cpu.py run` with the smoke test, the replay (22 words, none
  different, 370,107 cycles) and the benchmark gives exactly the RTL's results and cycle counts.

**Phase 1 done, 23 November 2026**: the floating-point unit (rtl/soc/fpu.v, Berkeley HardFloat behind PicoRV32's
coprocessor port; sw/fpu.c), an 8 KB cache in front of the SRAM (rtl/soc/sram_cache.v) and an 8 KB fast RAM for
the stack (rtl/soc/scratch.v).

- The unit against this computer's IEEE arithmetic: 70,154 vectors, every bit the same (`tb/run_soc.py --test fpu`:
  every operation, the special cases, subnormals, infinities and NaNs).
- The benchmark (cycles, from the RTL and the board alike):

  | | soft float | with the unit and the caches |
  |---|---|---|
  | double add, multiply | 1,229, 2,865 | 55, 51 |
  | divide, sqrt | 3,193, 12,921 | 106, 106 |
  | exp, log, erfc | 48,931, 45,460, 54,689 | 2,341, 2,084, 1,915 |
  | a Black-Scholes call | 232,501 (4.65 ms) | 8,760 (175 us) |

- The build: 22,942 ALMs (79 %), 439 of 446 RAM blocks (98 %), 145 DSP blocks (97 %); timing met in all four
  corners (worst setup slack 3.03 ns, hold 0.034 ns) once the unit was kept out of register retiming (the retimed
  registers escaped its multicycle constraint).
- On the board: board_check word for word; the processor's programs with exactly the RTL's cycle counts; and the
  pipeline's carry, European equivalents and desk surface on a recorded AMC chain (sw/test_marks.c) give the same
  bits as the same source built for this computer, in 23.1 s on the board (carry 5.2, equivalents 5.3, surface
  12.6) against 3.7 ms here.

Phase 2, 23 November 2026: **the strategy's whole cycle runs on the board's processor, Heston on its PDE engine.**
The computer feeds a recorded cycle (six Cboe chains, closes, the curve) into the module's receive buffer as the
ESP-01S would send it; the processor fits the carry, the European equivalents and the SVI surface, fits Heston on
the engine, prices the legs, makes the candidates, sizes them and places the orders. tools/run_cycle.py:

| | the board's processor | the same C on this computer, the board's engine over USB |
|---|---|---|
| the cycle, six names | 270.5 s | 47.8 s |
| per name: carry, equivalents, surface | 5-14 s, 5-14 s, 10-17 s | a few ms |
| per name: Heston fitted and the legs priced on the engine | 5-17 s | 4-11 s |
| records (86 candidates, 6 books, 2 orders, the equity line) | every number the same (tools/compare_cycles.py) | |

Bates, 23 November 2026 (quartus/bates_soc_c5g: the PDE engine with its jump unit and the processor, no particle
filter; 18,101 ALMs, 359 RAM blocks, 142 DSPs, setup slack 1.79 ns): the same cycle in 549.4 s on the board's
processor, 330.4 s for the same C on this computer with the board's engine; 94 records, every number the same.
Per name the fit takes 37 to 70 s on either (the engine's solves: 178 to 298 of them), and the board's own
stages 26 to 43 s. Bates fits these chains closer than Heston (AMC 10.4 vol points rms against 16.1, INTC 5.7
against 7.1); 16 candidates pass (Heston: 18), the same two orders.

LSV, 23 November 2026 (lsv/quartus/lsv_soc_c5g: 28,698 ALMs, 99 %; setup slack 0.21 ns). The LSV build had no room
for the processor as it was: its engine is now forward-only (lsv/rtl/lsv_engine.v FWD_ONLY: no backward march,
no second density, no M2 array; bit for bit the model's on its forward marches, lsv/tb/run_engine.py --fwd-only),
the processor's floating-point unit narrow and without an integer divider (sw/build.py --lite), the synthesis
balanced. Without the backward march a leg's American price is the LSV's European price plus the desk's
early-exercise premium, as on the PDE engine, and its delta comes from European prices with the stock either side.
The same cycle in 332.1 s on the board's processor, 41.7 s for the same C on this computer with the board's engine;
91 records, every number the same. The LSV reprices the board's SVI surface to 0.04-0.16 vol points rms on INTC,
PFE and T and 0.6-1.2 on SOFI, F and AMC, whose far wings (strikes past twice the forward) it misses with the
leverage at its bounds; at the strategy's legs it is within 0.3 vol points for 248 of the 250 candidates' legs (the
other 2 take the desk's price). 14 candidates pass, one order (SOFI's put spread). The C's marches are the
Python's word for word (tools/check_lsv_c.py).

| six names, one cycle | the board's processor | the same C on this computer, the engine on the board |
|---|---|---|
| Heston | 278.3 s | 47.8 s |
| Bates | 549.4 s | 330.4 s |
| LSV | 332.1 s | 41.7 s |
| rough Bergomi | 784.2 s | 16.7 s |

Rough Bergomi, 23 November 2026 (rbergomi/quartus/rbergomi_soc_c5g: 20,647 ALMs, 71 %; setup slack 1.85 ns): the
engine as it was and the processor with its full unit. sw/lib/rb.c makes a solve's words as the Python's make
them (tools/check_rb_c.py: given the board's kernel exponentials - fitted on fewer samples, within 0.4 % of the
kernel - every word the same; a solve on the simulator gives the Python client's prices to 4e-16). The strategy has
no rough Bergomi path on the computer; the board's (sw/lib/model_rb.c) fits the shape H, eta, rho to the market's
vols with the forward variance curve bootstrapped from the ATM vols and prices every leg from one solve. On the six
chains it fits 2.2 to 6.9 vol points rms (AMC 19.4: three shape parameters and a bootstrapped curve cannot follow its
wings); 76 candidates, 11 passing, one order. The board's engine gives the bit-accurate simulator's records.

**Phase 3, 24 November 2026: the ESP-01S feeds the board's processor live** (esp01s/README.md *The board's fetcher*, with
what has been checked and how). It reads Alpaca's clock, chains, contracts (the open interest), stock, bars and
dividends and the Treasury's curve and sends the records as the processor has room for them; the board's LSV program
builds its books from them with the computer only listening (tools/board_live.py). Three whole live cycles that
afternoon, none failing: 39 requests each, 239,595 bytes, 594 to 692 s, six books; no order, nothing passing (and after
15:00 in New York the strategy enters nothing). With the smiles' fit below, the same evening on the closing quotes:
705 s from the request to the last book. Alpaca's option chain has no open interest and the strategy
asks 200 contracts on every leg: the module reads it from the contracts list and the board adds it to the quotes
(REC_OI); the last trades' times (the strategy's simulated fills) and the stock's price after the chain come too.

**The LSV on live quotes, 24 November 2026.** On the afternoon's chains the board's LSV was off by 1.2 to 4.3 vol points
rms where the Python's (the split, on the same inputs) fits to 0.006-0.29, and unstable on PFE and T: the engine's
flag, every leg at the desk's price. The cause was the desk surface's: one SVI smile per expiry fitted nearly on its
own, so that neighbouring smiles crossed (a total variance down to a sixth of the expiry before's), where the local
variance the leverage comes from is negative. sw/lib/surface.c now fits them in parameters that do not cancel, with
quotes that contradict one another counting in proportion only, past its own quotes each by one SSVI surface through
all of them, and over the one before and under the next one where they meet. On the six names' chains of the day, five
times, and of October, and on 35 other names' (71 surfaces): steps of -0.7 % of the variance at worst where there were
more than 500 under -1 %; more quotes inside their bid-ask than before (14,816 against 14,280); every LSV stable,
repricing its surface to 0.00-0.09 vol points rms on the six, and every candidate's leg within 0.3. The board gives
this computer's numbers (3,825 of them, the open's chains), in 458 s a cycle there (332 s in the table above, on parts
of two chains); against the Python on the same inputs, 69 candidates of the two's 85 and 102 the same, the same
decision on each, the spreads' fair values 0.6 cents apart at the median. The candidates that differ come from the
deltas: the Python's are the backward march's, the board's the prices with the stock either side. Heston, Bates and
rough Bergomi: the October cycle's fits and orders as before (INTC's closer: its whole chain).

**The records' ring buffers, 25 November 2026.** The board's program used to wait when the 512-word ring to the computer
was full. A cycle writes about 6,000 words, so with nobody reading the board stopped at the first or second name. Now it
waits for nobody (sw/lib/outq.h, outq.c). The same 512 words are two ring buffers, one for the orders, cancels, fills and
closes, one for the rest, and their oldest words are overwritten, read or not. The processor counts a record's words as
claimed, writes them, then counts them as written; every record has its number, the processor's clock and a hash. So the
computer keeps its own place, never takes words that were overwritten while it read them, and knows what it missed. The
board writes its candidates in bursts (49 words every 0.42 ms, 117 a millisecond; the USB link carries 50), so the records
come at a pace a reader can follow, 3,052 words a second and half a ring at once. Those made faster wait in the memory of
the surface's rows, which is free from the first candidate to the next surface, and go out while the processor waits for
the module or for an engine. The bitstreams are the same; the programs load over USB.

The computer's end is in C (tools/board_listen.c): one thread at real-time priority only reads, about 1,000 looks at the
board a second, into a queue in memory; another prints the orders and writes every record down, so that neither a disk
nor a terminal holds the reading up. Stopped and started, or with the cable out, it goes on from the last record it had.
It takes 0.8 % of one core.

Checked, without the board (tools/check_outq.py): the writer's very code against the reader's on a simulated board where
the two take turns word by word, 210 runs, the reader under the address, undefined-behaviour and thread sanitizers. A
reader held up for 33 ms at a time misses nothing. Held up for longer, started late, stopped and started, with wrong and
lost bytes on the link, the program restarted: it gives out nothing twice and nothing the board did not write, and it
counts what it missed exactly. On the board: each model's recorded cycle, read in C, has every number of the computer's
(7,862 of them) and no record missing. LSV's cycle takes 402.7 s with nobody reading and 403.0 s with a reader; a reader
started after the one nobody read has its order, the last 16 reports, and says it has not read 75. A live cycle (the
module's, 692 s) with the reader stopped or killed 14 times, up to 3 s at a time: all its 134 records, each once. A
question to the board and its record back: 3.0 ms, 3.1 ms at the worst of 3,000 (7.0 ms with every core of the computer
busy), the looks at most 1.2 ms apart (8.0 ms); an order takes less, one way, and waits for nothing but two others just
before it (then up to 20 ms). The cycles with these programs, one run each: Heston 377.8 s, Bates 649.6 s, LSV 403.0 s,
rough Bergomi 845.0 s. The table above has the programs before (386.3, 659.6, 421.3, 882.5 s); part of the difference is
the recorded inputs' feed, which the reader in C does faster.

**How long an order stands, and when the next cycle starts, 25 November 2026.** The Python strategy gives an order 15
minutes from its cycle's start, and checks it on the next cycle's chain. Its chains are Cboe's, 15 minutes old, so that
chain shows a moment within the order's 15 minutes. The board's are live and its cycle takes 11 to 13 minutes: an order
went out with 1.5 to 4 of its minutes left, and the next cycle's prices came after them. On paper it could be filled by
the legs' trades only, and a board that holds nothing has nothing to close (the program as it was, on the timing of 24
November: an order for 0.10 cancelled while the market paid 0.11). Now an order stands until the board next sees its
underlying's prices after it was sent, and is filled or cancelled then; the session's close ends it at the latest
(sw/lib/strategy.c). And the board asks the module for the next cycle as soon as one has ended - the 'S' it sends when a
program starts, after which the module begins a cycle within seconds while the market is open - instead of waiting for
the module's next quarter of an hour. An LSV cycle then begins about every 12 minutes, and an order's prices are read 1
to 10 minutes after it has gone out, by its underlying's place in the list. The module is as it was.

Checked: an order's every end (sw/host/test_orders.c, in tools/check_strategy_c.py); a trade from its order to its close
on the board alone, six cycles on SOFI's recorded chain with two legs' quotes moved by hand (tools/check_trade.py: the
order, filled, held, half the credit gone, the order to close it, cancelled, a cent more, filled, the money right); the
module's own code with the board asking for every next cycle, through three and a half simulated days with Wi-Fi gone,
the board restarted, Thanksgiving and a 13:00 close (esp01s/test/test_schedule.c: a cycle 6 s after the one before, none
after a close). The LSV cycle's every number is as before but the order's times (410.4 s now: the same
steps, its arrays elsewhere in the cache). Seen with the market open on 25 November: below.

**No lights, 25 November 2026.** The builds with the processor drive none of the board's 18 LEDs (the wrappers' WITH_SOC),
and the module as the fetcher keeps its blue one off (esp01s/README.md; flashed that day after the close, a whole cycle
since). The fitter's result moves with it, and LSV's and Bates' seeds were chosen again: LSV's bitstream 28,653 ALMs,
setup slack 0.47 ns, hold 0.07 (seed 2); Heston 3.19 and 0.04 (seed 2, as it was); Bates 2.02 and 0.018 (seed 4: seed 2
now misses the hold by 0.018); rough Bergomi 1.81 and 0.09. On the board LSV's: the recorded cycle's 92 records are those
of the bitstream before, 3,019 numbers with every stage's milliseconds (410.4 s), and a cycle the module sent came whole.
The other three's recorded cycles there (386.5, 659.6 and 844.0 s): the 8,472 numbers are those of the bitstreams before
but the stages' milliseconds and the orders' times, which the programs' changes since have moved.

**The first session, 25 November 2026.** The dark LSV build and its program, loaded at 06:48, with nobody touching
anything: the module began its first cycle at 9:30:06 and the board's cycles followed one another to 16:03:59, 31 of
them, 719 to 799 s each (the processor's share 405 to 480 s) and 7 to 8 s apart, every one with all six books (186 in
all; 3,116 candidates, 78 passing). The computer read all 3,432 records, none missed; the module made 1,210 requests,
none failed, and its free memory was the same at the close as at the open. Three orders, the day's three: SOFI's condor
of 11 December, two, for 0.25 (10:19:25), F's of 4 December for 0.20 (10:31:55) and for 0.17 (10:44:24), each cancelled
at the next look at its prices (F's natural price then 0.13 and 0.04). No fill, so no position and no exit yet live. Two
things showed. Twice, about 13:55 to 14:06 and 14:15 to 14:26, Alpaca's option quotes stopped coming: a chain's newest
quote was up to 584 s old when the module had read it, against 41 s at the median, and the strategy checks the quotes'
age only against the session's open. And AMC's LSV failed in two cycles (below).

**AMC's LSV unstable, 25 November 2026.** At 13:22 and 13:35 AMC's book had no legs: the engine's march was unstable at
every step count and with the narrowed box (the Python's steps), and the program took the deltas of those marches
anyway, which put every leg outside the band. Reproduced on this computer with the board's engine (tools/
check_lsv_unstable.py): AMC's chain of the close with its quotes moved a cent here and there, 8 of 80 such chains. AMC
trades near $3 and its options in cents, and the desk surfaces such quotes give can have smiles that cross far out in
the wings, a local variance there from -100 to +750; no stochastic part given to the engine made those marches stable.
Now nothing of an unstable march is used, neither its prices nor its deltas nor its at-the-money variances: the book
takes the desk's prices (the say record "the desk's prices", as when the engine fails otherwise), and the name's next
fit starts afresh rather than from the failed one. Checked: the program before and after on 82 inputs, the board's
engine for both (the six recorded chains, AMC's of the close and 80 moved ones): 71 the same to the last number but the
times, 7 at the desk's prices where the engine was unstable (10 to 13 legs, where before there were 0 to 12 at no price
of the engine's), and 4 with a leg or two more, whose delta's march alone was unstable.

**Orders at once, and none on old quotes, 25 November 2026.** Each underlying's steps now follow its book at once
(sw/lib/strategy.c st_book_done): its open orders are looked at on the chain just read, its positions marked and closed
where a rule says so, and its passing candidates entered, best first, within the day's counts. Before, all of that
waited for the cycle's end, so an order went out on prices up to 12 minutes old (SOFI's of 10:19:25 on prices of
10:07:27); now 1 to 2.5 minutes after the chain has been read, and it stands until that name's prices of the next cycle,
about 12 minutes on. The candidates are ranked within their own book, so the names earlier in the list (SOFI, F, AMC,
INTC, PFE, T) have the first claim on the day's three orders; the entries' hours (10:00 to 15:00) and the expiry day's
15:30 are those of the moment, not of the cycle's start. And no order goes out, to open or to close, on a chain whose
newest quote was more than 120 s old when it had been read (max_quote_age; the say record "no orders on these prices",
with its age): on 25 November that age was 41 s at the median and at most 71 s, but for the two stalls. The day's
unrealized, for the daily loss, is the positions' at their latest marks, and a cycle that runs past the session's close
(13:00 on 27 November) sends nothing once it is over. One book's passing candidates are held at a time now (32 at most),
which leaves the LSV program 5,800 bytes of the 512 KB. Checked: tools/check_strategy_c.py with the Python's entries
given one book at a time, as the board now makes them (the same order, every number); tools/check_trade.py on the board
alone and on this computer, 13 checks: the trade from its order to its close as before, the order sent once SOFI was
priced, the chain 30 s before the cycle traded and 300 s before it not (the board saying why), and nothing sent after a
close 5 s into the cycle; the recorded cycle on the board, 92 records, 2,983 numbers the same but the order's time (336 s
earlier: after SOFI's book) and the stages' milliseconds, 401.2 s.

The parts of the C checked against the Python: the PDE client word for word, the carry and the European equivalents
to rounding at the same tree steps, the strategy's candidates and entries exactly (tools/check_strategy_c.py: the
Python's books through the C). What differs is the lighter numerics' (sw/README.md).
