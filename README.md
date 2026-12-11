# FPGA-based medium and high frequency trading system with finance GUI.mp4

https://youtu.be/v-d4hSZhNQw?si=L8W9uMlNdqw6qB1P

This project consists of an FPGA-based high frequency trading system with gui control as well as a medium-frequency options-pricer. The Finance GUI is equipped with the capabilities to implement trading algorithms, price options with a simple stochastic model, quote options in real time, and run an inventory aware market maker. Separate from the Finance GUI, the Medium Frequency FPGA system implements either the Heston, Bates, Rough Bergomi, or Local Stochastic Volatility models on the Cyclone V GX starter kit to price American or European options and make trading decisions in real time. 

Contributors: 
Vincent Candela 
Kit Feeney 
Yixuan Huang 
Avyukta Srikrishna

# Heston, Bates, rough Bergomi and LSV options pricing and volatility calculations on the Cyclone V GX

Four engines for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7), the PicoRV32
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
- **Local Stochastic Volatility (LSV)**: Heston's variance times a leverage function that
  reprices the desk's marks. A forward pass of the (x, v) density prices is calculated for every
  strike and expiry; a second one gives spot greeks and barrier options
  (knock-outs, knock-ins, touches; continuous or daily fixings); a backward process
  prices American options (US stocks and ETFs, using options chains from Alpaca or CBOE,
  with dividends).

## Wiring

An ESP-01S Wi-Fi module on the 40-pin header (JP9) fetches, over HTTPS, Alpaca's
clock, the six stocks' prices, daily bars, dividends, option chains and open
interest, and the Treasury's curve (the bitcoin build: Deribit's clock, bitcoin
index, daily closes and option chain). A 50 MHz RISC-V with a floating-point unit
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
- The board's HDMI port shows all eight status pages at once: the engines,
  their load, the processor and links (drawn by the hardware,
  `rtl/top/hdmi_monitor.v`; LSV's build has no room for the load and link
  counters), then the strategy now, the last book, the trades, the account and
  the books (written by its program, `sw/lib/screen.c`). With
  `set_global_assignment -name VERILOG_MACRO "HDMI_FOUR=1"` in the revision's
  `.qsf`, it shows only the engines, the processor and links, the strategy now
  and the books, two by two in the middle of the screen.
