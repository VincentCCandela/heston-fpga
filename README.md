# Heston, Bates, rough Bergomi and LSV on a Cyclone V GX: option pricing and a volatility filter

Four engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7)
and the software for an Ubuntu computer that feeds them market data.

- **PDE engine.** Prices a whole option chain - every strike and expiry - in
  one solve of the pricing equation, under Heston or Bates (Heston plus
  jumps, for short-dated options). The computer calibrates the model by
  asking for solves, then has every listed option priced.
- **Particle filter.** Tracks the spot variance from the stream of trades,
  one trade at a time, with or without jumps.
- **Rough Bergomi Monte Carlo engine** (`rbergomi/`). Rough Bergomi has no
  PDE and no closed form, so this engine simulates paths: six lanes, one
  path-step per clock in each. One solve still prices every strike of every
  expiry, and path-dependent options too: barriers, touches, lookbacks,
  Asian and forward-start options. It has its own model, RTL, tests, host
  software, bitstream and README (`rbergomi/README.md`).
- **LSV engine** (`lsv/`). Local-stochastic volatility: Heston's variance
  times a leverage function that makes the model reprice the desk's marks
  (below). The engine marches the joint density of (x, v) forward, fits the
  leverage at every step and evaluates the local variance from the surface
  on chip; one march prices every strike and expiry. A second density on the
  chip, marched with the same leverage, gives the model's spot greeks and
  barrier options (knock-outs, knock-ins, touches; continuous or daily
  fixings). A backward march with early exercise prices American options:
  US stock and ETF options, marked from Alpaca's or Cboe's chains with their dividends.
  It has its own model, RTL, tests, host software, bitstream and README
  (`lsv/README.md`).

The PDE engine and the filter share a bitstream, which comes in two
variants (*Bitstreams*, below). The rough Bergomi and LSV engines have a
bitstream each. The board runs one bitstream at a time, and all of them speak
the same serial protocol.

Next to the engines' prices the computer puts a desk's marks: an
arbitrage-free volatility surface fitted to the market's bid-ask spreads in
a second or two, inside them for 99.5 to 100 % of the quotes, and for 95 to
99 % of quotes it was not given (*Desk-ready marks*, below). The FPGA's
models are the dynamics; the surface is what a desk would book vanillas at.

## How it is wired

The models' engines are on the board either way. What differs is who fetches
the market data and runs the work around the engines: the board on its own,
fetching over Wi-Fi and running the strategy itself (this branch), or the
computer as the board's network card, which is how the rest of this README
runs it.

**The board alone** ([docs/all_on_board.md](docs/all_on_board.md)). An ESP-01S
Wi-Fi module on the board's 40-pin header (JP9) fetches the market data
itself, over HTTPS: Alpaca's market clock, the six stocks' prices, daily bars,
dividends, option chains and open interest, and the Treasury's yield curve. A
processor inside the FPGA (a 50 MHz RISC-V with a floating-point unit, next to
the engines) runs the whole strategy: each stock's dividends and borrow, its
volatility surface, the model's fit and prices on the engine, the candidates,
the orders and their paper fills. The computer loads the board's program and
then only listens: it reads the board's orders and reports over USB and writes
them down.

    internet --> Wi-Fi router --> ESP-01S --UART--> C5G board ---USB---> Ubuntu computer
                                  (fetches the       (its processor runs   (reads the orders
                                   data: HTTPS)       the strategy, the     and reports, and
                                                      engine the model)     writes them down)

- **The board never waits for the computer.** It writes its records into two
  ring buffers in its memory, one for the orders and fills and one for the
  rest. The computer's reader (`tools/board_listen.c`) looks at them about
  1,000 times a second and knows exactly what, if anything, it missed.
- **The module and the processor keep in step over the UART.** The module
  never sends more than the processor has room for (`esp01s/main/credit.c`,
  `sw/plat_board.c`). Either side can restart: the round in progress is
  dropped, and the two are in step again for the next one.
- **Set up as the fetcher, the module has no `hft-c5g.local` name.** Its status
  page is at its address on your network (`esp01s/README.md`, *The board's
  fetcher*). The processor's bitstreams (`*_soc_c5g.sof`) do not read SW0: the
  module is always the processor's.
- **After a power cut** the board starts from the bitstream in its flash, the
  LSV build without the processor (`lsv/README.md`): the computer loads the
  processor's bitstream and the strategy's program again over the USB cables.

How long each step takes on the board, live: *The board alone*, under *Timing*.

**The computer as the board's network card.** The computer reads the feeds,
fits the surfaces, calibrates and prices, and sends the engines their work over
USB:

    internet --> modem --> Ubuntu computer --USB--> C5G board
                           (network card           (runs the models)
                            for the board)   <--USB-- results

The board cannot be plugged into a modem or router by cable, and this is
hardware, not a missing feature:

- Both USB sockets on the board are the kind that plugs *into* a computer:
  the programming cable (USB-Blaster) and a USB-to-serial bridge (FT232R).
  Neither can drive another device, and the board has no Ethernet jack.
- A modem's USB port is either the same kind (square, Type-B: it wants a
  computer too) or a socket for a storage stick or printer (flat, Type-A).
  If yours is the square kind, plug it into the computer: Ubuntu should use
  it as a network card.
- Every free data feed is encrypted (HTTPS, secure websockets). Reading
  them takes a processor with a TLS library: the computer here, the ESP-01S
  in the board-alone setup above.

**Or over Wi-Fi, the module as the link.** With the ESP-01S set up as the link
rather than the fetcher (its settings choose, not its firmware:
`esp01s/scripts/flash.py` without `--fetch`) and SW0 up, the board is on your
network instead of on a USB cable, and every tool of every build reaches it
with `--port tcp:hft-c5g.local` (`esp01s/README.md`). The module then passes
the same bytes the USB cable carries; the computer still reads the feeds,
calibrates and prices.

    internet --> modem --> a computer on --Wi-Fi--> ESP-01S --UART--> C5G board
                           your network

What the link costs in time is small next to the internet itself:

| leg | time |
|---|---|
| venue to your computer | tens of milliseconds; Deribit's free trade feed is batched every 100 ms |
| USB there and back, and the filter | 2.0 ms median, 3.0 ms at the 99th percentile, 3.1 ms at most (measured on the board by `host/board_check.py`, 300 round trips; 0.08 ms of it is the filter) |
| Wi-Fi there and back through the module, and the filter | 8.5 ms median, nearly all of it the network (`host/board_check.py --port tcp:hft-c5g.local`, *Status*) |

The software on the computer keeps three kinds of work apart (`host/live.py`):

- **Fast path, synchronous.** A trade comes off the socket, becomes one
  observation, goes to the filter, and the answer is back before the next
  trade is looked at. Nothing else is in that loop.
- **Slow path, in the background.** The option chain is fetched, the desk
  surface fitted, the model calibrated and every option priced in a second
  thread. It shares the USB link in pieces of at most 512 bytes, about 5 ms
  at 1 Mbaud, and never holds it while the PDE engine works, so the fast path
  does not wait for it.
- **Saving, asynchronous.** Everything that goes to disk is queued and
  written by a third thread. A slow disk makes the queue longer, nothing
  else.

## Status

**Verified on the board.** The Bates build (`bates_c5g`), compiled with
Quartus Prime Lite 24.1std on Ubuntu 24.04, runs on the C5G:
`host/board_check.py` finds every result word, status word and cycle count
identical to the simulator: Heston and Bates solves on both grids (Bates with
one jump law, an intensity per expiry interval and a law per interval), 300
filter observations, and both engines at once. The build was rebuilt on 10
October with a jump law per segment (`quartus/README.txt`). It calibrates to the live
Deribit BTC chain and prices it (*A real session*, below). Two things in
Quartus needed working around, both described in `quartus/README.txt`: the
fitter runs on one processor (with several it crashed), and the v-direction
solver has a little logic in front of its multipliers so that Quartus
cannot feed them through the DSP blocks' input chain. Quartus had built that
chain one register short, and the board's prices were then a little off
with moderate parameters and far off with a large vol-of-vol.

