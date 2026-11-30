# Heston, Bates, rough Bergomi and LSV on a Cyclone V GX: option pricing and a volatility filter

Four engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7), and
the software for an Ubuntu computer that feeds them market data (on this branch
the board can also fetch its own: *How it is wired*):

- **PDE engine:** a whole option chain, every strike and expiry, in one solve,
  under Heston or Bates (Heston plus jumps). The computer calibrates by asking
  for solves.
- **Particle filter:** the spot variance from the trade stream, one trade at a
  time, with or without jumps.
- **Rough Bergomi Monte Carlo** (`rbergomi/`, with its own model, RTL, tests,
  software, bitstream and README): six lanes, one path-step per clock each. One
  solve prices every strike and expiry, and barriers, touches, lookbacks, Asian
  and forward-start options.
- **LSV** (`lsv/`, likewise): Heston's variance times a leverage function that
  reprices the desk's marks. A forward march of the (x, v) density prices every
  strike and expiry; a second one gives spot greeks and barrier options
  (knock-outs, knock-ins, touches; continuous or daily fixings); a backward march
  prices American options (US stocks and ETFs, from Alpaca's or Cboe's chains,
  with dividends).

The PDE engine and the filter share a bitstream in two variants; rough Bergomi
and LSV have one each. The board runs one at a time, all on the same serial
protocol. Beside the engines the computer fits a desk's marks: an
arbitrage-free volatility surface fitted to the bid-ask spreads. The models are
the dynamics; the surface is what a desk would book vanillas at.

## How it is wired

**The board alone** (this branch, [docs/all_on_board.md](docs/all_on_board.md)):
an ESP-01S Wi-Fi module on the 40-pin header (JP9) fetches, over HTTPS, Alpaca's
clock, the six stocks' prices, daily bars, dividends, option chains and open
interest, and the Treasury's curve. A 50 MHz RISC-V with a floating-point unit
in the FPGA runs the whole strategy. The computer loads its program, then only
records its orders and reports.

    internet --> Wi-Fi router --> ESP-01S --UART--> C5G board ---USB---> Ubuntu computer
                                  (fetches the       (its processor runs   (reads the orders
                                   data: HTTPS)       the strategy, the     and reports, and
                                                      engine the model)     writes them down)

- Records go into two ring buffers (orders and fills; the rest) that the
  computer's reader (`tools/board_listen.c`) reads about 1,000 times a second:
  the board never waits, and the reader knows what it missed.
- The module never sends more than the processor has room for
  (`esp01s/main/credit.c`, `sw/plat_board.c`). After a restart of either, the
  round in progress is dropped and the next comes whole.
- As the fetcher the module has no `hft-c5g.local` name (its status page is at
  its address, `esp01s/README.md`); the processor's bitstreams (`*_soc_c5g.sof`)
  ignore SW0.
- After a power cut the board loads the LSV build without the processor from
  its flash (`lsv/README.md`); the computer reloads the processor's bitstream and
  program over USB.

**The computer as the board's network card:** it reads the feeds, fits,
calibrates and prices, and sends the engines their work over USB.

    internet --> modem --> Ubuntu computer --USB--> C5G board
                           (network card           (runs the models)
                            for the board)   <--USB-- results

The board cannot take a modem or router directly: its two USB sockets
(USB-Blaster, FT232R serial bridge) plug *into* a computer, it has no Ethernet
jack, and every free feed is encrypted (HTTPS, secure websockets), which needs a
processor with a TLS library. A modem's USB port is the same kind (square,
Type-B) or for storage and printers (flat, Type-A); a square one plugs into the
computer as a network card.

**Wi-Fi, the module as the link** (its settings choose: `esp01s/scripts/flash.py`
without `--fetch`; SW0 up): the module carries the USB bytes, and every tool
reaches the board with `--port tcp:hft-c5g.local` (`esp01s/README.md`).

    internet --> modem --> a computer on --Wi-Fi--> ESP-01S --UART--> C5G board
                           your network

