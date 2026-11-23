# LSV on the Cyclone V GX: the desk surface's marks with dynamics

A fourth engine for the Terasic C5G board, next to the Heston/Bates PDE engine, the particle filter and the
rough Bergomi engine, and separate from them. It has its own model, RTL, tests, host software and Quartus
project, all under `lsv/`.

It reproduces the desk surface (`host/hestonfpga/surface.py`, the arbitrage-free marks the host fits to a
chain) with a local-stochastic-volatility model: Heston's stochastic variance times a leverage function that
makes the model reprice the surface.

    dx = -L^2 v/2 dt + L sqrt(v) dW1,   dv = kappa (theta - v) dt + xi sqrt(v) dW2,   L^2 = sigma_Dupire^2 / E[v|x]

- **A forward march of the joint density** on a 256 x 32 grid. It fits the leverage at every step from the
  density's conditional mean of v, and prices every strike of every expiry from one march.
- **Exact mass conservation**: every operator, explicit and implicit, is written in flux form.
- **On the FPGA**: the march, the leverage, the local variance (Dupire) from the surface's slices, the
  v-direction tables, the prices.
- **On the computer**: the surface fit, the program words (schedule, slices, quote weights) and the implied vols
  of the prices that come back. A new chain's Heston part is fitted with the engine as the pricer.

`docs/design.md` explains the choices, the alternatives, the numbers and the verification.

It uses, unchanged, the generic blocks `rtl/common/{mul_pipe,delay_line,ram_sdp,uart}.v`, the command interpreter
`rtl/top/bus_bridge.v` and the host's link layer `host/hestonfpga/link.py`. The board speaks the same serial
protocol and identifies itself as "LSV3" at 0xC000 (the builds before the backward march, "LSV2", and before the
second density, "LSV1": the host refuses them).

## Status

**Verified on the board** (2026-10-11/12; build "LSV3" on 2026-10-17). `host/board_check_lsv.py` runs 29
marches on the board and on the bit-accurate model:
- the eleven marches of the five saved chains: fine and coarse, 120 to 200 steps each, and a short one for the
  1-hour expiry of 12 October;
- the greeks' eleven marches with the second density, which starts from the forward moved by the greeks' bump;
- the marches of a 28-day double barrier option and of a 20-day barrier with daily fixings;
- the fine marches of two surfaces that the greeks and the vega move: by 1 % in k, and one expiry's vols up a
  point.

Every price, every row of each final marginal and the flags are identical. It then runs the fine and coarse
marches of BTC 11 Oct and SPY 16 Oct with their snapshots, and four backward marches with early exercise after
each (American puts and calls, a European put). Every node of the value, the flags and the clock counts are
identical (below, *American options*).

**Pricing a chain on the board** takes 0.7 s: 0.37 s on the serial link, of which 0.25 s is engine time. The
two marches take 94 and 157 ms at 50 MHz (an expiry within hours adds a short march of 10-50 ms). Against the
desk marks, in vol points:

| chain | median | rms | max | inside bid..ask | the desk's own marks inside |
|---|---|---|---|---|---|
| BTC 9 Oct | 0.007 | 0.021 | 0.14 | 407/441 | 408 |
| BTC 11 Oct | 0.011 | 0.027 | 0.17 | 396/433 | 398 |
| ETH 11 Oct | 0.010 | 0.025 | 0.12 | 349/360 | 349 |

**Live** (`price_lsv.py --live BTC|ETH`). The computer fetches the chain from Deribit (0.5 s) and fits the desk
surface (1 s). The board fits the Heston part (48 marches, 4-6 s) and prices the chain. On 12 Oct, 00:32 UTC:

| chain | time | median | rms | max | inside bid..ask | desk |
|---|---|---|---|---|---|---|
| BTC | 8.2 s | 0.010 | 0.025 | 0.18 | 398/433 | 399 |
| ETH | 7.8 s | 0.009 | 0.016 | 0.08 | 349/357 | 349 |

**Watching** (`price_lsv.py --live BTC --watch 10`): the same every ten minutes, one line each. From the
second cycle on, the Heston fit starts from the last one and needs about 12 marches (1 s), so a cycle takes about
4 s. Half of that is the computer's own surface fit. On BTC at 00:36 UTC: rms 0.025 vol points, 401-402 of 433
quotes inside bid..ask (the desk's marks: 402-403).

**Products** (`host/products_lsv.py`, `docs/design.md` section 9): a second density on the chip, marched with
the leverage fitted to the first, gives the model's spot greeks and barrier options (knock-outs, knock-ins,
one-touch and no-touch; continuous or daily fixings; spot or forward barriers; any maturity up to the last
expiry). Verified on the board bit for bit (`board_check_lsv.py`), and against a Monte Carlo of the same model
(`docs/products_validation.txt`). Below, "Products".