**Rough Bergomi, verified on the board as well** (`rbergomi/`). Its own
check, `rbergomi/host/board_check_rb.py`, finds every word of 17 solves
identical to its simulator: about 95 000 histogram words, path-dependent
solves included, every status word and every cycle count. A whole
calibration on the board is identical to the simulator's to the last bit.
It calibrates to the live Deribit BTC chain on the board (*A real session*,
below).

**LSV, verified on the board as well** (`lsv/`, 2026-10-11/12 and 17, build
"LSV3"). Its board check, `lsv/host/board_check_lsv.py`, finds every price,
every row of each final marginal and the flags of 29 marches identical to the
bit-accurate model: the marches of five saved chains (one with an expiry an
hour away, which gets a march of its own, and SPY's), the greeks' marches,
those of two barrier options (one with daily fixings) and those of two
surfaces that the greeks and the vega move; and every node of 16 backward
marches with early exercise (American puts and calls). On the board the
model reprices the desk marks to 0.021-0.027 vol points rms. It puts as many quotes inside
the market's spread as the marks do, give or take two: 407, 396 and 349 of
441, 433 and 360. A chain takes 0.7 s. A live chain takes about 8 s: fetched
from Deribit, its surface fitted on the computer, then its Heston part fitted
on the engine and the chain priced. The LSV build runs its link at 2 Mbaud;
the other builds run at 1 Mbaud. A chain's greeks take 3 s under three smile
dynamics (sticky strike and sticky moneyness with the leverage refitted on the
engine, and the model's own); a barrier option takes about 3 s, its greeks
8-15 s and its vega per expiry 24-44 s; against a Monte Carlo of the same model its knock-outs agree to
0.0002 of the forward and its no-touch probabilities to 0.001-0.003
(`lsv/docs/products_validation.txt`). It prices every expiry from 15 minutes
away, the day's own options included. As a service (`lsv/host/lsv_service.py`)
it marks BTC and ETH every few minutes, holds its stochastic part between
daily refits, and prices and checks three reference barrier options every
cycle, with a deep check against float64 and a Monte Carlo every hour.
`lsv/host/lsvctl.sh` starts it, stops it, reports on it and installs it
permanently. `lsv/docs/service.md` explains each step, and shows how to view
the results while it runs and afterwards. `lsv/host/paper.py` trades on
paper: crypto options simulated on Deribit's live market, and US stock options
in Alpaca's paper account (`lsv/docs/paper.md`). Those are American: an
option takes two backward marches on the engine, with the exercise and
without, about 0.4 s (`lsv/docs/design.md` section 13), and the service marks
the account's stock options every few cycles.

**Every bitstream over Wi-Fi as well** (`esp01s/`, 22 November). With an
ESP-01S on the board's header JP9 and SW0 up, the board is on the network
(`--port tcp:hft-c5g.local`), through the same module firmware as the
`hft_fpga` repository's. On the board, all of it through the module:
`board_check.py` (Bates build) and `pde_field_probe.py` agree with the
simulator word for word, and one filter observation there and back takes
8.5 ms (median, against 2.0 ms over USB), nearly all of it the network;
`board_check_rb.py` agrees word for word, and the live BTC chain was fitted
on the rough Bergomi build; `board_check_lsv.py` agrees word for word on BTC
11 Oct, through the LSV build's converter between the module's 1 Mbaud and
its own 2 Mbaud, and a live LSV chain took 11 s; `esp01s/test/link_check.py`
(flow control under a forced stall, one client at a time, no byte lost)
passes with all three. With SW0 down every bitstream passes its board check
over USB too, as fast as before the link (2.0 ms for one observation there
and back).

**Checks that need no reference** (22 November). Next to the comparisons
with the bit-accurate models, the closed forms and the market, the LSV and
rough Bergomi evaluations check their prices against nothing but themselves:
no closed form, no Black-Scholes, no market (`host/hestonfpga/reference_free.py`).
- **Static arbitrage**, in strike and expiry, in units of the forward.
- **LSV:** each march's final marginal has its mass exact to the last bit,
  its mean forward 1 and no negative mass.
- **Rough Bergomi:** E[F_T/F_0] is 1 within its standard errors, and every
  price's Monte Carlo error comes from repeats with independent seeds.

On the board the same day, the live BTC chain was clean on all of them under
both models. The rough Bergomi prices carried a median Monte Carlo error of
0.7 % of the price at 262 144 paths.

**The better fits of *Fit quality* (below) were made on the board.** Bates
with a jump law per interval ran on the rebuilt Bates bitstream; on it, the
one-law fits come out exactly as on the one before. The Bates fit of the
live chain on its clock ends at the same parameters, in the same 376 solves,
on the board and on the simulator. Both board checks still agree with their
simulators word for word (the rough Bergomi one now with a solve of the
kernel with a cutoff).

**Desk-ready marks, on the computer** (*Desk-ready marks*, below).
`price.py` and `live.py` also fit an arbitrage-free surface to the bid-ask
spreads of every chain they get, and price every option on it next to the
FPGA model. On five saved chains it puts 99.5 to 100 % of the quotes it is
fitted to between bid and ask (Deribit's own mark: 97.8 to 100 %), and 95
to 99 % of quotes it was not given; it passes the static-arbitrage checks
and takes one or two seconds, half a second from the previous snapshot. The
self-test checks all of that, a known surface recovered from noisy quotes,
and wrong quotes. In `price.py`'s table of the live 9 October chain, with
Bates calibrated on the board, the desk's mark is inside the bid-ask spread
for all 754 options with time value.

**`host/live.py`, live, on the board** (11 October, 04:03 to 04:13 UTC).
Deribit's BTC perpetual trades went into the board's filter: 436 trades, 113
observations. From a trade's arrival to the filter's answer took 2.3 ms at
the median and 7.5 ms at the longest, 83 us of it on the chip. Every five
minutes a whole chain was fetched in the background, without holding up the
filter:
- the desk surface, in 1.4 s and then 0.6 s, put 399 of 401 and 397 of 400
  quotes between bid and ask;
- Bates with one jump law was calibrated on the board, in 223 s and then,
  from the first fit, in 28 s;
- all 866 options were priced with their Greeks in 7 more solves.

The filter's vol (14.9 %) and the options' at-the-money level (14.4 %) came
out together, above the 9.3 % realised in those ten minutes. The run found
one bug, since fixed: `--save` did not create the folder it saves the
chains in.

**Verified, in simulation.** Every RTL block reproduces an integer Python
model bit for bit: all table words, the whole field after every segment, all
particles, every reply byte at the serial pins of both builds, even the
cycle counters. The models are in turn measured against float64 and the
closed-form Heston and Bates prices. `python3 tb/run_all.py` reruns all of
it; `docs/test_report.txt` is what it printed here, on Ubuntu 24.04 with the
versions of Python, numpy and scipy that Ubuntu 24.04 ships. The rough
Bergomi engine is checked the same way by its own suite,
`python3 rbergomi/tb/run_all.py` (34 steps, numpy and Icarus Verilog only;
`rbergomi/docs/test_report.txt`).

**Not done. Treat everything on this list as untested.**

- The **Heston build** (`heston_c5g`) was compiled and on the board for the
  first time on 22 November, with the ESP-01S link: `board_check.py` passes
  word for word (`quartus/README.txt`), but it has not been used for
  anything else. The 100 MHz option has not been compiled: the Bates build's
  longest path is about 12 ns, more than a 100 MHz clock allows.
- **Only Deribit's trade feed has been run live** (`host/live.py`, above).
  The Coinbase, Kraken and Binance feeds were checked against each venue's
  documentation and are tested against local servers that speak those
  formats.
- `host/setup_ubuntu.sh` itself has only been run in its report-only mode.
- The ITCH reader is written from the specification and tested only on
  files produced by its own encoder.

**Not built**, although the original sketch had them: HDMI output, a feed
handler on the chip (the computer parses the feeds - see above), a replay
buffer in the board's LPDDR2.

## Timing: the board against the computer

Each engine's job run again and again with the same inputs, on the board and on
the computer alone. **The board** (23 November, over USB): the whole job there
and back as the computer timed it, and its three parts - the computer's own
work (building the words to send, reading the reply), the link (the bytes on
the wire and the USB bridge) and the engine (its own count of its clock
cycles). **The computer**: the same job alone, in C on one core of an
i9-14900K (`tools/cjobs.c`), unloaded (22 November, no other programs open).
Mean ± standard deviation of the run time:

| job | board, there and back | the computer's work | the link | the engine | computer alone (C), unloaded |
|---|---|---|---|---|---|
| filter observation | 2.111 ms ± 315 µs | 53.75 µs ± 15.4 µs | 1.974 ms ± 315 µs | 83.02 µs ± 0 | 65.14 µs ± 42.6 µs |
| Heston solve | 40.96 ms ± 45.9 µs | 182.9 µs ± 22.6 µs | 5.725 ms ± 50 µs | 35.052 ms ± 0 | 2.501 ms ± 105 µs |
| Bates solve | 105.9 ms ± 95.2 µs | 214.7 µs ± 37.5 µs | 5.656 ms ± 94.8 µs | 100.04 ms ± 0 | 12.28 ms ± 214 µs |
| rough Bergomi solve | 47.04 ms ± 471 µs | 12.35 ms ± 483 µs | 28.81 ms ± 180 µs | 5.8753 ms ± 0 | 19.37 ms ± 109 µs |
| LSV fine march | 98.91 ms ± 72.8 µs | 489.2 µs ± 45.9 µs | 4.879 ms ± 84.7 µs | 93.54 ms ± 0 | 12.07 ms ± 83.5 µs |
| LSV coarse march | 163.9 ms ± 341 µs | 785.6 µs ± 301 µs | 6.167 ms ± 82 µs | 156.93 ms ± 0 | 19.51 ms ± 181 µs |

Unloaded, the computer is faster for every job once the board's whole round
trip is counted; for rough Bergomi, whose engine alone is faster (5.9 ms
against 19.4), the link (28.8 ms, its histograms coming back at 1 Mbaud) and
the computer's work (12.4 ms) decide it. The engine itself never varies: every
run of a job took the same number of clock cycles (6 310 runs), with other
parameters and with the computer busy. Around it the link and the computer's
own work vary by 0.07 to 1 % of the mean for the solves and marches, and by
15 % for the filter observation, whose 2.1 ms round trip is nearly all link.
With every core of the computer busy, the board's round trip still varies by
under 3 % for the PDE and LSV jobs, while the computer alone varies by 15 to
46 %; its slowest run is then longer than the board's slowest round trip for
Bates, rough Bergomi and the LSV marches, not for the Heston solve or the
filter observation. That table, and every condition with medians,
percentiles and the slowest runs: [docs/timing.md](docs/timing.md) (in
seconds: [docs/timing.csv](docs/timing.csv)); the report:
[docs/jitter_report.txt](docs/jitter_report.txt); the samples: `jitter_runs/`.
Over Wi-Fi the link takes longer and varies more (one filter observation:
8.4 ms at the median against 2.0 over USB); the engine's clock counts are the
same.

### The board alone

The same six jobs with neither the computer nor the link in them (24 November;
the experiment of [docs/all_on_board.md](docs/all_on_board.md)): the board's own
processor - a 50 MHz RISC-V with a floating-point unit, in the FPGA beside the
engine - makes the job's words, starts the engine, reads the results and turns
them into prices, timed by its clock-cycle counter around the whole job
(`tools/jitter_alone.py`, `sw/timing.c`). The three ways side by side, mean ±
standard deviation (the first two columns are the table's above):

| job | all on the computer (C), unloaded | computer and board, there and back | board alone | of it its processor's work | of it the engine |
|---|---|---|---|---|---|
| filter observation | 65.14 µs ± 42.6 µs | 2.111 ms ± 315 µs | 208.3 µs ± 1.77 µs | 125.2 µs | 83.10 µs |
| Heston solve | 2.501 ms ± 105 µs | 40.96 ms ± 45.9 µs | 36.70 ms ± 0.931 µs | 1.652 ms | 35.052 ms |
| Bates solve | 12.28 ms ± 214 µs | 105.9 ms ± 95.2 µs | 102.0 ms ± 1.49 µs | 1.955 ms | 100.04 ms |
| rough Bergomi solve | 19.37 ms ± 109 µs | 47.04 ms ± 471 µs | 1.487 s ± 0.367 µs | 1.481 s | 5.8753 ms |
| LSV fine march | 12.07 ms ± 83.5 µs | 98.91 ms ± 72.8 µs | 100.7 ms ± 1.94 µs | 7.170 ms | 93.495 ms |
| LSV coarse march | 19.51 ms ± 181 µs | 163.9 ms ± 341 µs | 168.6 ms ± 2.92 µs | 11.73 ms | 156.85 ms |

Without the link the board alone takes a tenth of the computer and board's time
for a filter observation, and 4 % and 10 % less for a Bates and a Heston solve.
An LSV march takes 2 to 3 % longer: the processor makes and writes every word of
it each time, which over USB were on the board already. A rough Bergomi solve
takes 32 times as long: the processor fits the kernel's exponentials for every
solve (1.02 s) and inverts the quotes' implied vols, work the computer does in
12 ms. The computer alone is the fastest for all six (its rough Bergomi column
is the simulation only, without that fit and those vols). The board alone is the
steadiest: standard deviations of 0.4 to 3 µs, and nothing the computer does
reaches it. Every result is, to the bit, what the computer's clients get from
the bit-accurate models (rough Bergomi's, whose kernel fit is a lighter one:
what the same C gets). What differs in the jobs - the filter is the Heston
processor build's, 4 x 1024 particles where the other two columns have 2 x 1024;
the LSV marches use the smiles' raw SVI, with no correction pieces to walk
(a few thousand clocks fewer) - and every number: [docs/timing.md](docs/timing.md).

**A whole cycle of the option-selling strategy** (`lsv/docs/strategy.md`): six
names, from recorded chains to orders, one run each on the same inputs. The
computer and board run it two ways: the Python strategy with its full numerics
(23 November), and the board's own C program, whose numerics are the lighter ones
of `sw/README.md`, run on the computer with the engine over USB (24 November).
The board alone runs that same program (25 November), the recorded inputs fed to
it in the ESP-01S's place, and every number it gives is the same. Its orders and
reports go into ring buffers that the computer reads as it likes: the board does
not wait for it. No cycle has been run on the computer alone: the prices come
from the engines.

| model | computer and board: the Python strategy | computer and board: the board's program | board alone | of it the model's fits and prices |
|---|---|---|---|---|
| Heston | 129.5 s | 46.1 s | 377.8 s | 50.8 s |
| Bates | 2,135.2 s | 330.9 s | 649.6 s | 322.0 s |
| LSV | 192.0 s | 34.8 s | 403.0 s | 63.9 s |
| rough Bergomi | no such path | 16.6 s | 845.0 s | 543.2 s |

Most of the rest, 280 to 304 s, is the board's processor working out the
forwards, the European equivalents and the desk surfaces of the six names, which
the computer does in 0.04 s. Live, with the ESP-01S fetching, an LSV cycle took
705 and 709 s (24 November, after the close): 392 and 396 s of them the
processor's, the other 313 s waiting for the module's 39 requests and their
data. The other three models have not run live. With the same 313 s Heston's
cycle would take about 670 s, Bates' about 940 s and rough Bergomi's about
1,140 s. The next cycle starts as soon as one has ended.

**Live with the market open, 25 November.** The board ran the LSV strategy
through the whole session by itself: 31 cycles back to back from 9:30:06 to
16:03:59, 719 to 799 s each, 405 to 480 s of them the processor's. Each name's
work, from the moment all of its data has arrived to its book (and, since that
evening, its orders), the mean over the 31 cycles, from the stage times each
book record carries:

| name | the carry (dividends and borrow) | the European equivalents of the American quotes | the desk surface (the volatility surface's fit) | the model's fit and prices (the engine) | all |
|---|---|---|---|---|---|
| SOFI | 12.6 s | 19.2 s | 50.1 s | 13.4 s | 95.4 s |
| F | 9.1 s | 10.8 s | 26.8 s | 9.4 s | 56.1 s |
| AMC | 5.8 s | 6.4 s | 27.1 s | 10.1 s | 49.7 s |
| INTC | 5.2 s | 30.2 s | 38.0 s | 18.1 s | 91.6 s |
| PFE | 13.9 s | 12.4 s | 26.0 s | 9.7 s | 62.1 s |
| T | 16.9 s | 16.1 s | 39.3 s | 11.3 s | 83.6 s |

A name takes 39 to 111 s, 71 s at the median. The model's fit and prices are the
smaller part, 9 to 18 s on average; the rest is the processor preparing the
model's inputs, which the computer does in about 0.03 s for all six names. The
desk surface is the largest step, 41 to 54 % of a name's time on average. From
the newest option quote's time stamp to the book it is 59 to 187 s (68 to 152 s
at the names' medians), the two stalls of Alpaca's quotes that afternoon aside:
the module goes on downloading a name's data, the rest of its chain and its open
interest, for 20 to 135 s after that quote, 40 s at the median.

## Correctness: how the results are checked

Every engine is checked against a bit-accurate integer model of itself, on the
board and, down to every bit of the RTL, in simulation; the models in turn
against float64, the closed forms, Monte Carlo and the market:

| what | against | result | the record |
|---|---|---|---|
| the board, every build | the bit-accurate simulator: `host/board_check.py`, `rbergomi/host/board_check_rb.py`, `lsv/host/board_check_lsv.py` | every price, status word and clock count identical: Heston and Bates solves on both grids, 600 filter observations, both engines at once; 17 rough Bergomi solves; 33 LSV marches and 16 backward (American) ones | [docs/board_report.txt](docs/board_report.txt), [rbergomi/docs/board_report.txt](rbergomi/docs/board_report.txt), [lsv/docs/board_report.txt](lsv/docs/board_report.txt) |
| the RTL | the integer models: `tb/run_all.py`, `rbergomi/tb/run_all.py`, `lsv/tb/run_all.py` | bit for bit: every table word, the field after every segment, every particle and histogram word, every reply byte at the serial pins, the clock counters | [docs/test_report.txt](docs/test_report.txt), [rbergomi/docs/test_report.txt](rbergomi/docs/test_report.txt), [lsv/docs/test_report.txt](lsv/docs/test_report.txt) |
| the integer models | float64 | the PDE engine within 2e-6 in price, LSV within 2e-7; rough Bergomi against float64, an exact (Cholesky) simulation and Black-Scholes | `docs/design.md`, `lsv/README.md`, `rbergomi/README.md` |
| the PDE engine | the closed-form Heston and Bates prices | at worst 0.1 to 0.7 vol points on the short grid, up to 2.4 on the wide grid a day out (*Numbers*) | `docs/design.md` |
| LSV | a Monte Carlo of the same model; the desk's marks | knock-outs within 0.0002 of the forward, no-touch probabilities within 0.001 to 0.003; the desk's marks repriced to 0.021 to 0.027 vol points rms | `lsv/docs/products_validation.txt`, `lsv/README.md` |
| LSV and rough Bergomi prices | nothing: no model, no market (`host/hestonfpga/reference_free.py`) | no static arbitrage; LSV's marginals exact in mass and E[e^x] = 1; rough Bergomi's E[F_T/F_0] = 1 within its standard errors | *Checks that need no reference* (*Status*) |
| the computer's C jobs (*Timing*) | the float64 models: `tools/cjobs.py` | within 1e-15 | [docs/jitter_report.txt](docs/jitter_report.txt) |

**The checks as figures** (`docs/correctness/`, 23 November). Four of them come
from runs on the board that day, each on its build (`tools/correctness.py pde`,
`lsv` and `rb` write the data next to the figures); the Monte Carlo one is drawn
from `lsv/docs/products_validation.txt`. `python3 -s tools/correctness.py plot`
redraws them all without a board.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_closed_form-dark.png">
  <img alt="The PDE engine's smiles on the board against the closed form, and its worst error at every expiry on both grids" src="docs/correctness/pde_closed_form.png">
</picture>

The PDE engine's Heston and Bates prices on the board fall on the closed form's
smiles. The worst error at each expiry is the table in *Numbers*: 0.63 vol
points at one day on the short grid and 1.92 on the wide one in exact implied
vols, 0.7 and 2.4 measured to first order as the table does. All 2,708 prices
are the simulator's, bit for bit.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_error_budget-dark.png">
  <img alt="The PDE engine's error split into the board's fixed point and the grid and time steps" src="docs/correctness/pde_error_budget.png">
</picture>

Of that error the board's fixed point is at most 4.6e-7 of the strike, under
the 2e-6 the table gives; the rest is the grid and the time steps, which float64
has as well.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/lsv_vs_market-dark.png">
  <img alt="LSV on the board against the market's bid and ask and the desk's marks, BTC 11 October" src="docs/correctness/lsv_vs_market.png">
</picture>

LSV on the board reprices the desk's marks to 0.027 vol points rms, and 396 of
the 400 two-sided BTC quotes come out inside the market's spread (ETH: 0.025,
349 of 349).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/lsv_monte_carlo-dark.png">
  <img alt="LSV barrier options against a Monte Carlo of the same model, at 120 and 400 time steps" src="docs/correctness/lsv_monte_carlo.png">
</picture>

The barrier products against a Monte Carlo of the same model: at 400 steps every
knock-out within 2.0 basis points of the forward and every no-touch probability
within 0.33 points; at 120 steps up to 4.3 basis points and 0.87 points.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/reference_free-dark.png">
  <img alt="Checks that need no reference: LSV's final marginals, the chain's calls, rough Bergomi's martingale" src="docs/correctness/reference_free.png">
</picture>

With nothing to compare against: each LSV march's final marginal holds its mass
to the last bit and its forward to 8.4e-7, the chain's 433 prices break no
static-arbitrage bound, and rough Bergomi's forward averages to 1 within 2.3
standard errors at every expiry.

**More checks, most of them needing no reference at all** (23 November, each
on its build: `tools/correctness.py pde-more`, `lsv-more` and `rb-more` write
`docs/correctness/*_more.json` and `lsv_hedging.json.gz`, and `plot` draws the
figures below):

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

Each price computed twice, at two resolutions: the gap is an error bar that
needs no closed form. On the PDE engine it tracks the closed form's verdict;
on rough Bergomi at H 0.01 it shows the time step, not the paths, limiting
the accuracy.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/pde_identities-dark.png">
  <img alt="The PDE engine against identities of its models: put-call symmetry, expected variance, static arbitrage" src="docs/correctness/pde_identities.png">
</picture>

Identities that hold whatever the price: two solves that must give the same
price, smiles that must integrate to the model's expected variance, and fitted
chains free of static arbitrage.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/greeks-dark.png">
  <img alt="Greeks two ways: vega against two solves, gamma against the bump, LSV's gamma at three bumps" src="docs/correctness/greeks.png">
</picture>

The greeks two ways: the engine's vega against bumped solves, and where the
fixed point starts to show in a finite-difference gamma.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/american_bounds-dark.png">
  <img alt="American options: early-exercise premiums under four carries" src="docs/correctness/american_bounds.png">
</picture>

American prices against bounds no model can break: positive premiums where
theory allows them, zero within 0.07 basis points where it does not.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/filter_calibration-dark.png">
  <img alt="The particle filter's calibration: PIT histogram, standardised returns, autocorrelation of their squares" src="docs/correctness/filter_calibration.png">
</picture>

The particle filter scored by its own forecasts: on the recorded morning it is
not calibrated. Its arithmetic is the simulator's, bit for bit, so the fault is
most likely the model it is given: no jumps, and volatility that moves too
slowly for those minutes.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/monte_carlo-dark.png">
  <img alt="Monte Carlo health: standard error against paths, the skew's power law, the rough driver, the random draws, the expected variance" src="docs/correctness/monte_carlo.png">
</picture>

Rough Bergomi against what its model fixes: the noise falls as one over the
square root of the paths, the skew carries the roughness H, the draws are
normal and independent, and the prices integrate to the forward variance curve.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/correctness/model_quality-dark.png">
  <img alt="The models on data they were not fitted to: delta hedging, fits carried forward in time" src="docs/correctness/model_quality.png">
</picture>

How good the models are, not the arithmetic: on these two days LSV's deltas
hedge no better than Black-Scholes at Deribit's marks (valued at those same
marks), and a fit carried forward a few hours costs up to a vol point.

## Getting started on Ubuntu 24.04

    ./host/setup_ubuntu.sh --check     # what is installed, what is missing; changes nothing
    ./host/setup_ubuntu.sh             # Ubuntu's own packages, access to the serial port (asks for sudo)

**Without a board** - everything below runs on a bit-accurate simulator of
the FPGA behind the same register interface and serial protocol, and says so
in its first line:

    python3 host/selftest.py --quick   # the host software, about six minutes
    python3 host/risk.py --book host/data/sample_book.csv --chain host/data/deribit_btc_options_2026-10-11.csv
    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv --hours 6 \
                                --trades host/data/deribit_btc_option_trades_2026-10-11.csv
    python3 host/price.py --chain host/data/deribit_btc_options_2026-10-06_short.csv --model heston
    python3 host/live.py --plot replay.png        # replay a recorded morning through both engines
    python3 rbergomi/host/price_rb.py --chain host/data/deribit_btc_options_2026-10-06_short.csv   # rough Bergomi

The RTL tests also need the two simulators, which Ubuntu 24.04 has in the
versions used here (`sudo apt install iverilog verilator`):

    python3 tb/run_all.py              # everything: 44 steps, about 27 minutes on two cores
    python3 tb/run_all.py --quick      # shorter schedules: about 15 minutes
    python3 rbergomi/tb/run_all.py     # the rough Bergomi engine: 35 steps, about eight minutes
    python3 -s lsv/tb/run_all.py       # the LSV engine: 42 steps, about an hour (needs Verilator too)

**With the board:**

1. Compile and program one of the two bitstreams (`quartus/README.txt`).
2. Connect the board's **UART-to-USB** socket to the computer. The tools find
   it by themselves (`--port /dev/ttyUSB0` names it, `--port sim` forces the
   simulator).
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
both implied volatilities, for every option. Next to them are the desk's
marks (*Desk-ready marks*, below): `--target desk` fits the model to them
instead of to Deribit's marks, `--no-desk` leaves them out.

**Rough Bergomi on the board.** Program
`rbergomi/quartus/output_files/rbergomi_c5g.sof` instead (compile it in
`rbergomi/quartus/` if it is missing, `rbergomi/README.md`) and use its
tools with `--port auto` (or `--port tcp:hft-c5g.local`, over Wi-Fi):

    python3 rbergomi/host/board_check_rb.py --fit               # board against simulator, word for word, and a fit
    python3 rbergomi/host/price_rb.py --live BTC --port auto     # fetch the BTC chain now, calibrate, price
    python3 rbergomi/host/exotics_rb.py --live BTC --port auto   # then barriers, touches, lookbacks, Asians

Programming one bitstream replaces the other, and a `.sof` is lost at power
off. With another bitstream on the board, `board_check_rb.py` stops and says
so; the other rough Bergomi tools say so on their first line and run on the
simulator.

**LSV on the board.** Program `lsv/quartus/output_files/lsv_c5g.sof` (compile
it in `lsv/quartus/` if it is missing, `lsv/README.md`), then (`--port
tcp:hft-c5g.local` instead of `--port auto` over Wi-Fi):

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

**Both models on the board at once?** The Bates build is exactly that. Bates
with the jump intensity at zero *is* Heston, and the engine was built so that
it then produces the Heston build's bits, in the Heston build's time
(verified in simulation). So one bitstream compares the two models on the
same chain - `python3 host/calibrate.py --model both` - and the switch is a
register, per solve.

What does not fit next to the jump unit is the *larger filter*: jump unit
plus 4 x 1024 particles came to an estimated 430 of 446 memory blocks, 134
of 150 multipliers and 79 % of the logic in Yosys
(`python3 tb/yosys_estimate.py --build bates --pf-p 4`), and the real fit of
the Bates build with 2 x 1024 already takes 425 memory blocks and all 150
DSP blocks. The Bates build therefore carries 2 x 1024, which on a simulated
path with jumps tracks as well as 4 x 1024 (`python3 model/exp_pf_jumps.py`).
The Heston build is for when you want the larger filter and no jumps.

**Rough Bergomi next to them?** It would not fit: its six lanes take 126 of
the 150 DSP blocks, and the Bates build already uses all 150. So it is a
bitstream of its own, and the board runs it instead of the other two. Its
5.9 ms buys Monte Carlo prices with sampling error: on the live chain 0.4
to 0.5 vol points per quote at 16 384 paths and about 0.1 at 262 144, the
count it uses on the board (`rbergomi/docs/design.md`, 7.5).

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
weekend itself takes a clock in which weekend hours count for less, a
change to how the host turns dates into model time. That is now done: the
models run on a business-time clock fitted with them (*Fit quality*, below).

A Bates solve of the whole chain takes 217 ms rather than 100: the explicit
jump term keeps `lam dt` at or below 1 for the largest jump intensity the
search may try (100 a year), which stretches the 50 time steps to 108 for a
chain out to a year.

**All three models on one live chain, 9 October, on the board.**
`rbergomi/host/price_rb.py --live BTC` fetched 960 options at 06:59 UTC and
kept 255 out-of-the-money quotes in 11 expiries, from 1 to 350 days. Heston
and Bates were fitted to the same quotes on the Bates build
(`host/calibrate.py --model both`; the quotes are in `rbergomi/data/`):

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

The first three rows are as first published; this paragraph is about them.
Rough Bergomi is best at 8 of the 11 expiries, most clearly at the short
end: 1.6 vol points at one day, against 3.6 for Bates and 4.9 for Heston.
It also has the most parameters, and its roughness ends at the floor of
its search (H = 0.01). Its worst quotes are the far wings of the 77-day
quarterly expiry, whose skew one rho cannot match. With the same fit,
path-dependent options come out far from Black-Scholes at the same
at-the-money vols: a one-touch one standard deviation up is worth about a
third less, and a down-and-in put a quarter to a third more
(`rbergomi/README.md`).

**Saved chains, on the simulator.** `host/data/` holds what Deribit
published on two mornings in October 2026. Both chains were retrieved
through a fetch tool rather than a direct download, so the loader
re-derives every option price from its quoted implied volatility and drops
what does not match or is stale. Next to them are two whole chains, BTC and
ETH, that `price.py`'s own download fetched at 00:06 UTC on 11 October
(*Desk-ready marks*, below).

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
6.5, mu_j -0.013, delta 0.086). On a fitted clock (*Fit quality*, below)
the same quotes give Heston 1.00 / 3.10 and Bates 0.51 / 1.57 vol points,
50 of the 55 quotes inside their bid-ask spread under Bates (on the board).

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
it was added for, the limit is far away. On a fitted clock the same quotes
give Heston 1.38 / 4.65 and Bates 0.63 / 2.55 vol points (on the board),
Bates again at that limit.

**Filter** (seven hours of one-minute BTC-PERPETUAL bars, 344 observations
after merging minutes without a trade):

![replay](docs/replay_2026-10-04.png)

The filter starts from a 30 % prior and comes down, hour by hour, towards
the 4-12 % that the quiet Sunday morning realised. It is slow on the move in
the last hour (realised 17 %, filtered 9 %); that is the model it was given
(`--pf-params`, default kappa 10, theta 0.09, sigma 2, rho -0.1), not
arithmetic: the hourly means of the fixed-point filter are within 4 % of a
float64 reference filter (`python3 model/exp_pf_real.py`).

## Fit quality

The first fits were mediocre: 1.2 to 2.1 vol points rms on the live chain
of 9 October and 6 to 8 vol points on the worst quotes, with parameters at
the edges of their search. Five things caused it. The first four are fixed
on the computer's side. The fifth needed a new Bates bitstream.

1. **The calendar.** Heston's and Bates' expected variance can only move
   steadily towards one level, and the at-the-money term structure of a BTC
   chain has weekends in it: 33 % forward vol to Saturday morning, 20 % to
   Sunday, 30 % to Monday on 9 October. The fits spent their parameters on
   that and still missed the first days by 4 to 5 vol points. Now the model
   runs on a business-time clock fitted with it, one speed per interval
   between expiries (the last one 1). That is a deterministic time change
   of the model, so it stays arbitrage-free; the engine sees only other time
   steps, and the whole clock costs one more solve per Jacobian. It is to
   Heston and Bates what the forward variance curve is to rough Bergomi.
   (`--clock none` turns it off; `docs/design.md` section 8.)
2. **Calls far above the forward.** The PDE engine solves for the put and
   gets a call by parity. Far above the forward, a year out, the put's small
   error is a large part of a cheap call: at the old Bates fit of 9 October
   the engine was 3.8 vol points off on such calls, hidden in the rms. Now
   those calls come from a second solve of the model's mirror image (put-call
   symmetry in the share measure), and the error is 0.08. This doubles the
   engine time (`--no-otm` turns it off; `docs/design.md` section 1).
3. **Rough Bergomi's single power law.** Its fits put H at the floor of the
   search, buying the short end's smile with extreme roughness, and one
   power law could not serve one day and one year: the quarterly expiry's
   wings missed by 8 vol points. Now the kernel has a cutoff (old shocks
   fade; new host words, same engine), and the forward has Merton jumps,
   priced on the computer from the engine's histograms, so they cost no
   engine time. The jumps keep the forward variance curve's clock (a quiet
   weekend has few of them). On the live chain H comes off its floor (to
   0.12), and the quarterly expiry's wings miss by 2.3 instead of 8
   (`--plain` turns both off; `rbergomi/docs/design.md` 7.7).
