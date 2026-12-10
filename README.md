# Heston, Bates, rough Bergomi and LSV options pricing and volatility calculations on the Cyclone V GX

Four engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7),
the Ubuntu computer's software that drives them with live market data, and
firmware for the ESP-01S Wi-Fi module that can replace the USB data cable:

- **PDE engine:** a whole option chain, every strike and expiry in one solve
  under Heston or Bates (Heston plus jumps).
- **Particle filter:** the spot variance from the trade stream, one trade at a
  time, with or without jumps.
- **Rough Bergomi Monte Carlo:** six lanes, one path-step per clock each. One
  solve prices every strike and expiry, and barriers, touches, lookbacks, Asian
  and forward-start options.
- **Local Stochastic Volatility (LSV):** Heston's variance times a leverage
  function that reprices the desk's marks. A forward pass of the (x, v) density
  prices every strike and expiry; a second one gives spot greeks and barrier
  options (knock-outs, knock-ins, touches; continuous or daily fixings); a
  backward process prices American options (US stocks and ETFs, from Alpaca's or
  Cboe's option chains, with dividends).

## Wiring

The computer fetches the market data, fits the models and sends the engines
their work; the board solves and sends the results back. The link is USB, or an
ESP-01S Wi-Fi module on the 40-pin header (JP9).

    internet --> Wi-Fi router --> Ubuntu computer <--USB--> C5G board
                                  (fetches the data,        (its engines
                                   fits the models)          run the models)

    internet --> Wi-Fi router --> Ubuntu computer <--Wi-Fi--> ESP-01S (gpio pins & UART) <--> C5G board

- SW0 chooses the link: down USB (1 Mbaud; the LSV build 2 Mbaud), up the
  ESP-01S (1 Mbaud). Over Wi-Fi every tool takes `--port tcp:hft-c5g.local`.
- The board cannot be plugged into a router: both its USB sockets plug into a
  computer, it has no Ethernet jack, and the data feeds are encrypted.
- `host/live.py` sends each trade to the filter and has the answer before it
  reads the next. A second thread fetches chains, fits and prices, in pieces of
  at most 512 bytes on the link (about 5 ms); a third writes the files.

# Timing

## Timing data on a sample option chain (single solve)

**Computer and board:** the computer makes the words, sends them over USB and
reads the results (`tools/jitter.py`); the engine is timed by its own cycle
counter. **Computer alone:** the same job in C on one i9-14900K core
(`tools/cjobs.c`) with most programs unloaded but not with real-time status.
Mean ± standard deviation:

| job | Computer Only | Computer and Board (round trip) | Computations on Computer | USB Link | Engine Computations on Board |
|---|---|---|---|---|---|
| filter observation | 65.14 µs ± 42.6 µs | 2.111 ms ± 315 µs | 53.75 µs ± 15.4 µs | 1.974 ms ± 315 µs | 83.02 µs ± 0 |
| Heston solve | 2.501 ms ± 105 µs | 40.96 ms ± 45.9 µs | 182.9 µs ± 22.6 µs | 5.725 ms ± 50 µs | 35.052 ms ± 0 |
| Bates solve | 12.28 ms ± 214 µs | 105.9 ms ± 95.2 µs | 214.7 µs ± 37.5 µs | 5.656 ms ± 94.8 µs | 100.04 ms ± 0 |
| rough Bergomi solve | 19.37 ms ± 109 µs | 47.04 ms ± 471 µs | 12.35 ms ± 483 µs | 28.81 ms ± 180 µs | 5.8753 ms ± 0 |
| LSV fine process | 12.07 ms ± 83.5 µs | 98.91 ms ± 72.8 µs | 489.2 µs ± 45.9 µs | 4.879 ms ± 84.7 µs | 93.54 ms ± 0 |
| LSV coarse process | 19.51 ms ± 181 µs | 163.9 ms ± 341 µs | 785.6 µs ± 301 µs | 6.167 ms ± 82 µs | 156.93 ms ± 0 |

- The engine took the same number of clock cycles in every one of 6,310 runs,
  with other parameters and with the computer busy.
- Rough Bergomi's engine alone is faster than the computer (5.9 ms against
  19.4), but its link (28.8 ms at 1 Mbaud) and the computer's part (12.4 ms)
  make the whole slower.
