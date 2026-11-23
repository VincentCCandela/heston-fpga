# The LSV engine: design notes

A fourth engine for the Terasic C5G board, separate from the Heston/Bates PDE engine, the particle filter and the
rough Bergomi engine. Its job: reproduce the desk surface's marks (`host/hestonfpga/surface.py`, the
arbitrage-free surface the host fits to a chain) with a model that also has dynamics. It is a local-stochastic
volatility (LSV) model. Its stochastic part is Heston's; the leverage function makes it reprice the surface.

Contents: 1 the model; 2 the scheme; 3 numbers (the LF format, fixed point); 4 the hardware; 5 the host's part;
6 results; 7 verification; 8 strengths, weaknesses, changing things; 9 products: the second density; 10 expiries
within hours; 11 the stochastic part over time; 12 greeks and vega with the leverage refitted; 13 American
exercise and US stock options.

## 1. The model

Under the forward measure, with x = ln(F_t / F_0(t)):

    dx = -L(x,t)^2 v/2 dt + L(x,t) sqrt(v) dW1
    dv = kappa (theta - v) dt + xi sqrt(v) dW2,      d<W1, W2> = rho dt
    L(x,t)^2 = sigma_Dupire^2(x,t) / E[v | x_t = x]

With L = 1 this is Heston. The leverage gives x the marginals of Dupire's local-volatility model for the desk
surface (Gyongy), so the model reprices the surface by construction, up to discretisation error. E[v | x] needs
the joint density of (x, v) at time t, hence a **forward** march: the Fokker-Planck equation m_t = A^T m for the
masses m (density times cell size). One march prices every strike of every expiry: at an expiry the masses are
summed against the payoffs.

**sigma_Dupire** comes from the desk surface in total variance w(k, T) (lsv/model/smiles.py: the SVI smiles
plus their B-spline corrections, as the host fitted them; the engine evaluates them itself, section 4):

    sigma^2 = w_T / g,   g = (1 - k w'/(2w))^2 - (w'^2/4)(1/w + 1/4) + w''/2

with w, w', w'' interpolated linearly in time between the expiries' slices, and w_T their difference quotient.
g is floored at 1e-4 and sigma^2 capped at 400.

**The stochastic part** is Heston fitted to the desk marks of the expiries of 30 days and more. Fitting all
expiries pushes kappa to 29-87 and xi to 7-21, and the leverage's feedback is then unstable at any mixing. The
three saved chains' fits are in `lsv_float.SURFACES`. For a new chain the host fits them **on the engine**, with
the leverage off (section 5).

## 2. The scheme

**Grid.** 256 x 32 nodes; x in [-3, 3] concentrated at 0 (sinh), v in [0, 8] concentrated at 0 (v_conc 0.1).
There are two x profiles: *fine* (x_conc 0.02) and *coarse* (0.15). The marks do not depend on NV (16, 32 and 64
give the same marks); this v grid gives Heston its best accuracy. Rows 0 and 255 absorb: what flows into them
stays. Closing (reflecting) them cost up to 1.4 vol points on ETH's one-year deep puts, because 1.4 % of the
mass lies below x = -3.

**Flux form.** Every operator, explicit and implicit, is written as fluxes across the interfaces between nodes:
a flux leaves one node and enters the next. The mass is then conserved **exactly**, rounding included. This
mattered more than anything else in fixed point. The transposed solve's column sums cancel 1 + A + C ~ 1e4, so
2^-26 rounding leaked 3e-4 of the mass onto high-v lines, which wrecked E[v|x] at the density's front.

**Time stepping.** Hundsdorfer-Verwer in delta form on A^T (th = 1/2 + sqrt(3)/6), with the corrector in half
fluxes:

    D0/2 = explicit;  D2 = W' Z' (2 D0/2);  Y = m + D2;  E0 = D0/2 + F(Y)/2 - D2;  m' = Y + W' Z' E0

    Z' = (I - th dt A1^T)^-1 (x: Thomas on the interface fluxes, row-dominant, factors in [0,1] made per step)
    W' = (I - th dt A2^T)^-1 (v: cyclic reduction of the interface system, tables per segment)

Halving after the fact (rnd(D0 + FY, 1)) leaked 0.25 LSB per node and step; the half fluxes leak nothing.
The march starts from a point mass split over four nodes, with Douglas (th = 1) damping steps. Their length is
capped so that the first explicit increment stays below 1 (`damping_cap`). Where that cap is under the engine's
shortest step (DT_MIN, 2.01 min), the damping steps are DT_MIN long instead, and the increment may reach
`D0_OVER` = 1.5 (`schedule(damp_over=)`, which `plan()` passes); past that the plan refuses. The case was MARA
on 22 Oct: about 100 % vol, a local vol of 116 % at the start, and a cap of 1.6 to 2.0 min. Run bit for bit on
its chain, the datapath saturated no word with first increments up to 1.96, 4 words at 2.35 and 10 at 2.94. The
whole 331-step march agreed with float64 to 5e-7 of the forward at increments of 1.01 and 1.39, as at 0.99.

**Two marches.** A *fine* one (x_conc 0.02, 120 steps, at least 40 in the first interval) prices the expiries
of up to 35 days. A *coarse* one (0.15, 200 steps) prices the rest. The fine grid at long steps makes the
leverage's feedback unstable: the Jacobian's spectral radius exceeds 1 at two-day steps, in modes within 0.01
of the money. Both marches have segments that end on every expiry up to their last, so that each segment lies
inside one interval of the surface. An expiry under half a day away gets a third, short march of its own, and the
other two then start after it (section 10).

**Leverage per step.**

    E = (S1 + eps vbar) / (S0 + eps)        S0, S1: the row's mass and sum of v m; eps = 1e-7, vbar this step's
    Em = E + f (E - E_back)                 the trend over two steps, f = min(0.5 dt/(dt_1 + dt_2), 0.5) ...
    Em = min(max(Em, 0.8 E), 1.2 E)         ... at most 20 % of E (on the fine march; the coarse needs none)
    lam = clamp(sigma^2 / Em, 1e-3, 4096)   L = sqrt(lam)

The upper bound 4096 is needed: 64 clipped the deep wings, which need a local vol of 2 to 4 at short t.

## 3. Numbers

**LF**, the engine's small floating point (lsv/model/lfloat.py): a 27-bit signed mantissa normalised to
2^25 <= |m| < 2^26, a 10-bit exponent, zero = (0, -512), every operation rounded half up once. Its operations
are exact integer formulas, so the Python model and the RTL agree bit for bit:
- `mul`, `add` (4 guard bits), `div` (floor(|a| 2^27/|b|), then normalised), `sqrt` (isqrt);
- `prod` (an LF coefficient times a fixed-point datum: the exact product, rounded once);
- `mac` (exact sums of products), `to_fix`, `lt`.

The host's words are 32-bit floats {mantissa[31:8], exponent[7:0]} (23 significant bits), widened on chip.

**Fixed point** (lsv/model/lsv_fixed.py, the integer model):
- masses Q2.40 (42 bits; Q2.34 left 0.1 vol in deep wings);
- the solves' interface fluxes Q6.40 (they reach 3.3 in the first steps);
- the x solve's pivots and factors with 26 fraction bits, the v solve's tables Q3.24 (27 bits).

The integer model equals the float64 design to 1.7e-7 in price and 0.0025 vol points on all three chains.

## 4. The hardware

`rtl/lsv_engine.v`: four arrays of 8192 words, M (masses, 42 bits), B (42), C (46), Q (28), address {row, line}.
A step is four streaming passes, one node a clock, no gaps:

| pass | rows | does |
|---|---|---|
| A | down | stencil(M) = D0/2 -> B; 2 D0/2 -> x elimination -> f', cq -> C, Q |
| B | up | x substitution -> v solve -> D2; Y = M + D2 -> M; D2 -> C |
| C | down | stencil(Y) = F(Y)/2; E0 = D0/2 + F(Y)/2 - D2 -> B; E0 -> x elimination -> C, Q |
| D | up | x substitution -> v solve -> E2; m' = Y + E2 -> M; row sums |