4. **Which quotes.** The PDE host cut its sorted list at the engine's 256
   quotes, which dropped the longest expiries of a full live chain. It now
   thins every expiry evenly, the same 255 quotes the rough Bergomi host
   picks.
5. **One jump law for a year of expiries.** With the clock, Bates still
   missed the live chain by 0.75 vol points rms: the jumps that shape a
   one-day smile are not the ones that shape a one-year smile. The Bates
   bitstream now takes a jump law per interval between expiries (rebuilt
   2026-10-10, `quartus/README.txt`). The jump unit rebuilds its kernel at
   the start of every segment: 3 % more engine time, no more multipliers.
   One march still prices every expiry exactly, because the jumps are
   independent of the variance (`docs/design.md` section 2). On the
   computer's side, a Jacobian bumps the 33 jump parameters only every
   fourth step and updates them in between. The search also keeps the
   jumps' drift of the engine's frame within 0.5, where its prices are
   accurate. A first fit without that limit reported 0.51 vol points on the
   board, but the same parameters priced exactly gave 0.66 (`docs/design.md`
   section 8). `--jumps one` keeps one law.

All on the board, rms / worst in vol points, and in brackets how many of
the calibration quotes the fit puts inside their bid-ask spread:

| | 9 October, live (255 quotes, 1 to 350 days) | 6 October (55 quotes, 0.8 to 17 days) | 4 October (44 quotes, 2 to 173 days) |
|---|---|---|---|
| Heston | 2.06 / 7.68 (68) | 1.86 / 5.24 (26) | 1.55 / 5.22 (8) |
| Heston, fitted clock | 1.34 / 7.97 (82) | 1.00 / 3.10 (33) | 1.38 / 4.65 (16) |
| Bates | 1.62 / 6.10 (75) | 0.76 / 2.05 (43) | 0.93 / 4.18 (22) |
| Bates, fitted clock | 0.75 / 3.72 (148) | 0.51 / 1.57 (50) | 0.63 / 2.55 (24) |
| Bates, fitted clock, a jump law per interval | **0.42 / 2.27 (221)** | **0.26 / 0.87 (54)** | **0.07 / 0.19 (44)** |
| rough Bergomi | 1.23 / 8.19 (76) | 0.83 / 2.41 (39) | 1.13 / 2.82 (14) |
| rough Bergomi, cutoff and jumps | 0.57 / 2.34 (185) | 0.54 / 1.56 (48) | 0.32 / 1.12 (41) |

