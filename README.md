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

# Timing

## Timing data on a whole sample option chain

**Board alone:** the board's 50 MHz RISC-V makes the words, runs the engine and
prices, timed by its own cycle counter (`tools/jitter_alone.py`, `sw/timing.c`).
**Computer alone:** the same job in C on one i9-14900K core (`tools/cjobs.c`)
with most programs unloaded but not with real-time status. Mean ± standard
deviation:

| job | Computer Only | Board Alone | Other Computations on Board Processor | Engine Computations on Board |
|---|---|---|---|---|
| filter observation | 65.14 µs ± 42.6 µs | 208.3 µs ± 1.77 µs | 125.2 µs | 83.10 µs |
| Heston solve | 2.501 ms ± 105 µs | 36.70 ms ± 0.931 µs | 1.652 ms | 35.052 ms |
| Bates solve | 12.28 ms ± 214 µs | 102.0 ms ± 1.49 µs | 1.955 ms | 100.04 ms |
| rough Bergomi solve | 19.37 ms ± 109 µs | 1.487 s ± 0.367 µs | 1.481 s | 5.8753 ms |
| LSV fine march | 12.07 ms ± 83.5 µs | 100.7 ms ± 1.94 µs | 7.170 ms | 93.495 ms |
| LSV coarse march | 19.51 ms ± 181 µs | 168.6 ms ± 2.92 µs | 11.73 ms | 156.85 ms |

- The computer alone is fastest for all six. The board alone takes 3 times as
  long for a filter observation, 8 to 15 times for the PDE solves and the LSV
  marches, and 77 times for rough Bergomi, whose processor refits the kernel's
  exponentials every solve (1.02 s) and computes the quotes' implied vols. Its
  engine alone (5.9 ms) is 3 times faster than the computer (whose rough
  Bergomi column is the simulation only).
- The board alone is steadiest: 0.4 to 3 µs standard deviation, against 43 to
  214 µs on the computer.
- Results match the models run on cpu with bit-accuracy. Differences: the filter is the Heston processor
  build's 4 x 1024 particles (2 x 1024 on the computer); the LSV computations use
  raw SVI smiles without correction pieces (a few thousand clock-cycles fewer).

**A whole strategy cycle on the board alone** (25 November): six stocks (SOFI,
F, AMC, INTC, PFE, T), from their recorded chains to the orders, fed in the
ESP-01S's place so every model sees the same inputs, one run each. Each step is
timed by the board's own clock; the whole cycle is from the program's start to
the cycle's end.

| model | whole cycle | model's fits and prices | solves | per solve | forwards and dividends | American quotes to European | desk surfaces | reading the chains, choosing the orders |
|---|---|---|---|---|---|---|---|---|
| Heston | 386.4 s | 51.2 s | 454 | 113 ms | 78.4 s | 90.6 s | 142.1 s | 24.1 s |
| Bates | 659.5 s | 323.8 s | 1,589 | 204 ms | 78.7 s | 91.0 s | 142.0 s | 24.0 s |
| LSV | 401.2 s | 62.4 s | 286 | 218 ms | 76.2 s | 87.1 s | 142.3 s | 33.2 s |
| rough Bergomi | 843.9 s | 542.4 s | 232 | 2.34 s | 62.8 s | 72.5 s | 144.2 s | 22.0 s |

The model's fits by stock (seconds, solves), with the quotes fitted:

| stock | quotes fitted (Heston and Bates / LSV / rough Bergomi) | Heston | Bates | LSV | rough Bergomi | forwards, equivalents and surface (Heston run) |
|---|---|---|---|---|---|---|
| SOFI | 209 / 268 / 268 | 11.7 s, 94 | 63.2 s, 294 | 13.7 s, 61 | 112.6 s, 34 | 58.5 s |
| F | 93 / 136 / 136 | 5.5 s, 56 | 50.0 s, 252 | 6.4 s, 30 | 97.6 s, 46 | 45.5 s |
| AMC | 73 / 95 / 95 | 8.3 s, 93 | 52.1 s, 296 | 10.3 s, 67 | 103.8 s, 56 | 33.1 s |
| INTC | 247 / 382 / 191 | 11.3 s, 75 | 65.7 s, 274 | 15.7 s, 62 | 74.0 s, 31 | 65.4 s |
| PFE | 119 / 170 / 170 | 5.1 s, 42 | 37.6 s, 178 | 8.4 s, 36 | 87.0 s, 36 | 56.9 s |
| T | 101 / 177 / 177 | 9.4 s, 94 | 55.3 s, 295 | 7.9 s, 30 | 67.4 s, 29 | 51.7 s |

- A fit is a search: it tries parameters, solves the whole chain, compares
  with the quotes and tries again, 29 to 296 solves per stock. Bates searches
  the jumps' parameters too, so it takes about three and a half times as many solves as
  Heston, each nearly twice as long.
- A solve here takes longer than in the timing table above: the real chains
  have 73 to 382 quotes against the sample's 55. Rough Bergomi's 2.34 s per
  solve is mostly the processor refitting the kernel's exponentials (about
  1 s) and computing the quotes' implied vols; its engine takes milliseconds.
- Forwards and dividends, American quotes to European, and the desk surfaces
  are the same work for every model, 280 to 312 s of each cycle. They run on
  the processor: the program is built for `rv32im`, which has no
  floating-point instructions, so every floating-point operation is a call
  that hands the numbers to the FPGA's floating-point unit (`sw/fpu.c`), and
  exp, log and sqrt are built from those calls, all at 50 MHz.
- Reading the chains is mostly the 19 to 21 s before INTC, whose chain is the
  largest (1,280 quotes more than the board holds); choosing the orders takes
  under a second.


### Reference-Free Verification (tools/correctness.py pde-more`, `lsv-more`, `rb-more`):

`tools/scorecard.py` judges the four models without a reference: nothing is compared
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
   the forward.

Prices, gaps and probabilities are in units of the forward.

**The 15-minute rounds**): six US
stocks (AMC, F, INTC, PFE, SOFI, T), 74 snapshots of Alpaca's chains and 60 of
Cboe's, 134 in all; every model fitted and priced on the board.

| model | scored | worst arbitrage | violations over 1e-6 | error bar: largest; median sample | fit and price: median; slowest | P below the lowest strike, largest | P above the highest, largest | mean off the forward, largest |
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

The results (*Reference-Free Verification*) use US stock options alone: six
names (AMC, F, INTC, PFE, SOFI, T), recorded on 27 November 2026 every 15
minutes from 9:45 to 12:45 New York time, from two sources, by
`python3 -s tools/scorecard.py record`:

| source | what | note |
|---|---|---|
| Alpaca, `data.alpaca.markets` (its free indicative feed) | each name's option chain (bid, ask), the stock's price, its dividends | needs a free paper account's API key (`ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`) |
| Cboe, delayed quotes (`www-api.cboe.com/delayed_quote/api/v2/options/<SYMBOL>`) | each name's whole option chain | 15 minutes old, so each round is taken 15 minutes after the moment it shows; read through Cboe's quotes page in headless Chrome (`tools/cboe_pages.py`), as Cboe refuses requests made without a browser |
| US Treasury, the daily yield curve (CSV) | the risk-free rates | |

US stock options are American and the engines price European options, so each
chain is turned into its European equivalents (the carry the options imply,
Alpaca's dividends, the Treasury's curve: `lsv/host/lsvfpga/equity_marks.py`)
and saved as one snapshot file, with the raw chain beside it. Every model is
fitted and priced on the very same files: 74 of Alpaca's snapshots and 60 of
Cboe's (a Cboe chain that still showed the moment of the name's last one was not
saved again).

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
