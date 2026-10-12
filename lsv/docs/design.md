# The LSV engine: design notes

A fourth engine for the Terasic C5G board, separate from the Heston/Bates PDE engine, the particle filter and the
rough Bergomi engine. Its job: reproduce the desk surface's marks (`host/hestonfpga/surface.py`, the
arbitrage-free surface the host fits to a chain) with a model that also has dynamics. It is a local-stochastic
volatility (LSV) model. Its stochastic part is Heston's; the leverage function makes it reprice the surface.

Contents: 1 the model; 2 the scheme; 3 numbers (the LF format, fixed point); 4 the hardware; 5 the host's part;
6 results; 7 verification; 8 strengths, weaknesses, changing things.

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
capped so that the first explicit increment stays below 1 (`damping_cap`).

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
   every reply byte compared.
7. **The second density** (section 9): the integer model against float64 (a bumped start, barrier rows that move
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