`host/price.py` on the board then prices every listed option of the 9
October chain (882, three more solves): 0.41 vol points rms over the 754
with time value to speak of, with a jump law per interval (its default on
the rebuilt bitstream; 19 minutes from chain to table). It gave 0.74 with one
law (`--jumps one`), and 1.52 with `--clock none --no-otm --jumps one`.

What to keep in mind:

- **More parameters.** A clock speed per interval adds ten to Heston and
  Bates on the live chain, the cutoff and the jumps four to rough Bergomi.
  Every model now has a free term structure, so the comparison between them
  is like for like: on 4 October Bates with one law and rough Bergomi both
  have 15 parameters for 44 quotes, and there an expiry with one quote (two
  of them) fits exactly. A jump law per interval adds three parameters per
  interval: 48 on the live chain, and 36 for the 44 quotes of 4 October,
  where the fit comes close to interpolating them. On the live chain it holds
  up on the 122 quotes the calibration left out: 0.38 vol points rms there,
  in exact prices, against 0.43 on the 255 it used. Bold marks the best fit
  of each chain.
- **The engine against exact prices.** At each fit's parameters, the
  closed form's prices give 0.43, 0.29 and 0.13 vol points rms for the three
  chains with a law per interval. The engine is within 0.05 to 0.10 rms of
  them, most at the shortest expiries. The fit keeps the jumps' drift of the
  engine's frame within 0.5 (`docs/design.md` section 8). Without that, a fit
  of the live chain had reported 0.51 that was 0.66 in exact prices.
