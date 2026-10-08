# Heston and Bates on a Cyclone V GX: option pricing and a volatility filter

Two engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7)
and the software for an Ubuntu computer that feeds them market data.

- **PDE engine.** Prices a whole option chain - every strike and expiry - in
  one solve of the pricing equation, under Heston or Bates (Heston plus
  jumps, for short-dated options). The computer calibrates the model by
  asking for solves, then has every listed option priced.
- **Particle filter.** Tracks the spot variance from the stream of trades,
  one trade at a time, with or without jumps.

## How it is wired

    internet --> modem --> Ubuntu computer --USB--> C5G board
                           (network card           (runs the models)
                            for the board)   <--USB-- results

The computer is the board's network card. **The board cannot be plugged
into a modem or router directly**, and this is hardware, not a missing
feature:

- Both USB sockets on the board are the kind that plugs *into* a computer:
  the programming cable (USB-Blaster) and a USB-to-serial bridge (FT232R).
  Neither can drive another device, and the board has no Ethernet jack.
- A modem's USB port is either the same kind (square, Type-B: it wants a
  computer too) or a socket for a storage stick or printer (flat, Type-A).
  If yours is the square kind, plug it into the computer: Ubuntu should use
  it as a network card.
- Every free data feed is encrypted (HTTPS, secure websockets). Reading
  them takes a processor with a TLS library.

What that costs in time is small next to the internet itself:

| leg | time |
|---|---|
| venue to your computer | tens of milliseconds; Deribit's free trade feed is batched every 100 ms |
| the computer's own work per trade | 0.06 ms median, 0.2 ms at the 99th percentile (measured, `host/selftest.py`) |
| USB there and back, and the filter | 2.0 ms median, 3.0 ms at the 99th percentile, 3.1 ms at most (measured on the board by `host/board_check.py`, 300 round trips; 0.08 ms of it is the filter) |

The software keeps three kinds of work apart:

- **Fast path, synchronous.** A trade comes off the socket, becomes one
  observation, goes to the filter, and the answer is back before the next
  trade is looked at. Nothing else is in that loop.
- **Slow path, in the background.** The option chain is fetched, the model
  calibrated and every option priced in a second thread. It shares the USB
  link in pieces of at most 5 ms and never holds it while the PDE engine
  works, so the fast path does not wait for it.
- **Saving, asynchronous.** Everything that goes to disk is queued and
  written by a third thread. A slow disk makes the queue longer, nothing
  else.

## Status

**Verified on the board.** The Bates build (`bates_c5g`), compiled with
Quartus Prime Lite 24.1std on Ubuntu 24.04, runs on the C5G:
`host/board_check.py` finds every result word, status word and cycle count
identical to the simulator - Heston and Bates solves on both grids, 300
filter observations, and both engines at once. It calibrates to the live
Deribit BTC chain and prices it (*A real session*, below). Two things in
Quartus needed working around, both described in `quartus/README.txt`: the
fitter runs on one processor (with several it crashed), and the v-direction
solver has a little logic in front of its multipliers so that Quartus
cannot feed them through the DSP blocks' input chain. Quartus had built that
chain one register short, and the board's prices were then a little off
with moderate parameters and far off with a large vol-of-vol.

**Verified, in simulation.** Every RTL block reproduces an integer Python
model bit for bit: all table words, the whole field after every segment, all
particles, every reply byte at the serial pins of both builds, even the
cycle counters. The models are in turn measured against float64 and the
closed-form Heston and Bates prices. `python3 tb/run_all.py` reruns all of
it; `docs/test_report.txt` is what it printed here, on Ubuntu 24.04 with the
versions of Python, numpy and scipy that Ubuntu 24.04 ships.

**Not done. Treat everything on this list as untested.**

- The **Heston build** (`heston_c5g`) has not been compiled. Nor has the
  100 MHz option: the Bates build's longest path is about 11.5 ns, more than
  a 100 MHz clock allows.
- **`host/live.py` has not been run on the board**: trades into the filter
  with chains calibrated in the background. Its trade feeds were checked
  against each venue's documentation and are tested against local servers
  that speak those formats; the chain download it shares with `price.py`
  and the serial link work for real.