The computer's software (`host/live.py`) runs a synchronous fast path (trade,
observation, filter, answer, before the next trade), a background thread for
chains, surfaces, calibration and pricing (sharing the link in pieces of at most
512 bytes, about 5 ms at 1 Mbaud, never while the PDE engine works), and a third
thread that queues everything for disk.

## Status

- **Every bitstream over Wi-Fi** (`esp01s/`, 22 November; the `hft_fpga`
  repository's module firmware, the ESP-01S on JP9, SW0 up): each build's board
  check agrees with its simulator word for word through the module
  (`board_check.py` and `pde_field_probe.py` on the Bates build,
  `board_check_rb.py`, and `board_check_lsv.py` through the LSV build's converter
  between the module's 1 Mbaud and its 2 Mbaud), and `esp01s/test/link_check.py`
  (flow control under a forced stall, one client at a time, no byte lost) passes
  with all three. With SW0 down every board check passes over USB as before.
- **Every build on the board against its bit-accurate simulator, and the RTL in
  simulation:** *Correctness*, below.
- **The four models on the same snapshots** (`tools/scorecard.py`): six US
  stocks' option chains (SOFI, F, AMC, INTC, PFE, T), recorded every 5 minutes
  from Alpaca and Cboe on 27 November, each model fitted and priced on the board
  and judged without a reference: no-arbitrage, error bars (every setting
  doubled), speed, and the distribution its prices imply. **The results are not
  complete yet**, so none are given here: the 15-minute rounds are done; the
  5-minute ones are still running, on the board for their timing and on this
  computer's bit-accurate simulators, which give the board's results bit for
  bit, for their correctness.

**Untested:** the Heston build (`heston_c5g`: first on the board 22 November,
`board_check.py` word for word, nothing else run; the 100 MHz option not
compiled); live trade feeds other than Deribit's (Coinbase, Kraken and Binance
are checked against their documentation and local servers);
`host/setup_ubuntu.sh` beyond its report-only mode; the ITCH reader beyond its
own encoder's files. **Not built:** HDMI output, a feed handler on the chip, a
replay buffer in the LPDDR2.

## Timing: the board against the computer

Each job repeated on the same inputs. **Board** (23 November, over USB): the
round trip as the computer timed it, split into the computer's work (building
the words, reading the reply), the link (wire and USB bridge) and the engine
(its own cycle count). **Computer alone:** the same job in C on one i9-14900K
core (`tools/cjobs.c`), unloaded (22 November). Mean ± standard deviation:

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
  histograms back at 1 Mbaud) and the computer's work (12.4 ms) decide it.
- The engine's cycle count never varied (6 310 runs, other parameters, the
  computer busy). The link and the computer's work vary by 0.07 to 1 % of the
  mean for solves and marches, 15 % for the filter observation (its 2.1 ms is
  nearly all link).
- With all cores busy, the board's round trip varies under 3 % (PDE, LSV), the
  computer alone 15 to 46 %, its slowest run then longer than the board's for
  Bates, rough Bergomi and the LSV marches, not for Heston or the filter.

Every condition with medians, percentiles and slowest runs:
[docs/timing.md](docs/timing.md) (seconds: [docs/timing.csv](docs/timing.csv)),
[docs/jitter_report.txt](docs/jitter_report.txt), samples in `jitter_runs/`.

### The board alone

The same jobs with no computer or link (24 November,
[docs/all_on_board.md](docs/all_on_board.md)): the board's 50 MHz RISC-V makes
the words, runs the engine and prices, timed by its cycle counter
(`tools/jitter_alone.py`, `sw/timing.c`). The first two columns repeat the
table above:

| job | all on the computer (C), unloaded | computer and board, there and back | board alone | of it its processor's work | of it the engine |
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
- Results match the bit-accurate models to the bit (rough Bergomi's lighter
  kernel fit matches the same C). Differences: the filter is the Heston processor
  build's 4 x 1024 particles (2 x 1024 in the other columns); the LSV marches use
  raw SVI smiles without correction pieces (a few thousand clocks fewer).
  Details: [docs/timing.md](docs/timing.md).