- The module fetches while the options trade (Alpaca's clock): 09:30 to 16:00
  New York, and for stocks whose options also trade early and late (Alpaca's
  `has_options_extended_hours`: F, INTC, PFE) 07:30 to 09:25 and 15 minutes
  past the close. New trades from 10:00 to 15:00; for those stocks 08:00 to 15:15.

# Timing

## Timing data on a sample option chain (single solve)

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
| LSV fine process | 12.07 ms ± 83.5 µs | 100.7 ms ± 1.94 µs | 7.170 ms | 93.495 ms |
| LSV coarse process | 19.51 ms ± 181 µs | 168.6 ms ± 2.92 µs | 11.73 ms | 156.85 ms |


## A whole strategy cycle on the board alone: 
### six stocks' recorded chains, the same for every model, one run each. Several solves are needed for each model.

| model | whole cycle | fits and prices | solves | per solve | forwards and dividends | American to European | desk surfaces | reading chains, orders |
|---|---|---|---|---|---|---|---|---|
| Heston | 386.4 s | 51.2 s | 454 | 113 ms | 78.4 s | 90.6 s | 142.1 s | 24.1 s |
| Bates | 659.5 s | 323.8 s | 1,589 | 204 ms | 78.7 s | 91.0 s | 142.0 s | 24.0 s |
| LSV | 401.2 s | 62.4 s | 286 | 218 ms | 76.2 s | 87.1 s | 142.3 s | 33.2 s |
| rough Bergomi | 843.9 s | 542.4 s | 232 | 2.34 s | 62.8 s | 72.5 s | 144.2 s | 22.0 s |

Fits by stock (seconds, solves):

| stock | quotes (Heston, Bates / LSV / rough Bergomi) | Heston | Bates | LSV | rough Bergomi | forwards, European, surface |
|---|---|---|---|---|---|---|
| SOFI | 209 / 268 / 268 | 11.7 s, 94 | 63.2 s, 294 | 13.7 s, 61 | 112.6 s, 34 | 58.5 s |
| F | 93 / 136 / 136 | 5.5 s, 56 | 50.0 s, 252 | 6.4 s, 30 | 97.6 s, 46 | 45.5 s |
| AMC | 73 / 95 / 95 | 8.3 s, 93 | 52.1 s, 296 | 10.3 s, 67 | 103.8 s, 56 | 33.1 s |
| INTC | 247 / 382 / 191 | 11.3 s, 75 | 65.7 s, 274 | 15.7 s, 62 | 74.0 s, 31 | 65.4 s |
| PFE | 119 / 170 / 170 | 5.1 s, 42 | 37.6 s, 178 | 8.4 s, 36 | 87.0 s, 36 | 56.9 s |
| T | 101 / 177 / 177 | 9.4 s, 94 | 55.3 s, 295 | 7.9 s, 30 | 67.4 s, 29 | 51.7 s |

- A fit solves the whole chain once per guess: 29 to 296 solves per stock.
  Bates, with jump parameters, needs 3.5 times Heston's solves.
- Forwards, European equivalents and surfaces (280 to 312 s) run on the
  processor, whose floating-point operations are calls to the FPU
  (`sw/fpu.c`) at 50 MHz.
- Reading chains is mostly INTC's, the largest (about 20 s).


### Reference-Free Verification (`tools/correctness.py pde-more`, `lsv-more`, `rb-more`):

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

## Build and run

Parts: Terasic C5G, ESP-01S, 5 × 1 kΩ, jumper wires and a breadboard, two USB
cables (USB-Blaster, UART), an HDMI monitor (optional).

Ubuntu 24.04; Quartus Prime Lite 24.1 with Cyclone V support and Ashling
RiscFree (its RISC-V GCC builds the board's programs), in
`~/intelFPGA_lite/24.1std`, on the PATH. Once:

    sudo apt install build-essential git curl cmake ninja-build
    sudo snap install astral-uv --classic     # the module SDK's Python 3.8
    ./host/setup_ubuntu.sh --blaster          # Python packages, the USB ports
    bash esp01s/scripts/setup_esp8266.sh      # the module's SDK and compiler

The module, wired with the board off: an ESP-01S on JP9, the board's 40-pin
header, its five signals each through 1 kΩ:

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

For stocks, a free Alpaca paper-trading account's API key, in
`~/.config/lsv/alpaca.env`, `chmod 600` (bitcoin needs none):

    ALPACA_KEY_ID=<key ID>
    ALPACA_SECRET_KEY=<secret key>

Build:

    esp01s/scripts/build.sh                   # module, stocks: esp01s/build/
    HFT_FEED=btc esp01s/scripts/build.sh      # module, bitcoin: esp01s/build_btc/
    python3 sw/build_strategies.py            # the eight board programs: build/soc/strategy_<model>[_btc].words
    (cd <dir> && quartus_sh --flow compile <project> -c <revision>)   # FPGA: <dir>/output_files/<revision>.sof

| model | `<model>` | `<dir>` | `<project>` | `<revision>` |
|---|---|---|---|---|
| Heston | `heston` | `quartus` | `heston_c5g` | `heston_soc_c5g` |
| Bates | `bates` | `quartus` | `heston_c5g` | `bates_soc_c5g` |
| rough Bergomi | `rb` | `rbergomi/quartus` | `rbergomi_c5g` | `rbergomi_soc_c5g` |
| LSV | `lsv` | `lsv/quartus` | `lsv_c5g` | `lsv_soc_c5g` |

Run (module and program both stocks, or both bitcoin):

    quartus_pgm -c 1 -m jtag -o "p;<dir>/output_files/<revision>.sof"            # 1. FPGA
    esp01s/scripts/flash.py --ssid <Wi-Fi> --fetch SOFI,F,AMC,INTC,PFE,T          # 2. module, stocks (SW1 up, then down)
    esp01s/scripts/flash.py --ssid <Wi-Fi> --fetch --build esp01s/build_btc       #    or bitcoin
    python3 -s tools/board_live.py --model <model> --load                         # 3. program, stocks
    python3 -s tools/board_live.py --model <model> --load --program build/soc/strategy_<model>_btc.words   # or bitcoin

- Step 2 writes the module's firmware, its Wi-Fi network (2.4 GHz; it asks for
  the password) and, for stocks, the six stocks and the Alpaca keys. The module
  keeps them: repeat only to change one. Its status page:
  `http://<its IP address>/`.
- For a network with a login (eduroam), step 2 takes `--user <login>`. The
  module keeps four networks. With none in range for 45 s it opens its own,
  `HFT-C5G-SETUP` (password `c5g-` and the last six hex digits of its
  address): a Mac or phone that joins it is shown the page to add one
  (`http://192.168.4.1/`). The page also takes new Alpaca keys, and opens by
  itself when Alpaca refuses the saved ones. Logging in to eduroam, the module
  waits up to 90 s for a Duo approval on the phone.
- `python3 tools/flash_board.py --program` writes the Bates bitstream and its
  stock program into the board's flash: the board then starts both on its own
  at power-up.
- `board_live.py` builds the computer's reader (`tools/board_listen.c`), loads
  and starts the program, then only records what the board sends, to
  `build/live/<date>_<model>.jsonl`, until Ctrl-C.
- The USB cables may then come out: the board runs on alone (a pull-up holds
  its USB input idle).

RTL tests (`sudo apt install iverilog verilator`):

    python3 tb/run_all.py; python3 rbergomi/tb/run_all.py; python3 -s lsv/tb/run_all.py

The tables:

    python3 tools/jitter.py --report jitter_runs --markdown timing.md   # Timing, from the saved samples
    python3 -s tools/jitter_alone.py --build <build> --program          # new board-alone samples (heston, bates, rbergomi, lsv)
    python3 tools/jitter.py --no-board --build all                      # new computer samples
    python3 esp01s/test/sim_sdk.py cycle.bin                            # a cycle's inputs, the module's fetch run here (market open)
    python3 -s tools/run_cycle.py --where board --model <model> --records cycle.bin   # A whole strategy cycle
    python3 -s tools/scorecard.py record --stocks SOFI,F,AMC,INTC,PFE,T --dir <dir>   # snapshots, every 15 minutes
    python3 -s tools/scorecard.py run <model> --dir <dir>               # its USB build on the board (Heston: bates_c5g)
    python3 -s tools/scorecard.py score --dir <dir>                     # Reference-Free Verification

FPGA tables: each build's `output_files/<revision>.fit.rpt` (resources by
entity) and `.sta.rpt`; the USB builds are the revisions `heston_c5g`,
`bates_c5g`, `rbergomi_c5g`, `lsv_c5g`.