- **Heston uses the clock for more than the calendar.** It runs the first
  day at the speed limit (4) with v0 at its floor: business time stands in
  for the short-dated smile curvature Heston cannot produce. Bates' clock
  reads as a calendar - 0.27 from Saturday to Sunday, 0.57 to Monday on 9
  October.
- **Bates with one law ends at sigma = 5.5**, the register range. The closed
  form with no such limit gains nothing (0.750 against 0.748). With a law
  per interval it does not (3.3 on 9 October).
- **Rough Bergomi's jumps are for vanillas.** Path-dependent payoffs would
  need them on the paths, which the engine does not simulate;
  `exotics_rb.py` keeps fitting rough Bergomi without the extensions.
- **On the live chain rough Bergomi's jump rate ends at the top of its range**
  (100 a year, of about 3 %): many small jumps act like a second, steadier
  diffusion next to the rough one. On the two small chains the extensions
  gain less, and on the 17-day chain of 6 October H stays at its floor.
- **Time on the board, 9 October:** Heston 18 s, Bates 3.3 min with one law and
  15 min with a law per interval, rough Bergomi 4.8 min (it reads every
  histogram, 45 KB a solve, for the jumps). A law per interval costs 33
  solves for a full Jacobian, so its columns are bumped only every fourth
  Jacobian and updated in between (`docs/design.md` section 8).

