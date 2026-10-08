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
| USB there and back, and the filter | about 3 ms (estimate: 0.8 ms of bytes at 1 Mbaud, up to 1 ms for USB to take them, 1 to 2 ms for the bridge to hand back the reply, 0.08 ms of filter). **Not measured** - `host/board_check.py` measures it on your board |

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

**Verified, in simulation.** Every RTL block reproduces an integer Python
model bit for bit: all table words, the whole field after every segment, all
particles, every reply byte at the serial pins of both builds, even the
cycle counters. The models are in turn measured against float64 and the
closed-form Heston and Bates prices. `python3 tb/run_all.py` reruns all of
it; `docs/test_report.txt` is what it printed here, on Ubuntu 24.04 with the
versions of Python, numpy and scipy that Ubuntu 24.04 ships.

**Not done. Treat everything on this list as untested.**

- The design has **never been through Quartus**: no fit, no timing analysis,
  no bitstream, no run on a board. The machine it was written on had no
  Quartus and no board. A Yosys estimate puts each build at about two
  thirds of the logic, 84 % of the memory blocks and 61 to 76 % of the
  multipliers (see *Numbers*), so the fit is not a formality.
  `quartus/README.txt` lists what to check in the first compilation.
- The software has **never talked to a real exchange or a real serial
  port**. The machine it was written on could reach neither. Message formats
  were checked against each venue's documentation, the clients are tested
  against local servers that speak those formats, the serial code against a
  pseudo-terminal with the simulator behind it. The first real connection is
  yours; expect a few minutes of adjustment.
- `host/setup_ubuntu.sh` was run here only in its report-only mode.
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
must match. A difference is a build problem, never rounding.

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

What does not fit comfortably next to the jump unit is the *larger filter*:
jump unit plus 4 x 1024 particles comes to an estimated 430 of 446 memory
blocks, 134 of 150 multipliers and 78 % of the logic
(`python3 tb/yosys_estimate.py --build bates --pf-p 4`). The Bates build
therefore carries 2 x 1024, which on a simulated path with jumps tracks as
well as 4 x 1024 (`python3 model/exp_pf_jumps.py`). The Heston build is for
when you want the larger filter and no jumps.

## A real session

`host/data/` holds what Deribit published on two mornings in October 2026.
Both chains were retrieved through a fetch tool rather than a direct
download, so the loader re-derives every option price from its quoted
implied volatility and drops what does not match or is stale.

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

**Speed**, exact cycle counts from simulation, at 50 MHz:

| | clock cycles | time |
|---|---|---|
| Heston solve, short-dated sample chain (7 segments, 50 steps, 55 quotes) | 1 752 617 | 35 ms |
| Bates solve, same chain | 5 002 125 | 100 ms |
| Heston calibration to that chain | 66 solves | 2.3 s |
| Bates calibration to that chain, from three starting points | 248 solves | 25 s |
| pricing the chain once calibrated | 1 solve per 256 strike-expiry points | |
| particle filter, one observation | 4 155 (4 159 with jumps) | 83 us |

**Size** (Yosys `synth_intel_alm`, not Quartus; `python3 tb/yosys_estimate.py`):

| | Heston build | Bates build | device |
|---|---|---|---|
| LUT cells | 37 100 | 39 300 | 29 080 ALMs of two each |
| flip-flops | 47 400 | 53 600 | 116 320 |
| M10K blocks | 374 | 374 | 446 |
| DSP blocks | 92 | 114 | 150 |

Yosys keeps delay lines in flip-flops where Quartus would use memory, and
Quartus usually packs logic tighter, so the real numbers will differ in both
directions. If a build does not fit, the cheap knobs are in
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
                virtual_board.py, hestonfpga/ (library), data/
    quartus/    project with two revisions, pins, constraints, first-compilation checklist
    docs/       design.md: how everything works, register maps, what the tests cover;
                test_report.txt: the last full regression; size_estimates.txt: the Yosys numbers
# hft_fpga
# hft_fpga
