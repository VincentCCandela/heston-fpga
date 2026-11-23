# Rough Bergomi on the Cyclone V GX: a Monte Carlo engine

A third engine for the Terasic C5G board, next to the Heston/Bates PDE
engine and the particle filter, and separate from them. It has its own
model, RTL, tests, host software and Quartus project, all under `rbergomi/`.

It uses, unchanged, the generic blocks `rtl/common/{mul_pipe,delay_line,ram_sdp,uart}.v`,
the command interpreter `rtl/top/bus_bridge.v` and the host's link layer
`host/hestonfpga/link.py`. The board speaks the same serial protocol, so the
same tools reach it. No file outside `rbergomi/` was changed, apart from the
top-level README, which describes this engine too.

    dF/F = sqrt(V) dW,   V_t = xi0(t) exp(eta Y_t - eta^2/2 t^(2H)),   Y_t = int_0^t sqrt(2H) (t-s)^(H-1/2) dZ_s

Rough Bergomi has no PDE and no characteristic function, so this is a
Monte Carlo engine:

- **Per path, constant work.** The hybrid scheme with an exact last cell and
  the older history as eight exponentials keeps ten numbers of state per
  path.
- **One path-step per clock per lane, no stalls.** Six lanes keep 32 paths
  each in flight.
- **Histograms that price every strike of every expiry exactly** for the
  simulated paths.
- **Path-dependent payoffs the same way.** Instead of the forward, an
  expiry's histogram can receive the path's running maximum or minimum, its
  average, or its return since an earlier expiry, with knock-out barriers
  and the knocked paths in a histogram of their own. One solve then prices
  barriers (knock-in and knock-out), touches, lookbacks, Asians or
  forward-start options at every strike and level.
- **Two extensions for the vanilla fits, with no change to the engine.** A
  cutoff in the kernel, so that old shocks fade (host words), and Merton
  jumps in the forward, priced on the computer from the histograms. On the
  live chain of 9 October they take the fit from 1.23 to 0.57 vol points
  rms and lift H off the floor of its search (`docs/design.md` 7.7).

`docs/design.md` explains every choice, the alternatives and their costs,
the results, the strengths and weaknesses, and what is verified.

## Status

**Verified on the board** (2026-10-09, the build with path statistics,
"RBG2"). `host/board_check_rb.py` runs one session on the board and on the
bit-accurate simulator of the build and compares every word:

- **Seventeen solves, every word identical.** That covers about 95 000
  histogram words, every status word (including the saturation and overrun
  flags) and every cycle count. The solves include both BTC chains, 16
  expiries, 1024 steps, one batch, crafted words that drive every clamp,
  and the kernel with a cutoff (`docs/design.md` 7.7; added 9 October).
  Four have path statistics: every statistic, windows, barriers, knocked
  paths kept or left out, saturated keys, and a client's path solve that
  reads all 16 histograms. A repeated solve and a 192-quote solve over four
  transfers also match.
- **A whole calibration, identical to the last bit.** The short-dated chain
  takes 71 solves: 3.1 s on the board, 16 s on the simulator, same fit.
- **The exotics on the live chain** (`host/exotics_rb.py`): the fit and 56
  path solves of 262 144 paths in 44 s on the board. Eight of the solves,
  replayed through the simulator, were identical.

**Verified in simulation.**

