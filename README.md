# Heston, Bates, rough Bergomi and LSV options pricing and volatility calculations on the Cyclone V GX

Four engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7), a
RISC-V processor in the FPGA that runs the whole trading strategy, firmware for
the ESP-01S Wi-Fi module that fetches the market data, and software for an
Ubuntu computer that loads the board and records its orders:

- **PDE engine:** a whole option chain, every strike and expiry in one solve
  under Heston or Bates (Heston plus jumps).
- **Particle filter:** the spot variance from the trade stream, one trade at a
  time, with or without jumps.
- **Rough Bergomi Monte Carlo**: six lanes, one path-step per clock each. One
  solve prices every strike and expiry, and barriers, touches, lookbacks, Asian
  and forward-start options.
- **Local Stocastic Volatility (LSV)**: Heston's variance times a leverage function that
  reprices the desk's marks. A forward pass of the (x, v) density prices is calculated for every
  strike and expiry; a second one gives spot greeks and barrier options
  (knock-outs, knock-ins, touches; continuous or daily fixings); a backward march
  prices American options (US stocks and ETFs, using options chains from Alpaca or CBOE,
  with dividends).

## Wiring

An ESP-01S Wi-Fi module on the 40-pin header (JP9) fetches, over HTTPS, Alpaca's
clock, the six stocks' prices, daily bars, dividends, option chains and open
interest, and the Treasury's curve. A 50 MHz RISC-V with a floating-point unit
in the FPGA runs the whole strategy. The computer loads its program, then only
records its orders and reports.

    internet --> Wi-Fi router --> ESP-01S (gpio pins & UART) --> C5G board ---USB---> Ubuntu computer
                                  (fetches the       (its processor runs   (reads the orders
                                   data: HTTPS)       the strategy, the     and reports, and
                                                      engine the model)     writes them down)

- Records go into two ring buffers (orders and fills; the rest) that the
  computer's reader (`tools/board_listen.c`) reads about 1,000 times a second:
  the board never waits, and the reader knows what it missed.
- The module never sends more than the processor has room for
  (`esp01s/main/credit.c`, `sw/plat_board.c`). After a restart of either, the
  round in progress is dropped and the next comes whole.

## Timing: the board against the computer on shared sample data

**Board**: the
round trip as the computer timed it, split into the computer's work (building
the words, reading the reply), the link (wire and USB bridge) and the engine
(its own cycle count). 
**Computer alone:** the same job in C on one i9-14900K
core (`tools/cjobs.c`) with most programs unloaded but not with real-time status. Mean ± standard deviation:

| job | board, there and back | the computer's work | the link | the engine | computer alone (C), unloaded |
|---|---|---|---|---|---|
| filter observation | 2.111 ms ± 315 µs | 53.75 µs ± 15.4 µs | 1.974 ms ± 315 µs | 83.02 µs ± 0 | 65.14 µs ± 42.6 µs |
| Heston solve | 40.96 ms ± 45.9 µs | 182.9 µs ± 22.6 µs | 5.725 ms ± 50 µs | 35.052 ms ± 0 | 2.501 ms ± 105 µs |
| Bates solve | 105.9 ms ± 95.2 µs | 214.7 µs ± 37.5 µs | 5.656 ms ± 94.8 µs | 100.04 ms ± 0 | 12.28 ms ± 214 µs |
| rough Bergomi solve | 47.04 ms ± 471 µs | 12.35 ms ± 483 µs | 28.81 ms ± 180 µs | 5.8753 ms ± 0 | 19.37 ms ± 109 µs |
| LSV fine march | 98.91 ms ± 72.8 µs | 489.2 µs ± 45.9 µs | 4.879 ms ± 84.7 µs | 93.54 ms ± 0 | 12.07 ms ± 83.5 µs |
| LSV coarse march | 163.9 ms ± 341 µs | 785.6 µs ± 301 µs | 6.167 ms ± 82 µs | 156.93 ms ± 0 | 19.51 ms ± 181 µs |

- Unloaded, the computer wins every job once the round trip counts. Rough
  Bergomi's engine alone is faster (5.9 against 19.4 ms), but its link (28.8 ms,
  at 1 Mbaud) and the computer's work (12.4 ms) give the computer the upper hand in computation power.