A Douglas step is passes A and B. A down pass takes 257 x 32 + 61 clocks (the flush row completes row 0), an up
pass 8192 + 85. The units' recurrences close on the same line of the next row, 32 clocks later, which leaves
time for a pipelined divider in the x elimination's pivot recurrence.

The units, each bit-exact against its model function:

| unit | file | does |
|---|---|---|
| stencil | lsv_stencil.v | half of dt A^T m in flux form (x, v and mixed fluxes), 12 clocks |
| x elimination | lsv_xsolve.v | the pivots P = 1/den on the fly (a 12-clock divider in a 32-clock loop), f' |
| x substitution | lsv_xsolve.v | phi and z = r + phi_(m-1) - phi_m, 6 clocks |
| v solve | lsv_vsolve.v | the interface system's right-hand side, N0, five PCR levels, 63 clocks |
| row sums | lsv_rowsum.v | S0 (exact) and S1 = sum v_j (x) m per row, the totals |
| builder | lsv_builder.v | every v-direction table of a segment from 4 + 3 host numbers: about 9 700 clocks |
| LF processor | lsv_lfp.v | the smiles, the Dupire unit's and the combiner's arithmetic as programs (below) |
| smile walk | lsv_gather.v | each row's cubic piece of an expiry's smile (about 850 clocks an expiry) |
| pricer | lsv_pricer.v | node prices from the marginal (exact prefix sums), 4-point quotes, 10 clocks a quote |

**The LF processor** (lsv/model/lfp.py, lsv_lfp.v). The Dupire unit (about 26 LF operations per row) and the
combiner (about 20) were first two pipelines with one unit per operation, one row a clock. They took 28k of
the engine's 63k LUTs, the main reason the first compile needed 197 % of the C5G's logic, and they sat idle 98
% of the time. They are now programs on one processor: one adder, multiplier, divider, square root and
normaliser, one operation a clock, 32 rows interleaved, so that every result is written back before the same
row's next instruction (16 clocks against 32). Same operations, same order: bit for bit the same results. The
Dupire program (7 547 clocks) runs under the passes of the step before; the combiner (3 483 clocks, or 5 275
with the trend) runs between the last pass and the next pass A. The pipelined versions are kept in
`rtl/alt/` with their tests.

**The smiles on chip.** The host sends each expiry's smile as numbers, not as values at the rows:
- the raw SVI parameters a, b, rho, m, sigma;
- the B-spline correction as cubic pieces, one per knot interval: the knot rounded to a host word, and the
  cubic's Taylor coefficients re-centred on it (35-43 pieces an expiry, about 200 words instead of 768).

At the start of a march, for each expiry:
1. `lsv_gather.v` walks the rows and the pieces upward together and writes each row's piece to a RAM.
2. The processor's SMILE program evaluates w, w', w'' at the row's x (SVI, its slope and curvature, plus the
   piece's cubic and its derivatives; 35 operations a row, 8 699 clocks an expiry).

The slices land in the RAMs the Dupire program reads. In float64 the cubic pieces equal the B-spline to 2e-15.
In LF, from the host's words, the slices equal the float64 surface to 1.6e-7 of each slice's size. The marks of
the three chains are unchanged to the last printed digit.

**The sequencer.**
1. Init pass: the four start masses and their row sums. The builder's phase V runs under it.
2. Leverage on: each expiry's smile (the walk, then the SMILE program). Leverage off: the unit coefficients,
   once.
3. Per segment: the words, then the builder's tables (the first step's sigma^2 under it).
4. Per step: the combiner, then the passes (the next step's sigma^2 under them).
5. Per priced segment: the pricer.

Every state has a fixed length, so the clock count of a march follows from its program
(`lsvfpga/simdev.engine_cycles`, checked against the RTL on every engine test).

**Area.** The first compile needed 57k ALMs of 29k. Four changes, all bit-exact:
- the v solve's level tables became RAMs (read asynchronously from five places, they were 13k flip-flops and
  wide multiplexers);
- normalisers of products, quotients and roots shift by one of two fixed amounts (their operands are
  normalised);
- `lf_prod`'s shifter works at the product's width, not 134 bits;
- the builder's divider is sequential, and the LF processor replaces the two pipelines.

Synthesis went from 62.6k to 36.5k LUTs. Section 6 has the fitted numbers.

## 5. The host's part

The FPGA does the march, the leverage, the smiles' values at its rows, the Dupire evaluation, the tables and
the prices. The host keeps the data and does what is small or once per chain (`host/lsvfpga`):
- **the desk surface** (`host/hestonfpga/surface.py`), sent as each expiry's SVI and cubic pieces;
- **the program words**: the schedule (lsv_float.plan), block exponents, interpolation points, trend factors,
  the quotes' 4-point weights (program.py);
- **the implied vols** of the prices that come back (chain.py);
- **the Heston fit for a new chain** (calib.py): least squares over kappa, theta, xi, rho, v0, each evaluation
  one coarse march **on the engine** with the leverage off.

A march is one batch on the link: about 2 300 words for a fine march and 3 700 for a coarse one. Within one
pricing, the coarse march leaves out the smiles the fine march already sent: the device keeps its stores, and
both grids span the same x range. The link runs at 2 Mbaud (the other builds: 1 Mbaud); 50 MHz / 2 MHz = 25 is
an exact divider for the UART. A chain spends 0.37 s on the link, 0.25 s of it engine time.

Over Wi-Fi the ESP-01S (`esp01s/README.md`, SW0 up) talks 1 Mbaud, as to every build. `lsv/rtl/esp_rate.v` sits
between the link switch and the engine: each byte from the module is passed on at 2 Mbaud, and each byte of a
reply joins a 16-byte queue drained at 1 Mbaud, the engine's transmitter held (`lsv_top`'s `tx_hold`) while it
is half full. The command interpreter sees the same byte streams as on USB, at half the rate. Measured on 22 November
(BTC 11 Oct): a chain spends 0.71 s on the link over Wi-Fi, against 0.42 s over USB the same day; the fine march
0.28 s and the coarse 0.43 s (0.16 and 0.26 s over USB), each with its engine time (94 and 157 ms).

Every program word lands in a store the engine keeps between marches (registers, segment, quote and smile
RAMs). Within a pricing or a fit, the client therefore leaves out the words the device already holds from it:
a fit's marches then send only the Heston words and the schedule.

The Heston fit's marches have 100 steps and the fit stops at a tolerance of 1e-4. On the live BTC chain of 12 Oct
that took 48 marches and 4 s, where 200 steps and 1e-8 took 83 marches and 16 s. The parameters agreed to the
third digit, and the marks were the same. Watching a chain (`--watch`) or as a service, the fit starts from the
held parameters and needs 12-18 marches (1-2 s); whether its result replaces them is section 11.

Tools:
- `price_lsv.py`: price a chain, compare with the marks;
- `products_lsv.py`: the model's greeks, barrier options (section 9);
- `board_check_lsv.py`: the board against the model, bit for bit;
- `selftest_lsv.py`: the host on the simulated device;
- `validate_products.py`: the products against a Monte Carlo of the model (section 9);
- `export_surface.py`: fit and save a surface.

## 6. Results

**On the board** (2026-10-11): the six marches of the three saved chains, every word identical to the integer
model (`host/board_check_lsv.py`). Against the desk marks, in vol points:

| chain | median | rms | max | inside bid..ask (model) | (desk) |
|---|---|---|---|---|---|
| BTC 9 Oct | 0.007 | 0.021 | 0.14 | 407/441 | 408 |
| BTC 11 Oct | 0.011 | 0.027 | 0.17 | 396/433 | 398 |
| ETH 11 Oct | 0.010 | 0.025 | 0.12 | 349/360 | 349 |

