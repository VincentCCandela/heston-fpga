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
arbitrage-free surface inside the bid-ask spreads for 99.5 to 100 % of the
quotes (95 to 99 % of quotes it was not given), in a second or two. The models
are the dynamics; the surface is what a desk would book vanillas at.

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

| leg | time |
|---|---|
| venue to your computer | tens of milliseconds; Deribit's free trade feed is batched every 100 ms |
| USB there and back, and the filter | 2.0 ms median, 3.0 ms at the 99th percentile, 3.1 ms at most (measured on the board by `host/board_check.py`, 300 round trips; 0.08 ms of it is the filter) |
| Wi-Fi there and back through the module, and the filter | 8.5 ms median, nearly all of it the network (`host/board_check.py --port tcp:hft-c5g.local`, *Status*) |

The computer's software (`host/live.py`) runs a synchronous fast path (trade,
observation, filter, answer, before the next trade), a background thread for
chains, surfaces, calibration and pricing (sharing the link in pieces of at most
512 bytes, about 5 ms at 1 Mbaud, never while the PDE engine works), and a third
thread that queues everything for disk.

## Status

**Verified on the board, against the bit-accurate simulators:**

- **Bates build** (`bates_c5g`, Quartus Prime Lite 24.1std, Ubuntu 24.04;
  rebuilt 10 October with a jump law per segment): `host/board_check.py` finds
  every result, status word and cycle count identical: Heston and Bates solves on
  both grids (one jump law, an intensity per expiry interval, a law per
  interval), 300 filter observations, both engines at once. Quartus workarounds
  (`quartus/README.txt`): the fitter on one processor (it crashed with several),
  and logic in front of the v-solver's multipliers, because Quartus built their
  DSP input chain one register short (prices a little off with moderate
  parameters, far off with a large vol-of-vol).
- **Rough Bergomi:** `rbergomi/host/board_check_rb.py`, 17 solves identical
  (about 95 000 histogram words, path-dependent included, every status word and
  cycle count); a whole calibration identical to the last bit.

**LSV** (`lsv/`, build "LSV3", checked on the board 11, 12 and 17 October 2026):