- `host/setup_ubuntu.sh` itself has only been run in its report-only mode.
- The ITCH reader is written from the specification and tested only on
  files produced by its own encoder.

**Not built**, although the original sketch had them: HDMI output, a feed
handler on the chip (the computer parses the feeds - see above), a replay
buffer in the board's LPDDR2.

## Getting started on Ubuntu 24.04

    ./host/setup_ubuntu.sh --check     # what is installed, what is missing; changes nothing
    ./host/setup_ubuntu.sh             # Ubuntu's own packages, access to the serial port (asks for sudo)

**Without a board** - everything below runs on a bit-accurate simulator of
the FPGA behind the same register interface and serial protocol, and says so
in its first line:

    python3 host/selftest.py --quick   # the host software, about four minutes
    python3 host/price.py --chain host/data/deribit_btc_options_2026-10-06_short.csv --model heston
    python3 host/live.py --plot replay.png        # replay a recorded morning through both engines

The RTL tests also need the two simulators, which Ubuntu 24.04 has in the
versions used here (`sudo apt install iverilog verilator`):

    python3 tb/run_all.py              # everything: 41 steps, about 25 minutes on two cores
    python3 tb/run_all.py --quick      # shorter schedules: about 13 minutes

**With the board:**

1. Compile and program one of the two bitstreams (`quartus/README.txt`).
2. Connect the board's **UART-to-USB** socket to the computer. The tools find
   it by themselves (`--port /dev/ttyUSB0` names it, `--port sim` forces the
   simulator).
3. Check the build, then use it:

       python3 host/board_check.py              # board against simulator, word for word; times the USB link
       python3 host/price.py                    # fetch the BTC chain now, calibrate, price every option
       python3 host/price.py --watch 60         # ... again every minute
       python3 host/live.py --venue deribit --save run1     # trades into the filter, a chain every two minutes;
                                                            # everything received and computed is kept in run1/

`board_check.py` is the acceptance test: the RTL and the simulator agree bit
for bit, so on a correctly built board every word and every cycle counter
must match. A difference is a build problem, never rounding. If it is in the
PDE engine, two more tools narrow it down, on the board and the simulator
side by side:

    python3 host/pde_probe.py           # the model's terms switched on one at a time: which one differs
    python3 host/pde_field_probe.py     # the whole 128 x 64 grid after one and two time steps: where it starts

That is how the one build problem so far was found (`quartus/README.txt`).

`price.py` is the short answer to "price options on the FPGA": the computer
fetches the chain, the board calibrates and prices, and the table comes back
on the terminal and in `prices.csv` - bid, ask, mark, the board's price,
both implied volatilities, for every option.

## Two bitstreams

| | Heston build | Bates build |
|---|---|---|
| Quartus revision | `heston_c5g` | `bates_c5g` |
| PDE engine prices | Heston | Bates **and** Heston |
| particle filter | 4 x 1024 particles | 2 x 1024, with or without jumps |
| one solve of the short-dated sample chain | 35 ms | Heston 35 ms, Bates 100 ms |

**Both models on the board at once?** The Bates build is exactly that. Bates
with the jump intensity at zero *is* Heston, and the engine was built so that
it then produces the Heston build's bits, in the Heston build's time
(verified in simulation). So one bitstream compares the two models on the
same chain - `python3 host/calibrate.py --model both` - and the switch is a
register, per solve.

What does not fit next to the jump unit is the *larger filter*: jump unit
plus 4 x 1024 particles came to an estimated 430 of 446 memory blocks, 134
of 150 multipliers and 78 % of the logic in Yosys
(`python3 tb/yosys_estimate.py --build bates --pf-p 4`), and the real fit of
the Bates build with 2 x 1024 already takes 421 memory blocks and all 150
DSP blocks. The Bates build therefore carries 2 x 1024, which on a simulated
path with jumps tracks as well as 4 x 1024 (`python3 model/exp_pf_jumps.py`).
The Heston build is for when you want the larger filter and no jumps.

## A real session

**On the board, 8 October, live.** `python3 host/price.py` fetched
Deribit's whole BTC chain (956 options) at 18:10 UTC on a Thursday and
calibrated Bates to 256 out-of-the-money quotes in twelve expiries, from 14
hours to 351 days. Two more calibrations, within six minutes, split the
chain at a week (`--max-days 14`, `--min-days 7`):