## Desk-ready marks

A desk books its vanillas at marks from a surface that sits inside the
market's bid-ask spreads and allows no static arbitrage, and prices exotics
and hedges with a dynamic model. The FPGA's models are the dynamics. None of
them is a marking surface: a handful of parameters for a year of expiries
does not sit inside the spreads (Bates with a jump law per interval, the
best fit above, puts 83 % of the live chain's quotes between bid and ask).
The marks come from `host/hestonfpga/surface.py`, on the computer: a whole
chain is a few small least-squares problems, one or two seconds from
scratch and half a second from the previous snapshot, and the Bates
bitstream has no multiplier left for it. `price.py` fits it every round and
lists its marks next to the board's prices (the `desk` columns of
`prices.csv`); `live.py` fits it with every chain.

It marks every expiry from 15 minutes away (`surface.MIN_DAYS`; until 12
October it left out those under half a day), including the day's own
options before their 08:00 UTC settlement. Such an expiry has few two-sided
quotes (2 to 9 on the snapshots of 11 and 12 October, from 1 to 8 hours
away); its smile then rests on the surface's shared backbone, every one of
those quotes is inside its spread, and the other expiries are unchanged. The
FPGA calibrations keep their own `--min-days` (0.5); `--desk-min-days` sets
the surface's.

Near the money the surface keeps the density away from zero: within one
width of the smile from the money (its lowest quoted vol times the root of
the expiry), Gatheral's g stays at 0.25 or more
(`surface.G_NEAR`; elsewhere 0.001). On 12 October the mids of one expiry
zig-zagged near the money, and its smile came out with g = 0.010 there, a
near-hole in the density that no market means and that made the LSV engine's
march of the chain fail. On the 46 snapshots tested the floor changed 5
smiles, by at most 0.05 vol points within three widths of the money, and no
quote's place against its spread (15 850 of 15 939 inside, before and after).