## At BU (eduroam), with a Mac

Before leaving, once, on the Mac:

- Safari, logged in to GitHub:
  `https://github.com/VincentCCandela/heston-fpga/archive/refs/heads/main.zip`
- Terminal:

      xcode-select --install                     # only if python3 --version fails
      cd ~/Downloads && { [ -d heston-fpga-main ] || unzip -q heston-fpga-main.zip; }
      python3 -m venv ~/hft-venv
      ~/hft-venv/bin/pip install "esptool<5" pyserial
      ~/hft-venv/bin/python -m esptool version   # prints esptool.py v4...

BU Wi-Fi:

- Board: SW0 up, SW1 down.
- Power on the board. Wait 1 minute.
- Mac Wi-Fi menu: `HFT-C5G-SETUP`, password `c5g-1116d9`.
- Page not open: Safari, `http://192.168.4.1/`.
- Add a network: Its name `eduroam`, Login `yourname@bu.edu`, Password the BU
  password.
- Save and join.
- Phone: approve Duo within 90 s.
- Mac Wi-Fi menu: `eduroam`.
- Wait 3 minutes. `HFT-C5G-SETUP` gone from the Wi-Fi list: done.

`HFT-C5G-SETUP` back:

- Join `HFT-C5G-SETUP`, password `c5g-1116d9`.
- Read the line next to `eduroam`.
- Fix the login or the password. Save and join.
- Still refused with the right password: tick "Do not check the login server's
  certificate". Save and join.

New Alpaca keys (the page says Alpaca refused the keys):

- Join `HFT-C5G-SETUP`, password `c5g-1116d9`.
- Alpaca keys: API key ID, Secret key.
- Save the keys.
- Phone: approve Duo.