The model puts as many quotes inside the market's spread as the surface it reproduces, give or take two.

**Speed** (50 MHz):

| march | steps | clocks | time |
|---|---|---|---|
| fine | 120 | 4.6 M | 92 ms |
| coarse | 200 | 7.7 M | 155 ms |

A chain takes 0.7 s on the board: 0.37 s on the link, 0.25 s of it engine time. Before the smiles moved on chip
and the link went to 2 Mbaud it took 1.3 s.

**Live:** the chain from Deribit, the desk surface, the Heston part fitted on the engine, the marches. BTC took
8.2 s and ETH 7.8 s on 12 Oct, with rms 0.025 and 0.016 vol points against the marks (README).

**Resources** (Quartus Prime Lite 24.1, 5CGXFC5C6F27C7): 24,332 ALMs (84 %), 440 M10K (99 %), 92 DSP (61 %).
Fmax is 55.0 MHz at the slow 85 C corner, against the 50 MHz clock (56 MHz before the second density's array,
section 9, took 44 of the last 50 memory blocks).

## 7. Verification

Each step below is bit-exact against the step before; `tb/run_all.py` reruns all of it without a board.
1. **float64** (lsv_float.py): operators against dense matrices (4.5e-15), Heston against its closed form, the
   marks of three chains.
2. **Integer model** (lsv_fixed.py) against float64 on all three chains.
3. **The LF processor's programs** (lfp.py) against the integer model's Dupire and combiner.
4. **Every RTL unit against its model function** on random and real data (`tb/run_*.py`, Icarus):
   - LF units with three data widths;
   - stencil, x and v solves;
   - the builder: every table word of 60 segments, and the error flag;
   - row sums and the pricer on both grids;
   - the LF processor: every store, the flag, the clock count.
5. **The engine against `run_program`** (Verilator), for every price, the final marginal, the status flags and
   the clock count:
   - short marches of every kind (leverage on and off, HV and Douglas, both grids, three chains);
   - all six full marches.
6. **At the serial pins** (`tb/run_lsv_top.py`): a recorded host session, three marches and a reset while busy,
   every reply byte compared. With `--link esp` the same session comes through the ESP-01S side of the board
   (`rtl/top/esp_link.v` and the 1 to 2 Mbaud converter `rtl/esp_rate.v`, from a behavioural module at half the
   engine's rate with random pauses: `tb/tb_esp_top.v` at the top of the repository); `tb/run_esp_rate.py` tests
   the converter alone.
7. **Reference-free**: what needs nothing but the engine's own output (`host/lsvfpga/chain.py`,
   `ChainResult.reference_free`; no closed form, no Black-Scholes, no market): the prices free of static arbitrage
   (bounds, call spreads, butterflies, calendar spreads at the same K/F, in units of the forward), and each march's
   final marginal exact in mass (the flux form conserves it to the last bit, section 2), its mean forward E[e^x] = 1 (the
   martingale: -5e-8 for the fine 19-day march, -8e-7 for the coarse year's, on the saved chains) and no negative
   mass. `price_lsv.py` prints them; the service alerts on a mass that is not exact.
8. **The second density** (section 9): the integer model against float64 (a bumped start, barrier rows that move
   per segment, a maturity between expiries; started at 0 without a barrier it is the first density bit for bit);
   the engine against `run_program` on short marches of every kind and on the whole fine march; the host's
   products (greeks, a barrier option) against float64's marches of the same plan; on the board, the greeks' and
   a barrier option's marches bit for bit.

## 8. Strengths, weaknesses, changing things

**Strengths.** One march prices every strike and expiry, and the marks come back within 0.03 vol rms. Mass is
conserved exactly. The hardware is deterministic to the clock.

**Weaknesses.**
- The desk surface fit stays on the computer: a nonlinear least squares with arbitrage penalties (1 s a chain).
  The FPGA has no room left for it next to this engine (84 % of the logic, 99 % of the memory blocks).
- The combiner costs 10 to 15 % of a march.
- The stochastic part needs a fit to the long expiries.
- The model's accuracy at one-day expiries rests on the fine grid.

**Changing things.**
- Formats and constants live in lsv_fixed.py; `model/gen_rtl.py` writes them for the RTL.
- The LF processor's programs live in lfp.py.
- After a change, run `tb/run_all.py`.

## 9. Products: the second density

The chain's vanillas come from one density. A product that depends on where the march starts or on the path
needs a density of its own, marched in the same model: the **second density** (MODE bit 2, build "LSV2").

**On the chip.** A mass array M2 (8192 x 42 bits; with its row sums 44 M10K, the last free blocks), its own start
(four masses at any nodes: registers 0x14, 0x18..0x1F) and, per segment, the rows that absorb it (segment word
11: rows <= down and >= up) and the steps after which they do (word 12: every P-th from the F-th; default all). Each step runs the first density's passes, then the same passes on M2 with the same
row coefficients and v tables (B, C and Q are scratch, `sel2` picks the array the stencil and the new masses
use). So M2 sees the leverage fitted to the first density: the model with its leverage frozen as a function of x.
M2's last pass zeroes the absorbed rows and makes its row sums S0. The pricer then prices M2's marginal, and a
quote with the mass bit returns its total, the probability of not having touched. A step costs twice the passes;
the Dupire and combiner programs run once (a fine march: 175 ms instead of 94; a coarse one 288 instead of 157).
The model is `lsv_fixed.SecondProg` and `run_program`; float64 is `model/products.py march_pair`.

**Spot greeks** (`host/lsvfpga/products.py greeks`). The second density starts at x = ln(1 + h) and ln(1 - h)
(h = 1 %): every forward bumped by 1 +- h, the leverage the same function of the level. delta = dV/dF and
gamma = F d2V/dF2 come by central differences from three marches per plan march (the plain one and two with
M2) on **one** schedule: the first damping step is capped for all three starts, because gamma divides by h^2
and a different schedule would show up 10^4 times larger. A chain's greeks take 6 marches, 1.5 s on the board.

These are the model's own greeks with its leverage held, i.e. local-volatility dynamics with the stochastic part
on top. A Monte Carlo of the same frozen model confirms them (19-day ATM call: delta 0.529 against 0.528, gamma
12.9 against 13.0). Their gamma is 2-3 times Black's at every maturity. The surface's 1.3-day smile is so convex
that the early local vol has a valley at today's spot (0.21 at x = 0, 0.25 at +-1 %, 0.35-0.38 at +-2 %, gone
after 2-3 days). A density started 1 % away sits on its slope and gains about 2e-4 of total variance on either
side, which divided by h^2 adds about twice Black's gamma. Real markets move the short smile with the spot, so this
gamma is not a hedge ratio. The deltas are within 0.01-0.06 of Black's at the marks; they go into the desk's book
(below).

**Barrier options** (`products.py price_barrier`). A barrier on the spot at level H is the moving level
x_B(t) = ln(H / S_0) - carry t in the march's coordinates (carry: the forward curve's to the maturity); a barrier on
the expiry's forward F_t(T) stays at ln(H / F_0(T)). Each segment gets the rows at its midpoint's level, and
segments may end between expiries (`make_program`'s `ends`), so a maturity can be any time up to the last
expiry. Three corrections make the absorbing march a desk price:
1. **The level between rows.** Two marches, one row apart, bracket the level, and the prices are interpolated
   linearly in it (four marches for a double barrier). The grid spacing at the barrier is 0.1-1.3 % of the level.
2. **Continuous monitoring.** Absorbing after each step is discrete monitoring: the no-touch comes out 1-3 % too
   high. The Broadie-Glasserman-Kou shift does not fix it: the ADI step's effective constant is 0.36-0.70 of
   BGK's 0.5826 and varies with dt and dx, so the shift over-corrects. Instead a **Black-Scholes control
   variate runs on the engine**: the same schedule and rows with the leverage off and the variance on a v node
   near the barrier's implied variance. Its exact price (the killed density of a drifted Brownian motion,
   `model/products.py bs_barrier`; with the carry for spot barriers) minus its marched price corrects the LSV's.