Against the order book, over every out-of-the-money quote with a bid and an
ask; vol points from the mid (median and rms), and how far beyond the bid or
the ask the worst one is:

| chain | quotes | desk surface: between bid and ask | median | rms | worst outside | Deribit's mark: between | median | rms | worst outside | fit |
|---|---|---|---|---|---|---|---|---|---|---|
| 4 October | 45 | **45** | 0.02 | 0.06 | 0.00 | 45 | 0.05 | 0.12 | 0.00 | 0.7 s |
| 6 October | 57 | **57** | 0.11 | 0.31 | 0.00 | 56 | 0.18 | 0.32 | 0.15 | 1.0 s |
| 9 October, live | 408 | **408** | 0.07 | 0.22 | 0.00 | 399 | 0.06 | 0.29 | 0.38 | 2.3 s |
| 11 October, BTC | 400 | **398** | 0.07 | 0.25 | 0.03 | 392 | 0.04 | 0.28 | 0.21 | 1.4 s |
| 11 October, ETH | 349 | **349** | 0.06 | 0.24 | 0.00 | 346 | 0.05 | 0.32 | 0.34 | 1.0 s |

Every one of them passes the static-arbitrage checks: butterflies (the
density is positive), calendar spreads (total variance grows with the
expiry), and the call prices themselves (decreasing and convex in the
strike, growing with the expiry), on a fine grid of strikes from 0.0025 to
400 times the forward. On the calibration quotes of the first three chains,
the board's Bates fits with a jump law per interval (priced exactly) have 43
of 44, 53 of 55 and 212 of 255 between bid and ask, 0.11 to 0.23 vol points
from the mid at the median and up to 1.45 outside a spread. The two
11 October chains are in `host/data/`, so these numbers can be rerun.

**Quotes it was not given.** The table is about the quotes the surface was
fitted to, and the fit aims at exactly what it measures. What a desk needs
from its marks is also what they say where nobody quotes: the strikes beyond
the last quote, the ones with only an ask, the ones between. So the surface
is also judged, and its settings were chosen, on quotes it was not given:
every fourth strike of each expiry hidden in turn (put and call), the surface
fitted to the rest, the hidden quotes marked. On the three whole chains:

| hidden quotes | quotes | desk surface: between bid and ask | median | rms | worst outside | Deribit's mark: between | rms | a line between neighbours: between | rms |
|---|---|---|---|---|---|---|---|---|---|
| 9 October, live | 408 | **392** | 0.10 | 0.33 | 1.41 | 399 | 0.29 | 373 | 1.05 |
| 11 October, BTC | 400 | **381** | 0.10 | 0.35 | 0.57 | 392 | 0.28 | 359 | 1.12 |
| 11 October, ETH | 349 | **347** | 0.09 | 0.35 | 0.19 | 346 | 0.33 | 320 | 2.13 |

Deribit's mark saw those quotes, so it is no fair comparison; it shows what
is still to gain. The same test against the other ways of marking them,
harder versions of it included: the outermost two strikes on each side of
every expiry hidden (extrapolation), and a whole expiry hidden in turn
(interpolation in time). Per cent of the hidden quotes inside their bid-ask
spread, with the rms distance from the mid in vol points:

| hidden | desk surface | its SVI backbone | SSVI | Heston | Bates, one law | Bates, a law per interval | naive | Deribit's mark (saw them) |
|---|---|---|---|---|---|---|---|---|
| strikes (1 157 quotes) | **96.8 % (0.34)** | 90.9 % (0.44) | 28.7 % (2.38) | 28.5 % (2.23) | 51.5 % (1.61) | 67.0 % (1.20) | 90.9 % (1.48) | 98.3 % (0.30) |
| wings (132) | **88.6 % (0.93)** | 78.8 % (1.31) | 23.5 % (5.75) | 21.2 % (5.20) | 40.2 % (4.12) | 49.2 % (3.28) | 10.6 % (7.32) | 98.5 % (0.63) |
| expiries (970) | **58.4 % (1.06)** | 56.0 % (1.16) | 27.7 % (2.30) | 29.5 % (2.47) | 37.8 % (2.48) | 48.7 % (2.01) | 51.0 % (3.41) | 98.4 % (0.26) |

The models are fitted to every quote that is left, on a fitted clock, in
closed form: the equations the FPGA solves, without its grid. Their hidden
expiry is priced at its own time (the clock and the jump law of its
interval). SSVI is the backbone's starting point, one skew for all
expiries. Naive means a straight line in total variance between the
neighbouring quotes; for the wings, the vol of the last quote kept; for an
expiry, the neighbouring expiries' mids, linear in time. A whole expiry is
the hard case for everything that did not see it: its level and shape are
its own. Interpolating at a fixed standardised moneyness instead of a fixed
k gives 58.0 %. A straight line in total variance between the neighbouring
quotes misses by up to 18 vol points. Three things moved the surface from
384, 377 and 340 (0.39 to 0.59 rms) to these numbers. First, the backbone
gives each expiry its own smile, so a missing quote falls back on that
expiry's shape rather than an average of all of them. Second, the
in-the-money quotes are fitted too, by put-call parity. Third, the smoothness
was set by this test rather than by the quotes the fit sees.

End to end, `python3 host/price.py --chain rbergomi/data/deribit_btc_options_2026-10-09.csv`
on the board: the desk surface (under 3 s on this chain), then Bates with a
jump law per interval calibrated in 19 minutes, then all 882 listed options
priced. The desk's mark is inside the bid-ask spread for all 754 options
with time value, in-the-money ones included; the board's Bates price for
694. Bates is 0.41 vol points rms from the desk's marks. (The board run was
made with the surface before its last changes; the desk's column here is
that run's table repriced with the surface as it is now.)

How it is built (`docs/design.md` section 8). The backbone is a raw SVI
smile for every expiry, fitted together. The slopes of their wings far out
grow from one expiry to the next, so the tails, where nobody quotes, are in
calendar order, and their densities are positive. It starts from an eSSVI
fit (Hendriks and Martini), itself started from SSVI (Gatheral and
Jacquier). On it, each expiry has a smooth correction with a knot at every
quoted strike. Each quote is measured against its own spread, with a cost
that grows slowly for a quote far away, so one wrong quote cannot drag a
smile with it; the arbitrage conditions are penalties wherever a correction
reaches. A quote no arbitrage-free smile can go near (more than three
half-spreads outside) is left out and named. Fitted from the previous
snapshot, as `price.py --watch` and `live.py` do, an unchanged chain moves
by at most 0.01 vol points, in a quarter to a half of the time. Plotted against their
quotes, the smiles of the live chains are smooth, and beyond the last quote
each carries on the way its quotes were going.

Between and beyond the listed expiries it interpolates in time
(`Surface.iv_at`): total variance linear in time at a fixed k between the
two expiries around it, constant vol before the first and after the last.
That keeps calendar spreads in order, and on all five chains the smiles in
between pass the butterfly check. With an expiry hidden it does as in the
table above: better than any model here, far from a quoted expiry.