- The board's round trip varies under 3 % (PDE, LSV), the
  computer alone 15 to 46 %. Its slowest run is then longer than the board's for
  Bates, rough Bergomi and the LSV marches, not for Heston or the filter.

The samples of every condition: `jitter_runs/`.

### The board alone

Computations on the board's 50 MHz RISC-V makes the words, and runs the engine and prices. 
It is timed by its cycle counter (`tools/jitter_alone.py`, `sw/timing.c`). 

| job | Computer Only | Computer and Board (round trip) | Board Alone | of it its processor's work | of it the engine |
|---|---|---|---|---|---|
| filter observation | 65.14 µs ± 42.6 µs | 2.111 ms ± 315 µs | 208.3 µs ± 1.77 µs | 125.2 µs | 83.10 µs |
| Heston solve | 2.501 ms ± 105 µs | 40.96 ms ± 45.9 µs | 36.70 ms ± 0.931 µs | 1.652 ms | 35.052 ms |
| Bates solve | 12.28 ms ± 214 µs | 105.9 ms ± 95.2 µs | 102.0 ms ± 1.49 µs | 1.955 ms | 100.04 ms |
| rough Bergomi solve | 19.37 ms ± 109 µs | 47.04 ms ± 471 µs | 1.487 s ± 0.367 µs | 1.481 s | 5.8753 ms |
| LSV fine march | 12.07 ms ± 83.5 µs | 98.91 ms ± 72.8 µs | 100.7 ms ± 1.94 µs | 7.170 ms | 93.495 ms |
| LSV coarse march | 19.51 ms ± 181 µs | 163.9 ms ± 341 µs | 168.6 ms ± 2.92 µs | 11.73 ms | 156.85 ms |

- Without the link a filter observation takes a tenth of the computer and
  board's time, Bates and Heston solves 4 % and 10 % less, LSV marches 2 to 3 % more (the processor writes every
  word each time), rough Bergomi 32 times as long (the kernel's exponentials
  refitted every solve, 1.02 s, and the quotes' implied vols: 12 ms on the
  computer).
- The computer alone is fastest for all six (its rough Bergomi column is the
  simulation only); the board alone is steadiest, 0.4 to 3 µs standard
  deviation.
- Results match the models run on cpu with bit-accuracy. Differences: the filter is the Heston processor
  build's 4 x 1024 particles (2 x 1024 in the other columns); the LSV computations use
  raw SVI smiles without correction pieces (a few thousand clock-cycles fewer).

**Computations on the Board vs Altenatives**

| model | computer and board: the Python strategy | computer and board: the board's program | board alone | of it the model's fits and prices |
|---|---|---|---|---|
| Heston | 129.5 s | 46.1 s | 377.8 s | 50.8 s |
| Bates | 2,135.2 s | 330.9 s | 649.6 s | 322.0 s |
| LSV | 192.0 s | 34.8 s | 403.0 s | 63.9 s |
| rough Bergomi | no such path | 16.6 s | 845.0 s | 543.2 s |

## Correctness: how the results are checked

Each engine against a bit-accurate integer model of itself, on the board and, to
every bit of the RTL, in simulation; the models against float64, the closed
forms, Monte Carlo and the market:

| what | against | result |
|---|---|---|
| the board, every build | the bit-accurate simulator: `host/board_check.py`, `rbergomi/host/board_check_rb.py`, `lsv/host/board_check_lsv.py` | every price, status word and clock count identical: Heston and Bates solves on both grids, 600 filter observations, both engines at once; 17 rough Bergomi solves; 33 LSV marches and 16 backward (American) ones |
| the RTL | the integer models: `tb/run_all.py`, `rbergomi/tb/run_all.py`, `lsv/tb/run_all.py` | bit for bit: every table word, the field after every segment, every particle and histogram word, every reply byte at the serial pins, the clock counters |
| the integer models | float64 | the PDE engine within 2e-6 in price, LSV within 2e-7; rough Bergomi against float64, an exact (Cholesky) simulation and Black-Scholes |
| the computer's C jobs (*Timing*) | the float64 models: `tools/cjobs.py` | within 1e-15 |

**More checks, most needing no reference** (23 November;
`tools/correctness.py pde-more`, `lsv-more`, `rb-more`):