3. **Daily fixings.** No single control variate vol corrects both continuous and daily monitoring (the daily
   correction is about 0.04 in no-touch, and the LSV's is 15 % smaller than Black-Scholes's at the barrier's vol).
   So the march monitors exactly: `fixing_schedule` cuts each interval between expiries at its first and last
   fixing, puts a whole number of steps between fixings, and segment word 12 makes only the steps that end on a
   fixing absorb (every P-th step from the first). The control variate then corrects the time steps only, against
   the exactly discretely monitored Black-Scholes price (`bs_barrier_discrete`: the Gaussian transition from
   fixing to fixing by FFT). The fixings default to 08:00 UTC, Deribit's settlement time, which is also when the
   listed expiries are.

A single barrier takes 5 marches (the vanilla, two knock-out corners, two control variate corners), 2.5 s on the
board at 400 steps; with the greeks (below) 15 marches, 8 s. Knock-ins are vanilla minus knock-out; the no-touch
and one-touch are paid at maturity. Prices are in units of the maturity's forward, undiscounted.

**Barrier greeks** (`products.py barrier_greeks`). Desks hedge exotics with the smile moving with the spot. With
the surface unchanged in ln(K / F) (sticky moneyness), the option at the spot times 1 + h is the same model with
every level and strike relative to the new spot divided by 1 + h: three pricings give delta and gamma of the
knock-outs, knock-ins and the no-touch.

**Validation** (`host/validate_products.py`, `docs/products_validation.txt`). The products' procedure with the
float64 march in place of the engine (which equals it to 2e-7) against a Monte Carlo of the same model
(`model/mc_lsv.py`: the march's leverage step by step, full truncation Euler, 48 steps a day, the Brownian bridge
for continuous monitoring), 600 000 paths, BTC 11 Oct, maturities of 28 and 90 days between listed expiries, spot
barriers moving with a 5.4-5.9 % carry:

| at 400 steps | knock-outs: engine method - MC | no-touch: method - MC | (the absorbing march alone) |
|---|---|---|---|
| 28 d up-and-out calls, H 1.10, K 0.95 / 1 / 1.05 | -0.00009 -0.00009 -0.00002 | +0.0003 | +0.0090 |
| 28 d down-and-out puts, H 0.90, K 1.05 / 1 / 0.95 | -0.00014 -0.00014 -0.00003 | +0.0004 | +0.0094 |
| 28 d double 0.88 / 1.12, ATM call, put | -0.00020 -0.00016 | -0.0033 | +0.0139 |
| 28 d down-and-out puts, H 0.90, daily fixings | +0.00001 -0.00009 -0.00003 | +0.0024 | -0.0064 |
| 90 d down-and-out calls, H 0.80, K 0.9 / 1 / 1.1 | -0.00005 -0.00016 -0.00008 | -0.0008 | +0.0082 |
| 90 d up-and-out puts, H 1.25, K 1.1 / 1 / 0.9 | +0.00005 -0.00002 +0.00002 | -0.0009 | +0.0047 |

The knock-outs are worth 0.001-0.14 (units of the forward), the no-touches 0.63-0.82; the Monte Carlo's standard
errors are 0.00001-0.00016 and 0.0004-0.0006. The vanillas of the same marches agree with it to 0.0001 at 28 days
and 0.0004 (2-3 standard errors) at 90. With the chain's 120 steps the errors are 2-4 times larger, hence 400 for
the products. Greeks: the frozen-leverage deltas agree with the Monte Carlo's bumped start to 0.002 and the gammas
to 3-5 %; the sticky-moneyness barrier deltas to 0.002, their gammas to 10-20 % (the noise of second differences).

**Limits.** Rebates, payment at the hit, windows and American exercise are not covered. A barrier must lie at
least two rows from the start. One product per march: the pricer prices one density. The grid is fixed: a barrier
far out (beyond about 30 % on the fine grid) is resolved more coarsely. Products mature at most at the surface's
last expiry.

**The desk's book.** `products_lsv.py greeks --out FILE` writes every option of the chain at the surface's
expiries in `host/price.py`'s table, with the LSV price, vol, delta and gamma in its model columns and the LSV
delta as `desk_delta_smile`. `host/risk.py --book BOOK --prices FILE` then reports the book's deltas with the LSV
model's dynamics next to Black's. Positions at expiries the chain does not list get none, as with price.py's tables.

## 10. Expiries within hours

The desk surface marks every expiry from 15 minutes away (`host/hestonfpga/surface.py` MIN_DAYS), including the
day's own options before their 08:00 UTC settlement; until 12 October it left out those under half a day. Such
an expiry has 2 to 9 two-sided quotes (on the snapshots of 11 and 12 October, 1 to 8 hours away), so its smile
rests on the surface's shared backbone. Every one of those quotes is inside its spread, the surface stays free of
static arbitrage (also between expiries, interpolated in time: g >= 0.049), and the other expiries' marks do not
change.

**An expiring day without bids.** On a cheap stock, the options of the next expiry or two are often bid at
nothing and offered at a cent. On 22 Oct this was true of every out-of-the-money option of NIO's and GRAB's 23 Oct
expiry. An ask is only an upper bound, so nothing in such an expiry's quotes held its smile up. The fit started
from nothing, because Cboe gives no marks, and left the day at 0.3 % vol at the money for NIO and 10 % for GRAB,
against 52 and 46 % a week out. The march through it saturated at every step count, 600 vol points off, and the
strategy took those prices as the board's: NIO and GRAB had no usable legs that day. The surface now sets such an
expiry's level at the money from the exchange's marks where there are any (Deribit's), else from the expiries with
two-sided quotes around it, as `w_at` interpolates in time, and never above its lowest ask
(`surface._anchors`). NIO's 23 Oct expiry now sits at the 30 Oct level, and the march on the board is clean: its
two-sided quotes are 0.011 vol points rms from the desk, all inside their spreads (selftest
`bidless_expiry_checks`). A chain with no such expiry is fitted exactly as before, bit for bit.

**In one march with the others, a short smile does harm.** Before a very convex short smile, Dupire's local vol is
a narrow valley at today's spot. With the 7.9-hour smile of 11 October (BTC) it is 0.15 at x = 0, 0.39 at +-1 %
and 1.0-1.3 at +-2 %. At the expiry it jumps: at -2 % from 1.31 to 0.77 within the hour after. Marched together
with the other expiries, the next ones lost about half their accuracy: 31.9 hours from 0.037 to 0.056 vol points
rms (two-sided quotes), whatever the step count (120 to 240). The coarse march, whose grid cannot resolve the first
hours at all, lost more: 47 days from 0.017 to 0.036.

**So the short expiries march alone.** `lsv_float.plan` gives the expiries under SHORT_DAYS (half a day) a fine
march of their own, of at most SHORT_STEPS (64). The fine and coarse marches start at the first expiry after them
(`March.first`): they march on `surf.after(first)`, so their programs are word for word those of the surface
without the short expiries. Every user of the plan builds its programs through `lsv_fixed.march_program`. The
Heston fit's coarse marches leave the short expiries out as well. Products maturing after half a day leave them
out; those maturing within it keep them. The greeks of a short expiry use a bump of half its standard deviation
(at least three grid cells at the money) instead of 1 %, which there would be several standard deviations.

**Accuracy.** On the fine grid, in the Black-Scholes limit, the error is spatial: steps do not change it, and it
falls with the square of the cells per standard deviation.

| expiry | at the money | +-1 sd | +-2 sd (vol points) |
|---|---|---|---|
| 15 min | +0.02 | +0.28 | +0.97 |
| 30 min | 0.00 | +0.13 | +0.52 |
| 1 h | -0.01 | +0.06 | +0.28 |
| 2 h | -0.01 | +0.03 | +0.14 |
| 4 h and more | <= 0.01 | <= 0.01 | <= 0.07 |

On the board, with the four snapshots of 11 and 12 October (BTC and ETH, 7.9 and 1.04 hours before expiry), the
short expiry's two-sided quotes come out within 0.08-0.22 vol points rms of the marks, all inside their spreads.
The quotes with asks alone, out in the wings, differ more in vol: up to 16.5 vol points on the 1.04-hour BTC
expiry, 56 standard deviations out. In price they do not: the error is relative, in the density's far tails, where
the fine grid's cells are wide for a density this narrow, and the prices there are 1e-12 to 1e-5 of the forward.
Every quote of that expiry is within 0.1 of Deribit's smallest tick (0.0001 BTC) of the desk's price; the largest,
0.1 tick, is a put 2.7 standard deviations out at the minimum ask. Three calls 24-32 standard deviations out come
back at -3e-12 to -8e-14, below zero by the rounding, with no implied vol. The other expiries are as before:
0.012-0.023 vol points rms over the two-sided quotes, with the same quotes inside their spreads. The short march
costs 10-50 ms.

**Limits.** The engine's shortest step is 2^-18 years (2.005 minutes), the smallest block exponent (lsv_fixed
EXP_MAX = 17). So the short march takes at most T / (4 min) + 2 steps (17 for one hour), every damping half step
at least DT_MIN, and an expiry must be at least 15 minutes away (lsv_float MIN_EXPIRY_DAYS). `schedule()` refuses
a shorter step. The fixing schedules respect the same floor, and a fixing less than 15 minutes away is taken as
observed now: the spot is inside the barriers, or the option would be gone.

**Greeks.** The damping cap is taken over all of a march's starts (`damping_cap`'s x0s). For the short march,
starts 1 % away would be several of its standard deviations out, in the steep walls of the local vol's valley: on
12 October (1.04 hours) the cap there was 0.48 minutes, against 21.8 minutes from the forward itself, and the
plan could not be built. So `plan(short_x0s=)` gives the short march the starts of its own bump
(`products.short_bump`: 0.27 % that day, cap 10.5 minutes). `greeks()`, `board_check_lsv.py` and the validation
use it.