**A whole strategy cycle** (`lsv/docs/strategy.md`): six names, recorded chains
to orders, one run each. The Python strategy with its full numerics (23
November); the board's C program with the lighter numerics of `sw/README.md`, on
the computer with the engine over USB (24 November) and on the board alone (25
November, the inputs fed in the ESP-01S's place, every number the same). The
prices always come from the engines.

| model | computer and board: the Python strategy | computer and board: the board's program | board alone | of it the model's fits and prices |
|---|---|---|---|---|
| Heston | 129.5 s | 46.1 s | 377.8 s | 50.8 s |
| Bates | 2,135.2 s | 330.9 s | 649.6 s | 322.0 s |
| LSV | 192.0 s | 34.8 s | 403.0 s | 63.9 s |
| rough Bergomi | no such path | 16.6 s | 845.0 s | 543.2 s |

- The rest, 280 to 304 s, is the processor's forwards, European equivalents and
  desk surfaces for the six names: 0.04 s on the computer.
- Live, with the ESP-01S fetching (24 November, after the close): 705 and 709 s,
  of which 392 and 396 s the processor's and 313 s the module's 39 requests. With
  the same 313 s Heston would take about 670 s, Bates about 940 s, rough Bergomi
  about 1,140 s (only LSV has run live). Cycles run back to back.

## Correctness: how the results are checked

Each engine against a bit-accurate integer model of itself, on the board and, to
every bit of the RTL, in simulation; the models against float64, the closed
forms, Monte Carlo and the market:

| what | against | result | the record |
|---|---|---|---|
| the board, every build | the bit-accurate simulator: `host/board_check.py`, `rbergomi/host/board_check_rb.py`, `lsv/host/board_check_lsv.py` | every price, status word and clock count identical: Heston and Bates solves on both grids, 600 filter observations, both engines at once; 17 rough Bergomi solves; 33 LSV marches and 16 backward (American) ones | [docs/board_report.txt](docs/board_report.txt), [rbergomi/docs/board_report.txt](rbergomi/docs/board_report.txt), [lsv/docs/board_report.txt](lsv/docs/board_report.txt) |
| the RTL | the integer models: `tb/run_all.py`, `rbergomi/tb/run_all.py`, `lsv/tb/run_all.py` | bit for bit: every table word, the field after every segment, every particle and histogram word, every reply byte at the serial pins, the clock counters | [docs/test_report.txt](docs/test_report.txt), [rbergomi/docs/test_report.txt](rbergomi/docs/test_report.txt), [lsv/docs/test_report.txt](lsv/docs/test_report.txt) |
| the integer models | float64 | the PDE engine within 2e-6 in price, LSV within 2e-7; rough Bergomi against float64, an exact (Cholesky) simulation and Black-Scholes | `docs/design.md`, `lsv/README.md`, `rbergomi/README.md` |
| the computer's C jobs (*Timing*) | the float64 models: `tools/cjobs.py` | within 1e-15 | [docs/jitter_report.txt](docs/jitter_report.txt) |

**More checks, most needing no reference** (23 November;
`tools/correctness.py pde-more`, `lsv-more`, `rb-more` write
`docs/correctness/*_more.json`, `plot` draws them):

| what | checked against | result |
|---|---|---|
| every engine's prices, computed twice | themselves at twice the time steps; the PDE engine's on its other grid | PDE: the two grids differ by about the worse one's error (1.5 vol points at one day, where it is 1.9); twice the steps moves the short grid's one-day prices by 0.35 and halves their error (0.63 to 0.29). LSV: at most 0.03 vol points. Rough Bergomi at H 0.01: 0.64 at the median, beyond the Monte Carlo noise for 236 of 255 quotes, so there the time step is the main error |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/refinement-dark.png">
  <img alt="Error bars without a reference: each engine's prices computed twice" src="docs/correctness/refinement.png">
</picture>

Each price at two resolutions: the gap is an error bar without a closed form. On
the PDE engine it tracks the closed form; on rough Bergomi at H 0.01 the time
step, not the paths, limits the accuracy.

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

1. Compile and program a bitstream (`quartus/README.txt`).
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
far, `quartus/README.txt`):

    python3 host/pde_probe.py           # the model's terms switched on one at a time: which one differs
    python3 host/pde_field_probe.py     # the whole 128 x 64 grid after one and two time steps: where it starts