| fit | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | rms, all options | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| whole chain | 3.98 | 0.179 | 5.48 * | -0.40 | 0.069 | 73 | -0.008 | 0.033 | 2.05 vol pts (800) | 324 | 70 s |
| up to a week | 30.0 * | 0.005 * | 2.60 | -0.19 | 0.119 | 7.5 | -0.030 | 0.080 | 2.66 vol pts (180) | 193 | 19 s |
| a week and more | 3.96 | 0.166 | 1.84 | -0.05 | 0.123 | 0.28 | -0.298 | 0.223 | 1.55 vol pts (666) | 242 | 51 s |

\* at the edge of the search range. The whole-chain fit also ends at the
engine's limit on the jumps' drift (`lam kbar T = -0.5` over the last
expiry). "All options" are the listed options with at least 0.0003 of time
value, not only the calibration quotes. Pricing them took one to three more
solves.

| rms by expiry, vol pts | 0.6 d | 1.6 d | 2.6 d | 3.6 d | 7.6 d | 15 d | 22 d | 50 d | 78 d | 169 d | 260 d | 351 d |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| whole chain | 5.34 | 4.65 | 2.52 | 2.95 | 1.41 | 1.43 | 1.70 | 1.21 | 1.25 | 1.64 | 1.59 | 1.52 |
| up to a week | 4.30 | 3.27 | 1.68 | 2.59 | 1.83 | | | | | | | |
| a week and more | | | | | 1.61 | 0.79 | 1.55 | 1.02 | 2.91 | 1.27 | 0.85 | 0.67 |

The misses are the model's, not the board's: for the twelve options the
whole-chain fit missed most, the closed-form Bates price with the fitted
parameters gives the board's implied volatility within 0.2 vol points.

From a week out, one parameter set does well, with parameters that make
sense: variance reverting towards 41 % vol, and rare crashes, one every 3.6
years of about -26 %. The exception is 25 December, whose deep puts (35 000
to 45 000) traded at 65 to 80 % vol, steeper than March at the same strikes.

The days around the weekend are what no single parameter set fits. From
the at-the-money levels that day, the market's forward volatility was
about 39 % until Saturday morning, 23 % from Saturday to Sunday, 30 % from
Sunday to Monday and 38 % for the rest of the next week. Bates' expected
variance can only move steadily towards one long-run level, so the short
fit ends with mean reversion and long-run variance at the edges of the
search, and the whole-chain fit buys its short end with 73 small jumps a
year and a vol-of-vol at its limit. Calibrating the two ends separately is
the practical answer:

    python3 host/price.py --max-days 15 --out prices_short.csv
    python3 host/price.py --min-days 7 --out prices_long.csv

(15 keeps the two-week expiry, which the 14 above just missed.) Fitting the
weekend itself would take a clock in which weekend hours count for less, a
change to how the host turns dates into model time. That has not been done.

A Bates solve of the whole chain takes 217 ms rather than 100: the explicit
jump term keeps `lam dt` at or below 1 for the largest jump intensity the
search may try (100 a year), which stretches the 50 time steps to 108 for a
chain out to a year.

**Saved chains, on the simulator.** `host/data/` holds what Deribit
published on two mornings in October 2026. Both chains were retrieved
through a fetch tool rather than a direct download, so the loader
re-derives every option price from its quoted implied volatility and drops
what does not match or is stale.

**Short-dated chain, 6 October** (55 out-of-the-money quotes, six expiries
from 20 hours to 17 days, median bid-ask half-spread 0.86 vol points):

| | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | fit: rms / worst | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Heston | 30.0 | 0.173 | 5.50 | -0.04 | 0.097 | | | | 1.86 / 5.24 vol pts | 66 | 2.3 s |
| Bates | 30.0 | 0.083 | 1.20 | +0.23 | 0.069 | 6.4 | -0.013 | 0.086 | 0.76 / 2.05 vol pts | 248 | 24.8 s |

| rms by expiry, vol pts | 0.8 d | 1.8 d | 2.8 d | 3.8 d | 9.8 d | 16.8 d |
|---|---|---|---|---|---|---|
| Heston | 3.05 | 1.61 | 1.70 | 0.72 | 0.94 | 1.19 |
| Bates | 1.02 | 0.64 | 0.87 | 0.40 | 0.20 | 0.98 |