**When the short march cannot be built.** The cap from the forward is 21.8 minutes on the 1-hour snapshots and
62 minutes at 7.9 hours, while a 15-minute expiry needs damping half steps of 2.5 minutes. A local vol at the
money about three times today's would break it. `plan()` then leaves the short march out rather than failing:
`lsv_float.unpriced()` lists its expiries, every chain pricer returns nan for them, the statistics leave them out,
and the service warns that they carry the desk surface's marks only. The other marches are unchanged (their
programs do not depend on the short expiries).

## 11. The stochastic part over time, and products unattended

**What the marks do not pin down.** Whatever Heston's parameters, the leverage makes the model reprice the marks:
moving kappa, xi or rho moved the vanillas by under 1e-7 (`products.parameter_risk`). The exotics do move, and
the marks pin the parameters only loosely, because kappa and xi lie along a flat valley. On 11 October (BTC) two
parameter sets fit the expiries of 30 days and more within 0.1 vol points of each other: the float64 fit kept in
`lsv_float.SURFACES` (kappa 6.0, xi 2.76: 1.52 vol points rms on the engine) and the engine's own fit (8.14,
3.49: 1.42). A 28-day double no-touch at 0.90 / 1.10 is 0.508 under the first and 0.527 under the second. That
gap is the model's uncertainty, not the market's. The engine's refit on 12 October at 06:57 UTC (9.27, 3.79) fits
that day 0.035 vol points better than 11 October's engine fit, and moves the same option by 0.004 (0.503 to
0.507). (The 2.1 points first reported for the overnight refit compared the float64 fit with the engine's.)

**Held, refitted once a day** (`lsvfpga/calib.py` update_heston). With policy "hold", the service's default,
every cycle runs the fit from the held parameters (12-18 marches, 1-2 s). Its result replaces them only when it
fits the marks better by more than 0.25 vol points rms, or at the first cycle after 08:00 UTC, Deribit's
settlement. Policy "refit" takes every fit. The state is kept in `<dir>/<CUR>_heston.json` across restarts: a
cold start could land elsewhere in the valley.

**Replayed on the board.** BTC and ETH, 22 snapshots each: 11 October 00:06, 12 October 06:57, and twenty from
17:05 to 18:02 UTC, three minutes apart. Each snapshot ran under three policies: "refit", "hold" with the 08:00
refit, and "hold" alone. Within the afternoon:

| | BTC | ETH |
|---|---|---|
| "refit": kappa / xi over the afternoon | 8.32-8.56 / 3.49-3.55 | 8.01-8.20 / 4.34-4.40 |
| how much better a refit fits than the held parameters | at most 0.02 vol points | at most 0.05 |
| 28-day down-and-out no-touch: 3-minute moves, rms, "refit" / "hold" | 0.00080 / 0.00074 | 0.00080 / 0.00082 |
| 7-day double no-touch (daily fixings): the same | 0.0021 / 0.0021 | 0.0026 / 0.0026 |
| "refit" minus "hold", rms (largest): 28-day / 7-day | 0.00012 (0.00032) / 0.00014 (0.00037) | 0.00020 (0.00049) / 0.00022 (0.00057) |
| LSV marks against the desk's, two-sided quotes, any policy | 0.018 rms (0.027 worst) | 0.016 (0.031) |

Within a day the warm fit does not wander. The threshold never fired, and the exotics' moves are the market's: a
refit every three minutes adds a tenth of a 3-minute move. The day's refit, at 17:05, moved the reference
no-touches by 0.0003 (BTC) and 0.0034-0.0038 (ETH) from 11 October's parameters. Those fit ETH's 12 October
marks 0.18-0.22 vol points worse, which is under the threshold: "hold" alone would have kept them. So the default
keeps the daily refit (`--heston-refit-at ''` turns it off).

**What the parameters are worth** (`products_lsv.py barrier --model-risk`). For the 28-day down-and-out put at
0.90 on 12 October 06:57 (BTC), the no-touch of 0.7368 moves by 0.009 between xi -10 % and +10 %, by 0.008 between
rho -0.1 and +0.1, and by 0.008 between kappa -25 % and +25 % (the other way). Along the valley, where kappa and xi
rise together, the moves partly cancel. A desk would hold a reserve of this size against the stochastic part, or
fit it to traded exotics, which Deribit does not list.

**A surface the march could not follow.** The replay first ran on the desk surface as it was, and 2 of the 40
afternoon snapshots failed on the engine. On BTC 17:17 the barrier options' march saturated the datapath: in
float64 its masses went negative (-8.9e-4) and the squared leverage spanned 0.001-2780. On ETH 17:41 the chain's
marks came out 459 vol points rms off. On both, the 16 October mids zig-zagged near the money and the desk surface
followed them, down to g = 0.010 half a width from the money. Dupire's local vol jumped there from 0.33 to 3
between neighbouring nodes (local variance 8.8 next to 0.1), and the leverage's feedback turned the spike into
oscillating masses. The engine's flags reported both runs (saturation, leverage at its bounds), so the service would
have raised an alert. The fix is in the surface (`host/hestonfpga/surface.py` G_NEAR): g >= 0.25 within one width
of the money. On 46 snapshots it changed 5 smiles, by at most 0.05 vol points, and no quote's place against its
spread. Both snapshots now march stably: in float64 the smallest mass is -2e-13 and the squared leverage stays
within 0.31-352, and the board replayed all 44 snapshots without a flag.

**Products unattended** (`lsvfpga/checks.py`, run by the service, README "Running it as a service"):
- every cycle, from the result itself: the knock-outs within [0, vanilla] and the no-touch within [0, 1] before
  clipping (to 1e-4); the control variate's correction at most 0.04 on the no-touch and 0.004 on a knock-out (at
  400 steps the validated corrections are a third of that); and a move of more than 0.03 in a no-touch or 15 % in
  a knock-out, with the stochastic part held and the spot within 0.5 %, counts as unexplained;