| check | result |
|---|---|
| the board against the bit-accurate model (`lsv/host/board_check_lsv.py`) | identical: every price, every row of each final marginal and the flags of 29 marches, and every node of 16 backward marches with early exercise (American puts and calls) |
| the 29 marches | five saved chains (SPY's among them, and one with an expiry an hour away, on a march of its own), the greeks' marches, two barrier options (one with daily fixings), and two surfaces moved by the greeks and the vega |
| the desk's marks repriced | 0.021-0.027 vol points rms |
| quotes inside the market's spread | 407, 396 and 349 of 441, 433 and 360: as many as the marks, give or take two |
| barrier options against a Monte Carlo of the same model | knock-outs within 0.0002 of the forward, no-touch probabilities within 0.001-0.003 (`lsv/docs/products_validation.txt`) |

| job on the board | time |
|---|---|
| a chain | 0.7 s |
| a live chain: fetched from Deribit, its surface fitted on the computer, its Heston part fitted on the engine, the chain priced | about 8 s |
| a chain's greeks under three smile dynamics: sticky strike and sticky moneyness (each with the leverage refitted on the engine), and the model's own | 3 s |
| a barrier option, its greeks, its vega per expiry | about 3 s, 8-15 s, 24-44 s |
| an American option: two backward marches, with and without early exercise (`lsv/docs/design.md` section 13) | about 0.4 s |

- It prices every expiry from 15 minutes away, the day's own options included.
  Its link runs at 2 Mbaud, the other builds' at 1 Mbaud.
- **The service** (`lsv/host/lsv_service.py`) marks BTC and ETH every few
  minutes, refits its stochastic part once a day, and prices and checks three
  reference barrier options every cycle, with a deeper check against float64 and
  a Monte Carlo every hour. `lsv/host/lsvctl.sh` starts, stops, reports on and
  installs it permanently; `lsv/docs/service.md` explains each step and how to
  view the results.
- **Paper trading** (`lsv/host/paper.py`, `lsv/docs/paper.md`): crypto options
  simulated on Deribit's live market, and US stock options in Alpaca's paper
  account, which the service marks every few cycles.

**Also verified on the board:**

- **Every bitstream over Wi-Fi** (`esp01s/`, 22 November; the `hft_fpga`
  repository's module firmware, the ESP-01S on JP9, SW0 up): `board_check.py`
  (Bates) and `pde_field_probe.py` word for word, a filter observation 8.5 ms
  there and back at the median (2.0 ms over USB), nearly all network;
  `board_check_rb.py` word for word and a live BTC fit on rough Bergomi;
  `board_check_lsv.py` word for word on BTC 11 Oct through the LSV build's
  converter between the module's 1 Mbaud and its 2 Mbaud, a live LSV chain in
  11 s; `esp01s/test/link_check.py` (flow control under a forced stall, one
  client at a time, no byte lost) passes with all three. With SW0 down every
  board check passes over USB as before (2.0 ms).
- **Checks that need no reference** (22 November,
  `host/hestonfpga/reference_free.py`: no closed form, Black-Scholes or market):
  static arbitrage in strike and expiry, in units of the forward; LSV's final
  marginals exact in mass to the last bit, mean forward 1, no negative mass;
  rough Bergomi's E[F_T/F_0] = 1 within its standard errors, the errors from
  repeats with independent seeds. The live BTC chain passed all of them under
  both models; rough Bergomi's median Monte Carlo error was 0.7 % of the price at
  262 144 paths.
- **The fits of *Fit quality*** ran on the rebuilt Bates bitstream, where the
  one-law fits come out exactly as before; the live chain's Bates fit on its
  clock ends at the same parameters in the same 376 solves on board and
  simulator, and both board checks still agree (rough Bergomi's with the cutoff
  kernel).
- **Desk-ready marks** (on the computer): on five saved chains 99.5 to 100 % of
  the fitted quotes between bid and ask (Deribit's mark: 97.8 to 100 %), 95 to
  99 % of unseen ones, no static arbitrage, one or two seconds (half a second
  from the previous snapshot); the self-test adds a known surface recovered from
  noisy quotes, and wrong quotes. With Bates calibrated on the board, the live 9
  October chain's desk mark is inside the spread for all 754 options with time
  value.
- **`host/live.py` live** (11 October, 04:03 to 04:13 UTC): 436 Deribit BTC
  perpetual trades, 113 observations into the board's filter, 2.3 ms at the
  median and 7.5 ms at most from a trade's arrival to the answer (83 us on the
  chip). Every five minutes, without delaying the filter: the desk surface in
  1.4 s, then 0.6 s (399 of 401 and 397 of 400 quotes between bid and ask); Bates
  with one jump law calibrated on the board in 223 s, then 28 s from the first
  fit; all 866 options with their Greeks in 7 more solves. Filter vol 14.9 %,
  at-the-money 14.4 %, realised 9.3 %. One bug found and fixed: `--save` did not
  create its folder.

**Verified in simulation:** every RTL block matches an integer Python model bit
for bit (table words, the field after every segment, particles, every reply
byte at the pins of both builds, cycle counters), and the models are checked
against float64 and the closed forms: `python3 tb/run_all.py`
(`docs/test_report.txt`, with Ubuntu 24.04's Python, numpy and scipy);
`python3 rbergomi/tb/run_all.py` (34 steps, numpy and Icarus Verilog only;
`rbergomi/docs/test_report.txt`).

**Untested:** the Heston build (`heston_c5g`: first on the board 22 November,
`board_check.py` word for word, nothing else run; the 100 MHz option not
compiled, as the Bates build's longest path is about 12 ns); live trade feeds
other than Deribit's (Coinbase, Kraken and Binance are checked against their
documentation and local servers); `host/setup_ubuntu.sh` beyond its report-only
mode; the ITCH reader beyond its own encoder's files. **Not built:** HDMI
output, a feed handler on the chip, a replay buffer in the LPDDR2.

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
- Over Wi-Fi a filter observation takes 8.4 ms at the median (2.0 over USB),
  with the same cycle counts.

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

**Live with the market open, 25 November, the LSV model:** the board ran the
strategy with the LSV model, on the LSV build with the processor
(`lsv/quartus/lsv_soc_c5g.qsf`): 31 cycles back to back from 9:30:06 to
16:03:59, 719 to 799 s each (405 to 480 s the processor's). Per name, from all
its data arriving to its book and orders, the mean of the 31 cycles from the book
records' stage times. The first three columns are work any model needs; only the
fourth is the LSV model's:

| name | the carry (dividends and borrow) | the European equivalents of the American quotes | the desk surface (the volatility surface's fit) | the LSV model's fit and prices (on the LSV engine) | all |
|---|---|---|---|---|---|
| SOFI | 12.6 s | 19.2 s | 50.1 s | 13.4 s | 95.4 s |
| F | 9.1 s | 10.8 s | 26.8 s | 9.4 s | 56.1 s |
| AMC | 5.8 s | 6.4 s | 27.1 s | 10.1 s | 49.7 s |
| INTC | 5.2 s | 30.2 s | 38.0 s | 18.1 s | 91.6 s |
| PFE | 13.9 s | 12.4 s | 26.0 s | 9.7 s | 62.1 s |
| T | 16.9 s | 16.1 s | 39.3 s | 11.3 s | 83.6 s |

- A name takes 39 to 111 s (71 s at the median): the LSV model 9 to 18 s on
  average, the rest preparing its inputs (0.03 s on the computer for all six);
  the desk surface alone 41 to 54 %.
- From the newest quote's time stamp to the book: 59 to 187 s (68 to 152 s at
  the names' medians, the afternoon's two stalls of Alpaca's quotes aside), of
  which 20 to 135 s (40 s at the median) is the module still downloading the
  rest of the chain and its open interest.

## Correctness: how the results are checked

Each engine against a bit-accurate integer model of itself, on the board and, to
every bit of the RTL, in simulation; the models against float64, the closed
forms, Monte Carlo and the market:

| what | against | result | the record |
|---|---|---|---|
| the board, every build | the bit-accurate simulator: `host/board_check.py`, `rbergomi/host/board_check_rb.py`, `lsv/host/board_check_lsv.py` | every price, status word and clock count identical: Heston and Bates solves on both grids, 600 filter observations, both engines at once; 17 rough Bergomi solves; 33 LSV marches and 16 backward (American) ones | [docs/board_report.txt](docs/board_report.txt), [rbergomi/docs/board_report.txt](rbergomi/docs/board_report.txt), [lsv/docs/board_report.txt](lsv/docs/board_report.txt) |
| the RTL | the integer models: `tb/run_all.py`, `rbergomi/tb/run_all.py`, `lsv/tb/run_all.py` | bit for bit: every table word, the field after every segment, every particle and histogram word, every reply byte at the serial pins, the clock counters | [docs/test_report.txt](docs/test_report.txt), [rbergomi/docs/test_report.txt](rbergomi/docs/test_report.txt), [lsv/docs/test_report.txt](lsv/docs/test_report.txt) |
| the integer models | float64 | the PDE engine within 2e-6 in price, LSV within 2e-7; rough Bergomi against float64, an exact (Cholesky) simulation and Black-Scholes | `docs/design.md`, `lsv/README.md`, `rbergomi/README.md` |
| the PDE engine | the closed-form Heston and Bates prices | at worst 0.1 to 0.7 vol points on the short grid, up to 2.4 on the wide grid a day out (*Numbers*) | `docs/design.md` |
| LSV | a Monte Carlo of the same model; the desk's marks | knock-outs within 0.0002 of the forward, no-touch probabilities within 0.001 to 0.003; the desk's marks repriced to 0.021 to 0.027 vol points rms | `lsv/docs/products_validation.txt`, `lsv/README.md` |
| LSV and rough Bergomi prices | nothing: no model, no market (`host/hestonfpga/reference_free.py`) | no static arbitrage; LSV's marginals exact in mass and E[e^x] = 1; rough Bergomi's E[F_T/F_0] = 1 within its standard errors | *Checks that need no reference* (*Status*) |
| the computer's C jobs (*Timing*) | the float64 models: `tools/cjobs.py` | within 1e-15 | [docs/jitter_report.txt](docs/jitter_report.txt) |

**As figures** (`docs/correctness/`, 23 November): four from board runs, each
on its build (`tools/correctness.py pde`, `lsv`, `rb`), the Monte Carlo one from
`lsv/docs/products_validation.txt`; `python3 -s tools/correctness.py plot`
redraws them without a board.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_closed_form-dark.png">
  <img alt="The PDE engine's smiles on the board against the closed form, and its worst error at every expiry on both grids" src="docs/correctness/pde_closed_form.png">
</picture>

On the closed form's smiles; the worst errors as in *Numbers*: 0.63 vol points
at one day on the short grid and 1.92 on the wide one in exact implied vols (0.7
and 2.4 to first order). All 2,708 prices are the simulator's, bit for bit.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_error_budget-dark.png">
  <img alt="The PDE engine's error split into the board's fixed point and the grid and time steps" src="docs/correctness/pde_error_budget.png">
</picture>

The fixed point is at most 4.6e-7 of the strike, under the table's 2e-6; the
rest is the grid and the time steps, as in float64.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/lsv_vs_market-dark.png">
  <img alt="LSV on the board against the market's bid and ask and the desk's marks, BTC 11 October" src="docs/correctness/lsv_vs_market.png">
</picture>

0.027 vol points rms from the desk's marks; 396 of 400 two-sided BTC quotes
inside the spread (ETH: 0.025, 349 of 349).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/lsv_monte_carlo-dark.png">
  <img alt="LSV barrier options against a Monte Carlo of the same model, at 120 and 400 time steps" src="docs/correctness/lsv_monte_carlo.png">
</picture>

At 400 steps every knock-out within 2.0 basis points of the forward and every
no-touch probability within 0.33 points; at 120 steps 4.3 basis points and 0.87
points.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/reference_free-dark.png">
  <img alt="Checks that need no reference: LSV's final marginals, the chain's calls, rough Bergomi's martingale" src="docs/correctness/reference_free.png">
</picture>

LSV's marginals exact in mass, their forward within 8.4e-7; the chain's 433
prices free of static arbitrage; rough Bergomi's forward 1 within 2.3 standard
errors at every expiry.

**More checks, most needing no reference** (23 November;
`tools/correctness.py pde-more`, `lsv-more`, `rb-more` write
`docs/correctness/*_more.json` and `lsv_hedging.json.gz`, `plot` draws them):

| what | checked against | result |
|---|---|---|
| every engine's prices, computed twice | themselves at twice the time steps; the PDE engine's on its other grid | PDE: the two grids differ by about the worse one's error (1.5 vol points at one day, where it is 1.9); twice the steps moves the short grid's one-day prices by 0.35 and halves their error (0.63 to 0.29). LSV: at most 0.03 vol points. Rough Bergomi at H 0.01: 0.64 at the median, beyond the Monte Carlo noise for 236 of 255 quotes, so there the time step is the main error |
| the PDE engine's prices | the same prices from the mirrored solve (put-call symmetry) | within 0.04 vol points to a month out, at most 0.37 |
| the PDE engine's smiles | the models' expected variance, a one-line formula | 0.06 to 0.64 % above it (closed-form prices on the same strikes: within 0.04 %) |
| Heston and Bates chains fitted on the board | static arbitrage, which `host/price.py` and `host/live.py` now check for every chain they price | no violation in BTC's 866 and ETH's 720 prices under either model |
| greeks | vega from the engine against two solves; gamma's finite differences on the board against float64; LSV's at three bumps | vega within 1e-3 (9e-5 at the median); the fixed point's rounding shows in gamma only below bumps of 1e-3, the host's smallest; LSV's gamma the same at every bump narrower than the expiry's own spread |
| LSV's American prices | bounds that hold in any model | 168 SPY options under four carries: no premium below -4e-11 and no price more than 4e-8 below the exercise value; where the premium must be 0 (calls without dividends, anything at zero rates), at most 0.07 basis points |
| LSV's final marginals | the desk surface's expected variance over the strikes its quotes cover | within 0.05 % (further out the surface's extrapolated wings add up to 4 % a year out) |
| rough Bergomi | what the model fixes: the standard error's fall with paths, the skew's power law, the expected variance, the random draws, the rough driver | slope -0.545 against -0.5; skew slopes -0.44, -0.40, -0.20 against H - 1/2 = -0.45, -0.40, -0.20; the expected variance within 0.2 % at vol of vol 1.0 (1.2 % short at 1.9, the heavy tail); draws with variance 1.0012 and kurtosis 2.998, no correlation beyond 2 standard errors; the driver's variance as t^2H, exponents within 0.003 |
| the particle filter | its own predictive distribution, on the 4 October bars | it fails, under the default model and a calmer one: PIT not uniform and squared returns correlated (p < 0.01); most returns smaller than it expects, a few far larger. No degenerate step |
| the models, not the arithmetic | data they were not fitted to | delta hedging over 5 minutes across 93 recorded cycles: Black-Scholes at Deribit's mark leaves 1.58 % of the P&L variance, LSV 1.63 % (sticky strike) to 2.61 % (its own dynamics). Fits carried forward up to 18 hours: up to 0.7 (Heston) and 1.1 (Bates) vol points worse than fits made there |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/refinement-dark.png">
  <img alt="Error bars without a reference: each engine's prices computed twice" src="docs/correctness/refinement.png">
</picture>

Each price at two resolutions: the gap is an error bar without a closed form. On
the PDE engine it tracks the closed form; on rough Bergomi at H 0.01 the time
step, not the paths, limits the accuracy.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_identities-dark.png">
  <img alt="The PDE engine against identities of its models: put-call symmetry, expected variance, static arbitrage" src="docs/correctness/pde_identities.png">
</picture>

Two solves that must agree, smiles that must integrate to the expected variance,
fitted chains free of static arbitrage.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/greeks-dark.png">
  <img alt="Greeks two ways: vega against two solves, gamma against the bump, LSV's gamma at three bumps" src="docs/correctness/greeks.png">
</picture>

Vega against bumped solves, and where the fixed point shows in a
finite-difference gamma.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/american_bounds-dark.png">
  <img alt="American options: early-exercise premiums under four carries" src="docs/correctness/american_bounds.png">
</picture>

Positive premiums where theory allows them, zero within 0.07 basis points where
it does not.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/filter_calibration-dark.png">
  <img alt="The particle filter's calibration: PIT histogram, standardised returns, autocorrelation of their squares" src="docs/correctness/filter_calibration.png">
</picture>

Not calibrated on the recorded morning. Its arithmetic is the simulator's, so
the likely fault is its model: no jumps, and volatility too slow for those
minutes.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/monte_carlo-dark.png">
  <img alt="Monte Carlo health: standard error against paths, the skew's power law, the rough driver, the random draws, the expected variance" src="docs/correctness/monte_carlo.png">
</picture>

The noise falls as one over the root of the paths, the skew carries H, the draws
are normal and independent, the prices integrate to the forward variance curve.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/model_quality-dark.png">
  <img alt="The models on data they were not fitted to: delta hedging, fits carried forward in time" src="docs/correctness/model_quality.png">
</picture>

On these two days LSV's deltas hedge no better than Black-Scholes at Deribit's
marks (valued at those marks), and a fit carried forward a few hours costs up to
a vol point.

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
- **2 x 1024 particles in the Bates build:** the jump unit plus 4 x 1024 came to
  an estimated 430 of 446 memory blocks, 134 of 150 multipliers and 79 % of the
  logic (Yosys, `python3 tb/yosys_estimate.py --build bates --pf-p 4`), and the
  real Bates fit with 2 x 1024 takes 425 memory blocks and all 150 DSP blocks;
  2 x 1024 tracks a simulated path with jumps as well as 4 x 1024
  (`python3 model/exp_pf_jumps.py`). The Heston build has the larger filter,
  without jumps.
- **Rough Bergomi on its own:** its six lanes take 126 of the 150 DSP blocks. Its
  5.9 ms buys Monte Carlo prices with sampling error: on the live chain 0.4 to 0.5
  vol points per quote at 16 384 paths, about 0.1 at 262 144, the count used on
  the board (`rbergomi/docs/design.md`, 7.5).

## A real session

**8 October, live, on the board:** `python3 host/price.py` fetched Deribit's BTC
chain (956 options, 18:10 UTC, a Thursday) and calibrated Bates to 256
out-of-the-money quotes in twelve expiries, 14 hours to 351 days; two more fits
within six minutes split it at a week (`--max-days 14`, `--min-days 7`):

| fit | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | rms, all options | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| whole chain | 3.98 | 0.179 | 5.48 * | -0.40 | 0.069 | 73 | -0.008 | 0.033 | 2.05 vol pts (800) | 324 | 70 s |
| up to a week | 30.0 * | 0.005 * | 2.60 | -0.19 | 0.119 | 7.5 | -0.030 | 0.080 | 2.66 vol pts (180) | 193 | 19 s |
| a week and more | 3.96 | 0.166 | 1.84 | -0.05 | 0.123 | 0.28 | -0.298 | 0.223 | 1.55 vol pts (666) | 242 | 51 s |

\* at the edge of the search range; the whole-chain fit also at the engine's
jump-drift limit (`lam kbar T = -0.5` over the last expiry). "All options": the
listed ones with at least 0.0003 of time value; pricing them took one to three
more solves.

- The misses are the model's: for the twelve worst options, the closed-form
  Bates price at the fitted parameters gives the board's implied vol within 0.2
  vol points.
- From a week out one parameter set does well, and makes sense: variance
  reverting to 41 % vol, a crash of about -26 % every 3.6 years. The exception is 25 December, whose deep
  puts (35 000 to 45 000) traded at 65 to 80 % vol, steeper than March.
- The chain was split because, before the fitted clock, one fit missed the two
  expiries before the weekend by about 5 vol points; *Fit quality*'s fixes
  removed the need.
- A whole-chain Bates solve takes 217 ms, not 100: keeping `lam dt` at or below 1
  for the largest intensity searched (100 a year) stretches 50 time steps to 108
  for a year-long chain.

**9 October, live, all three models on the board:**
`rbergomi/host/price_rb.py --live BTC` (960 options at 06:59 UTC, 255
out-of-the-money quotes in 11 expiries, 1 to 350 days); Heston and Bates fitted
to the same quotes on the Bates build (`host/calibrate.py --model both`; the
quotes are in `rbergomi/data/`):

| model | parameters | fit: rms / worst | solves, time |
|---|---|---|---|
| Heston | 5 | 2.06 / 7.68 vol pts | 66, 4.0 s |
| Bates | 8 | 1.62 / 6.10 vol pts | 211, 59.6 s |
| rough Bergomi, 262 144 paths | 3 + a forward variance level per expiry | 1.23 / 8.19 vol pts | 99, 26 s |
| *the same quotes with the changes of Fit quality, below:* | | | |
| Heston on a fitted clock | 5 + 10 clock speeds | 1.34 / 7.97 vol pts | 150, 18 s |
| Bates on a fitted clock | 8 + 10 clock speeds | 0.75 / 3.72 vol pts | 376, 198 s |
| Bates on a fitted clock, a jump law per interval | 5 + 33 + 10 clock speeds | **0.42 / 2.27 vol pts** | 1976, 15 min |
| rough Bergomi with a kernel cutoff and jumps | 7 + 11 levels | 0.57 / 2.34 vol pts | 354, 288 s |

In the first three rows (as first published) rough Bergomi is best at 8 of the
11 expiries, most at the short end (1.6 vol points at one day; Bates 3.6, Heston
4.9), with the most parameters and H at the floor of its search (0.01); its
worst quotes are the far wings of the 77-day quarterly, whose skew one rho cannot
match. Its path-dependent prices differ from Black-Scholes at the same
at-the-money vols: a one-touch one standard deviation up about a third cheaper, a
down-and-in put a quarter to a third dearer (`rbergomi/README.md`).

**Saved chains, on the simulator:** `host/data/` has Deribit's chains of two
mornings in October 2026 (fetched through a tool, so every price is re-derived
from its quoted implied vol, mismatched or stale ones dropped), and two whole
chains, BTC and ETH, from `price.py`'s own download at 00:06 UTC on 11 October.

**6 October, short-dated** (55 out-of-the-money quotes, six expiries from 20
hours to 17 days, median half-spread 0.86 vol points):

| | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | fit: rms / worst | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Heston | 30.0 | 0.173 | 5.50 | -0.04 | 0.097 | | | | 1.86 / 5.24 vol pts | 66 | 2.3 s |
| Bates | 30.0 | 0.083 | 1.20 | +0.23 | 0.069 | 6.4 | -0.013 | 0.086 | 0.76 / 2.05 vol pts | 248 | 24.8 s |

Heston runs to the edge of its range (mean reversion 30, vol-of-vol 5.5) and is
still 3 vol points off at the first expiry; Bates puts the curvature into jumps
(about six a year, of 9 %) with a vol-of-vol of 1.2. Priced (`host/price.py`), 44
of the 58 options fall in their spread under Bates, 26 under Heston. At both
optima the engine is within 0.05 vol points of the closed form (rms 0.02), and a
closed-form calibration finds the same parameters (lam 6.5, mu_j -0.013, delta
0.086). On a fitted clock: Heston 1.00 / 3.10 and Bates 0.51 / 1.57 vol points,
50 of the 55 quotes in their spread under Bates (on the board).

**4 October, longer** (44 quotes, eight expiries from 2 to 173 days, median
half-spread 0.47 vol points):

| | kappa | theta | sigma | rho | v0 | lam | mu_j | delta | fit: rms / worst | solves | engine time |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Heston | 18.9 | 0.184 | 4.89 | -0.12 | 0.086 | | | | 1.55 / 5.22 vol pts | 60 | 2.1 s |
| Bates | 13.3 | 0.148 | 5.20 | -0.23 | 0.055 | 38 | +0.027 | 0.020 | 0.93 / 4.18 vol pts | 190 | 23.6 s |

Heston's parameters describe prices, not how variance moves (vol-of-vol 4.9,
mean reversion 19). Bates ends at the engine's jump-drift limit (`lam kbar T <=
0.5`, design notes section 8), where the engine's own error reaches 0.4 vol
points at the 173-day expiry (0.06 at the Heston optimum); the closed form goes
on to lam 51 and rms 0.84. So Bates on this engine is a constrained fit for
half-year chains, not for the short-dated ones it was added for. On a fitted
clock: Heston 1.38 / 4.65 and Bates 0.63 / 2.55 vol points (on the board), Bates
again at the limit.

**Filter** (seven hours of one-minute BTC-PERPETUAL bars, 344 observations after
merging minutes without a trade):

![replay](docs/replay_2026-10-04.png)

From a 30 % prior it comes down towards the 4-12 % that quiet Sunday morning
realised, but lags the last hour's move (realised 17 %, filtered 9 %). That is its
model (`--pf-params`, default kappa 10, theta 0.09, sigma 2, rho -0.1), not its
arithmetic, whose hourly means are within 4 % of a float64 filter
(`python3 model/exp_pf_real.py`).

## Fit quality

The first fits missed the live 9 October chain by 1.2 to 2.1 vol points rms (6
to 8 on the worst quotes), parameters at their limits. Five fixes, the fifth a
new Bates bitstream:

1. **The calendar.** A BTC chain's at-the-money term structure has weekends in
   it (on 9 October 33 % forward vol to Saturday morning, 20 % to Sunday, 30 % to
   Monday), which Heston's and Bates' expected variance cannot follow: the first
   days missed by 4 to 5 vol points. The models now run on a fitted
   business-time clock, one speed per interval between expiries (the last 1): a
   deterministic, arbitrage-free time change for one more solve per Jacobian
   (`--clock none` turns it off; `docs/design.md` section 8).
2. **Calls far above the forward.** A call by parity from the put solve was 3.8
   vol points off a year out (the old Bates fit of 9 October). These calls now
   come from a mirrored solve (put-call symmetry in the share measure): an error
   of 0.08, for twice the engine time (`--no-otm` turns it off; `docs/design.md`
   section 1).
3. **Rough Bergomi's single power law** put H at its floor and missed the
   quarterly expiry's wings by 8 vol points. Now the kernel has a cutoff (new
   host words, same engine) and the forward has Merton jumps, priced on the
   computer from the engine's histograms at no engine time, on the forward
   variance curve's clock: H rises to 0.12, the wings miss by 2.3 (`--plain`
   turns both off; `rbergomi/docs/design.md` 7.7).
4. **Which quotes.** The PDE host cut its list at the engine's 256 quotes,
   dropping a live chain's longest expiries; it now thins every expiry evenly,
   the same 255 quotes as rough Bergomi's.
5. **One jump law for a year.** With the clock, Bates still missed by 0.75 vol
   points rms. The bitstream now takes a jump law per interval (rebuilt
   2026-10-10, `quartus/README.txt`): 3 % more engine time, no more multipliers,
   every expiry still exact in one march (`docs/design.md` section 2). The search
   keeps the jumps' drift in the engine's frame within 0.5: without that a fit
   reported 0.51 vol points that was 0.66 in exact prices (`docs/design.md`
   section 8). `--jumps one` keeps one law.

On the board, rms / worst in vol points (calibration quotes inside their
spread):

| | 9 October, live (255 quotes, 1 to 350 days) | 6 October (55 quotes, 0.8 to 17 days) | 4 October (44 quotes, 2 to 173 days) |
|---|---|---|---|
| Heston | 2.06 / 7.68 (68) | 1.86 / 5.24 (26) | 1.55 / 5.22 (8) |
| Heston, fitted clock | 1.34 / 7.97 (82) | 1.00 / 3.10 (33) | 1.38 / 4.65 (16) |
| Bates | 1.62 / 6.10 (75) | 0.76 / 2.05 (43) | 0.93 / 4.18 (22) |
| Bates, fitted clock | 0.75 / 3.72 (148) | 0.51 / 1.57 (50) | 0.63 / 2.55 (24) |
| Bates, fitted clock, a jump law per interval | **0.42 / 2.27 (221)** | **0.26 / 0.87 (54)** | **0.07 / 0.19 (44)** |
| rough Bergomi | 1.23 / 8.19 (76) | 0.83 / 2.41 (39) | 1.13 / 2.82 (14) |
| rough Bergomi, cutoff and jumps | 0.57 / 2.34 (185) | 0.54 / 1.56 (48) | 0.32 / 1.12 (41) |

`host/price.py` then prices all 882 listed options of 9 October (three more
solves): 0.41 vol points rms over the 754 with time value with a law per interval
(the default on the rebuilt bitstream; 19 minutes from chain to table), 0.74 with
`--jumps one`, 1.52 with `--clock none --no-otm --jumps one`.

- **Parameters:** the clock adds ten to Heston and Bates on the live chain, the
  cutoff and jumps four to rough Bergomi; a law per interval adds three per
  interval (48 on the live chain, 36 for 4 October's 44 quotes, nearly
  interpolating them). On 4 October Bates with one law and rough Bergomi both
  have 15 for 44 quotes (an expiry with one quote, two of them, fits exactly). On
  the live chain the law-per-interval fit holds on the 122 quotes left out: 0.38
  vol points rms in exact prices, against 0.43 on the 255 used. Bold: each
  chain's best.
- **Exact prices:** at each fit's parameters the closed form gives 0.43, 0.29 and
  0.13 vol points rms (a law per interval); the engine is within 0.05 to 0.10 rms
  of them, most at the shortest expiries.
- **Clocks:** Heston runs the first day at the speed limit (4) with v0 at its
  floor, business time standing in for the curvature it lacks; Bates' clock reads
  as a calendar (0.27 from Saturday to Sunday, 0.57 to Monday, 9 October).
- **Bates with one law ends at sigma = 5.5**, the register range; the closed
  form without that limit gains nothing (0.750 against 0.748). With a law per
  interval it does not (3.3 on 9 October).
- **Rough Bergomi:** its jumps are for vanillas (the engine does not simulate them
  on paths, so `exotics_rb.py` fits without the extensions). On the live chain
  its jump rate ends at the top of its range, 100 a year of about 3 %, a second,
  steadier diffusion; on the small chains the extensions gain less, and on 6
  October's 17-day chain H stays at its floor.
- **Time on the board, 9 October:** Heston 18 s, Bates 3.3 min with one law and
  15 min with a law per interval, rough Bergomi 4.8 min (reading every histogram,
  45 KB a solve, for the jumps). A full Jacobian would cost 33 solves for the jump
  laws, so their columns are bumped every fourth Jacobian and updated in between
  (`docs/design.md` section 8).

## Desk-ready marks

Desks book vanillas at an arbitrage-free surface inside the spreads and use
dynamic models for exotics and hedges. The FPGA's models are not such a surface:
the best one (Bates, a law per interval) puts 83 % of the live chain's quotes
between bid and ask. The marks come from `host/hestonfpga/surface.py` on the
computer (the Bates bitstream has no multiplier left): a few small least-squares
problems, one or two seconds a chain, half a second from the previous snapshot.
`price.py` (the `desk` columns of `prices.csv`) and `live.py` fit it every round.

- **Every expiry from 15 minutes away** (`surface.MIN_DAYS`; before 12 October,
  half a day), the day's own before their 08:00 UTC settlement: 2 to 9 two-sided
  quotes (snapshots of 11 and 12 October, 1 to 8 hours away), every one inside
  its spread, the smile resting on the shared backbone, the other expiries
  unchanged. The FPGA calibrations keep `--min-days` 0.5; `--desk-min-days` sets
  the surface's.
- **Near the money** (one smile width: its lowest quoted vol times the root of
  the expiry) Gatheral's g stays at 0.25 or more (`surface.G_NEAR`; 0.001
  elsewhere). On 12 October one expiry's zig-zagging mids had given g = 0.010, a
  near-hole in the density that made the LSV march fail. On 46 snapshots the
  floor changed 5 smiles, by at most 0.05 vol points within three widths, and no
  quote's place against its spread (15 850 of 15 939 inside, before and after).

Every out-of-the-money quote with a bid and an ask; vol points from the mid
(median, rms), and how far beyond the bid or ask the worst one is:

| chain | quotes | desk surface: between bid and ask | median | rms | worst outside | Deribit's mark: between | median | rms | worst outside | fit |
|---|---|---|---|---|---|---|---|---|---|---|
| 4 October | 45 | **45** | 0.02 | 0.06 | 0.00 | 45 | 0.05 | 0.12 | 0.00 | 0.7 s |
| 6 October | 57 | **57** | 0.11 | 0.31 | 0.00 | 56 | 0.18 | 0.32 | 0.15 | 1.0 s |
| 9 October, live | 408 | **408** | 0.07 | 0.22 | 0.00 | 399 | 0.06 | 0.29 | 0.38 | 2.3 s |
| 11 October, BTC | 400 | **398** | 0.07 | 0.25 | 0.03 | 392 | 0.04 | 0.28 | 0.21 | 1.4 s |
| 11 October, ETH | 349 | **349** | 0.06 | 0.24 | 0.00 | 346 | 0.05 | 0.32 | 0.34 | 1.0 s |

All pass the static-arbitrage checks (butterflies, calendar spreads, call prices
decreasing and convex in the strike and growing with the expiry) on strikes from
0.0025 to 400 times the forward. The board's Bates fits with a law per interval
(priced exactly) put 43 of 44, 53 of 55 and 212 of 255 calibration quotes of the
first three chains between bid and ask, 0.11 to 0.23 vol points from the mid at
the median, up to 1.45 outside. The two 11 October chains are in `host/data/`.

**Quotes it was not given** (which also chose its settings): every fourth strike
of each expiry hidden in turn (put and call), the surface fitted to the rest, the
hidden quotes marked:

| hidden quotes | quotes | desk surface: between bid and ask | median | rms | worst outside | Deribit's mark: between | rms | a line between neighbours: between | rms |
|---|---|---|---|---|---|---|---|---|---|
| 9 October, live | 408 | **392** | 0.10 | 0.33 | 1.41 | 399 | 0.29 | 373 | 1.05 |
| 11 October, BTC | 400 | **381** | 0.10 | 0.35 | 0.57 | 392 | 0.28 | 359 | 1.12 |
| 11 October, ETH | 349 | **347** | 0.09 | 0.35 | 0.19 | 346 | 0.33 | 320 | 2.13 |

Deribit's mark saw those quotes: an upper bound, not a fair comparison. Harder:
the outermost two strikes each side hidden (extrapolation), a whole expiry hidden
(interpolation in time). Per cent of hidden quotes inside their spread (rms from
the mid, vol points):

| hidden | desk surface | its SVI backbone | SSVI | Heston | Bates, one law | Bates, a law per interval | naive | Deribit's mark (saw them) |
|---|---|---|---|---|---|---|---|---|
| strikes (1 157 quotes) | **96.8 % (0.34)** | 90.9 % (0.44) | 28.7 % (2.38) | 28.5 % (2.23) | 51.5 % (1.61) | 67.0 % (1.20) | 90.9 % (1.48) | 98.3 % (0.30) |
| wings (132) | **88.6 % (0.93)** | 78.8 % (1.31) | 23.5 % (5.75) | 21.2 % (5.20) | 40.2 % (4.12) | 49.2 % (3.28) | 10.6 % (7.32) | 98.5 % (0.63) |
| expiries (970) | **58.4 % (1.06)** | 56.0 % (1.16) | 27.7 % (2.30) | 29.5 % (2.47) | 37.8 % (2.48) | 48.7 % (2.01) | 51.0 % (3.41) | 98.4 % (0.26) |

- The models are fitted in closed form (the FPGA's equations without its grid) on
  a fitted clock; a hidden expiry is priced at its own time (its interval's clock
  and jump law). SSVI is the backbone's start, one skew for all expiries. Naive:
  linear in total variance between neighbouring quotes; the last kept quote's vol
  in the wings; for an expiry, the neighbouring expiries' mids, linear in time.
- A whole expiry is the hard case (its level and shape are its own): a fixed
  standardised moneyness instead of a fixed k gives 58.0 %, and a straight line
  in total variance between neighbours misses by up to 18 vol points.
- From 384, 377 and 340 (0.39 to 0.59 rms) to these numbers: each expiry its own
  backbone smile, the in-the-money quotes fitted by put-call parity, and the
  smoothness set by this test.

**End to end** (`python3 host/price.py --chain
rbergomi/data/deribit_btc_options_2026-10-09.csv`, on the board): the surface
(under 3 s), Bates with a law per interval (19 minutes), all 882 options priced.
The desk's mark is inside the spread for all 754 with time value, in-the-money
included, the board's Bates price for 694; Bates is 0.41 vol points rms from the
desk. (The run used the surface before its last changes; its desk column is
repriced with the current one.)

**How it is built** (`docs/design.md` section 8): a raw SVI smile per expiry,
fitted together with far-wing slopes rising with the expiry, so the unquoted
tails keep calendar order and positive density; started from eSSVI (Hendriks and
Martini), itself from SSVI (Gatheral and Jacquier). Per expiry a smooth
correction with a knot at every quoted strike; each quote is measured against its
own spread with a cost growing slowly far away, so one wrong quote cannot drag a
smile; the arbitrage conditions are penalties; a quote more than three
half-spreads from any arbitrage-free smile is dropped and named. From the
previous snapshot (`price.py --watch`, `live.py`) an unchanged chain moves at
most 0.01 vol points, in a quarter to a half of the time. The live chains'
smiles are smooth and carry on past the last quote as their quotes were going.
Between and beyond the listed expiries (`Surface.iv_at`): total variance linear
in time at a fixed k, constant vol outside, keeping calendars in order; on all
five chains the smiles in between pass the butterfly check.

Not yet: the FPGA's models are fitted to the surface (`--target desk`), not made
to reproduce it. That takes a local volatility, which breaks the strike scaling
that lets the engine price every strike in one march.

## From marks to a desk

**Greeks** (`price.py`, per one BTC in USD, `hestonfpga/pricing.py`): the desk's
(Black's at the desk's vol, sticky strike: delta, gamma, vega per vol point,
theta per day), and the FPGA model's delta and gamma off the same solve's grid
(each strike also sampled a tenth of a standard deviation either side; within
0.0005 and 0.1 % of the closed form at the median). `desk_delta_smile` combines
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

      instrument                   qty  vol %      mark        value    delta  gamma 1%   vega/pt  theta/day  mark: how, +- vol pts
      BTC-13OCT26-83000-P        20.00  25.36   0.00842       13,966  -10.178    3.9371     528.5    -2877.7  quoted +-1.57
      BTC-20NOV26-90000-C         4.00  35.76   0.01961        6,545    1.128    0.1137     374.8     -166.2  between expiries +-1.06
      ...
      total                                                   34,276   -9.941    3.2435     924.3    -2260.3

      forward       vol -10      vol -5      vol +0      vol +5     vol +10
         -10 %      158,600     154,872     151,980     149,887     148,482
          +0 %       -9,777      -4,746           0       4,512       8,829
         +10 %      -55,602     -49,104     -43,085     -37,543     -32,423

      explain: ... to now, 41.1 hours
        actual P&L -9,977   delta -4,024   gamma 167   vega -2,854   theta -3,345   residual 79

The self-test: no shock revalues to zero; 1 % of the forward and 1 vol point
revalue within 1 % of what the Greeks say; a known move (forwards +1 %, vols +1
point, an hour later) is explained to a residual of 55 USD out of 6,054.

**The marks against the trades that followed** (`host/check_marks.py`): the
desk's and Deribit's marks of a snapshot, read at each later trade's moneyness
(each expiry's forward moved with the index), against the trades' implied vols
from Deribit's public archive; trades within half a day of expiry left out (they
trade at vols like 999 %). In vol points:

| snapshot, trades after it | trades | desk: median distance | rms | Deribit's mark: median | rms | desk closer | within the snapshot's half-spread: desk | Deribit's mark |
|---|---|---|---|---|---|---|---|---|
| 9 October BTC, one hour | 408 | 0.31 | 1.24 | 0.32 | 1.25 | 205 | 275 of 403 | 291 |
| 11 October BTC, six hours | 229 | 0.28 | 0.99 | 0.34 | 0.97 | 111 | 176 of 225 | 158 |
| 11 October ETH, six hours | 97 | 1.06 | 2.60 | 0.95 | 3.42 | 47 | 53 of 95 | 57 |

The desk's marks are as good as the exchange's: closer about half the time, the
same median distance for BTC within a few hundredths, the same share within the
half-spread. The 11 October trades are saved, to rerun offline:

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

**PDE accuracy** against the closed form, vol points, worst over strikes to two
standard deviations; the *short* grid when the first expiry is under ten days
away, *wide* otherwise (`--grid`):

| worst case, vol points | 12 h | 1 d | 2 d | 7 d | 30 d | 6 m | 1 y |
|---|---|---|---|---|---|---|---|
| short grid, chain of 3 h to 7 d | 0.2 | 0.1 | 0.1 | 0.1 | | | |
| short grid, chain of 1 d to 1 y | | 0.7 | 0.2 | 0.2 | 0.1 | 0.3 | 0.3 |
| wide grid, chain of 1 d to 1 y | | 2.4 | 1.4 | 0.7 | 0.1 | 0.2 | 0.1 |

Fixed point costs under 2e-6 in price (`docs/design.md`). More than two standard
deviations above the forward, a call by parity degrades fast (4.2 vol points at
2.5 standard deviations a year out, vol-of-vol 5.5, many small jumps); the
mirrored solve (*Fit quality*, item 2) gives 0.10, for twice the engine time.

**Speed:** exact simulated cycle counts at 50 MHz, the same on the board's
counters (`board_check.py` compares them):

| | clock cycles | time |
|---|---|---|
| Heston solve, short-dated sample chain (7 segments, 50 steps, 55 quotes) | 1 752 617 | 35 ms |
| Bates solve, same chain | 5 002 125 | 100 ms |
| Heston calibration to that chain | 66 solves | 2.3 s |
| Bates calibration to that chain, from three starting points | 248 solves | 25 s |
| Bates solve, the whole live chain of 8 October (13 segments, 108 steps, 256 quotes) | 10 845 964 | 217 ms |
| Bates calibration to it, on the board | 324 solves | 70 s (92 s with the computer's share) |
| pricing the chain once calibrated | 1 solve per 256 strike-expiry points | |
| desk surface of the live chain of 9 October (11 expiries), on the computer | | 2.3 s; 0.5 s from the previous snapshot's |
| particle filter, one observation | 4 155 (4 159 with jumps) | 83 us |
| rough Bergomi solve, short-dated sample chain (6 expiries, 105 steps, 16 512 paths) | 293 766 | 5.9 ms |
| rough Bergomi calibration to that chain, on the board | 71 solves | 0.42 s (3.1 s in all) |
| rough Bergomi calibration to the live chain of 9 October (255 quotes, 175 steps, 262 144 paths), on the board | 99 solves | 15 s (26 s in all) |
| rough Bergomi path-dependent menu on that chain, two models, four seeds, on the board | 56 solves | 4.7 s (17.6 s in all) |

For rough Bergomi the 1 Mbaud link outweighs the engine: 29 of a calibration
solve's 35 ms are its words sent and histogram entries read, and a path-dependent
solve reads whole histograms (`rbergomi/docs/design.md`, 7.4).

**The computer's timing** (`tools/jitter.py`, `docs/jitter_report.txt`,
`jitter_runs/`; C on one core, `tools/cjobs.c`, within 1e-15 of the float64
models; the board's side: *Timing*). Quiet, its solves and marches vary by 0.2 to
4 % (standard deviation over mean), and its 38 us filter step takes about 3.5
times as long in a third of the runs, after its core went into a deep idle
state. With all cores busy, its Heston, Bates and LSV runs exceeded the board's
engine time in 16 to 44 % of cases. Pinned to a P-core at real-time priority
(no preemption, but its core's other thread and the shared cache and memory
still interfere): 1.2 to 2 times slower with its whole core kept free, 2.8 to 8
times without.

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

Timing is met in all four corners. The Bates build's jump-law table takes four
memory blocks, and it needed fitter seed 2 for hold (`quartus/README.txt`).
Yosys had estimated (`synth_intel_alm`, `python3 tb/yosys_estimate.py`,
`docs/size_estimates.txt`) the Heston and Bates builds at 36 800 and 39 900 LUT
cells (two to an ALM), 374 M10K blocks and 92 and 114 DSP blocks; Quartus packs
logic tighter, puts more delay lines into memory blocks and gives many 18 x 18
products their own DSP block. The cheap knobs if a build does not fit:
`quartus/README.txt`.

## What to expect from it

A complete, checkable implementation of non-trivial numerics in fixed-point
hardware, not a speed record. At one grid point, particle or path-step per
element per clock at 50 MHz, one desktop core running compiled C is faster (an
i9-14900K at 4.5 GHz): 2.5 ms for the sample chain's Heston solve (the engine
35 ms, 41 ms there and back over USB), 12 ms for an LSV march (94; 99), 38 us for
a filter observation (83 us; 2.1 ms). Rough Bergomi is the exception, 5.9 against
19 ms (each of its six lanes finishes a path-step, three random numbers, an
exponential and a square root, every clock), though over the 1 Mbaud link its
histograms make it 47 ms there and back.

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