Heston cannot bend enough for a smile that is one day from expiry: it runs
to the edge of its parameter range (mean reversion 30, vol-of-vol 5.5) and
is still 3 vol points off at the first expiry. Bates puts the short-dated
curvature into jumps - about six a year, 9 % in size - and gets by with a
vol-of-vol of 1.2. Priced with the fitted models (`host/price.py`), 44 of
the 58 options land inside their bid-ask spread under Bates, 26 under Heston.

These are the bit-accurate model's numbers. At both optima the engine is
within 0.05 vol points of the closed-form prices (rms 0.02), and a
calibration with the closed-form pricer lands on the same parameters (lam
6.5, mu_j -0.013, delta 0.086).

**Longer chain, 4 October** (44 quotes, eight expiries from 2 to 173 days,
median half-spread 0.47 vol points):

| | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | fit: rms / worst | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Heston | 18.9 | 0.184 | 4.89 | -0.12 | 0.086 | | | | 1.55 / 5.22 vol pts | 60 | 2.1 s |
| Bates | 13.3 | 0.148 | 5.20 | -0.23 | 0.055 | 38 | +0.027 | 0.020 | 0.93 / 4.18 vol pts | 190 | 23.6 s |

Heston's fit is poor here too, and its parameters describe option prices, not
how variance moves (vol-of-vol 4.9 with a mean reversion of 19). Bates helps
less than on the short chain, and with a caveat that *is* about the engine:
the fit ends at the engine's limit on how far the jumps' drift may carry the
last expiry across the grid (`lam kbar T <= 0.5`, design notes section 8).
The closed-form pricer has no such limit and goes on to lam 51 and rms 0.84.
At the limit the engine's own error has grown to 0.4 vol points at the
173-day expiry (0.06 at the Heston optimum). For chains that reach out half
a year, Bates on this engine is a constrained fit; for the short-dated chains
it was added for, the limit is far away.

**Filter** (seven hours of one-minute BTC-PERPETUAL bars, 344 observations
after merging minutes without a trade):

![replay](docs/replay_2026-10-04.png)

The filter starts from a 30 % prior and comes down, hour by hour, towards
the 4-12 % that the quiet Sunday morning realised. It is slow on the move in
the last hour (realised 17 %, filtered 9 %); that is the model it was given
(`--pf-params`, default kappa 10, theta 0.09, sigma 2, rho -0.1), not
arithmetic: the hourly means of the fixed-point filter are within 4 % of a
float64 reference filter (`python3 model/exp_pf_real.py`).

## Data

All free, none needs an account. `python3 host/live.py --probe <venue>`
prints what a feed sends.

| source | what | note |
|---|---|---|
| Deribit, HTTPS `get_book_summary_by_currency` | the whole BTC or ETH option chain: bid, ask, mark, implied vol, the forward of each expiry | what `price.py` and the calibration use |
| Deribit, websocket `trades.BTC-PERPETUAL.100ms` | perpetual trades | batched every 100 ms; unbatched needs an account |
| Coinbase Exchange, websocket `matches` | every BTC-USD trade | the venue may drop messages under load |
| Kraken, websocket v2 `trade` | every BTC/USD trade | |
| Binance, websocket `btcusdt@trade` | the busiest of the four | not served to US addresses; `--ws-url` for binance.us |
| Nasdaq, `emi.nasdaq.com/ITCH/Nasdaq ITCH/` | full-day ITCH 5.0 files, 3.5-5.6 GB each | replay with `--itch FILE --symbol AAPL` |

The options are Deribit's BTC and ETH options: European, quoted with a
forward per expiry, which is exactly what the engine prices. US stock options
are American and their free quotes are delayed; adding a delayed index chain
(Cboe publishes SPX) would be a new parser in `host/hestonfpga/feeds.py` and
nothing else.

`live.py --save DIR` keeps what a live run receives and computes - every
trade, every chain, the filter's output, the price table, the fitted
parameters - and `--trades` and `--chain` replay it. All of it is written in
the background.

## Numbers