`price.py` fetches the chain, calibrates and prices on the board, and prints and
writes to `prices.csv` the bid, ask, mark, the board's price, both implied vols
and the desk's marks of every option; `--target desk` fits the model to the
desk's marks, `--no-desk` leaves them out.

**Rough Bergomi:** program `rbergomi/quartus/output_files/rbergomi_c5g.sof`
(compile it in `rbergomi/quartus/` if missing, `rbergomi/README.md`); `--port
auto`, or `--port tcp:hft-c5g.local` over Wi-Fi:

    python3 rbergomi/host/board_check_rb.py --fit               # board against simulator, word for word, and a fit
    python3 rbergomi/host/price_rb.py --live BTC --port auto     # fetch the BTC chain now, calibrate, price
    python3 rbergomi/host/exotics_rb.py --live BTC --port auto   # then barriers, touches, lookbacks, Asians

One bitstream replaces another, and a `.sof` is lost at power off. With another
bitstream loaded, `board_check_rb.py` stops; the other rough Bergomi tools say
so and use the simulator.

**LSV:** program `lsv/quartus/output_files/lsv_c5g.sof` (compile it in
`lsv/quartus/` if missing, `lsv/README.md`); over Wi-Fi `--port
tcp:hft-c5g.local` instead of `--port auto`:

    python3 tools/spread.py -- python3 -s lsv/host/board_check_lsv.py --port auto   # board against the model
    python3 -s lsv/host/price_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto
    python3 -s lsv/host/price_lsv.py --chain host/data/deribit_eth_options_2026-10-11.csv --fit --port auto
    python3 -s lsv/host/price_lsv.py --live BTC --port auto      # the chain on Deribit now, fitted and priced
    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto \
        barrier --days 28 --lo 0.90 --strikes 1.0 --put --greeks   # a down-and-out put, its greeks
    lsv/host/lsvctl.sh start       # the desk service: BTC and ETH every 5 minutes, into ~/lsv_runs
    lsv/host/lsvctl.sh status      # and summary, log, stop: lsv/docs/service.md

## Bitstreams

| | Heston build | Bates build | rough Bergomi build | LSV build |
|---|---|---|---|---|
| Quartus revision | `heston_c5g` | `bates_c5g` | `rbergomi_c5g`, a project of its own in `rbergomi/quartus/` | `lsv_c5g`, a project of its own in `lsv/quartus/` |
| prices | Heston (PDE) | Bates **and** Heston (PDE) | rough Bergomi (Monte Carlo), European and path-dependent | LSV (forward PDE): the desk's marks, with Heston's dynamics; greeks and barrier options; American options (backward PDE) |
| particle filter | 4 x 1024 particles | 2 x 1024, with or without jumps | none | none |
| one solve of the short-dated sample chain | 35 ms | Heston 35 ms, Bates 100 ms | 5.9 ms with 16 512 paths | a whole chain: 0.25 s (two marches) |
| serial link: USB (SW0 down), or the ESP-01S over Wi-Fi (SW0 up) | 1 Mbaud, both | 1 Mbaud, both | 1 Mbaud, both | 2 Mbaud; 1 Mbaud through the ESP-01S (`lsv/rtl/esp_rate.v`) |

- **Both models at once:** the Bates build. Bates with zero jump intensity *is*
  Heston and gives the Heston build's bits in its time (verified in simulation);
  `python3 host/calibrate.py --model both` compares the two on one chain, a
  register switching them per solve.

## Desk-ready marks

The computer fits an arbitrage-free volatility surface to the bid-ask spreads of
every chain (`host/hestonfpga/surface.py`; how it is built: `docs/design.md`
section 8), and `price.py` lists its marks beside the board's prices (the `desk`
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

