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
- **Its outputs**: a mailbox of orders on the register bus, which the computer reads over USB with the
  existing protocol (`R` commands), so the link to the computer stays the USB cable.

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

## Phases

0. **Foundations**: the processor in simulation (PicoRV32, an SRAM model, the bus master, a UART), a C
   program driving an engine's solve and checked against the Python model; the SRAM's pins; one build
   compiled with the processor (fit, timing).
1. **The ESP-01S fetcher**: HTTPS on the module, measured (memory, time per chain). Flashing it needs SW1
   up and KEY0 (`esp01s/README.md`).
2. **The pipeline in C**: forwards and carry, European equivalents, the surface, the fits, the strategy's
   logic; each function checked against its Python original on the same inputs.
3. **The four builds** with the processor, stripped where needed; on the board.
4. **The comparison**, and a report.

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

Next: what to do about the processor's speed (above), then phase 1.