- **Bit-exact.** The RTL reproduces the integer Python model bit for bit
  (Icarus Verilog), in 23 engine configurations (every histogram word, every
  path's final state and path statistics, flags, cycle counter) and at the
  serial pins for a recorded host session with a reset in the middle.
- **Against float64 and theory.** The integer model is measured against
  float64, against an exact (Cholesky) simulation and against Black-Scholes,
  for path-dependent payoffs too. Its at-the-money skew follows the
  T^(H-1/2) power law of rough volatility.

**Reference-free.** `price_rb.py` ends with checks that need no reference at all: no closed form, no
Black-Scholes, no market (`docs/design.md`, 9). The prices are checked for static arbitrage (bounds, call spreads,
butterflies, calendar spreads, in units of the forward). E[F_T/F_0] is checked against 1 in standard errors. And
every price's Monte Carlo error comes from repeating the solve with independent seeds (`--replicates`, default 6).

`python3 rbergomi/tb/run_all.py` reruns all of it without a board (35 steps,
about three minutes). It needs only numpy (Ubuntu's 1.26 or 2.x) and Icarus
Verilog; there is no scipy anywhere in `rbergomi/`. `docs/test_report.txt` is
its last output.

**Compiled.** `quartus/rbergomi_c5g` (6 lanes, 8 factors) compiles with
Quartus Prime Lite 24.1 in about 9 minutes. It fits the 5CGXFC5C6F27C7 with
15,859 of 29,080 ALMs (55 %), 316 of 446 M10K blocks (71 %) and 126 of 150 DSP
blocks (84 %), with no critical warnings. It meets timing at 50 MHz in every
corner (worst setup slack 5.2 ns, about 68 MHz at most; hold met). No DSP
block uses the dedicated input chain that Quartus got wrong in the Bates
build (`quartus/README.txt`). The path statistics took no DSP block.

**The serial link's receive FIFO.** The link has no flow control, and the
commands queued behind a wait sit in a 512-byte FIFO. The first client put
every histogram read there: 275 bytes for the short-dated chain, but over
512 for a chain of about 100 quotes. On the board that overflow corrupted
the replies without any error. The prices were garbage.

The client now:
- splits the reads over several transfers,
- reads the engine's ID and the overflow flag at the end of every solve,
  and raises an error if either is wrong.

Tests cover it at the RTL's serial pins and on the board (`docs/design.md`
6.1).

**Live chains.** `price_rb.py --live BTC` fetches the chain from Deribit
(one public HTTPS request, numpy only) and fits it. The first full live
chain is in `data/` (section "Numbers"), and an offline test serves a saved
chain from a local stand-in for Deribit.

**Not done.**

- **American and Bermudan exercise.** Longstaff-Schwartz regresses on every
  path's state at every date, backwards in time: not a streaming datapath.
- **Payoffs that combine several dates of one path**, such as a cliquet
  with a global cap. A histogram keeps one statistic per expiry.
- **Continuous monitoring.** Barriers and fixings are on the schedule's
  steps; a continuous barrier takes the Broadie-Glasserman-Kou shift on the
  host (`docs/design.md` 3.8).

## Commands

No board needed: everything runs on the bit-accurate simulator of the build.

    python3 rbergomi/tb/run_all.py                                  # every check (Icarus Verilog, numpy)
    python3 rbergomi/host/price_rb.py --chain host/data/deribit_btc_options_2026-10-06_short.csv
    python3 rbergomi/host/price_rb.py --live BTC --save btc.csv     # the chain as Deribit quotes it now
    python3 rbergomi/host/price_rb.py --chain FILE --seeds 2        # refit with other seeds: the Monte Carlo spread
    python3 rbergomi/host/mc_spread_rb.py --chain FILE --port auto  # 8 seeds x 3 path counts (board: minutes)
    python3 rbergomi/host/price_rb.py --chain FILE --lev 0          # the textbook forward step
    python3 rbergomi/host/price_rb.py --chain FILE --plain          # rough Bergomi alone: no cutoff, no jumps
                                                                    # (--no-cutoff, --no-jumps: one of them)
    python3 rbergomi/model/exp_euler.py                             # why the forward step is corrected (3.4)
    python3 rbergomi/model/exp_skew.py                              # the skew's power law (7.3)
    python3 rbergomi/host/exotics_rb.py --chain FILE                # fit, then barriers, touches, lookbacks,
                                                                    # Asians, forward-starts against Black-Scholes
    python3 rbergomi/host/exotics_rb.py --chain FILE --params 0.01,2.37,-0.46   # no fit: H, eta, rho
    python3 rbergomi/model/exp_paths.py                             # path statistics against float64 and theory

With a board: compile `rbergomi/quartus/rbergomi_c5g` if
`output_files/rbergomi_c5g.sof` is missing
(`quartus_sh --flow compile rbergomi_c5g -c rbergomi_c5g` in
`rbergomi/quartus/`), program it, check it, and use `--port auto`:

    cd rbergomi/quartus && quartus_pgm -c 1 -m jtag -o "p;output_files/rbergomi_c5g.sof" && cd ../..
    python3 rbergomi/host/board_check_rb.py           # the board against the simulator, word for word
    python3 rbergomi/host/board_check_rb.py --fit     # and a whole calibration on both
    python3 rbergomi/host/price_rb.py --chain FILE --port auto
    python3 rbergomi/host/exotics_rb.py --chain rbergomi/data/deribit_btc_options_2026-10-09.csv --port auto

Programming replaces whatever bitstream the board runs (a `.sof` is lost at
power-off); `quartus_pgm -c 1 -m jtag -o "p;quartus/output_files/bates_c5g.sof"`
puts the Bates build back.

**Over Wi-Fi.** The bitstream has the ESP-01S link of the other builds
(`esp01s/README.md`): with the module on the board's header JP9 and SW0 up,
every tool here takes `--port tcp:hft-c5g.local` instead of a serial port,
from any computer on the network:

    python3 rbergomi/host/board_check_rb.py --port tcp:hft-c5g.local
    python3 rbergomi/host/price_rb.py --chain FILE --port tcp:hft-c5g.local

The module talks 1 Mbaud, this build's own rate, so only the network's round
trips are added. Compiled with the link on 22 November: 15,775 ALMs (54 %),
316 M10K and 126 DSP blocks, timing met at 50 MHz in all four corners (worst
setup slack 5.28 ns). On the board the same day, through the module:
`board_check_rb.py` word for word (7.0 s on the device, 420 KB back; one
register read there and back 7.2 ms median), `esp01s/test/link_check.py`
4 of 4, and `price_rb.py --live BTC` fitted and priced the chain (270
solves, 214 s, 41 s of them in the engine). With SW0 down it passes over USB
as before: a calibration solve there and back in 34.8 ms, against 50.9 ms
over Wi-Fi.

## Numbers

**BTC options, 6 October 2026, the short-dated chain** (55 quotes, 6
expiries, 0.8 to 17 days):

| model | parameters | rms / worst, vol pts |
|---|---|---|
| Heston (PDE engine, top-level README) | 5 | 1.86 / 5.24 |
| Bates (PDE engine, top-level README) | 8 | 0.76 / 2.05 |
| **rough Bergomi**, 16 384 paths (simulator) | 3 + a forward variance level per expiry | **0.81 / 2.30** |
| **rough Bergomi**, 262 144 paths (board) | 3 + a forward variance level per expiry | **0.83 / 2.41** |

The fit has H = 0.01 (the floor of the search), eta = 2.5 and rho = 0.0, with
40 of 55 quotes inside their bid-ask spread. Two other seeds give rms 0.79
and 0.83. The roughness runs to its limit to produce the short end's
curvature, as Bates needed jumps for it (`docs/design.md` 7.2).

With the kernel's cutoff and jumps (7.7, the default now) the board's fit is
**0.54 / 1.56 vol pts with 48 of 55 quotes inside the spread**: 4.3 jumps a
year of about -4 % (delta 0.075). H stays at its floor here and the cutoff
goes to the top of its range (30 a year): on a chain of 17 days the kernel
is asked to be rough and short-lived at once. Heston and Bates on a fitted
clock: 1.00 / 3.10 and 0.51 / 1.57 (top-level README, *Fit quality*).

On the **4 October chain** (44 quotes, 8 expiries from 2 to 173 days) the
path count matters:
- **262 144 paths on the board:** rms 1.13 / worst 2.82 vol pts, with
  H = 0.01, eta = 2.43 and rho = -0.39. That lies between Heston (1.55)
  and Bates (0.93).
- **16 384 paths:** the fit stops in another basin (H = 0.077, rms 1.44).
- **With the kernel's cutoff and jumps** (262 144 paths, board): rms 0.32 /
  worst 1.12 vol pts, 41 of 44 quotes inside the spread, with H = 0.14,
  eta = 3.54, rho = -0.28, a cutoff of 2.1 a year and 57 jumps a year of
  about 2 %. Bates on a fitted clock, with as many parameters (15 for 44
  quotes): 0.63 / 2.55.

**A full live chain, 9 October 2026** (`data/deribit_btc_options_2026-10-09.csv`,
960 options). The fit used 255 out-of-the-money quotes in 11 expiries from 1
to 350 days, all three models on the same quotes and on the board:

| model | parameters | rms / worst, vol pts | solves, time |
|---|---|---|---|
| Heston | 5 | 2.06 / 7.68 | 66, 4.0 s |
| Bates | 8 | 1.62 / 6.10 | 211, 59.6 s |
| **rough Bergomi**, 262 144 paths | 3 + 11 curve levels | **1.23 / 8.19** | 99, 26 s |

Rough Bergomi is best at 8 of the 11 expiries, most clearly at the short
end: 1.6 vol pts at one day, against 3.6 for Bates and 4.9 for Heston. Its
worst quotes are the far wings of the 77-day quarterly expiry, whose skew
one rho cannot match. It has more parameters than Bates here (one curve
level per expiry).

The fit puts H at the floor of its search (0.01), where the model is so
heavy-tailed that 16 384 paths leave the fitted H to the seed.
`host/mc_spread_rb.py` measured this on the board with 8 seeds
(`docs/design.md` 7.5). With 262 144 paths, seven of eight fits agree on
eta 2.37 ± 0.01 and rho -0.46 ± 0.01. `price_rb.py` therefore uses 262 144
paths on the board by default.

**The same quotes with the two extensions** (`docs/design.md` 7.7; the
default of `price_rb.py` now, `--plain` for the rows above). Heston and
Bates also run on a fitted business-time clock now (top-level README, *Fit
quality*). All on the board:

| model | parameters | rms / worst, vol pts | inside the spread | solves, time |
|---|---|---|---|---|
| Heston, fitted clock | 5 + 10 clock speeds | 1.34 / 7.97 | 82 of 255 | 150, 18 s |
| Bates, fitted clock | 8 + 10 clock speeds | 0.75 / 3.72 | 148 of 255 | 376, 198 s |
| **rough Bergomi, kernel cutoff and jumps** | 7 + 11 curve levels | **0.57 / 2.34** | 185 of 255 | 354, 288 s |

| rms by expiry, vol pts | 1 d | 2 d | 3 d | 7 d | 14 d | 21 d | 49 d | 77 d | 168 d | 259 d | 350 d |
|---|---|---|---|---|---|---|---|---|---|---|---|
| rough Bergomi | 1.59 | 1.24 | 1.06 | 0.79 | 0.84 | 1.13 | 1.13 | 2.43 | 0.95 | 0.68 | 0.58 |
| with cutoff and jumps | 0.64 | 0.74 | 0.87 | 0.72 | 0.27 | 0.73 | 0.35 | 0.71 | 0.44 | 0.26 | 0.31 |

The fit is H = 0.12, eta = 3.15, rho = -0.31 and 100 jumps a year (the top
of the range) of about 3 % (mu_j +0.007, delta 0.028), on the forward
variance curve's clock; the cutoff is not used (0). The jumps take the short
end's curvature, so H comes off its floor, and so many small jumps act like
a second, steadier diffusion next to the rough one. The 77-day expiry, the
worst before at 2.43 rms, is 0.71, and its 35 000 put is 2.3 vol points off
instead of 8.2. A few path-steps hit the variance clamp at the optimum
(status bit 2; two of 46 million at a fit of the same shape), far below the
Monte Carlo error. The first version of the jumps, at a constant rate, gave
0.76: it had the diffusion give up the weekend's variance (6.9 % forward vol
from Saturday to Sunday; 17.8 % on the curve's clock).

**Path-dependent options on the same chain** (`host/exotics_rb.py` on the
board: the fit above, then 262 144 paths per solve and four seeds).
Rough Bergomi is compared with Black-Scholes at the market's at-the-money
vols, on the same dates and random numbers. Prices are in units of the
forward, and levels in units of the expiry's standard deviation sd:

| 77 days (the quarterly expiry) | rough Bergomi | Black-Scholes |
|---|---|---|
| call, strike 1 | 0.06703 | 0.06759 |
| down-and-in put, strike 1, barrier e^-1.5sd | 0.02916 | 0.02206 |
| down-and-out put, the same | 0.03789 | 0.04553 |
| one-touch up, e^sd | 0.1324 | 0.1952 |
| floating-strike lookback put, E[max - F_T] | 0.1073 | 0.1275 |
| Asian call, strike 1 | 0.02162 | 0.02140 |
| forward-start vol from 21 days, at the money | 36.84 % | 38.43 % |

The two models agree at the money, on vanillas and Asians. Rough Bergomi
makes touches up to a third rarer and the downside heavier, which moves
many barrier and lookback prices by 10 to 30 %. The full menu at four expiries,
with its accuracy checks, is in `docs/design.md` 7.6.

**Speed, measured on the board.** 6 lanes x 50 MHz = 3e8 path-steps per
second. A solve of the short-dated chain (105 steps, 16 512 paths) is 293 766
clocks: 5.9 ms in the engine, 35 ms there and back. The other 29 ms is the
1 Mbaud link moving about 3 KB. The whole fit (71 solves) takes 3.1 s on
the board and 16 s on the simulator. With 262 144 paths it takes 10.6 s on
the board; the simulator would need about 5 minutes.

The engine itself is about one CPU core's worth with the same scheme. What
the FPGA adds is a clock count known in advance and a datapath checked bit
for bit (`docs/design.md` 7.4).

## Where things are

    model/    kernel.py   kernel, sum-of-exponentials fit, schedules, scheme variance, leverage beta
              rb_float.py float64 references: exact (Cholesky), hybrid (convolution), the engine's scheme
              rb_fixed.py bit-accurate model: formats, tables, random numbers, lanes, histograms, timing,
                          host words
              gen_rtl.py  writes rtl/gen/ from rb_fixed.py
              exp_*.py    experiments: kernel fit, scheme accuracy and steps, forward step, skew power law,
                          path statistics (exp_paths.py, also a test)
    rtl/      rb_roms.v rb_lane.v rb_acc.v rb_engine.v rb_top.v rb_c5g_top.v; gen/ is generated
    tb/       run_rb_engine.py (RTL = model), run_rb_top.py (serial pins), check_project.py, run_all.py
    host/     rbfpga/ (session, simdev, client, chain, calib), price_rb.py, selftest_rb.py,
              board_check_rb.py (the board against the simulator), mc_spread_rb.py (Monte Carlo error of fits),
              exotics_rb.py (path-dependent options against Black-Scholes)
    quartus/  rbergomi_c5g.qpf/.qsf/.sdc (pins as the other builds)
    docs/     design.md, test_report.txt (run_all), board_report.txt (board_check_rb.py --fit on the board),
              exotics_report.txt (exotics_rb.py on the board)
    data/     the live BTC chain of 9 October 2026, and its 255 quotes alone (what host/calibrate.py fits
              for the comparison: that host would otherwise cut the longest expiries)