- every 12 cycles, in a second process (about 90 s): float64's marches of the same plan (the engine within 2e-5)
  and a 200 000-path Monte Carlo of the model with the march's leverage (knock-outs within 0.001, no-touch within
  0.012; an alert beyond twice that). In the service runs of 12 October the engine matched float64 to 1.5-1.6e-7
  (BTC) and 5e-8 (ETH), and the no-touch matched the Monte Carlo within 0.0009, about its standard error.

## 12. Greeks and vega with the leverage refitted

Section 9's greeks freeze the leverage as a function of the level: the model's own dynamics. Their gammas are 1-3
times Black's, because the short smile's local-vol valley stays at today's spot. A desk hedges under a convention
for how the smile moves with the spot instead, and the model is refitted in the moved world. `lsvfpga/products.py`
does this on the engine. The host only builds the bumped worlds and takes differences.

**The moved worlds.** With the spot times f = 1 + h:
- sticky moneyness: the surface stays the same in ln(K / F). Every strike and level, relative to the new spot, is
  divided by f. Prices come out in units of the new forward and are multiplied by f.
- sticky strike: each strike also keeps its implied vol. Every smile moves by ln f in k, which
  `Surface.shifted` does exactly: SVI's m and the spline's knots move by -ln f, to 7e-16.

The leverage is refitted on the engine in both, the Heston part is held, and the prices are then differenced. A
march of the chain under sticky moneyness is the base march with its quotes moved, which makes those greeks nearly
exact. Under sticky strike the moved surface gets a march of its own. All the pricings of one greek run on the same
schedule (`common_plan`, the most cautious damping) and, for barriers, on the same control variate (`pinned`).

**For the vanillas** the refitted greeks are the desk surface's own (`desk_greeks`, Black at the surface's vols
under the same bumps), less the repricing error. On the four saved chains, at 1 %:
- deltas agree to 0.0004 (0.0024 for a 1-hour expiry);
- sticky-moneyness gammas agree to 0.8 % of the ATM gamma;
- sticky-strike gammas agree to 1-3 % (up to 12 % on the coarse march of BTC 11 Oct).

The sticky-strike error is the base and moved marches' different repricing errors (a hundredth of a vol point)
divided by h². A 2 % bump cuts it fourfold, but a 3 % shift of BTC 11 Oct's 1.3-day smile, about two of its widths,
saturated the engine. That moved world has a short smile centred away from the spot, which no market quotes. The
chain therefore stays at 1 %, and the desk surface's greeks are the ones to use for vanillas.

**Barriers.** A barrier between two grid rows is priced by bracketing it with marches absorbed at each row and
interpolating, with one duration-weighted weight over the march's segments (section 9). Moving the spot by an
arbitrary h moves the barriers by part of a row, which changes the interpolation and, where the carry carries a
level across a row, the rows themselves. The second difference turned that into noise: the 90-day down-and-out
call's no-touch gamma came out +71, +4.3 and -7.8 at h = 0.5, 1 and 2 %. Its vanilla, priced by the same marches,
was exact. Vega, which leaves the barrier in place, was clean, which confirmed the cause.

The fix moves the spot by exactly what moves the barriers by k whole rows (`moved_rows`). The bumped pricings take
the base's rows moved by k, with its weight, and the levels move with the spot; the control variate's exact price,
at the true levels, takes up the difference between the two levels a double barrier's rows stand for. k is the
number nearest the bump aimed at (`barrier_bump`): 1 %, at most a tenth of the way to the nearest barrier (the price
curves steeply there), and for sticky strike on the coarse grid at least 2 %. Should a sticky-strike move saturate
the engine, k comes down by one. The bumps come out slightly uneven (+1.03 / -0.93 %), so the derivatives are those
of the parabola through the three points.