USB backup (`esp01s/scripts/flash.py`):

- USB: Mac to the C5G's UART-to-USB port (not the USB-Blaster port).
- SW1 up (LEDG6 lit).
- Terminal:

      cd ~/Downloads/heston-fpga-main
      ~/hft-venv/bin/python esp01s/scripts/flash.py --settings-only --ssid eduroam --user yourname@bu.edu --fetch SOFI,F,AMC,INTC,PFE,T

- Type the BU password, the Alpaca API key ID, the Alpaca secret key.
- Wait for `done.`
- SW1 down.
- Phone: approve Duo.
- Saved networks afterwards: `eduroam` only.

## Desk marks

The board marks every chain itself (`sw/lib`):

- `marks.c`: each out-of-the-money quote's European equivalent; for stocks,
  its early-exercise premium taken off (bitcoin options are European).
- `surface.c`: one SVI smile per expiry (up to 16, out to 400 days), fitted to
  those quotes (the tighter the bid-ask spread, the more weight), with
  penalties against butterfly and calendar arbitrage.
- `desk.c`: from the smiles, each option's price (stocks: a 50-step tree;
  bitcoin: Black), delta and chance of ending above a strike.

The strategy uses these where the model gives none and, for stocks, adds the
desk's early-exercise premium to the model's European prices. The LSV engine's
leverage function reprices the smiles.

## Data

The results (*Reference-Free Verification*) use US stock options alone: six
names (AMC, F, INTC, PFE, SOFI, T), recorded on 27 November 2026 every 15
minutes from 9:45 to 12:45 New York time, from two sources, by
`python3 -s tools/scorecard.py record` (not in the repository; record your own):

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

**What each model uses of the FPGA**, in the builds with the processor (the
board-alone builds; Quartus Prime Lite 24.1, the fitter's resources by
component, compiled 5 December). Each cell: ALMs / M10K memory blocks /
DSP blocks.

| component | Heston | Bates | rough Bergomi | LSV |
|---|---|---|---|---|
| the model's engine | 10,142 / 278 / 93 (PDE) | 12,549 / 334 / 138 (PDE with the jump unit) | 15,052 / 315 / 126 (6 Monte Carlo lanes) | 24,269 / 396 / 92 (forward process only) |
| particle filter | 5,648 / 136 / 48 (4 x 1024) | left out | none | none |
| processor (RISC-V, floating-point unit, cache, stack RAM, UART) | 5,257 / 24 / 4 | 5,200 / 24 / 4 | 5,251 / 24 / 4 | 4,052 / 24 / 4 (a narrower floating-point unit, no divider) |
| of it the floating-point unit | 3,638 / 0 / 4 | 3,587 / 0 / 4 | 3,642 / 0 / 4 | 2,632 / 0 / 4 |
| status screen (HDMI) | 552 / 2 / 0 | 443 / 2 / 0 | 440 / 2 / 0 | 202 / 2 / 0 (no load or link counters) |
| the rest: the links (USB interpreter, bus arbiter, ESP-01S switch), SRAM controller | 315 / 1 / 0 | 292 / 1 / 0 | 327 / 1 / 0 | 356 / 1 / 0 |
| **total** | **21,913 (75 %) / 441 (99 %) / 145 (97 %)** | **18,483 (64 %) / 361 (81 %) / 142 (95 %)** | **21,070 (72 %) / 342 (77 %) / 130 (87 %)** | **28,879 (99 %) / 423 (95 %) / 96 (64 %)** |

The device has 29,080 ALMs, 446 M10K blocks and 150 DSP blocks. The engine
takes most of every build; the processor costs about 5,200 ALMs, 24 memory
blocks and 4 DSP blocks in each, two thirds of the ALMs its floating-point unit;
the screen 200 to 550 ALMs and 2 memory blocks. What runs out first: the memory
blocks for Heston (99 %), the DSP blocks for Bates (95 %) and rough Bergomi
(87 %), the logic for LSV (99 %).