| what | checked against | result |
|---|---|---|
| every engine's prices, computed twice | themselves at twice the time steps; the PDE engine's on its other grid | PDE: the two grids differ by about the worse one's error (1.5 vol points at one day, where it is 1.9); twice the steps moves the short grid's one-day prices by 0.35 and halves their error (0.63 to 0.29). LSV: at most 0.03 vol points. Rough Bergomi at H 0.01: 0.64 at the median, beyond the Monte Carlo noise for 236 of 255 quotes, so there the time step is the main error |

Each price at two resolutions: the gap is an error bar without a closed form. On
the PDE engine it tracks the closed form; on rough Bergomi at H 0.01 the time
step, not the paths, limits the accuracy.

## The four models on the same snapshots

`tools/scorecard.py` judges the four models without a reference: nothing is set
against the market, Black-Scholes or another model, and every metric is
computed the same way for every model, on the same snapshots and the same
strikes (every expiry from 0.5 to 400 days, ln(K/F) from -2 to 2):

1. **No arbitrage:** the model's own calls and puts checked for price bounds,
   strike order, butterflies, put-call parity and calendar; the worst violation
   and how many exceed 1e-6.
2. **Error bars:** every price computed again with every numerical setting
   doubled (time steps; for rough Bergomi its paths too); the gap.
3. **Speed:** seconds to fit the model and price the snapshot on the board.
4. **Implied distribution:** from the model's calls, the probability it puts
   below the lowest strike and above the highest, and how far its mean is from
   the forward (it must be the forward).

Prices, gaps and probabilities are in units of the forward.

**The 15-minute rounds** (27 November, 9:45 to 12:45 New York time): six US
stocks (AMC, F, INTC, PFE, SOFI, T), 74 snapshots of Alpaca's chains and 60 of
Cboe's, 134 in all; every model fitted and priced on the board.

| model | scored | worst arbitrage | violations over 1e-6 | error bar: largest; median snapshot | fit and price: median; slowest | P below the lowest strike, largest | P above the highest, largest | mean off the forward, largest |
|---|---|---|---|---|---|---|---|---|
| Heston | 134 of 134 | 1.3e-5 (price bounds) | 7,204 of 350,126 (2.1 %) | 2.1e-4; 3.5e-5 | 15 s; 27 s | 0.039 | 0.0033 | 1.0e-7 |
| Bates | 133 of 134 | 2.0e-5 (price bounds) | 5,982 of 347,916 (1.7 %) | 1.5e-3; 4.1e-5 | 833 s; 1,214 s | 0.051 | 0.0033 | 1.0e-7 |
| rough Bergomi | 134 of 134 | 5.7e-2 (put-call parity) | 246,397 of 350,126 (70 %) | 2.4e-2; 3.9e-3 | 184 s; 484 s | 0.16 | 0.0030 | 2.6e-2 |
| LSV | 129 of 134 | 3.3e-5 (put-call parity) | 40,875 of 283,692 (14 %) | 1.4e-3; 7.2e-6 | 14 s; 74 s | 0.050 | 0.0030 | 3.2e-6 |

- **Heston and LSV** are the fast ones, about 15 s a snapshot. **Heston and
  Bates** are the cleanest: about 2 % of their checks exceed 1e-6, the worst by
  1 to 2e-5 of the forward, and their means sit on the forward. Their calls and
  puts are tied by parity in the pricing, so parity cannot fail for them.
- **LSV**'s worst violation is as small (3.3e-5) but 14 % of its checks exceed
  1e-6, and in every snapshot its worst is put-call parity.
- **Bates** is as clean as Heston but about 55 times slower to fit (the jump
  parameters); one fit failed (AMC 10:45: its starting point had a mean jump
  outside the search box).
- **Rough Bergomi** is the noisiest: its calls and puts come from Monte Carlo
  paths (262,144, doubled to 524,288), so put-call parity holds only to the
  noise, and its error bars are a hundred times Heston's.
- **LSV** failures: five snapshots (four of them the 11:15 round), the engine
  saturating at every setting tried (300, 600 and 1,200 steps, and refitted in a
  narrower box); 53,492 puts worth the forward or more are left out, as the
  engine caps its prices just below the forward; four snapshots have no error
  bar, their run at doubled steps having saturated.
- Alpaca's and Cboe's snapshots give the same picture.