**Accuracy of the PDE engine** against the closed form, in implied-vol
points, worst over strikes out to two standard deviations. The engine has
two x grids, chosen per chain (`--grid`): *short* when the first expiry is
closer than ten days, *wide* otherwise.

| worst case, vol points | 12 h | 1 d | 2 d | 7 d | 30 d | 6 m | 1 y |
|---|---|---|---|---|---|---|---|
| short grid, chain of 3 h to 7 d | 0.2 | 0.1 | 0.1 | 0.1 | | | |
| short grid, chain of 1 d to 1 y | | 0.7 | 0.2 | 0.2 | 0.1 | 0.3 | 0.3 |
| wide grid, chain of 1 d to 1 y | | 2.4 | 1.4 | 0.7 | 0.1 | 0.2 | 0.1 |

Fixed point costs less than 2e-6 in price. Details and the parameter sets:
`docs/design.md`.

**Speed**, exact cycle counts from simulation, at 50 MHz. The board's cycle
counters give the same numbers (`board_check.py` compares them).

| | clock cycles | time |
|---|---|---|
| Heston solve, short-dated sample chain (7 segments, 50 steps, 55 quotes) | 1 752 617 | 35 ms |
| Bates solve, same chain | 5 002 125 | 100 ms |
| Heston calibration to that chain | 66 solves | 2.3 s |
| Bates calibration to that chain, from three starting points | 248 solves | 25 s |
| Bates solve, the whole live chain of 8 October (13 segments, 108 steps, 256 quotes) | 10 845 964 | 217 ms |
| Bates calibration to it, on the board | 324 solves | 70 s (92 s with the computer's share) |
| pricing the chain once calibrated | 1 solve per 256 strike-expiry points | |
| particle filter, one observation | 4 155 (4 159 with jumps) | 83 us |

**Size.** Quartus' fit of the Bates build: 16 315 of 29 080 ALMs (56 %), 421
of 446 M10K blocks (94 %) and all 150 DSP blocks. Its first compile, before
the change to `rtl/pde/pde_pcr.v` described in `quartus/README.txt`, had
8.46 ns of setup slack at 50 MHz. The Yosys estimate (`synth_intel_alm`,
`python3 tb/yosys_estimate.py`), for both builds:

| | Heston build | Bates build | device |
|---|---|---|---|
| LUT cells | 37 100 | 39 300 | 29 080 ALMs of two each |
| flip-flops | 47 400 | 53 600 | 116 320 |
| M10K blocks | 374 | 374 | 446 |
| DSP blocks | 92 | 114 | 150 |

Quartus packs the logic much tighter than Yosys, puts more delay lines into
memory blocks and gives many 18 x 18 products a DSP block of their own, so
the real fit has fewer ALMs and more memory and DSP blocks than the
estimate. If a build does not fit, the cheap knobs are in
`quartus/README.txt`.

## What to expect from it

This is a complete, checkable implementation of non-trivial numerical
algorithms in fixed-point hardware. It is not a speed record. Both engines
handle one grid point or one particle per element per clock, which at 50 MHz
is, by my estimate, about what one desktop core does with the same algorithms
in compiled code - and for Heston and Bates a semi-analytic pricer on a PC
calibrates faster than any PDE solver. What the PDE route buys is generality
(the same machine prices under models with no closed form), and what the
hardware buys is determinism: every solve of a chain takes exactly the same
number of clock cycles.

## Where things are

    model/      reference models: float64 (adi_float, bates_float, pf_float), bit-accurate integer
                (adi_fixed, builder_fixed, jump_fixed, engine_model, pf_fixed), closed forms, experiments
    rtl/        common/  pde/  pf/  top/      Verilog-2005; */gen/ is written by model/gen_rtl.py
    tb/         testbenches and their Python runners; run_all.py; check_project.py; yosys_estimate.py
    host/       setup_ubuntu.sh, price.py, live.py, calibrate.py, board_check.py, selftest.py,
                pde_probe.py, pde_field_probe.py, virtual_board.py, hestonfpga/ (library), data/
    quartus/    project with two revisions, pins, constraints, compile notes and checklist
    docs/       design.md: how everything works, register maps, what the tests cover;
                test_report.txt: the last full regression; size_estimates.txt: the Yosys numbers
# hft_fpga
# hft_fpga