**Expiries within hours** (`docs/design.md` section 10). The day's own options are priced from 15 minutes
before their 08:00 UTC settlement. An expiry under half a day gets a fine-grid march of its own (10-50 ms),
and the other marches leave its smile out, so their prices do not change. On the snapshots of 11 and 12
October, 1 to 8 hours before expiry, its two-sided quotes are reproduced to 0.08-0.22 vol points rms, all inside
their spreads. The wings, which have only asks there, differ by up to 17 vol points, but at prices of 1e-12 to
1e-4 of the forward: every quote of the 1-hour BTC expiry is within 0.1 of Deribit's smallest tick (0.0001 BTC)
of the desk's price, and a few calls 25-30 standard deviations out come back a hair below zero (-3e-12, no
implied vol). The engine's shortest step is 2 minutes, which sets the 15-minute floor. Should a short expiry's
march ever need shorter steps (a local vol at the money several times today's), that expiry is left to the desk
surface's marks with a warning, and the rest of the chain is priced as usual.

**What the computer sends.** It sends each expiry's smile as numbers: SVI and the spline correction as cubic
pieces, about 200 words. The FPGA evaluates w, w', w'' at its rows itself (`docs/design.md`, 4). That cut a
march's upload from 5 600-9 800 words to 2 300-3 700. The link runs at 2 Mbaud, where the other builds run at
1 Mbaud.

**Verified in simulation, bit for bit.** The RTL reproduces the integer Python model (`model/lsv_fixed.py`):
- every unit on random and real data;
- the whole engine on the six full marches and on short marches of every kind: every price, the final marginal,
  the flags, the clock count;
- the build at the serial pins, for a recorded host session with a reset while busy.

The integer model equals the float64 design (`model/lsv_float.py`) to 2e-7 in price.

`python3 -s lsv/tb/run_all.py` reruns all of it without a board (40 steps, about an hour; `--quick` about 4;
`docs/test_report.txt` is its last output). It needs numpy, Icarus Verilog and Verilator; scipy only for the
Heston fit. Run it under `tools/spread.py`.

**Compiled.** `quartus/lsv_c5g` compiles with Quartus Prime Lite 24.1 in about 22 minutes. It fits the
5CGXFC5C6F27C7 with:
- 26,246 of 29,080 ALMs (90 %; the backward march took 1,914);
- 442 of 446 M10K blocks (99 %; the second density's mass array took 44);
- 92 of 150 DSP blocks (61 %).

There are no critical warnings. It meets timing at 50 MHz in every corner: Fmax 54.6 MHz at the slow 85 C corner
(55.0 MHz before the backward march, 56 MHz before the second density). The first compile needed 197 % of the
logic; `docs/design.md` (section 4) describes what changed. `quartus/output_files/` keeps the earlier
board-verified builds: `lsv_c5g_lsv2_2026-10-12.sof` ("LSV2", without the backward march) and
`lsv_c5g_vanilla_2026-10-11.sof` ("LSV1", without the second density).

## Layout

    model/   lsv_float.py   float64 design: grids, scheme, leverage, the plan of marches, the marks check
             lfloat.py      the LF floating point, exact integer operations
             lsv_fixed.py   the bit-accurate integer model of the engine (run_program)
             lsv_builder.py the on-chip table builder, bit-accurate
             lfp.py         the LF processor's programs (Dupire, combiner) and their interpreter
             smiles.py      the desk surface's smiles with numpy alone
             products.py    the second density in float64; Black-Scholes barrier prices (closed forms, the
                            killed density with a carry)
             american.py    the backward march with early exercise in float64 (snapshots, schedule, payoff),
                            and its checks against the binomial tree
             mc_lsv.py      a Monte Carlo of the model with a march's leverage (the products' check)
             gen_rtl.py     writes rtl/gen/: formats, constants, ROMs
    rtl/     lsv_engine.v (arrays, passes, sequencer, bus), lsv_stencil.v, lsv_xsolve.v, lsv_vsolve.v,
             lsv_builder.v, lsv_lfp.v (the LF processor), lsv_gather.v (the smiles' pieces of the rows),
             lsv_rowsum.v, lsv_pricer.v, lf_units.v, lsv_roms.v, lsv_top.v, lsv_c5g_top.v;
             alt/ the pipelined Dupire unit and combiner (not in the build)
    tb/      a testbench and runner per unit, run_engine.py (the engine against run_program),
             run_lsv_top.py (serial pins), check_project.py, run_all.py
    host/    lsvfpga/ (program words, simulated device, session, client, chain, Heston fit, products, the
             products' checks, American options (american.py) and the marks of US stock options
             (equity_marks.py, on host/hestonfpga/equity.py: Alpaca's or Cboe's chains, the carry, the European
             equivalents), mail, paper trading on Deribit and Alpaca, the trading strategy (strategy.py)),
             price_lsv.py, products_lsv.py
             (greeks, barrier options), lsv_service.py (the desk service; lsvctl.sh starts, stops, installs and
             summarizes it; run_summary.py, the run so far; lsv_mail.py, its e-mail; lsv_service.service, its
             systemd unit), paper.py (paper trading), board_check_lsv.py, selftest_lsv.py,
             validate_products.py, validate_greeks.py, validate_equities.py, validate_quotes.py (Alpaca's
             quotes against the market's), validate_delay.py (delayed marks moved to now), export_surface.py,
             strategy.py (the trading strategy)
    docs/    design.md; service.md (running the service, viewing its results); paper.md (paper trading);
             strategy.md (the trading strategy); market-data-options.md (data sources and their costs);
             products_validation.txt and greeks_validation.txt (on the board); test_report.txt (run_all.py's
             last output)
    data/    the saved desk surfaces (export_surface.py)
    quartus/ lsv_c5g.qpf/.qsf/.sdc

## Using it

    cd lsv/quartus && quartus_sh --flow compile lsv_c5g                      # the bitstream
    quartus_pgm -c 1 -m jtag -o "p;output_files/lsv_c5g.sof"                # program the board (until power-off)
    quartus_cpf -c -d EPCQ256 -s 5CGXFC5C6F27C7 output_files/lsv_c5g.sof output_files/lsv_c5g.jic
    quartus_pgm -c 1 -m jtag -o "ipv;output_files/lsv_c5g.jic"              # its flash: the build at power-up
    python3 -s lsv/host/board_check_lsv.py --port auto                      # the board against the model
                                                                            # (under tools/spread.py: 16 processes)
    python3 -s lsv/host/price_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto
    python3 -s lsv/host/price_lsv.py --chain host/data/deribit_eth_options_2026-10-11.csv --fit --port auto
    python3 -s lsv/host/price_lsv.py --live BTC --port auto --save btc_now.csv   # the chain on Deribit now
    python3 -s lsv/host/price_lsv.py --live ETH --watch 10 --port auto          # again every ten minutes

Without a board, `--port sim` runs the same programs on the bit-accurate simulator (minutes per chain).

The board configures itself from its flash (an EPCQ256) at power-up. Since 12 October 2026 the flash holds the LSV
build, since 17 October "LSV3": written with the two commands above (56 s, CRC-verified), so after a power cut the
board comes back running it. Writing the flash leaves the FPGA running the programmer's loader, so the `.sof` is
loaded again afterwards.

**Over Wi-Fi.** The bitstream has the ESP-01S link of the other builds (`esp01s/README.md`): with the module on the
board's header JP9 and SW0 up, every tool here, and the service, takes `--port tcp:hft-c5g.local` instead of a
serial port, from any computer on the network:

    python3 -s lsv/host/price_lsv.py --live BTC --port tcp:hft-c5g.local
    python3 tools/spread.py -- python3 -s lsv/host/board_check_lsv.py --port tcp:hft-c5g.local

The module talks 1 Mbaud to every build; `lsv/rtl/esp_rate.v` converts between that and this build's 2 Mbaud
(`docs/design.md`, 5). With the link and the converter the build takes 26,424 ALMs (91 %, 178 more than without
them), the same 442 M10K and 92 DSP blocks, and meets timing at 50 MHz in every corner (Fmax 54.3 MHz at the slow
85 C corner). On 22 November `board_check_lsv.py` passed through it word for word (BTC 11 Oct: both
marches, the products' nine and the American ones, every node). A chain spent 0.71 s on the link (the fine march
0.28 s, the coarse 0.43 s, 0.25 s of it engine time) against 0.42 s over USB the same day (0.16 and 0.26 s;
with SW0 down the board check passes as before), and `price_lsv.py --live BTC --fit`
took 11.2 s, the Heston fit's 48 marches 6 s of it. The programs on one computer take turns at the module as at the
USB port (the lock, `lsvfpga/session.py`); a program elsewhere that has the board is waited for the same way. The
service runs over Wi-Fi with `LSV_PORT=tcp:hft-c5g.local lsv/host/lsvctl.sh start`. Since 22 November the flash
holds this build with the link (the two commands above, 57 s, CRC-verified; the one before is kept as
`output_files/lsv_c5g_before_esp.jic`), so after a power cut the board comes back on the network with it, SW0 up.

## Products: greeks and barrier options

    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto greeks \
        --dynamics strike,moneyness,model
    python3 -s lsv/host/products_lsv.py --surface lsv/data/surface_btc_2026-10-11.json --port auto \
        barrier --days 28 --lo 0.90 --strikes 1.05,1.0,0.95 --put --greeks --dynamics both --vega
    python3 -s lsv/host/products_lsv.py --live BTC --port auto barrier --days 30 --hi 95000 --strikes 85000 \
        --monitor daily
    python3 -s lsv/host/products_lsv.py --chain host/data/deribit_btc_options_2026-10-11.csv --port auto \
        greeks --out lsv_greeks.csv
    python3 -s host/risk.py --book host/data/sample_book.csv --prices lsv_greeks.csv    # the book, LSV deltas

**Barrier options.** Levels and strikes are relative to the spot below 10, else in USD. The barriers are on the
spot (moving with the carry in the march's forward frame) or on the expiry's forward (`--on forward`), monitored
continuously or at daily fixings (08:00 UTC, Deribit's settlement, or `--first-look` hours). Prices come in units
of the maturity's forward and in USD, undiscounted like the chain's. A barrier option takes 5 marches (9 with two
barriers), about 2.7 s on the board at 400 steps; `--greeks` adds delta and gamma with the smile moving with the
spot (three pricings, 8 s). Against a 600 000-path Monte Carlo with the same leverage (BTC 11 Oct, 28 and 90
days), the knock-outs agree to 0.0002 in units of the forward (they are worth 0.001-0.14), and the no-touch to
0.001 for one barrier, 0.003 for two and 0.0024 with daily fixings (`docs/products_validation.txt`). Without the
control variate (the absorbing march alone) the no-touch is 0.5-1.4 % off.

**Greeks** (`docs/design.md`, 12). `greeks` gives every quote's delta dV/dF and gamma F d2V/dF2, the forward
bumped by 1 %, under three dynamics (`--dynamics`):
- `strike`: each strike keeps its implied vol. The surface moves with the spot in k, and the engine refits the
  leverage to it.
- `moneyness`: the surface stays the same in ln(K / F). The same march, with the quotes moved.
- `model`: the leverage frozen as a function of the level, the model's own dynamics.

All three share one schedule and the unbumped march: a chain takes 14-21 marches, 3 s on the board. For the
vanillas the refitted greeks are the desk surface's own, since the model reprices the surface. On the four saved
chains they agree with the surface's greeks under the same bumps to 0.0004 in delta (0.0024 for a 1-hour expiry).
Gammas agree to 0.8 % of the ATM gamma (moneyness) and 1-3 % (strike: the moved surface's march differs from the
base's by the repricing error, which the second difference magnifies; up to 12 % on one chain's coarse march). So
a book of vanillas should use the desk surface's greeks (`host/risk.py`), and the LSV's refitted greeks are for the
exotics. The model's own gammas are 1-3 times Black's: the frozen leverage keeps the short smile's local-vol valley
at today's spot (`docs/design.md`, 9). An expiry within hours is bumped by half its standard deviation (at least
three grid cells: 0.27 % for the 1-hour BTC expiry of 12 October) instead of 1 %, which would be several of its
standard deviations. `--out` writes the chain's options with the first dynamics' numbers in `host/price.py`'s
table, which `host/risk.py --prices` reads.

**Barrier greeks** (`barrier ... --greeks --dynamics moneyness|strike|both`): the knock-outs', knock-ins' and the
no-touch's delta and gamma with the leverage refitted at the moved spot, in three pricings (8-15 s). A barrier sits
between two grid rows, which the pricing brackets and interpolates. A bump that moved it by part of a row changed
that discretization between the pricings, and the gammas became noise: a no-touch's gamma came out +71, +4 and -8
at bumps of 0.5, 1 and 2 %. So the spot now moves by exactly what moves the barriers by whole rows, with the rows
pinned. The move is about 1 %, at most a tenth of the way to the nearest barrier, and for sticky strike on the
coarse grid at least 2 %. On five products (`docs/greeks_validation.txt`) the greeks then change by about 1 %
(delta) and 2-4 % (gamma) between half and twice the bump. The tightest, a 7-day double no-touch at 0.95 / 1.05,
keeps a 3-4 % truncation error in its delta. The vanillas' greeks from the same pricings match the desk surface's
to 0.0001 (moneyness) and 0.0003 (strike).

**Vega** (`barrier ... --vega`). Each expiry the option sees has its implied vols raised by one point (the smile's
spline refitted on its knots, and capped at half the calendar spread to the next expiry). The leverage is refitted
and the Heston part held. All of those expiries are also bumped at once, for the option's expiries + 2 pricings,
24-44 s. The vanillas' vega matches the desk surface's own to 1e-6 and comes only from the two expiries around the
maturity. The knock-outs' and the no-touch's vega spreads over the earlier ones as well, and the expiries' sum
matches the parallel bump to 0.2-2.3 %.

**Model risk** (`barrier ... --model-risk`). The vanillas fix the leverage, not the stochastic part: change
kappa, xi or rho and the leverage takes up the difference, so the vanillas stay on the marks (they moved by under
1e-7 here) while the exotics move. `--model-risk` reprices the option with xi +-10 %, rho +-0.1 and kappa +-25 %
(six more pricings, 18 s). For the 28-day down-and-out put at 0.90 on 12 October (06:57 UTC, BTC), the no-touch of
0.7368 moved by 0.009 for xi, 0.008 for rho and 0.008 for kappa, between down and up. The fit cannot pin these
down either: on 11 October, kappa 6.0 / xi 2.76 and kappa 8.1 / xi 3.5 fit the long expiries within 0.1 vol
points of each other (1.52 and 1.42 rms), and a 28-day double no-touch at 0.90 / 1.10 is 0.508 under one and
0.527 under the other (`docs/design.md`, 11).

**Limits.** No rebates, no payment at the hit, no windows, no American exercise (for vanillas: below). The
barrier must lie two grid rows or more from the spot. Maturities go to the surface's last expiry. One product per
march.

## American options and US stock options

    python3 -s lsv/host/paper.py alpaca chain SPY 2026-11-20 --puts --marks lsv   # Alpaca's quotes, our marks
    python3 -s lsv/host/paper.py alpaca status --marks lsv                       # the paper account's options
    python3 -s lsv/model/american.py                       # float64 against the binomial tree (Black-Scholes)
    python3 tools/spread.py -- python3 -s lsv/host/validate_equities.py --port auto            # 41 underlyings
    python3 tools/spread.py -- python3 -s lsv/host/validate_equities.py --port auto --intraday 0.5,2,6 \
        --chains ~/lsv_runs/equities                       # an expiry the same day, made up on those chains
    python3 tools/spread.py -- python3 -s lsv/host/validate_quotes.py record   # a session: Alpaca's quotes and the
                                                                               # market's at the same moments

In Python (`lsv/host` on the path):

    from lsvfpga.equity_marks import EquityMarks, book_marks
    em = EquityMarks.build("SPY")                 # Cboe's chain now, the carry, the desk surface (about 10 s)
    em.desk(T, K, call)                           # Black-Scholes American at the surface's vol: (USD, vol)
    em.fit(client); em.lsv(client, [(T, K, call)])  # the LSV engine's American prices (AmericanResult)
    book_marks(["SPY261120P00700000"], client)    # a book's options, per underlying

US stock and ETF options are American and their stocks pay dividends (`docs/design.md`, 13). On the engine an
option takes two backward marches with the forward march's leverage, one with the exercise and one without. Their
difference, the early-exercise premium, is added to the forward march's European price. That is about 0.4 s an
option on the board; the forward march of the expiry runs once for all its options. The computer prepares the
data:
- the chain: Alpaca's quotes now (free, its indicative feed), or Cboe's delayed chain (the real quotes, 15 minutes
  old during the session);
- the Treasury's curve and the dividends (Alpaca's corporate actions, projected);
- the forwards the options imply, and the spot the first expiry implies;
- each quote's European equivalent, and the desk surface fitted to them.

The desk's mark is Black-Scholes American at the surface's vol. On 16 Oct it is inside the market's spread for 693
of SPY's 720 two-sided quotes and 613 of AAPL's 615. On the board the LSV reprices the European equivalents to
0.028 (SPY) and 0.011 (AAPL) vol points rms.

The LSV model's own premium is not Black-Scholes's. Under SPY's skew it is 0.4-0.85 of it for puts, and 1.2-1.3
for calls with a dividend before their expiry. The market's prices follow Black-Scholes's premium, so on 192 test
options over SPY's 16 expiries the desk's marks are inside the spread for 187. The LSV's are inside for 167, or
178 with the surface refitted with its own premium (`EquityMarks.consistent`). For AAPL, all 192 are inside under
either. Mark to the desk; the LSV's American price is the model's own, for its dynamics. An LSV mark that fails
the checks (the engine's flags, the price bounds, the march's European against the surface's) is reported with a
note instead.

Across 41 underlyings on the chains of 16 Oct (`host/validate_equities.py`; `docs/design.md`, 13), the desk's
marks are inside the spread for 99.3 % of 2,187 test options within 15 days and 99.5 % of 1,476 out to a year.
The LSV's are inside for 99.1 % of each, and none failed the checks. On its last day, an option's last
(34 % / vol)² hours are more than the LSV's grid resolves: all of SPY's expiry day at its 11 % vol, a stock at
34 % its last hour. Its marks are then the desk's. On expiries made up 6, 2 and 0.5 hours out, the desk's marks
are inside the made-up spread for 100, 99.6 and 93.9 % of the options. Every miss is on an expiry with fewer than
6 two-sided quotes, which is left off the surface.

**Limits.** American vanillas only: no American barriers, no Bermudans.

## Running it as a service

**Start, stop, status, install permanently:**
`lsv/host/lsvctl.sh start|stop|restart|status|log|summary|install|uninstall`, explained step by step in
[`docs/service.md`](docs/service.md). That document also shows how to view the results while it runs and
afterwards (below, *Viewing the results*).

`host/lsv_service.py` runs the chains of BTC and ETH every few minutes (`--every`, default 5). Each cycle, per
currency:
1. Fetch the chain from Deribit and fit the desk surface (on the computer).
2. Look at the Heston part on the engine: it is **held** while it fits (below).
3. Price every quote with the LSV marches.
4. Price the reference barrier options and check them (below); every `--greeks-every` cycles also their greeks.
5. Keep and publish everything (below), and check it against the alert rules.

**Fresh marks every cycle, the board or not.** The desk surface is fitted on the computer, so a cycle with a chain
always publishes its marks (`desk_iv` per quote). The LSV engine's numbers (`lsv_iv`, `lsv_price_fwd`, the
products) come with them only when the engine priced the chain within the rules: no saturation flag, the marks
within `--max-rms`, and every march's final marginal holding its mass to the last bit (below). Otherwise those
fields are left empty and an alert says why.

**Checks that need no reference.** Every chain the engine prices (`price_lsv.py`, the service) is also checked
against nothing but itself: no closed form, no Black-Scholes, no market (`lsvfpga/chain.py`,
`host/hestonfpga/reference_free.py`). Its prices must be free of static arbitrage: within their bounds, call
spreads between nothing and their width, butterflies worth nothing or more, a later expiry's call worth at least an
earlier one's at the same K/F; all in units of the forward, beyond 1e-6. Each march's final marginal is read back
(2 KB). Its mass must be exact in the engine's fixed point, since the flux scheme conserves it to the last bit: a
difference means a lost word or a misbehaving device, and the service alerts and leaves the engine's numbers out.
Its mean forward E[e^x] must be 1 (the martingale; the service warns beyond 1e-5), and it may hold no negative
mass. On the saved BTC and ETH chains: no violation in 433 and 360 quotes, the mass exact, E[e^x] - 1 = -5e-8 and
-8e-7 for the 19-day and the year's march. The service keeps them in each cycle's record (`reference_free`). `latest_<CUR>.json` says which
with `lsv_ok` and `marks_source`. Tested on the board with the board held by another program (a warning, the desk's
marks, the engine again the next cycle) and with no board at all (an alert, the desk's marks).

**The board is shared.** Every program that uses the board holds a lock on its port while it does
(`lsvfpga/session.py`; another program waits for it, up to 5 minutes by default). The service holds it for a cycle
only, so `products_lsv.py`, `price_lsv.py` or a check started meanwhile runs between two cycles. After an overrun
the service still leaves the board free for a second before the next cycle. A cycle waits `--board-wait` seconds
(60) for a program that has the board, and otherwise publishes the desk's marks alone with a warning. A program
that keeps the board for long, such as `price_lsv.py --watch` or `validate_greeks.py`, leaves the service on the
desk's marks meanwhile. The deep check's second process is started afresh rather than forked: a fork would keep
the port and the lock open and shut every tool out.

**Notifications** (`--notify-file FILE`, which `lsvctl.sh` sets). The same three things as the e-mail below,
appended to a file to read by hand: alerts (new, still on after `--alert-repeat` hours, cleared), a notice at start
with the time down, and the day's summary. Every `--summary-every` cycles (12, hourly) the service also rewrites
`<dir>/summary.txt` with the run so far, read from its tables: cycles and gaps, how often the engine's numbers were
published and why not, the marks, the stochastic part, timings, problems, the products, the deep checks and the
latest greeks (`lsvctl.sh summary` makes it at any time).

**E-mail** (`--mail`). The service can mail the same three things through SMTP, with the settings in
`~/.config/lsv/mail.env` (owner-only, outside the repository; `lsv/host/lsv_mail.py --init ADDRESS` writes it
without the password):
- alerts: at most one message a cycle, for alerts that are new, still on after `--alert-repeat` hours (6), or
  cleared. Alerts are told apart by their text without the numbers, so a repeating one does not mail every cycle;
- a notice when the service starts, with how long it was down since its last cycle on record (with no UPS, a
  power cut shows up here);
- a summary of the day after `--daily-utc` (08:30): cycles, how many had the engine's numbers, marks against the
  desk's, refits, products, deep checks, warnings, free disk. If it does not arrive, the computer is down.

Warnings and notes stay in the log and `health.json`. For Gmail the password is an app password (Google account
> Security > 2-Step Verification > App passwords), put into the file by its owner; `lsv_mail.py --test` sends a
test message.

**Greeks, logged.** Every `--greeks-every` cycles (12, hourly at the default period) the service also takes the
reference products' delta and gamma under both sticky dynamics (`products.barrier_greeks`, about 60 s a
currency) and appends them to `<dir>/<CUR>_greeks.csv`. Together with the snapshots, this is the data for choosing
the hedging dynamics.

**The stochastic part is held** (`--heston-policy hold`, the default). Refitting it at every snapshot moves the
exotics with every move of the optimum, while the vanillas stay on the marks either way (the leverage takes up
the difference). So the service keeps its parameters and replaces them only when a refit fits the marks better
by more than `--heston-threshold` vol points (0.25 rms over the fit's quotes), and at the first cycle after
`--heston-refit-at` UTC (08:00, after Deribit's settlement; `''` never). Every replacement is logged as a note,
with the reason. The parameters, their fit and the reason are kept in `<dir>/<CUR>_heston.json` across restarts;
`price_lsv.py` and `products_lsv.py` read them with `--heston-state`. `--heston-policy refit` refits every cycle.
Replayed on the board over 22 snapshots per currency (`docs/design.md`, 11), a refit within the afternoon never fit
more than 0.05 vol points better than the held parameters. Refitting every three minutes moved the reference
no-touches by 0.0001-0.0002 rms against held parameters, a tenth of their 3-minute moves with the market. The day's
refit moved them by 0.0003 (BTC) and 0.0035 (ETH). The vanilla marks are the same under every policy.

**Reference products, checked.** Every `--products-every` cycles (1), the service prices three barrier options
on the engine: a 28-day down-and-out put at 0.90 and up-and-out call at 1.10 of the spot, and a 7-day double
no-touch 0.95/1.05 with daily fixings (`REFERENCE` in the script, about 10 s a currency). It checks each one
(`lsvfpga/checks.py`):
- the prices sit within their static bounds before anything clips them;
- the control variate's correction is no larger than the march's monitoring error can be;
- a move since the last check has a cause: the spot moved, or the stochastic part was refitted.

Every `--deep-every` cycles (12, hourly at the default period), a second process recomputes the first option
with float64's marches and a Monte Carlo of the model, in about 90 s. The engine must match float64 to 2e-5,
which catches a fault of the device or the link. The Monte Carlo must agree within three times the validated
errors. In a 5-cycle test on 12 October, every check passed: the engine matched float64 to 1.6e-7 (BTC) and
5e-8 (ETH), and the no-touch matched the Monte Carlo within 0.0005 (its standard error 0.0009).

    lsv/host/lsvctl.sh start        # runs the following in a session of its own (docs/service.md)
    python3 tools/spread.py -- python3 -s lsv/host/lsv_service.py --cur BTC,ETH --every 5 --dir ~/lsv_runs \
        --http 8765 --port auto --program --notify-file ~/lsv_runs/notifications.txt

What it keeps and publishes:
- `<dir>/<date>/<CUR>/<HHMM>_chain.csv`, `_surface.json`, `_quotes.csv`: every snapshot, its surface, and every
  quote's bid, ask, desk and LSV vol.
- `<dir>/<CUR>_cycles.csv`: one line a cycle (timings, Heston parameters and what was done with them, marks
  statistics, engine status, problems).
- `<dir>/<CUR>_products.csv`: one line per reference product per check (spot, forward, vanilla, knock-out,
  knock-in, no-touch); `<dir>/<CUR>_greeks.csv`: their greeks under both dynamics, each `--greeks-every` cycles;
  `<dir>/<CUR>_deep.csv`: the deep checks; `<dir>/<CUR>_heston.json`: the held stochastic part.
- `<dir>/notifications.txt` (with `--notify-file`) and `<dir>/summary.txt`: for reading by hand.
- `<dir>/latest_<CUR>.json` and `<dir>/health.json`, replaced in one step each cycle. With `--http PORT` they
  are also served at `http://127.0.0.1:PORT/latest/<CUR>` and `/health`.

**Viewing the results** ([`docs/service.md`](docs/service.md) has the details). While it runs:
- `lsvctl.sh status` at a glance;
- `notifications.txt` for the alerts;
- `lsvctl.sh summary` for the run so far, and `lsvctl.sh log` for each cycle;
- the newest `_quotes.csv` for the marks, and the web address for programs.

Afterwards the files stay, and `lsvctl.sh summary` covers the whole run. A saved snapshot can be priced again on
the board with that cycle's stochastic part: `--surface <HHMM>_surface.json`, with `--heston` from
`<CUR>_cycles.csv`. On 12 October that gave back the published marks (rms 0.013, the same clock count) and the
published no-touch (0.73786).

Alerts (the log, `health.json`, `--notify-file`, `--mail` and `--alert-cmd`):
- a chain that cannot be fetched twice in a row;
- a failed surface or Heston fit;
- an engine saturation flag;
- marks off by more than `--max-rms` (0.1 vol points rms over the two-sided quotes);
- a reference product outside its static bounds, the engine's marches not float64's, a Monte Carlo far off;
- more than `--max-gap` quotes (10) outside their spread beyond those the desk surface leaves;
- a board that does not answer (the desk's marks published alone).

Warnings: the board held by another program past `--board-wait` (the desk's marks alone), the leverage at its
bounds, a chain older than `--stale` minutes, a cycle longer than its period, a product check's warning (an
oversized control variate, an unexplained move, a Monte Carlo somewhat off). Notes: the stochastic part refitted.

With `--program` the service loads `quartus/output_files/lsv_c5g.sof` whenever the board answers as another
build or not at all, e.g. after a power cycle. Tested: with the Bates build loaded, it reprogrammed the board,
reconnected and priced within 20 s. After every march the client also reads back the registers it wrote. A
board reprogrammed under it, which comes up with zeros, is caught there, and the march runs again with every
word.

`host/lsv_service.service` is a systemd user unit for it; `lsvctl.sh install` installs it (`docs/service.md`).

## A trading strategy

`host/strategy.py` sells short-dated put spreads, call spreads and iron condors on cheap stocks with high open
interest, priced on the FPGA; [`docs/strategy.md`](docs/strategy.md) explains it. Every structure caps its loss
(the gap between the strikes less the credit), and the caps per trade, per underlying and in all are shares of a
configured capital. Every 15 minutes of a session it takes Cboe's delayed chains and the stock now. The engine
prices every leg at the chain's moment and moved to the stock now, with its delta and the chances of the stock
ending past each strike. Then the strategy picks the structures, sizes them within the caps, and opens and closes
them with limit orders: simulated on the market's later quotes ("dry"), or in Alpaca's paper account.

    python3 tools/spread.py -- python3 -s lsv/host/strategy.py scan               # the candidates now
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py compare --program  # LSV, Heston, Bates, desk
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py run --sessions 5   # dry run

The legs' prices come from the LSV engine by default, or from Heston or Bates on the PDE engine (the Bates
bitstream: `compare --program` switches the board between them and leaves the LSV build on it).

## Paper trading

`host/paper.py` trades on paper, explained in [`docs/paper.md`](docs/paper.md):
- **Crypto options on Deribit**, simulated here on Deribit's live market, with no account: its USDC-settled
  options (0.01 BTC the minimum), its order book, fees, ticks and delivery prices, and an estimate of its margin.
  Each position shows Deribit's marks next to the service's own.
- **US stock options on Alpaca**, in Alpaca's own paper account, once its keys are in
  `~/.config/lsv/alpaca.env` (`paper.py alpaca init` writes the file without them).

The service looks at both accounts every cycle: it records them in `<dir>/paper/`, notifies fills and
settlements, and raises an alert when the Deribit account falls below its maintenance margin.

    python3 -s lsv/host/paper.py deribit init --cash 1000
    python3 -s lsv/host/paper.py deribit chain BTC 23OCT26
    python3 -s lsv/host/paper.py deribit spread BTC_USDC-23OCT26-86000-C BTC_USDC-23OCT26-87000-C 0.01
    python3 -s lsv/host/paper.py deribit status