**The 5-minute rounds** (the same morning, every 5 minutes) are still running:
on the board for their timing, and on this computer's bit-accurate simulators,
which give the board's results bit for bit.

## Getting started on Ubuntu 24.04

    ./host/setup_ubuntu.sh --check     # what is installed, what is missing; changes nothing
    ./host/setup_ubuntu.sh             # Ubuntu's own packages, access to the serial port (asks for sudo)

**Without a board** (a bit-accurate simulator behind the same registers and
protocol; each tool says so on its first line):

    python3 host/selftest.py --quick   # the host software, about six minutes
    python3 host/risk.py --book host/data/sample_book.csv --chain host/data/deribit_btc_options_2026-10-11.csv
    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv --hours 6 \
                                --trades host/data/deribit_btc_option_trades_2026-10-11.csv
    python3 host/price.py --chain host/data/deribit_btc_options_2026-10-06_short.csv --model heston
    python3 host/live.py --plot replay.png        # replay a recorded morning through both engines
    python3 rbergomi/host/price_rb.py --chain host/data/deribit_btc_options_2026-10-06_short.csv   # rough Bergomi

The RTL tests also need `sudo apt install iverilog verilator`:

    python3 tb/run_all.py              # everything: 44 steps, about 27 minutes on two cores
    python3 tb/run_all.py --quick      # shorter schedules: about 15 minutes
    python3 rbergomi/tb/run_all.py     # the rough Bergomi engine: 35 steps, about eight minutes
    python3 -s lsv/tb/run_all.py       # the LSV engine: 42 steps, about an hour (needs Verilator too)

**With the board:**

1. Compile and program a bitstream (`quartus/`).
2. Connect the **UART-to-USB** socket (found automatically; `--port /dev/ttyUSB0`
   names it, `--port sim` forces the simulator).
3. Check the build, then use it:

       python3 host/board_check.py              # board against simulator, word for word; times the USB link
       python3 host/board_check.py --port tcp:hft-c5g.local   # ... through the ESP-01S, over Wi-Fi (SW0 up)
       python3 host/price.py                    # fetch the BTC chain now, calibrate, price every option
       python3 host/price.py --watch 60         # ... again every minute
       python3 host/price.py --target desk      # the model fitted to the desk's marks instead of Deribit's
       python3 host/price.py --clock none --no-otm --jumps one   # as first published: calendar time, calls by
                                                                 # parity, one jump law
       python3 host/live.py --venue deribit --save run1     # trades into the filter, a chain every two minutes;
                                                            # everything received and computed is kept in run1/

`board_check.py` is the acceptance test: every word and cycle counter must
match the simulator, and a difference is a build problem, never rounding. In the
PDE engine two more tools narrow it down (they found the one build problem so
far):

    python3 host/pde_probe.py           # the model's terms switched on one at a time: which one differs
    python3 host/pde_field_probe.py     # the whole 128 x 64 grid after one and two time steps: where it starts

`price.py` fetches the chain, calibrates and prices on the board, and prints and
writes to `prices.csv` the bid, ask, mark, the board's price, both implied vols
and the desk's marks of every option; `--target desk` fits the model to the
desk's marks, `--no-desk` leaves them out.

**Rough Bergomi:** program `rbergomi/quartus/output_files/rbergomi_c5g.sof`
(compile it in `rbergomi/quartus/` if missing); `--port
auto`, or `--port tcp:hft-c5g.local` over Wi-Fi:

    python3 rbergomi/host/board_check_rb.py --fit               # board against simulator, word for word, and a fit
    python3 rbergomi/host/price_rb.py --live BTC --port auto     # fetch the BTC chain now, calibrate, price
    python3 rbergomi/host/exotics_rb.py --live BTC --port auto   # then barriers, touches, lookbacks, Asians

One bitstream replaces another, and a `.sof` is lost at power off. With another
bitstream loaded, `board_check_rb.py` stops; the other rough Bergomi tools say
so and use the simulator.