- With every core of the computer busy, the round trip varies by under 3 %
  (Heston, Bates, LSV), the computer alone by 15 to 46 %.
- Over Wi-Fi a filter observation takes 8.5 ms at the median, 34 ms at the 99th
  percentile; over USB 2.0 and 3.0 ms.

Medians, slowest runs and every condition: [docs/timing.md](docs/timing.md).

## From market data to results, computer and board

| job | time |
|---|---|
| a trade, from Deribit to the computer | tens of ms (its free feed sends every 100 ms) |
| a trade, to the filter and back, live, with chains fitted in the background | 2.3 ms median, 7.5 ms longest |
| the desk's marks of a chain, on the computer alone | 0.7 to 2.3 s |
| Bates, a jump law per interval: a chain fitted, its 882 options priced | 19 min |
| Bates, one jump law, live: the first fit; the next, starting from it | 223 s; 28 s |
| rough Bergomi: barriers, touches, lookbacks, Asian and forward-start options on a chain's fit (56 solves) | 17.6 s |
| LSV: a chain priced; live, fetched and fitted too | 0.7 s; 8 s (11 s over Wi-Fi) |
| LSV: a chain's greeks, under three smile dynamics | 3 s |
| LSV: a barrier option; its greeks; its vega per expiry | 3 s; 8 to 15 s; 24 to 44 s |
| LSV: an American option | 0.4 s |

Fits on the board to three BTC chains of October 2026: rms / worst error in vol
points (quotes inside the bid-ask spread). Parameters, solves and time are the
live chain's, 9 October:

| model | parameters | solves | time | 9 October, live: 255 quotes, 1 to 350 days | 6 October: 55 quotes, 0.8 to 17 days | 4 October: 44 quotes, 2 to 173 days |
|---|---|---|---|---|---|---|
| Heston | 5 | 66 | 4.0 s | 2.06 / 7.68 (68) | 1.86 / 5.24 (26) | 1.55 / 5.22 (8) |
| Heston, fitted clock | 15 | 150 | 18 s | 1.34 / 7.97 (82) | 1.00 / 3.10 (33) | 1.38 / 4.65 (16) |
| Bates | 8 | 211 | 59.6 s | 1.62 / 6.10 (75) | 0.76 / 2.05 (43) | 0.93 / 4.18 (22) |
| Bates, fitted clock | 18 | 376 | 198 s | 0.75 / 3.72 (148) | 0.51 / 1.57 (50) | 0.63 / 2.55 (24) |
| Bates, fitted clock, a jump law per interval | 48 | 1,976 | 15 min | **0.42 / 2.27 (221)** | **0.26 / 0.87 (54)** | **0.07 / 0.19 (44)** |
| rough Bergomi | 14 | 99 | 26 s | 1.23 / 8.19 (76) | 0.83 / 2.41 (39) | 1.13 / 2.82 (14) |
| rough Bergomi, cutoff and jumps | 18 | 354 | 288 s | 0.57 / 2.34 (185) | 0.54 / 1.56 (48) | 0.32 / 1.12 (41) |

- **Fitted clock:** each interval between expiries runs at its own speed, as
  weekends are quieter.
- **A jump law per interval:** 36 parameters for 4 October's 44 quotes, which it
  nearly interpolates. On 122 live quotes left out of the fit, 0.38 vol points
  rms.
- **Rough Bergomi:** 262,144 paths a solve.
- **LSV** reprices the desk's marks instead: within 0.021 to 0.027 vol points
  rms; 407 of 408, 396 of 400 and 349 of 349 two-sided quotes inside the spread
  (BTC 9 and 11 October, ETH 11 October).
- **On later data,** a fit up to 18 hours old is up to 0.7 (Heston) and 1.1
  (Bates) vol points rms worse than a new one.