**The builds without the processor**, driven over USB:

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
    rtl/        common/  pde/  pf/  soc/  top/  third_party/   Verilog-2005; */gen/ is written by model/gen_rtl.py
    tb/         testbenches and their Python runners; run_all.py; check_project.py; yosys_estimate.py
    host/       setup_ubuntu.sh, price.py, live.py, calibrate.py, risk.py, check_marks.py, board_check.py,
                selftest.py, pde_probe.py, pde_field_probe.py, virtual_board.py, hestonfpga/ (library),
                data/ (saved chains and trades, a sample book)
    quartus/    the Heston and Bates project: USB and board-alone revisions, pins and constraints
    sw/         the board's own processor's programs: the strategy, timing.c; US stock options, or with
                MARKET_BTC Deribit's bitcoin options (sw/lib/market.h; build_strategies.py builds both)
    esp01s/     the ESP-01S Wi-Fi module's firmware (ESP8266_RTOS_SDK): Alpaca's stock options, or with
                HFT_FEED=btc Deribit's bitcoin options (scripts/build.sh); its flashing and its tests; the
                board's side of it is rtl/top/esp_link.v, in every bitstream
    tools/      spread.py: runs a long job with its busy threads moved from core to core
                flash_board.py: a bitstream and its program into the board's flash (rtl/top/flash_boot.v)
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


# Finance GUI (`finance_gui/Quant_toolbox`)
 
## Introduction
 
A set of desktop finance tools in Python (PySide6 windows, matplotlib plots),
several of which can hand their calculations to an FPGA.

## Structure
 
| file or folder | what it is |
|---|---|
| `finance_gui.py` | the main window, which opens the others |
| `trading_gui.py` | the trading algorithms window described above |
| `hft_signals.py` | the signal functions (integer cents, fixed point), written to match the Verilog |
| `fpga_signals.py` | the trading window's link to the board: JTAG (through Vivado) or UART (through the ARM program), loading the board when it doesn't answer, and the background mirror that checks the board against Python |
| `fpga_quote.py`, `fpga_quote_vio.py`, `fpga_link.py` | the board links for the other windows (UART at 921600 baud; Vivado VIO) |
| `live_quote_gui.py` | live quotes window |
| `option_gui.py`, `black_Scholes.py`, `montecarlo.py` | options pricing: Black-Scholes and Monte Carlo |
| `mm_gui.py`, `mm/`, `mm_run` | market-maker window and its files |
| `*.bit`, `*.ltx` | bitstreams and debug-probe files for the VIO builds (`pricer_top`, `quote_vio_top`, `mm_vio_top`) |
| `arm/`, `hw/`, `fpga/` | ARM programs and hardware files |
 
The signals engine on the board (`signals_core.v` behind the AXI register block
`signals_axi.v`) holds six pipelines: `obi.v`, `as_quote.v`, `trade_flow.v`,
`pairs_z.v`, `etf_arb.v` and `options_chain.v`, each one matching its function in
`hft_signals.py`.
 
## Dependencies
 
Python 3.9 or newer. To create an environment and install everything:
 
```
python -m venv .venv
source .venv/bin/activate
pip install PySide6 matplotlib numpy pandas alpaca-py pyserial
python finance_gui.py
```
 
Alpaca's market data needs a free paper-trading account's API key, as
environment variables (these names differ from the C5G build's `alpaca.env`):
 
```
export ALPACA_API_KEY=<key ID>
export ALPACA_SECRET_KEY=<secret key>
```
 
For **Run on FPGA**:
 
- Vivado and Vitis (`xsdb`), on the PATH or in their usual install folders, and
  the board's JTAG cable. Close Vivado's Hardware Manager first: it holds the cable.
- The board loader next to `fpga_signals.py`: `run_board.sh`, `quote_hw/` (the
  bitstream and `ps7_init.tcl`) and `vitis_ws/quote_app/build/quote_app.elf`.
  Or point to a loader elsewhere with `FPGA_LOAD_SCRIPT=<path to run_board.sh>`.
 
Optional settings (environment variables):
 
| variable | what it does |
|---|---|
| `FPGA_LINK` | `jtag` (default) or `uart` |
| `FPGA_PORT` | the serial port for `uart`, e.g. `/dev/ttyUSB1` |
| `FPGA_AXI_BASE` | the engine's address as the JTAG-to-AXI block sees it (default `0x40000000`) |
| `FPGA_BACKEND=emulate` | runs a Python copy of the board instead, to test without hardware |