On five products (BTC 12 Oct, `docs/greeks_validation.txt`), half and twice the default bump give:
- deltas within about 1 %, gammas within 2-4 % (the 28-day up-and-out call's no-touch gamma within 0.2 %, the
  90-day down-and-out call's within 1 %);
- the 7-day double no-touch at 0.95 / 1.05, curved most tightly, keeps a 3-4 % truncation error in its delta at the
  default 0.48 % (Richardson from 0.24 and 0.48 % gives -1.25 against -1.20);
- the vanillas' greeks matching the desk surface's under the same uneven bumps to 0.0001 (moneyness) and 0.0003
  (strike).

**Vega per expiry.** `barrier_vega` raises one expiry's implied vols by a point, w + 2 eps sqrt(w T) + eps^2 T, for
each expiry the option's marches see, and then all of them at once. SVI is kept and the bump goes into the spline,
refitted on its own knots by least squares over |k| <= 3.5, weighted to the density. Within four ATM standard
deviations it is the bump to 1.6 % of itself (the 1-hour smile; 0.7-1.4 % on the others). Far out in the long
expiries' wings, where the knots are a unit of k apart, Dupire's g of the bumped smile is off by up to 8 % (beyond
3.3 standard deviations). A one-point bump of one expiry crossed the next one's total variance far out in BTC 9 Oct's
right wing (the 7- and 14-day smiles lie within 2e-5 there). The leverage then hit its lower bound, so a bump is
capped at half the calendar spread to the next expiry.

On the five products:
- the vanillas' vega matches the desk surface's own under the same bumps to 1e-6, and only the two expiries around
  the maturity move it, as the time interpolation says;
- the knock-outs' and the no-touch's vega spreads over the earlier expiries as well;
- the expiries' sum matches the parallel bump to 0.2-2.3 %;
- an option's ladder takes its expiries + 2 pricings, 24-44 s on the board.

**Checks.** `selftest_lsv.py`, on the simulated device: the moved surface is exact and the bump within 3 %; the
chain's sticky greeks through the client equal float64's marches to 4e-8 in delta and the desk surface's to 0.0003;
the whole-row rows and the uneven differences behave. `board_check_lsv.py` adds a march of a moved surface and one of
a bumped expiry, bit-exact on the board. `validate_greeks.py` writes the report above.

## 13. American exercise and US stock options

US stock and ETF options are American: the holder may exercise them at any time. A put is exercised deep in the
money, for the interest on the strike; a call just before an ex-dividend date, for the dividend. Pricing that needs
the option's value marched backward in time with an exercise test at every step. The forward march carries the
density, not a value, so it cannot do this. The build "LSV3" also marches backward.

**The backward march** (`model/american.py` in float64, `lsv_fixed.run_backward` bit for bit). The value
u(t, x, v), in units of D(T) F(T), runs from the payoff at the maturity back to now. It takes the forward march's
HV steps with the operators in difference form (the transposes of the forward march's), and four Douglas half
steps at the payoff's kink. After every step:

    u = max(u, A_n + B_n e^x)       a put: A = k a(t), B = -b(t);  a call: A = -k a(t), B = b(t)
    a(t) = D(t) / D(T),  b(t) = D(t) F(t) / (D(T) F(T))

So A_n + B_n e^x is the exercise value at the step's end; a(t) is what the strike earns to T, b(t) what the stock
pays out. The payoff at T is the forward quote's 4-point blend of the node strikes around k. Without the exercise,
the backward march then prices what the forward march's quote does, to 1e-6.

**The leverage, going backward.** The forward march fits the leverage from its density at every step; the
backward march has no density. So the forward march keeps E[v | x], as extrapolated to each step's middle, at 32
of its steps (every K-th, K = ceil(steps / 32); MODE bit 4), in the second density's array. The backward march
interpolates E between the two snapshots around each of its steps (linear in time) and takes Dupire's sigma^2
from the smiles, as the forward march does. Its segments end on the surface's expiries, on the snapshots' times
and on every ex-date. At an ex-date the segment is followed by one step of 2 minutes: b drops there, so the call's
exercise falls just before it.

**The mark.** Each option takes two backward marches on the same snapshots, with the exercise and without. Their
difference is the early-exercise premium, and the mark is the forward march's European price plus that premium.
The snapshots' time interpolation and the backward march's own time grid are each off by 1e-5 or more, but they
hit both marches alike and cancel to 1e-6 in the difference. The mark is floored at the exercise value now: the
start's four nodes weigh it a few 1e-6 low. The value read back at the four rows around the start gives delta and
gamma, with the leverage held as a function of the level (`lsvfpga/american.py`).

**On the chip.** The stencil, the x solve, the v solve and the builder have a backward mode. It adds the
difference-form stencil, the node systems' right-hand sides and substitutions, and the builder's backward tables.
The LF processor runs two new programs:
- CMB_B: the leverage from the interpolated snapshots;
- PAY: the exercise value per row, A0 + n dA + (B0 + n dB) e^x, with e^x from the grid ROM.

A payoff RAM holds the exercise value as fixed point, and the last up pass of a step takes the maximum. u is held
divided by 16, since a call's payoff reaches e^3 at the grid's top. The interface:
- registers 0x20-0x28: LUNIT, TERMA/B and BROW/BH1/BH2 (the payoff at T and its two blended rows), NSNAP;
- segment words 7-13 in backward mode: the step's place between its two snapshots, and A0, dA, B0, dB;
- u read back at 0x4000 + 2 node + h.

A backward step takes 38,800 clocks with the exercise (38,100 without), as many as a forward one. A 200-step march
takes 157 ms at 50 MHz, about 0.18 s with the link. The build takes 1,914 more ALMs (26,246, 90 %) and 2 M10K
blocks (442 of 446). Fmax is 54.6 MHz at the slow 85 C corner.

**Checked.**
- The integer model equals float64 to 6e-8 (`lsv_fixed.check_backward`, on BTC and SPY).
- In Black-Scholes's limit (flat smiles, xi ~ 0) the premium is the binomial tree's within 6 % (`check_bs`).
  With a dividend of 1.5 % at 20 days it is within 1.2 %, calls exercised before it included (`check_dividend`).
  With an expiry 20 minutes, 3 or 10 hours away (on its short march) it is within 6 % or 2e-6 of the forward,
  every backward step at least the engine's 2 minutes (`check_short`).
- The RTL equals the integer model at every node, the flags and the clock count (`tb/run_engine.py --backward`):
  short marches, and the whole fine and coarse marches of BTC and SPY.
- The board equals it as well: `board_check_lsv.py` runs the fine and coarse marches of BTC 11 Oct and SPY
  16 Oct with their snapshots, and four backward marches after each (American puts at and in the money, a
  European put, an American call). 8192 of 8192 nodes and every clock count are equal (2026-10-17).
- `selftest_lsv.py` takes the words through the client and checks the pricer against float64's marches: prices
  to 4e-8, delta to 3e-6, gamma to 0.01 %.

**US stock options: the data** (`host/hestonfpga/equity.py`).
- **Quotes:** Alpaca's (current; without a subscription its free indicative feed, the quotes modified) or Cboe's
  delayed chains (the real quotes, free, 15 minutes old during the session). The marks of the paper account take
  Alpaca's; the validation below takes Cboe's.
- **Rates:** the Treasury's par curve.
- **Dividends:** from Alpaca's corporate actions, carried on at their rhythm.
- **Forwards:** each expiry's from put-call parity on the European equivalents of its pairs near the money, with
  strikes within 10 % of the forward, or 20 % or 30 % while fewer than three have two-sided quotes on both sides
  (AMC's strikes are 50 cents apart at $2.90).
- **Spot:** the one implied by the first expiry within 10 days that has three such pairs. A stock's last price
  can be minutes older than its options' quotes (SPY's options trade until 16:15), and the first expiry need not
  have the pairs. Two hours before its close, a same-day expiry of XLE ($68, strikes $1 apart) has two or three
  strikes within reach. INTC's first listed expiry of 16 Oct has one strike, at 190: its spot was then its last
  trade, 89.33, against the 89.85 its 7-day options imply, and 44 of its 48 short-dated test options (below)
  were inside the spread, all 48 now.
- **Each option's carry** runs from the spot to its own forward at a constant yield and drops at the ex-dates:
  b(t) = e^(q_T (T - t)) / prod (1 - delta), so b(0) = S / (D(T) F(T)) exactly. Running F(t) through the forwards
  fitted between would turn their scatter into a yield of percents for a few days, and with it a call premium
  that no dividend gives. AAPL's 10- and 12-day forwards of 16 Oct, for instance, lie 14 bp below their
  neighbours.

**The European equivalents.** Each quote has its premium taken off: Black-Scholes's at its own implied vol, on a
binomial tree. Each expiry keeps 45 two-sided quotes and the nearest asks in the wings, and the desk surface is
fitted to them (16 expiries). The desk's mark of an American option is Black-Scholes American at the surface's
vol. On 16 Oct it is inside the market's spread for 693 of SPY's 720 two-sided quotes and 613 of AAPL's 615.

**The stochastic part of a stock.**
- **Variance scale.** An index's variance is ten times smaller than crypto's, below the v grid's dense nodes. It
  is scaled by a power of two c (v' = c v; SPY 8, AAPL 2), which leaves the model the same
  (`calib.variance_scale`).
- **Box.** SPY's steep skew needs a tight one: kappa 2-8, xi 1-2.5 in the scaled variance, |rho| <= 0.3. Slow
  mean reversion with a large vol of vol, or a strong correlation, made negative masses. The fit lands on the
  box's edges, and the leverage takes up the rest.
- **One fine march.** All expiries go on one fine march of 300 steps. The coarse grid was 0.08-0.10 vol points off
  at 42-91 days. SPY's coarse march also went negative at one day's fitted parameters (-8e-4 by 349 days, the
  datapath saturated on the board, the marks meaningless), while the fine march takes them cleanly.
- **Quotes in parts.** A march holds at most 512 quotes, so a chain with more runs the same march once per part
  (`chain.quote_parts`: SPY's 757 in two).

On the board SPY's chain then comes back at 0.028 vol points rms, 696 of 757 quotes inside (the desk's own marks:
704), in two runs of the march (0.66 s on the link). AAPL's is at 0.011, 615 of 672 (615).

**The LSV's premium is not Black-Scholes's.** Measured on the engine on 16 Oct, as LSV over Black-Scholes:
- SPY puts at the money: 0.36-0.50 at 4-7 days, 0.53-0.85 at 14-42, 0.67-0.78 at 91-349;
- SPY calls with an ex-date before their expiry: 1.2-1.3;
- AAPL: 0.5-1.5 (the ratio's clip) for puts, 1.5 for its calls before the November dividend.

Under SPY's skew the local vol is high where a put would be exercised, so waiting is worth more. A call's premium
is the dividend times the chance of being in the money at the ex-date, and the skew raises that chance above
Black-Scholes's N(d2) at the strike's vol. So with the surface fitted with Black-Scholes's premiums, the LSV's
American prices of SPY's puts come out low. `EquityMarks.consistent` measures the LSV's premium on the engine (puts
at five strikes per expiry, calls at four where an ex-date comes first: SPY's 209 marches, 49 s) and fits the
surface again with it. On 192 test options over SPY's 16 expiries (six strikes, puts and calls), inside the spread:

| | OTM puts | ITM puts | OTM calls | ITM calls | all |
|---|---|---|---|---|---|
| the desk (Black-Scholes American) | 54/57 | 37/39 | 39/39 | 57/57 | 187 |
| the LSV, Black-Scholes's premiums | 39 | 34 | 38 | 56 | 167 |
| the LSV, its own (`consistent`) | 52 | 35 | 37 | 54 | 178 |

**The market's convention is Black-Scholes's.** With its own premium the LSV puts the out-of-the-money puts back
inside the spread, but the calls in the money, their parity partners, move up with them (3 of 57 leave it). The
market's puts and calls agree through parity with Black-Scholes's premium, which is what pricing each strike on a
tree at its own implied vol gives. So for marks the desk's Black-Scholes American price is the one that matches the
market, and the LSV's American price is the model's own, for its consistent dynamics. That is what exotics and
greeks need. AAPL's flatter skew puts its LSV premium near Black-Scholes's: there all 192 test options are inside
the spread under either.

**Across 41 underlyings** (`host/validate_equities.py` on the board, 18 Oct; `docs/equities_validation.txt`):
- the index, sector, gold and bond ETFs (SPY, QQQ, IWM, DIA, XLE, XLF, GLD, TLT) and the eight largest stocks;
- high dividends (XOM, KO, JNJ, PFE, T, VZ, MO: up to 6.3 % a year) and banks (JPM, BAC, GS);
- high vols (GME, AMC, COIN, MSTR, PLTR, MRNA: 65-115 %);
- low prices (F, SOFI, AMC at $2.90) and high ones (LLY at $1,258, COST at $989);
- NFLX, WMT, DIS, BA and INTC.

All are on their chains of 16 Oct at the close. Each takes its surface and the engine's fit, then test options:
- on the first three expiries within 15 days (SPY's, QQQ's and IWM's dailies from 3 days, the others' weeklies
  from 7), puts and calls at up to 12 strikes a side within 2.5 standard deviations;
- on the expiries nearest 1, 3 and 12 months, 6 a side.

Inside the spread:

| | options | the desk | the LSV | failed the checks |
|---|---|---|---|---|
| within 15 days | 2,187 | 2,171 (99.3 %) | 2,168 (99.1 %) | 0 |
| 1 to 12 months | 1,476 | 1,469 (99.5 %) | 1,462 (99.1 %) | 0 |

The LSV's European chains are within 0.005-0.033 vol points rms of the desk surfaces, except AMZN's (0.090) and
AMC's (0.098). An underlying takes 30-68 s, the 41 of them 35 minutes. Beyond the forwards' bands and the spot
(above), the stocks needed two things that SPY and AAPL did not:
- **Puts deep in the money.** The engine returns a quote in Q0.32, below one forward, and clips one above it
  without a flag. A put whose strike is above about twice the forward (a high vol's long expiry) is worth more
  than one forward. So a put in the money takes its European price from the call at its strike, by parity:
  P = C + K/F - 1 in units of D F (`lsvfpga/american.py`).
- **Marches that saturate.** On QQQ's fit (rho -0.3, on the box's edge) the fine march saturated at 300 and at
  600 steps, on the board and in the integer model alike; float64's masses go negative there. Dupire's local
  variance between its 3- and 4-day dailies reaches 194 within 25 % of the money, where the 4-day smile's density
  is nearly nil. At rho -0.2 the march is stable. So `EquityMarks.european` doubles the steps while the engine
  flags a saturation, up to 1,200. Past that it fits the stochastic part again within a narrower box (xi <= 2,
  |rho| <= 0.2). QQQ and AMC, the two that needed it, are clean at 1,200 steps (0.030 and 0.098 vol points rms).

**The same day** (`validate_equities.py --intraday 0.5,2,6`; `docs/equities_intraday.txt`). A chain at the close
has no expiry left that day, so the test makes one up, 0.5, 2 and 6 hours after the chain's time:
- its strikes are the first expiry's within four of its standard deviations;
- its options are priced Black-Scholes American at the first expiry's vol at the same number of standard
  deviations (the smile's shape kept), with bid and ask 2 % (at least a cent) around that.

It goes through what a real one would: the spot, the short march (section 10), and backward marches with every
step at least the engine's 2 minutes. Hours before the expiry, an option in the money can look below its European
bound at a forward a few cents off, and then no vol gives its price; its premium is next to nothing there anyway.
Where fewer than three pairs have one, parity takes every pair at no premium, and the next round, at the forward
they give, finds the premiums. Over the 41 underlyings, inside the made-up spread (none failed the checks):

| to the expiry | options | the desk | the desk's largest error | the LSV, of those it marks | left to the desk |
|---|---|---|---|---|---|
| 6 hours | 415 | 415 | $0.015 | 352 of 353 | 62 |
| 2 hours | 225 | 224 | $0.030 | 130 of 131 | 94 |
| 30 minutes | 115 | 108 | $0.023 | 29 of 31 | 84 |

**Where the LSV leaves its mark to the desk.** The fine grid's cell at the money is 0.0895 % of the spot. An
expiry whose ATM standard deviation spans fewer than four cells is more than its march resolves (section 10's
table: the error falls with the square of the cells per standard deviation). That is an expiry's last
(34 % / vol)^2 hours, at the first expiry's ATM vol on 16 Oct:

| | SPY | TLT | XLF, GLD, DIA, IWM | QQQ, AAPL | TSLA | MRNA |
|---|---|---|---|---|---|---|
| vol | 11.3 % | 11.0 % | 12.9-14.5 % | 19.3-19.5 % | 34.0 % | 94.2 % |
| hours | 8.8 (the whole session) | 9.2 | 5.3-6.7 | 3.0 | 1.0 | 0.13 |

`EquityMarks.check` then leaves the LSV's mark to the desk's. It does the same where the expiry's short march
was left out (section 10), as for MRNA's at 6 hours. Of the 62 at 6 hours, 22 are MRNA's and 40 the grid's
(SPY, GLD, TLT, XLF); at 2 hours and at 30 minutes, all are the grid's. That close to the expiry the LSV's
dynamics and premium are next to nothing anyway.

**Expiries off the surface.** An expiry needs 6 two-sided quotes to be on the surface (`select_expiries`). Off
it, the desk takes its vols from the surface between now and the first expiry, at a fixed ln K/F
(`EquityMarks.iv`), and the LSV's marks follow the same surface. A put two standard deviations out at
30 minutes is then 0.3 % from the money, where the first smile's vol is about its ATM vol. The made-up price
takes that smile's vol two of its own standard deviations out, higher under the skew. Every miss of the desk's
above is off the surface, 1.5-3 cents low and all near the money: seven puts just out of it, worth 2-12 cents,
and a call just in it (7 cents over its intrinsic value). So the misses show where the desk's rule and the made-up
prices' differ, not which of the two the market follows: only real quotes can tell that.

| to the expiry | on the surface | off it |
|---|---|---|
| 6 hours | 384 of 384 | 31 of 31 |
| 2 hours | 190 of 190 | 34 of 35 |
| 30 minutes | 57 of 57 | 51 of 58 |

The made-up expiry lists strikes within four standard deviations only. A real expiry the same day lists them
far beyond that, so it should be off the surface less often. The chains of a weekday session will show it, with
SPY's, QQQ's and IWM's dailies.

**Use.** `paper.py alpaca chain ... --marks desk|lsv` and `alpaca status --marks ...` show the marks. The service
marks the Alpaca account's stock options every third cycle (`--equity-marks`; `paper/alpaca_marks.csv`,
`latest_ALPACA.json`). An LSV mark that fails `EquityMarks.check` is reported with its note instead: the engine's
saturation flags, a price outside intrinsic .. K (puts) or S (calls), the march's European more than 0.3 vol
points from the surface's, or an expiry its march does not resolve or does not price (the same day, above).

**Limits.**
- American vanillas only: no American barriers, no Bermudans.
- The snapshots are 32 a march, which is enough because their error cancels in the premium.
- Cboe's quotes are 15 minutes old, and Alpaca's free ones current but modified. The real quotes in real time
  need Alpaca's Algo Trader Plus.
- One underlying's marks take its chain, the computer's surface (10 s) and the engine's fit, then about 0.4 s an
  option.
- On its last day, an expiry's last (34 % / vol)^2 hours have the desk's marks alone (above). An expiry with fewer
  than 6 two-sided quotes is off the surface and takes the first expiry's smile at a fixed ln K/F.