- **Delta hedging** over 5 minutes (93 recorded cycles): Black-Scholes leaves
  1.58 % of the P&L variance, LSV 1.63 to 2.61 %.

### Reference-Free Verification (`tools/correctness.py pde-more`, `lsv-more`, `rb-more`):

Each engine's prices on the board (23 November), checked against themselves and
what their own model fixes:

| check | PDE (Heston, Bates) | LSV | rough Bergomi |
|---|---|---|---|
| **No arbitrage:** price bounds, strike order, butterflies, calendar | no violation in 866 BTC and 720 ETH prices, put-call parity included | none in 433 BTC and 360 ETH prices | none in 255 BTC prices |
| **Error bars:** every price again with the time steps doubled; the gap in vol points | at most 0.35 at one day, 0.15 from two days | at most 0.03 | 0.64 at the median (H 0.01) |
| **Implied distribution:** its mean off the forward | | at most 8.4e-7 | at most 2.3 standard errors |
| its variance off the model's | 0.06 to 0.64 % above | within 0.05 % of the desk surface's | within 0.2 % at vol of vol 1.0, 1.2 % short at 1.9 |

- **PDE:** the same prices from a mirrored solve (put-call symmetry) agree
  within 0.04 vol points to a month out, 0.37 at most; vega agrees with two
  solves within 0.1 %.
- **LSV's American prices** (168 SPY options, four carries): no early-exercise
  premium below -4e-11 of the forward, and at most 0.07 basis points where it
  must be zero.
- **Rough Bergomi:** at H 0.01 the time steps, not the paths, are its main
  error. The noise falls with the paths to the power -0.545 (-0.5 expected), the
  skew with the expiry to -0.44, -0.40 and -0.20 (-0.45, -0.40 and -0.20
  expected for H 0.05, 0.1 and 0.3).
- **The particle filter fails:** on 4 October's one-minute bars its forecasts
  are not calibrated (p < 0.01). Its arithmetic is the simulator's, bit for bit,
  so the fault is most likely its model's: no jumps, and a volatility that moves
  too slowly.

### Verification against references

- **The board**, every build: every price, status word and cycle count the same
  as the bit-accurate simulator's ([PDE and filter](docs/board_report.txt),
  [rough Bergomi](rbergomi/docs/board_report.txt),
  [LSV](lsv/docs/board_report.txt)).
- **The Verilog:** bit for bit the integer models, down to every byte on the
  serial pins ([test report](docs/test_report.txt)).
- **The integer models** against float64: prices within 2e-6 (PDE) and 2e-7
  (LSV), the filter's hourly means within 4 %.
- **The PDE engine** against the closed form: prices in *Numbers*; delta within
  0.0005; gamma within 0.1 % at the median, 2.7 % at worst.
- **LSV's barrier options** against a Monte Carlo of the same model, 400 time
  steps: knock-outs within 0.0002 of the forward, no-touch probabilities within
  0.0033.

The checks as figures: [docs/correctness](docs/correctness).

## Build and run

Parts: Terasic C5G, two USB cables (USB-Blaster, UART). For Wi-Fi: ESP-01S, 5 ×
1 kΩ, jumper wires and a breadboard.

Ubuntu 24.04; Quartus Prime Lite 24.1 with Cyclone V support, on the PATH. Once:

    ./host/setup_ubuntu.sh --blaster          # Python packages, the USB ports

Build and load (a `.sof` is lost at power-off):

    (cd <dir> && quartus_sh --flow compile <project> -c <revision>)   # <dir>/output_files/<revision>.sof
    quartus_pgm -c 1 -m jtag -o "p;<dir>/output_files/<revision>.sof"

| build | `<dir>` | `<project>` | `<revision>` |
|---|---|---|---|
| Heston, the larger filter | `quartus` | `heston_c5g` | `heston_c5g` |
| Bates and Heston, the filter with jumps | `quartus` | `heston_c5g` | `bates_c5g` |
| rough Bergomi | `rbergomi/quartus` | `rbergomi_c5g` | `rbergomi_c5g` |
| LSV | `lsv/quartus` | `lsv_c5g` | `lsv_c5g` |