**LSV:** program `lsv/quartus/output_files/lsv_c5g.sof` (compile it in
`lsv/quartus/` if missing); over Wi-Fi `--port
tcp:hft-c5g.local` instead of `--port auto`:

    python3 tools/spread.py -- python3 -s lsv/host/board_check_lsv.py --port auto   # board against the model
    python3 -s lsv/host/price_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto
    python3 -s lsv/host/price_lsv.py --chain host/data/deribit_eth_options_2026-10-11.csv --fit --port auto
    python3 -s lsv/host/price_lsv.py --live BTC --port auto      # the chain on Deribit now, fitted and priced
    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto \
        barrier --days 28 --lo 0.90 --strikes 1.0 --put --greeks   # a down-and-out put, its greeks
    lsv/host/lsvctl.sh start       # the desk service: BTC and ETH every 5 minutes, into ~/lsv_runs
    lsv/host/lsvctl.sh status      # and summary, log, stop

## Desk-ready marks

The computer fits an arbitrage-free volatility surface to the bid-ask spreads of
every chain (`host/hestonfpga/surface.py`), and `price.py` lists its marks beside the board's prices (the `desk`
columns of `prices.csv`); `live.py` fits it with every chain. The FPGA's models
can be fitted to it (`--target desk`) but are not made to reproduce it: that
would take a local volatility, which breaks the strike scaling that lets the
engine price every strike in one march.

## From marks to a desk