**The computer's timing** (`tools/jitter.py`, `docs/jitter_report.txt`,
`jitter_runs/`; C on one core, `tools/cjobs.c`, within 1e-15 of the float64
models; the board's side: *Timing*). Quiet, its solves and marches vary by 0.2 to
4 % (standard deviation over mean). Pinned to a P-core at real-time priority (no
preemption, but its core's other thread and the shared cache and memory still
interfere): 1.2 to 2 times slower with its whole core kept free, 2.8 to 8 times
without.

**Size:** Quartus' fits with the ESP-01S link, compiled 22 November (each
project's `output_files/*.fit.summary` and `*.sta.summary`; Quartus Prime Lite
24.1, a 5CGXFC5C6F27C7 at 50 MHz):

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

Timing is met in all four corners for every build. The cheap knobs if a build
does not fit: `quartus/README.txt`.

## What to expect from it

A complete, checkable implementation of non-trivial numerics in fixed-point
hardware, not a speed record. At one grid point, particle or path-step per
element per clock at 50 MHz, one desktop core running compiled C is faster for
every job once the board's round trip is counted (*Timing*); rough Bergomi's
engine alone beats it, each of its six lanes finishing a path-step (three random
numbers, an exponential and a square root) every clock.

- For Heston and Bates a semi-analytic pricer on a PC calibrates faster; the PDE
  route buys generality, and Monte Carlo prices rough Bergomi (no closed form or
  PDE) and path-dependent options.
- The hardware buys determinism: a chain's solve takes the same cycle count
  whatever the parameters or the computer's load, while the computer's slowest
  runs take 13 to 42 times the usual when its other cores are busy.
- It does not mark vanillas inside their spreads: that needs a free shape per
  expiry, which the computer fits beside the engines (*Desk-ready marks*).

## Where things are

    model/      reference models: float64 (adi_float, bates_float, pf_float), bit-accurate integer
                (adi_fixed, builder_fixed, jump_fixed, engine_model, pf_fixed), closed forms, experiments
    rtl/        common/  pde/  pf/  top/      Verilog-2005; */gen/ is written by model/gen_rtl.py
    tb/         testbenches and their Python runners; run_all.py; check_project.py; yosys_estimate.py
    host/       setup_ubuntu.sh, price.py, live.py, calibrate.py, risk.py, check_marks.py, board_check.py,
                selftest.py, pde_probe.py, pde_field_probe.py, virtual_board.py, hestonfpga/ (library),
                data/ (saved chains and trades, a sample book)
    quartus/    project with two revisions, pins, constraints, compile notes and checklist
    sw/         the board's own processor's programs: the strategy (docs/all_on_board.md), timing.c
    esp01s/     the ESP-01S Wi-Fi module's firmware (ESP8266_RTOS_SDK), its flashing and its tests; the
                board's side of it is rtl/top/esp_link.v, in every bitstream
    tools/      spread.py: runs a long job with its busy threads moved from core to core
                jitter.py: the engines' timing stability, on the board and on the computer;
                cjobs.c, cjobs.py: its jobs in C; jitter_alone.py: the same jobs on the board alone
                board_live.py, board_listen.c: what the board's own program says, read as it says it
                correctness.py, correctness_plots.py: the figures of Correctness, their data from the board;
                correctness_more.py, correctness_plots_more.py: the further checks (pde-more, lsv-more, rb-more)
    docs/       design.md: how everything works, register maps, what the tests cover;
                test_report.txt: the last full regression; size_estimates.txt: the Yosys numbers;
                pin_layouts.html: the ESP-01S's wiring to the board's header JP9;
                jitter_report.txt, jitter.png: timing stability, the board against the computer;
                correctness/: the figures of Correctness (light and dark) and their data
    jitter_runs/ the samples behind docs/jitter_report.txt, one JSON file per run
    rbergomi/   the rough Bergomi Monte Carlo engine, separate from the rest: model/, rtl/, tb/, host/,
                quartus/, docs/ (design notes, test and board reports), data/; README.md
    lsv/        the LSV engine, separate from the rest: model/, rtl/, tb/, host/ (with the desk service:
                lsv_service.py, lsvctl.sh; paper.py), quartus/, docs/ (design.md; service.md: running the
                service and viewing its results; paper.md: paper trading; validations), data/; README.md