Run, each on its build (each `board_check` compares the board with the
simulator, word for word):

    # Heston, Bates
    python3 host/board_check.py
    python3 host/price.py                                # the BTC chain now: fitted, priced, into prices.csv
    python3 host/live.py --venue deribit --save run1     # trades into the filter, a chain every 2 minutes

    # rough Bergomi
    python3 rbergomi/host/board_check_rb.py
    python3 rbergomi/host/price_rb.py --live BTC --port auto
    python3 rbergomi/host/exotics_rb.py --live BTC --port auto     # barriers, touches, lookbacks, Asians

    # LSV
    python3 tools/spread.py -- python3 -s lsv/host/board_check_lsv.py --port auto
    python3 -s lsv/host/price_lsv.py --live BTC --port auto
    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto \
        barrier --days 28 --lo 0.90 --strikes 1.0 --put --greeks   # a down-and-out put
    lsv/host/lsvctl.sh start                             # BTC and ETH every 5 minutes, into ~/lsv_runs
    lsv/host/lsvctl.sh status                            # also summary, log, stop

- Without a board: `--port sim`, the bit-accurate simulator (slower).
- `price.py --watch 60` prices again every minute; `--target desk` fits the
  desk's marks instead of Deribit's.
- If `board_check.py` finds a difference, `host/pde_probe.py` and
  `host/pde_field_probe.py` show where it starts.
- `lsv/host/paper.py` trades on paper: Deribit's options, simulated, and stock
  options in Alpaca's paper account. `lsv/host/strategy.py` sells stock options,
  every loss capped, simulated or in that account.

The Wi-Fi module, wired with the board off: an ESP-01S on JP9, the board's
40-pin header, its five signals each through 1 kΩ:

| ESP-01S | IO0 | TX | IO2 | RX | RST | 3V3 and EN | GND |
|---|---|---|---|---|---|---|---|
| JP9 pin | 1 | 2 | 3 | 22 | 23 | 29 (3.3 V; pin 11 is 5 V and destroys it) | 30 |

On the breadboard, each resistor across the middle channel:

    ESP-01S           breadboard               JP9 pin
    IO0  -------  row --[1 kΩ]-- row  -------  1
    TX   -------  row --[1 kΩ]-- row  -------  2
    IO2  -------  row --[1 kΩ]-- row  -------  3
    RX   -------  row --[1 kΩ]-- row  -------  22
    RST  -------  row --[1 kΩ]-- row  -------  23
    3V3  -------  + rail  -------------------  29 (3.3 V; never 11)
    EN   -------  + rail
                  |
           [100 to 470 µF]   if you have one;
                  |          the leg by its stripe in the - rail
    GND  -------  - rail  -------------------  30

Its firmware, once:

    sudo apt install build-essential git curl cmake ninja-build
    sudo snap install astral-uv --classic     # the module SDK's Python 3.8
    bash esp01s/scripts/setup_esp8266.sh      # the module's SDK and compiler
    esp01s/scripts/build.sh
    esp01s/scripts/flash.py --ssid <Wi-Fi>    # over USB: SW1 up, then down

The network must be 2.4 GHz, WPA/WPA2 or open; the script asks for its password.
Then SW0 up. The module's status page: `http://hft-c5g.local/`.

RTL tests (`sudo apt install iverilog verilator`):

    python3 tb/run_all.py; python3 rbergomi/tb/run_all.py; python3 -s lsv/tb/run_all.py

The tables:

    python3 tools/jitter.py --report jitter_runs --markdown timing.md   # Timing, from the saved samples
    python3 tools/jitter.py                                             # new samples, on the board and the computer
    python3 host/calibrate.py --model both --csv <chain>                # the fits (plain: --clock none --no-otm --jumps one)
    python3 rbergomi/host/price_rb.py --chain <chain> --port auto       # rough Bergomi's (plain: --plain)
    python3 -s tools/correctness.py pde-more                            # Reference-Free Verification (lsv-more, rb-more)
    python3 host/check_marks.py --chain <chain> --hours 6               # the desk's marks against later trades