**Greeks** (`price.py`, per one BTC in USD, `hestonfpga/pricing.py`): the desk's
(Black's at the desk's vol, sticky strike: delta, gamma, vega per vol point,
theta per day), and the FPGA model's delta and gamma off the same solve's grid
(each strike also sampled a tenth of a standard deviation either side). `desk_delta_smile` combines
them, the desk's level with the model's smile dynamics (Black's delta plus vega
times the dσ/dF that matches the model's delta): the delta to hedge with when the
model is not the mark. Each mark gives its source (`desk_mark_source`: quoted,
between quotes, beyond them) and its trust (`desk_uncertainty_vol_pts`: the
half-spread if quoted, else what such marks missed by when their quotes were
hidden).

**A book** (`host/risk.py`, `hestonfpga/book.py`; a CSV of instrument, quantity
and optionally the price traded at): each position's mark and Greeks, by expiry
and in total; the P&L for moves of the forward and shifts of the vols, every
position revalued on the surface; `--explain` splits the P&L since an earlier
snapshot into its Greeks and a residual. Unlisted expiries are marked between the
listed ones and say so; `--prices` adds each position's delta with the FPGA
model's smile dynamics from a `price.py` table. The sample book on 11 October,
explained from 9 October:

    python3 host/risk.py --book host/data/sample_book.csv --chain host/data/deribit_btc_options_2026-10-11.csv \
                         --explain rbergomi/data/deribit_btc_options_2026-10-09.csv

`host/check_marks.py` sets a snapshot's desk and Deribit marks against the option
trades of the following hours, from Deribit's public archive; the 11 October
trades are saved in `host/data/`:

    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv --hours 6 \
                                --trades host/data/deribit_btc_option_trades_2026-10-11.csv

**What a desk would still miss:** the models do not reproduce the marks (their
dynamics enter only the desk's delta); the book is a file of vanillas, with no
trade capture, limits or exotics; and it all rests on five snapshots from one
week, none of a stressed market.

## Data

All free, no account needed; `python3 host/live.py --probe <venue>` prints what
a feed sends.

| source | what | note |
|---|---|---|
| Deribit, HTTPS `get_book_summary_by_currency` | the whole BTC or ETH option chain: bid, ask, mark, implied vol, the forward of each expiry | what `price.py` and the calibration use |
| Deribit, websocket `trades.BTC-PERPETUAL.100ms` | perpetual trades | batched every 100 ms; unbatched needs an account |
| Coinbase Exchange, websocket `matches` | every BTC-USD trade | the venue may drop messages under load |
| Kraken, websocket v2 `trade` | every BTC/USD trade | |
| Binance, websocket `btcusdt@trade` | the busiest of the four | not served to US addresses; `--ws-url` for binance.us |
| Nasdaq, `emi.nasdaq.com/ITCH/Nasdaq ITCH/` | full-day ITCH 5.0 files, 3.5-5.6 GB each | replay with `--itch FILE --symbol AAPL` |

Deribit's BTC and ETH options are European with a forward per expiry, as the
engines price. US stock options are American, their free quotes delayed; a
delayed index chain (Cboe publishes SPX) would need only a parser in
`host/hestonfpga/feeds.py`. `live.py --save DIR` records, in the background,
every trade, chain, filter output, price table and fitted parameter; `--trades`
and `--chain` replay it.

## Numbers

| | Heston build | Bates build | rough Bergomi build | LSV build | device |
|---|---|---|---|---|---|
| engines | PDE; filter 4 x 1024 | PDE with a 32-lane jump unit; filter 2 x 1024 with jumps | Monte Carlo, 6 lanes, 8 factors | LSV marches, forward and backward | |
| ALMs | 17 874 (61 %) | 17 987 (62 %) | 15 775 (54 %) | 26 424 (91 %) | 29 080 |
| registers | 26 124 (22 %) | 30 103 (26 %) | 17 938 (15 %) | 21 952 (19 %) | 116 320 |
| M10K blocks | 415 (93 %) | 425 (95 %) | 316 (71 %) | 442 (99 %) | 446 |
| block memory bits | 2 759 549 (60 %) | 2 885 612 (63 %) | 1 573 278 (34 %) | 2 827 699 (62 %) | 4 567 040 |
| DSP blocks | 141 (94 %) | 150 (100 %) | 126 (84 %) | 92 (61 %) | 150 |
| pins | 31 | 31 | 31 | 31 | 364 |
| PLLs | 0 | 0 | 0 | 0 | 12 |
| worst setup slack at 50 MHz | 7.28 ns | 6.74 ns | 5.28 ns | 1.59 ns | |
| worst hold slack | 0.054 ns | 0.018 ns | 0.081 ns | 0.077 ns | |
| Fmax, slow 85 C corner | 78.6 MHz | 75.4 MHz | 67.9 MHz | 54.3 MHz | |

Timing is met in all four corners for every build.

## What to expect from it

A complete, checkable implementation of non-trivial numerics in fixed-point
hardware with deterministic runtime. This board does not produce a raw latency speedup over a standard cpu run. 
At one grid point, particle or path-step per
element per clock at 50 MHz, one desktop core running compiled and compiled C is faster for
every job.

- For Heston and Bates a semi-analytic pricer on a PC calibrates faster; the PDE
  route buys generality, and Monte Carlo prices rough Bergomi (no closed form or
  PDE) and path-dependent options.
- The hardware buys determinism: a chain's solve takes the same cycle count, while the computer's slowest
  runs take 13 to 42 times the usual when its other cores are busy.

## Where things are

    model/      reference models: float64 (adi_float, bates_float, pf_float), bit-accurate integer
                (adi_fixed, builder_fixed, jump_fixed, engine_model, pf_fixed), closed forms, experiments
    rtl/        common/  pde/  pf/  top/      Verilog-2005; */gen/ is written by model/gen_rtl.py
    tb/         testbenches and their Python runners; run_all.py; check_project.py; yosys_estimate.py
    host/       setup_ubuntu.sh, price.py, live.py, calibrate.py, risk.py, check_marks.py, board_check.py,
                selftest.py, pde_probe.py, pde_field_probe.py, virtual_board.py, hestonfpga/ (library),
                data/ (saved chains and trades, a sample book)
    quartus/    project with two revisions, pins and constraints
    sw/         the board's own processor's programs: the strategy, timing.c
    esp01s/     the ESP-01S Wi-Fi module's firmware (ESP8266_RTOS_SDK), its flashing and its tests; the
                board's side of it is rtl/top/esp_link.v, in every bitstream
    tools/      spread.py: runs a long job with its busy threads moved from core to core
                jitter.py: the engines' timing stability, on the board and on the computer;
                cjobs.c, cjobs.py: its jobs in C; jitter_alone.py: the same jobs on the board alone
                board_live.py, board_listen.c: what the board's own program says, read as it says it
                correctness.py, correctness_plots.py: the figures of Correctness, their data from the board;
                correctness_more.py, correctness_plots_more.py: the further checks (pde-more, lsv-more, rb-more)
    jitter_runs/ the timing samples of tools/jitter.py, one JSON file per run
    rbergomi/   the rough Bergomi Monte Carlo engine, separate from the rest: model/, rtl/, tb/, host/,
                quartus/, data/
    lsv/        the LSV engine, separate from the rest: model/, rtl/, tb/, host/ (with the desk service:
                lsv_service.py, lsvctl.sh; paper.py), quartus/, data/