What it does not do yet: the FPGA's models are fitted to it (`--target
desk`), not made to reproduce it. Its Greeks, and the FPGA model's next to
them, are in the next section.
That would take a local volatility on top of the stochastic one, and the
engine prices every strike in one march only because its prices scale with
the strike, which a local volatility breaks.

## From marks to a desk

**Greeks.** `price.py`'s table has two sets for every option, per one BTC,
in USD (`hestonfpga/pricing.py`):
- **The desk's own Greeks:** Black's at the desk's vol (sticky strike), that
  is delta, gamma, vega per vol point and theta per day.
- **The FPGA model's delta and gamma, read off the engine's grid in the same
  solve.** Each strike is also sampled a tenth of a standard deviation
  either side, so these Greeks cost sampling points, not solves. Against the
  closed form, delta is within 0.0005 and gamma within 0.1 % at the median.

`desk_delta_smile` joins the two: the level from the desk's marks, the way
the smile moves with the forward from the FPGA model. It is Black's delta
plus vega times the dσ/dF that makes Black's delta at the model's vol equal
the model's delta, the delta a desk hedges with when its model is not its
mark. Every mark also says how it came about (`desk_mark_source`: quoted,
between quotes, beyond the quotes). It also says how far it can be trusted
(`desk_uncertainty_vol_pts`): the half-spread if quoted, else what such
marks missed by when their quotes were hidden.

**A book.** `host/risk.py` marks a book of positions on the desk surface
(`hestonfpga/book.py`). The book is a CSV of instrument, quantity and
optionally the price traded at. The tool prints:
- every position's mark and Greeks;
- the same by expiry and in total;
- the book's P&L for moves of the forward and shifts of the vols, with
  every position revalued on the surface;
- with `--explain`, the P&L since an earlier snapshot, split into what that
  snapshot's Greeks said and the residual.

An expiry the chain does not list is marked between the listed ones and
says so. With `--prices` it takes a `price.py` table and adds each
position's delta with the FPGA model's smile dynamics. The sample book on
the chain of 11 October, explained from 9 October:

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

The self-test holds it to its Greeks:
- **No shock:** revalues to zero.
- **Small moves:** 1 % of the forward and 1 vol point revalue to within 1 %
  of what delta, gamma and vega say.
- **A known move** (forwards +1 %, vols +1 point, an hour later) is
  explained to a residual of 55 USD out of 6,054.

**The marks against the trades that followed.** `host/check_marks.py`
takes a snapshot, fits the desk surface and fetches every option trade of
the following hours from Deribit's public archive. It sets each trade's
implied vol against two marks of the snapshot, both read at the trade's
moneyness (each expiry's forward moved with the index): the desk's, and
Deribit's own. Trades in an option within half a day of expiry are left out
(they trade at vols like 999 %). In vol points:

| snapshot, trades after it | trades | desk: median distance | rms | Deribit's mark: median | rms | desk closer | within the snapshot's half-spread: desk | Deribit's mark |
|---|---|---|---|---|---|---|---|---|
| 9 October BTC, one hour | 408 | 0.31 | 1.24 | 0.32 | 1.25 | 205 | 275 of 403 | 291 |
| 11 October BTC, six hours | 229 | 0.28 | 0.99 | 0.34 | 0.97 | 111 | 176 of 225 | 158 |
| 11 October ETH, six hours | 97 | 1.06 | 2.60 | 0.95 | 3.42 | 47 | 53 of 95 | 57 |

On the trades that followed, the desk's marks are as good as the exchange's
own: closer about half the time, the same median distance for BTC within a
few hundredths, and the same share of trades within the half-spread. The
11 October trades are saved in `host/data/`, so these numbers rerun without
a network:

    python3 host/check_marks.py --chain host/data/deribit_btc_options_2026-10-11.csv --hours 6 \
                                --trades host/data/deribit_btc_option_trades_2026-10-11.csv

**What a desk would still miss.**
- The FPGA's models are not made to reproduce the marks, so their prices
  are not the desk's (a local volatility on top; *Desk-ready marks*). Their
  dynamics already enter the desk's delta.
- The book is a file, and the risk is the vanillas' own. There is no trade
  capture, no limits, and nothing exotic in the book.
- Everything rests on five snapshots from one week, without a stressed
  market among them.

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
forward per expiry, which is exactly what the engines price. US stock options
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

Beyond two standard deviations above the forward, a call priced by parity
from the put solve loses accuracy fast: 4.2 vol points at 2.5 standard
deviations a year out, with a vol-of-vol of 5.5 and many small jumps. The
tools therefore price those calls from a second, mirrored solve (*Fit
quality*, item 2): 0.10 vol points there, for twice the engine time.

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
| desk surface of the live chain of 9 October (11 expiries), on the computer | | 2.3 s; 0.5 s from the previous snapshot's |
| particle filter, one observation | 4 155 (4 159 with jumps) | 83 us |
| rough Bergomi solve, short-dated sample chain (6 expiries, 105 steps, 16 512 paths) | 293 766 | 5.9 ms |
| rough Bergomi calibration to that chain, on the board | 71 solves | 0.42 s (3.1 s in all) |
| rough Bergomi calibration to the live chain of 9 October (255 quotes, 175 steps, 262 144 paths), on the board | 99 solves | 15 s (26 s in all) |
| rough Bergomi path-dependent menu on that chain, two models, four seeds, on the board | 56 solves | 4.7 s (17.6 s in all) |

For rough Bergomi the 1 Mbaud link takes longer than the engine: 29 of the
35 ms of a calibration solve go to sending its words and reading back
histogram entries, and a path-dependent solve reads whole histograms
(`rbergomi/docs/design.md`, 7.4).

**Timing stability** (`docs/jitter_report.txt`, measured with
`tools/jitter.py`; the samples are in `jitter_runs/`). Each job again and
again with the same inputs: on the board over USB - the whole job there and
back, and in it the engine's own count of its clocks - and on the computer
alone, the same job in C on one core (`tools/cjobs.c`, checked against the
float64 models to 1e-15). The engine took the same number of clocks in every
one of 6 310 runs, with other parameters and with the computer busy: a
standard deviation of zero. The round trip around it varies by 0.07 to 1 %
of the mean for the solves and marches, 15 % for the filter observation. The
computer:

(The means and standard deviations: *Timing: the board against the computer*,
above.)

Quiet, the computer's solves and marches vary by 0.2 to 4 % (standard
deviation over mean); its 38 us filter step takes about 3.5 times as long in
a third of the runs, when its core has gone into a deep idle state since the
last one. With every core busy, the Heston, Bates and LSV runs took longer
than the board's engine time in 16 to 44 % of cases. Pinned to a P-core at
real-time priority a job is no longer preempted, but its core's other thread
and the shared cache and memory still slow it down: 1.2 to 2 times with its
whole core kept free, 2.8 to 8 times without.

**Size.** Quartus' fits of the four bitstreams on the board, every one with
the ESP-01S link, as compiled on 22 November (each project's
`output_files/*.fit.summary` and `*.sta.summary`; Quartus Prime Lite 24.1, a
5CGXFC5C6F27C7 at 50 MHz):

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

Timing is met in all four corners for every build. The Bates build's table
of jump laws takes four of its memory blocks, and it needed fitter seed 2 to
meet hold (`quartus/README.txt`). Before the first fit, Yosys
(`synth_intel_alm`, `python3 tb/yosys_estimate.py`, `docs/size_estimates.txt`)
estimated the Heston and Bates builds at 36 800 and 39 900 LUT cells (two to
an ALM), 374 M10K blocks and 92 and 114 DSP blocks. Quartus packs the logic
much tighter than Yosys, puts more delay lines into memory blocks and gives
many 18 x 18 products a DSP block of their own, so the real fits have fewer
ALMs and more memory and DSP blocks than the estimate. If a build does not
fit, the cheap knobs are in `quartus/README.txt`.

## What to expect from it

This is a complete, checkable implementation of non-trivial numerical
algorithms in fixed-point hardware. It is not a speed record. The engines
handle one grid point, one particle or one path-step per element per clock,
at 50 MHz, and one core of a desktop processor does better with the same
algorithms in compiled code: the same jobs in C on a core of an i9-14900K held
at 4.5 GHz took 2.5 ms for the Heston solve of the sample chain (the engine 35
ms, 41 ms there and back over USB), 12 ms for an LSV march (94; 99) and 38 us
for a filter observation (83 us; 2.1 ms). Rough Bergomi's engine is the
exception: 5.9 ms against the computer's 19, its six lanes each finishing a
path-step - three random numbers, an exponential, a square root - every clock;
there and back, its histograms over the 1 Mbaud link make it 47 ms
(*Timing: the board against the computer*, above). For Heston and Bates a
semi-analytic pricer on a PC calibrates faster than any PDE solver. What the
PDE route buys is generality (the same machine prices under models with no
closed form). Rough Bergomi has neither a closed form nor a PDE, so its
engine is Monte Carlo, which also prices path-dependent options. What the
hardware buys is determinism: every solve of a chain takes exactly the same
number of clock cycles, whatever the parameters and whatever the computer is
doing, while the same jobs on the computer vary from run to run, and their
slowest runs take 13 to 42 times their usual time when its other cores are
busy. What it does not do is mark vanillas inside their spreads: that takes
a free shape per expiry, which the computer fits next to the engines
(*Desk-ready marks*).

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