FPGA tables: each build's `output_files/<revision>.fit.summary` and
`.sta.summary`.

## Desk marks

The computer marks every chain itself:

- `host/hestonfpga/surface.py` fits an arbitrage-free volatility surface to
  each chain's bid-ask spreads; `price.py` lists its marks and greeks beside the
  board's prices.
- `host/risk.py` marks a book (a CSV of positions) and explains its P&L by
  greek.
- `host/check_marks.py` checks the marks against the following hours' trades:
  the desk's was closer than Deribit's for 205 of 408 (BTC 9 October), 111 of
  229 (BTC 11 October) and 47 of 97 (ETH 11 October).
- Limits: vanillas only, five snapshots from one week.

Out-of-the-money quotes, expiries from half a day; *hidden* is every fourth
strike left out in turn and marked by a surface fitted to the rest:

| chain | quotes | inside the spread: desk / Deribit's mark | rms from the mid, vol points: desk / Deribit's mark | hidden quotes inside: desk | fit |
|---|---|---|---|---|---|
| 4 October | 45 | 45 / 45 | 0.06 / 0.12 | | 0.7 s |
| 6 October | 57 | 57 / 56 | 0.31 / 0.32 | | 1.0 s |
| 9 October, live | 408 | 408 / 399 | 0.22 / 0.29 | 392 | 2.3 s |
| 11 October, BTC | 400 | 398 / 392 | 0.25 / 0.28 | 381 | 1.4 s |
| 11 October, ETH | 349 | 349 / 346 | 0.24 / 0.32 | 347 | 1.0 s |

## Data

The results use Deribit's BTC and ETH options (European, a forward per expiry)
and one SPY chain from Cboe, saved in `host/data/` and `rbergomi/data/`. The
sources:

| source | what | note |
|---|---|---|
| Deribit, HTTPS `get_book_summary_by_currency` | the whole BTC or ETH option chain: bid, ask, mark, implied vol, each expiry's forward | no account |
| Deribit, websocket `trades.BTC-PERPETUAL.100ms` | perpetual trades, for the filter | sent every 100 ms |
| Coinbase `matches`, Kraken `trade`, Binance `btcusdt@trade`, websockets | BTC trades, for the filter | tested against local servers only; Binance does not serve US addresses |
| Nasdaq, `emi.nasdaq.com/ITCH/Nasdaq ITCH/` | full-day ITCH 5.0 files, 3.5 to 5.6 GB | `live.py --itch FILE --symbol AAPL`; tested only on files of its own encoder |
| Alpaca, `data.alpaca.markets` (its free indicative feed) | US stock option chains, stock prices, dividends | needs a free paper account's API key |
| Cboe, delayed quotes | US stock option chains | 15 minutes old; may refuse requests made without a browser (ours since 23 November) |
| US Treasury, the daily yield curve (CSV) | the risk-free rates | |

Alpaca's key goes in `~/.config/lsv/alpaca.env`, `chmod 600`:

    ALPACA_KEY_ID=<key ID>
    ALPACA_SECRET_KEY=<secret key>

## Numbers

**Accuracy of the PDE engine** against the closed form, vol points, the worst
over strikes to two standard deviations. It has two grids: short when the first
expiry is under ten days away, wide otherwise:

| worst case, vol points | 12 h | 1 d | 2 d | 7 d | 30 d | 6 m | 1 y |
|---|---|---|---|---|---|---|---|
| short grid, chain of 3 h to 7 d | 0.2 | 0.1 | 0.1 | 0.1 | | | |
| short grid, chain of 1 d to 1 y | | 0.7 | 0.2 | 0.2 | 0.1 | 0.3 | 0.3 |
| wide grid, chain of 1 d to 1 y | | 2.4 | 1.4 | 0.7 | 0.1 | 0.2 | 0.1 |

Calls above the forward come from a second, mirrored solve, for twice the engine
time: 2.5 standard deviations up and a year out, 0.10 vol points off instead of
4.2.

**What each build uses of the FPGA** (Quartus Prime Lite 24.1, compiled 22
November):

| | Heston build | Bates build | rough Bergomi build | LSV build | device |
|---|---|---|---|---|---|
| engines | PDE; filter 4 x 1024 | PDE with a 32-lane jump unit; filter 2 x 1024 with jumps | Monte Carlo, 6 lanes, 8 factors | LSV processes, forward and backward | |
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

## Where things are

    model/      reference models: float64 (adi_float, bates_float, pf_float), bit-accurate integer
                (adi_fixed, builder_fixed, jump_fixed, engine_model, pf_fixed), closed forms, experiments
    rtl/        common/  pde/  pf/  top/      Verilog-2005; */gen/ is written by model/gen_rtl.py
    tb/         testbenches and their Python runners; run_all.py; check_project.py; yosys_estimate.py
    host/       setup_ubuntu.sh, price.py, live.py, calibrate.py, risk.py, check_marks.py, board_check.py,
                selftest.py, pde_probe.py, pde_field_probe.py, virtual_board.py, hestonfpga/ (library),
                data/ (saved chains and trades, a sample book)
    quartus/    the Heston and Bates project: two revisions, pins and constraints
    esp01s/     the ESP-01S Wi-Fi module's firmware (ESP8266_RTOS_SDK), its flashing and its tests; the
                board's side of it is rtl/top/esp_link.v, in every bitstream
    tools/      spread.py: runs a long job with its busy threads moved from core to core
                jitter.py: the engines' timing stability, on the board and on the computer;
                cjobs.c, cjobs.py: its jobs in C
                correctness.py, correctness_plots.py: the checks' figures, their data from the board;
                correctness_more.py, correctness_plots_more.py: the further checks (pde-more, lsv-more, rb-more)
    docs/       design.md: how everything works; timing.md; the test and board reports; correctness/
    jitter_runs/ the timing samples of tools/jitter.py, one JSON file per run
    rbergomi/   the rough Bergomi Monte Carlo engine, separate from the rest: model/, rtl/, tb/, host/,
                quartus/, docs/, data/
    lsv/        the LSV engine, separate from the rest: model/, rtl/, tb/, host/ (with the desk service:
                lsv_service.py, lsvctl.sh; paper.py, strategy.py), quartus/, docs/, data/
    nexys/      VGA status screens for a Nexys A7-100T
    Quant_toolbox/ the Finance GUI (below)

# Finance GUI (`Quant_toolbox`)

## Introduction

A set of desktop finance tools in Python (PySide6 windows, matplotlib plots),
several of which can hand their calculations to an FPGA (a Zynq 7Z020, not the
C5G).

## Structure

| file or folder | what it is |
|---|---|
| `finance_gui.py` | the main window, which opens the others |
| `trading_gui.py` | trading algorithms window (work in progress) |
| `option_gui.py`, `montecarlo.py`, `black_Scholes.py` | options pricing: Monte Carlo and Black-Scholes |
| `live_quote_gui.py` | live quotes window |
| `mm_gui.py`, `mm/`, `mm_run/` | market-maker window and its files |
| `fpga_link.py`, `fpga_quote_vio.py`, `fpga_quote.py` | the board links (Vivado VIO; UART at 921600 baud or UDP) |
| `*.bit`, `*.ltx` | bitstreams and debug-probe files for the VIO builds (`pricer_top`, `quote_vio_top`, `mm_vio_top`) |
| `arm/`, `hw/` | ARM program and hardware files |

## Dependencies

    cd Quant_toolbox
    python3 -m venv .venv
    source .venv/bin/activate
    pip install PySide6 matplotlib numpy scipy pandas alpaca-py pyserial
    python finance_gui.py

Alpaca's market data needs a free paper-trading account's API key, as
environment variables (these names differ from `alpaca.env`'s):

    export ALPACA_API_KEY=<key ID>
    export ALPACA_SECRET_KEY=<secret key>

The FPGA needs Vivado on the PATH (or `VIVADO_BIN`) and the board's JTAG cable;
`FPGA_BACKEND=emulate` runs the options pricer without a board.
