# Design notes

How the two engines and the computer's side work, why they are built the way
they are, and what exactly has been checked. The README has the overview and
the commands.

Contents

1. [PDE engine: the mathematics](#1-pde-engine-the-mathematics)
2. [Bates: the jump term](#2-bates-the-jump-term)
3. [PDE engine: fixed point](#3-pde-engine-fixed-point)
4. [PDE engine: the hardware](#4-pde-engine-the-hardware)
5. [Particle filter: the mathematics](#5-particle-filter-the-mathematics)
6. [Particle filter: the hardware](#6-particle-filter-the-hardware)
7. [Bus, serial protocol, register maps](#7-bus-serial-protocol-register-maps)
8. [The computer's side](#8-the-computers-side)
9. [Verification](#9-verification)
10. [Changing things](#10-changing-things)

---

## 1. PDE engine: the mathematics

### One solve prices the whole chain

Heston under the pricing measure, written on the forward `F` of an expiry:

    dF = sqrt(v) F dW1
    dv = kappa (theta - v) dt + sigma sqrt(v) dW2,     d<W1, W2> = rho dt

Take `x = ln(F/K)` and the *undiscounted put divided by the strike*,
`p(x, v, tau) = E[(K - F_T)^+] / K` with `tau` the time to expiry. Then

    p_tau = (v/2)(p_xx - p_x) + rho sigma v p_xv + (sigma^2 v / 2) p_vv + kappa (theta - v) p_v
    p(x, v, 0) = (1 - e^x)^+

No strike, no rate and no dividend appears: they are all inside `x`. So a
single march in `tau` gives the price of every strike (a point on the x
axis), of every expiry (a point along the march) and for every spot variance
(a point on the v axis). A calibration step that needs the whole chain at one
parameter set is one solve; the derivative with respect to `v0` is a second
read of the same field. Calls follow from parity, `c = p + e^x - 1`.

### Grid

128 x 64 nodes, both axes stretched with a sinh map. The x axis comes in two
profiles, both stored in the grid ROM and chosen per solve (MODE bit 0):

    x in [-3, 3]     wide:   finest spacing 0.0087 at the money   a week to a year and more
                     short:  finest spacing 0.0018 at the money   a few hours to about two months
                     x = 0 lies midway between two nodes in both
    v in [0, 8]      finest spacing 0.0081 at v = 0

Boundaries: the two outer x columns are held at the payoff (deep in and deep
out of the money the undiscounted put is `1 - e^x` and 0); at `v = 0` the
equation degenerates to `p_tau = kappa theta p_v`, taken with a one-sided
difference; at `v = 8` a Neumann condition through a ghost node.

All operators are written in *difference form*,

    (L u)_i = a_i (u_{i-1} - u_i) + c_i (u_{i+1} - u_i)

so every stencil row sums to zero exactly, whatever the rounding of `a_i` and
`c_i`. A boundary is then nothing but a zero in a coefficient table - the
datapath has no boundary logic at all.

In `v`, central differences are used where they give non-negative weights
and first-order upwinding of the drift where they would not. `I - theta dt A2`
is therefore always an M-matrix, which is what allows cyclic reduction without
pivoting and keeps every reduced coefficient bounded.

### Time stepping

Hundsdorfer-Verwer ADI (second order, handles the mixed derivative
explicitly), written in increments rather than in solution values:

    D0 = dt F(U)                                      F = A0 + A1 + A2 (mixed, x, v)
    (I - th dt A1) D1 = D0
    (I - th dt A2) D2 = D1 ;   Y = U + D2
    E0 = (D0 + dt F(Y)) / 2 - D2
    (I - th dt A1) E1 = E0
    (I - th dt A2) E2 = E1 ;   U' = Y + E2            th = 1/2 + sqrt(3)/6

The increments are small numbers, which is what makes a 36-bit word enough.
The first two steps of a solve are half-length Douglas steps with `th = 1`
(only the first three lines), which damps the kink of the payoff.

The time axis is cut into segments that end on the expiries. Steps are
allotted roughly uniformly in `sqrt(tau)`; 50 steps for the whole march by
default. Three limits shape a schedule (`model/adi_float.py`,
`model/bates_float.py`):

- the damping steps may not be longer than `0.9 * 2 / (v_max max|X payoff|)`
  (2.9 days on the wide grid, 0.6 days on the short one), or the first step
  overshoots at the kink and the datapath clips; more, shorter damping steps
  are taken instead;
- no step is shorter than 2^-16 years (8 minutes), the range of the block
  exponent (section 3);
- with jumps, `lam dt <= 1` (section 2).

### How good is it

Against the closed form, in implied-volatility points, worst over strikes at
0, +-1 and +-2 standard deviations. Float64 solves, 50 time steps; fixed
point adds less than 2e-6 in price, far below what is shown here.

A chain of short expiries, three hours to a week, on each grid; worst of
three parameter sets and both models (`python3 model/exp_bates_accuracy.py`):

    expiry            3 h    6 h   12 h    1 d    2 d    3 d    5 d    7 d
    wide grid         7.8    3.4    3.0    2.1    1.3    0.9    0.7    0.5
    short grid        0.8    0.4    0.2    0.1    0.1    0.1    0.1    0.1

A chain from one day to one year in a single march, worst of three parameter
sets and both models (`python3 model/exp_grid_choice.py`):

    expiry            1 d    2 d    3 d    7 d   14 d   30 d   60 d   91 d  182 d  273 d  364 d
    wide grid         2.4    1.4    1.0    0.7    0.4    0.1    0.2    0.2    0.2    0.1    0.1
    short grid        0.7    0.2    0.1    0.2    0.1    0.1    0.3    0.4    0.3    0.3    0.3

The error at short expiries is spatial (too few x cells across one standard
deviation), not temporal: more time steps do not help, a grid that is finer
at the money does. The short grid buys one to two points at one to three
days for a few tenths at six months and beyond, so the host takes it whenever
a chain has an expiry closer than ten days (`pde.SHORT_BELOW_DAYS`).

### Calls far above the forward

The tables above stop at two standard deviations. A live chain goes further:
the 9 October chain quotes calls at 2.5 times the forward a year out
(x = -0.93). The engine solves for the put, and a call comes from parity,
`c = p + e^x - 1`. Far above the forward the put is nearly its intrinsic
value `1 - e^x`, so an error that is small for the put is a large part of a
call worth 0.003. At the Bates parameters that chain's fit ended at
(vol-of-vol 5.5, many small jumps), the short grid priced those calls 3.8
vol points too low (time steps change nothing; it is the coarse grid out
there, 0.08 at |x| = 0.9). The fit itself did not show it: the misses fell
on a dozen wing quotes, and the rms barely moved.

The fix uses put-call symmetry. Seen in the share measure (the forward as
numeraire), the model is the same model with other parameters, and the
call is a put of that model at -x:

    c(x; kappa, theta, sigma, rho, lam, mu_j, delta) = e^x p(-x; kappa', theta', sigma, -rho, lam', mu_j', delta)
    kappa' = kappa - rho sigma,   theta' = kappa theta / kappa',
    lam' = lam (1 + kbar),   mu_j' = -mu_j - delta^2

(v0 is the same; the identity holds to 1e-15 in the closed form).
`PdeClient(otm=True)`, the tools' default, prices every quote on its
out-of-the-money side: puts from the solve of the model, calls above the
forward from a second solve of its mirror image. Both solves read one quote
table, each quote placed where the solve that prices it samples (the
mirrored solve's moving frame runs the other way, so a call sits at -z). On
that chain the worst error fell from 3.8 to 0.08 vol points, at twice the
engine time. What is left at the clocked fit's optimum (0.5 vol points on
the deepest puts at 168 days) is the jump term's discretisation: the fitted
jumps (delta = 0.03) are narrower than the grid spacing out there.

---

## 2. Bates: the jump term

Bates is Heston plus lognormal jumps in the price: jumps arrive at rate `lam`
per year and multiply the price by `e^Y`, `Y ~ N(mu, delta^2)`. For the
normalised put the PDE becomes an integro-differential equation,

    p_tau = L_heston p  -  lam kbar p_x  +  lam ( E[p(x + Y)] - p ),     kbar = exp(mu + delta^2/2) - 1

Three decisions turn it into something the engine can do
(`model/bates_float.py` has the float64 version, with its identities checked).

**1. Moving frame.** With `z = x - lam kbar tau` the drift term disappears
exactly (no coefficient of `L_heston` depends on x). The grid is used as it
is, and a quote at `(x, T)` is simply sampled at `z = x - lam kbar T` - the
host shifts its quote table, the hardware does not know. The payoff kink
stays at `z = 0`, where the grid is fine.

**2. Slope form.** For a piecewise-linear `u` with slope changes `kappa_m`
at the nodes (and first slope `kappa_0`),

    E[u(z_i + Y)] - u(z_i) = sum_m k_i(z_m) kappa_m
    k_i(y) = E[(z_i + Y - y)^+] - (z_i - y)^+  =  delta R(t) + (a + mu)^+ - a^+
    a = z_i - y,   t = (a + mu)/delta,   R(t) = phi(t) - |t| Phi(-|t|)

Like the stencils of the diffusion part this is a difference form: a
constant and a straight line give exactly zero, and nothing has to be
truncated at the ends of the grid. `R` is even, 0.3989 at zero and gone
beyond `|t| = 6`: one small table.

**3. Simpson hat averaging.** Point values `k_i(z_m)` treat the curvature as
point masses at the nodes; the error is a bias of about `lam T h^2 u''/12`
that grows with expiry (several vol points at `lam = 40`). Spreading each
`kappa_m` as a hat over its two cells and integrating `k_i` against it with
Simpson's rule removes it:

    3 ghat[i][m] = k_i(z_m) + omega_m k_i(mid_{m-1}) + (2 - omega_m) k_i(mid_m),    omega_m = 2 dm / (dm + dp)

Two evaluations of `k` per coefficient, one multiply.

**Time stepping** is IMEX: the jump term is explicit, next to the mixed
derivative, in both stages of the scheme,

    D0 = dt F(U) + lam dt J(U),      FY = dt F(Y) + lam dt J(Y),      J(U)_i = sum_m ghat[i][m] kappa_m(U)

so the implicit solves are the Heston ones, untouched - and with `lam = 0`
the scheme *is* the Heston scheme. The explicit term limits `lam dt`: solves
stay accurate up to about 3 and blow up from 6 (`exp_bates_accuracy.py
--lamdt`); the host builds schedules with `lam_max dt <= 1` and gives
segments more steps where needed. `lam_max` is fixed when a chain is loaded,
so the time steps - and with them the discretisation error - do not change
from one trial parameter set to the next, which keeps a calibration's
objective smooth.

**A jump term structure.** The intensity can change from one interval between
expiries to the next, and on a bitstream with per-segment laws (section 4)
the whole law can. The single march still prices every expiry exactly, for a
reason particular to the jumps. They are independent of the variance, and a
convolution in x commutes with `L_heston`, none of whose coefficients depends
on x. A price at expiry k therefore depends on the jumps only through their
sum up to `T_k`: one convolution per interval, in any order. The march runs
segment s with interval s's law for that interval's length, so by the time
it samples expiry k it has applied exactly the intervals before `T_k`. The
frame moves at `lam_s kbar_s` in segment s, and a quote of expiry k is
sampled at `z = x - sum over s <= k of lam_s kbar_s dB_s`. The same argument
rules out a per-interval `rho` or `sigma`. Those do not commute with the rest
of the model, and the march would apply them in the wrong order for every
expiry but the first.

---

## 3. PDE engine: fixed point

`model/fixed.py` is the single source of every binary point; `model/gen_rtl.py`
writes them into `rtl/pde/gen/pde_defs.vh`.

| quantity | word | meaning |
|---|---|---|
| field `U`, increments, x differences | 36 bits, Q2.34 | range [-2, 2) |
| `X = (u_xx - u_x)/2` | 36 bits, Q9.27 | |
| x weights `l, r` / `gm, gp` (ROM) | 27 bits, binary point per row | see below |
| `vdt` = v dt 2^e | 27 bits, Q4.23 | |
| `Ea, Ec` = A2 weights dt 2^e | 27 bits, Q15.12 | up to 16384 |
| `Mm, Mp` = mixed-term weights | 27 bits, Q7.20 | |
| Thomas factors `P, Q, CP` | 27 bits, Q2.25 | all in [0, 1] |
| PCR prescale `N0` / level factors | 18 bits, Q2.16 / Q3.15 | |
| jump kernel `k` / coefficients `3 ghat 2^jsh` | 32 bits Q4.28 / 20 bits Q1.19 | |
| slope changes `kappa` | 27 bits, Q2.25 | |
| `lmd` = lam dt 2^e / 3 | 27 bits, Q7.20 | |

**Block exponent.** A time step of a few hours is `dt ~ 10^-3`; multiplied
into a 27-bit coefficient it would cost ten bits. Each segment therefore
carries an exponent `e` with `dt 2^e` in [0.5, 1): the explicit tables hold
their values times `2^e`, and the stencil shifts its 65-bit sum right by `e`
once, at the end.

**A binary point per grid row.** The x weights are `1/h^2`-sized: 13 000 at
the money on the wide grid, 320 000 on the short one, and a few units in the
wings of either. One format for all rows would either overflow at the money
or waste the wings. Each ROM row therefore carries two 3-bit shifts: `l, r`
have `8 + lsh` fraction bits and `gm, gp` have `17 + gsh`, and stencil and
table builder shift their sums accordingly. The wide grid uses the same
shifts in every row, which makes it exactly the format of the first version
of this design - its results did not change by a bit.

**Jump coefficients.** Every `|ghat|` is at most `E|Y|`, a few percent, so
the coefficients would use only the low bits of their 20. The host therefore
sends a block shift `jsh` (0..11) that scales them up as far as `E|Y|`
allows, and the output scaler takes it out again together with the block
exponent. A coefficient that still does not fit is clamped and raises
status bit 4.

**Rounding and saturation.** Every narrowing is round-half-up; every result
that can overflow is saturated and raises a sticky flag (status bit 2 for the
datapath, bit 3 for the table builder, bit 4 for the jump kernel). The host
reads the flags with the results, so an out-of-range parameter set cannot
produce a silently wrong price.

**Where the error comes from** (`python3 model/exp_wordlength.py`, worst
deviation from the float64 solve over the whole grid and all expiries):

    grid weights 27 bit    1.5e-7 .. 7.6e-7
    explicit tables 27 bit 0.9e-7 .. 1.5e-6
    Thomas factors 27 bit  3e-9 .. 5e-9
    PCR factors 18 bit     5e-7 .. 8e-7
    everything together    7e-7 .. 1.6e-6      (the discretisation error is 6e-5 .. 2e-4)

So 18-bit PCR coefficients - which let the nineteen PCR multipliers be 18 x 36
- cost nothing that matters, while three bits fewer everywhere would cost a
factor of six. The complete integer datapath, with its own rounding of the
data, stays within 1.6e-6 of the float64 solve on every parameter set tried;
with the jump unit, within 1.3e-6 on every Bates set.

**Why `Ea, Ec` have 15 integer bits.** The largest v-operator weight on this
grid is about `393 sigma^2`. A calibration to short-dated BTC options ends
near `sigma = 4.8` to 5.5, i.e. up to 12 000. The first version of the format
stopped at 8 192; the engine reported the clamp, the prices were off by up to
1.7 vol points, and the format was widened by one bit. It now covers the
whole register range `sigma^2 < 32`.

---

## 4. PDE engine: the hardware

One grid point per clock, no stalls anywhere: every read, table lookup and
write is scheduled by fixed latencies. A pass is a stream of the 8 192 points.

### Three arrays, four passes

    A   the field U (and the intermediate Y)          8192 x 36
    B   D0, kept for the corrector                    8192 x 36
    C   scratch: forward-sweep result, then D2        8192 x 36

    pass A   A --stencil--> D0 --> B ;        D0 --forward x--> C
    pass B   C --backward x--> --PCR v--> D2 ;  A <- A + D2 ;  C <- D2
    pass C   A --stencil--> FY ;  E0 = (B + FY)/2 - C ;  E0 --forward x--> C
    pass D   C --backward x--> --PCR v--> E2 ;  A <- A + E2

Passes A and C read in raster order (x slow, v fast). Passes B and D read
with x descending - the backward sweep - and v ascending, which is the order
the PCR stream wants; that is address `{~i, j}`, so "reverse order" is free.

A Bates step puts a jump sweep in front of pass A (`B <- lam dt J(U)`, which
pass A then adds to its stencil result) and one in front of pass C
(`B <- B + lam dt J(Y)`).

### Stencil (`pde_stencil.v`)

Two 64-deep line buffers give the x neighbours, one-cycle delays the v
neighbours. Nine 27 x 36 multipliers: four for `X` and `G = u_x`, five for
`vdt X`, the two mixed-derivative terms (differences of `G` in v) and the two
v-operator terms. Latency 64 + 13 clocks.

### x direction: Thomas, 64 lines interleaved (`pde_thomas.v`)

The Thomas recurrence `f_i = P_i d_i + Q_i f_{i-1}` is the textbook obstacle to
pipelining: each value needs the previous one. Here the samples arrive with
the v index fast, so the value the recurrence needs is exactly 64 samples
old. The feedback path gets 64 clocks: four are used by the multiply-add,
the other 60 are a delay line. The factorisation is normalised
(`P = 1/den`, `Q = A/den`, `CP = C/den`, all in [0, 1]) and done ahead of
time, so the sweeps contain no division. Forward sweep in passes A/C,
backward sweep `y_i = f_i + CP_i y_{i+1}` in passes B/D. Three multipliers.

### v direction: parallel cyclic reduction as a feed-forward pipeline (`pde_pcr.v`)

The matrix `I - th dt A2` is the same for every x line and for every sweep of
a segment, so the reduction of the *matrix* is done once, by the table
builder. What is left for the datapath is the right-hand side:

    prescale     de_j  = N0_j d_j
    level s=2^k  de'_j = KC_j de_j + K1_j de_{j-s} + K2_j de_{j+s}        k = 0..5

After six levels the rows are decoupled and `de` is the solution. Rows are
normalised to unit diagonal at every level, which keeps every intermediate
value the size of the solution - no growth, no scaling logic. A level with
stride `s` is a `2s`-deep delay line and three multipliers; the whole solver
is 1 + 3 x 6 = 19 multipliers of 18 x 36 and has no feedback path at all,
which is the point of choosing PCR over Thomas in this direction: lines can
follow each other back to back. Neighbours that fall outside a line
(`j - s < 0`, `j + s > 63`) are whatever the adjacent line left in the delay
line; their coefficients are exactly zero.

Each multiplier's data operand is zeroed while its sample is not valid.
That changes no result, but it puts logic between the three taps. Without
it, Quartus 24.1 built the taps of the first two levels out of the DSP
blocks' dedicated input chain, and at stride 2 the board behaved as if one
delay register of that chain were missing (`quartus/README.txt`).

### Jump unit (`pde_jump.v`, Bates build only)

`J(U)` is a 128 x 128 matrix applied along x to each of the 64 v lines: a
million multiply-adds per sweep, two sweeps per step. Thirty-two *lanes*
share the work, each a 27 x 20 multiplier, a 54-bit accumulator and a
512 x 20 coefficient RAM.

    kernel builder, once per solve
        for every pair (i, m): k at the node and at the midpoint, one evaluation per clock
        (a -> s = a + mu -> t = |s|/delta -> R(t) from a 1024-entry table with linear
        interpolation -> k), one coefficient per two clocks, written to lane (i mod 32)

    sweep
        the field is read column by column with m fast, so the slope change kappa_m needs
        only the two previous samples; kappa runs down a register chain past the lanes;
        lane l multiplies it by C[32 r + l][m] and accumulates over m.  The chain makes the
        lanes finish one clock apart, so their sums share one bus and one output scaler
        (x lmd, >> e + jsh, round, saturate) that writes B or adds to it.
        Four rounds r cover the 128 output rows.

A kernel build is 33 047 clocks, a sweep `128 x 128 x 64 / 32 + 52 = 32 820` -
about one pass's worth of time per sweep, which is why a Bates solve costs
2.9 times a Heston solve. The lane count is a parameter (`JUMP_LNL`, 2 to 64
lanes verified): half the lanes, half the multipliers, twice the sweep time.

**A law per segment** (MODE bit 2; CAPS bit 8 says the build has it). The
host writes one law per segment into a 16-entry table at `0x0200 + 4k`
(`mu_J`, `1/delta`, `delta`, JSH, in the formats of the one-law registers).
At the start of every segment with a non-zero jump word, the sequencer copies
that segment's law into the registers that the kernel builder and the output
scaler read. It then rebuilds the kernel (33 050 clocks) before the segment's
own tables, and skips the once-per-solve build. On the 9 October chain
(12 segments with jumps) a solve costs 3 % more than with one law. The table
uses four M10K blocks (425 of 446 in the Bates build) and no multiplier.

### Table builder (`pde_builder.v`)

The host sends four numbers per solve (`sigma^2`, `kappa theta`, `kappa`,
`rho sigma`) and three or four per segment (`e`, `dt 2^e`, `th dt 2^e`, and
for Bates `lam dt 2^e / 3`). Everything else is built on the chip:

    V  once per solve     rows of A2 (central / upwind decision per row), mixed-term rows
    E  per segment        vdt, Ea, Ec, Mm, Mp
    N  per segment        normalise I - th dt A2  ->  N0, alpha, gamma
    L  per segment, x6    PCR level factors KC, K1, K2 and the reduced alpha, gamma
    X  per segment        Thomas factors P, Q, CP for all 8192 (i, j)

V, E, N and L are micro-programs on a shared multiplier (they touch 64 rows).
X is a stream, one table entry per clock, with the `cp` recurrence closed
through a delay line exactly like the forward sweep it prepares. All
divisions go through one pipelined restoring divider with three numerators
and one denominator (`div3_pipe.v`, 34 clocks of latency) - each row needs
exactly such a triple.

Uploading the tables instead would be 25 000 words per segment over a
1 Mbaud link, about a second per segment; building them takes 0.3 ms.

### Sampler (`pde_sampler.v`) and sequencer (`pde_engine.v`)

After a segment the sampler evaluates the field at each quote that expires
there: a 4 x 4 Lagrange interpolation, weights in x from the quote table,
weights in v from two per-solve register sets (`v0` and `v0 + dv`). The host
reads two 32-bit words per quote.

The sequencer runs: load payoff, phase V, (Bates: build the kernel,) then
per segment (with a law per segment: build that segment's kernel,) build
tables, run the steps, sample. Clock cycles of a solve, exactly (the CYCLES
register is checked against this in simulation):

    Heston   9157 + sum over segments ( 16307 + steps x {33167 HV | 16585 Douglas} + 75 x quotes )
    Bates    the same + 33050 + 32821 x (2 per HV step, 1 per Douglas step)        (32 lanes)
             a law per segment: 33050 per segment with jumps instead of the one 33050

A solve takes the same number of clocks whatever the model parameters.
1.75 million for the short-dated sample chain (7 segments, 50 steps, 55
quotes): 35 ms at 50 MHz; 5.0 million with jumps: 100 ms.

---

## 5. Particle filter: the mathematics

Track the spot variance `v_t` from returns. Observation: the annualised
return of a bar or between two trades, `y = r / sqrt(dt) ~ N(0, v)`.
Dynamics: Heston's variance in log form (Euler), with the leverage term - the
part of the variance shock that is explained by the return just observed:

    h = ln v
    dh = [(kappa theta - sigma^2/2)/v - kappa] dt + sigma rho sqrt(dt) y / v + sigma sqrt((1 - rho^2) dt / v) zeta

**State.** `l = -(1/2) log2 v`, so that `2^l = 1/sqrt(v)` and `2^(2l) = 1/v`
are a table lookup and a shift - no divider and no logarithm in the loop.
In this variable

    weight      log2 w = l - 2^(LY + 2l)                     LY = log2( y^2 / (2 ln 2) )
    propagate   l' = l + C0 + B 2^(2l) + C3 2^l zeta
                C0 = kappa dt / (2 ln 2)
                B  = -[(kappa theta - sigma^2/2) dt + sigma rho sqrt(dt) y] / (2 ln 2)
                C3 = sigma sqrt((1 - rho^2) dt) / (2 ln 2)

The host turns each return into the four words `LY, B, C0, C3`; `dt` can be
different for every observation, which is what lets every trade be an
observation (section 8).

**Weights.** They are computed in the log domain and normalised by the
largest log-weight of the whole population before exponentiation, which
takes a second pass but means a 40-sigma return cannot underflow the weights.

**Output.** The weighted mean of `l` and of `l^2`. `2^(-2 mean)` is the
estimate of `v` (a geometric-mean type estimate), the standard deviation of
`l` gives the band.

Against a float64 single-population filter with exact Gaussian draws, on
simulated Heston paths (`python3 model/exp_pf_tracking.py`): rms error of
`ln v` 0.0539 against 0.0537 on one-minute bars, 0.0112 against 0.0117 on
one-second bars; on observations at irregular gaps of 0.2 to a few seconds,
as trades arrive, 0.021 against 0.028 (`python3 model/exp_pf_ticks.py`).

### Jumps

A return that a jump produced says next to nothing about the variance, but a
filter that knows only the diffusion has to explain it with variance: it
collapses onto its most extreme particles and takes half an hour of quiet
minutes to come back. With jumps enabled the weight is the two-component
mixture

    w = 2^(lw - lwmax) + 2^(LJ - lwmax),          lwmax = max(largest lw, LJ)
    LJ = log2( pJ/(1 - pJ) sqrt(dt/s^2) exp(-(r - mu)^2 / (2 s^2)) ),    s^2 = delta^2 + theta dt,   pJ = 1 - exp(-lam dt)

`LJ` is the jump component's likelihood relative to the diffusive one. It is
the same for every particle - the jump's own spread dwarfs `v dt` - so the
host computes it once per observation. The resampling walk then splits every
particle's weight into its diffusive and its jump share, so an offspring is
drawn together with its branch at no extra random numbers; the jump branch
propagates without the leverage term, with `(BJ, C3J) = (c1, sigma sqrt(dt)
/ (2 ln 2))` in place of `(B, C3)`. With jumps off the filter is the Heston
filter, bit for bit.

On a simulated Bates path (three days of minutes, twelve jumps;
`python3 model/exp_pf_jumps.py`): rms error of `ln v` 0.147 for the Heston
filter (0.215 in the half hour after a jump, with a 21 % upward bias), 0.067
and unbiased for the Bates filter with 4 x 1024 particles, the same with
2 x 1024, 0.066 for a float64 reference.

---

## 6. Particle filter: the hardware

### Processing elements

`P` elements (4 in the Heston build, 2 in the Bates build) with `2^LNP`
particles each (1024). All elements run the same three passes in lockstep:

    W1   every particle: lw = l - 2^(LY + 2l)                  -> lw RAM, local maximum
         (central unit: maximum over the elements; with jumps: j0 and each element's share of it)
    W2   every particle: w = G 2^(lw - lwmax) (+ j0)           -> cumulative sums, sum w, sum w l, sum w l^2
         (central unit: totals, next group weights, start the divider)
    R    resample locally, propagate, write the other buffer; the first M particles go to the neighbour

`2^x` is a 2048-entry mantissa table plus a barrel shift, with two read ports
(the propagation needs `2^l` and `2^(2l)` in the same clock).

### Resampling is the hard part

Systematic resampling is a walk over the cumulative sums: particle `m` takes
the first ancestor `j` with `c_j N >= (m + U) S`. A straightforward
implementation needs the whole population in one place and a division by
the total weight.

- **No division.** Both sides are compared as integers: `c_j << (LNP + 16)`
  against a threshold that starts at `U S` and grows by `S << 16` per emitted
  particle.
- **One clock per decision.** Every clock the walk either emits a particle or
  steps to the next cumulative sum. The RAM has a one-cycle read latency, so
  the walk keeps the current and the next sum in registers and the read port
  two entries ahead; the address is `j + 2` or `j + 3` depending on whether
  this clock advances.
- **No global resampling.** Each element resamples only its own population
  (always N in, N out), and then sends its first `M = 128` new particles to
  its right neighbour - a ring. An element's total weight becomes the *group
  weight* `G` of its particles in the next step; imported particles carry the
  sender's. This is resampling with non-proportional allocation (Bolic,
  Djuric, Hong 2005): the elements never wait for each other and the only
  global quantities are one maximum and three sums. Group weights are
  renormalised every step so the largest lies in [2^17, 2^18).
- **The jump branch rides along.** Within a particle's slice of the
  cumulative sum the top part is its jump share: the offspring is a "jump"
  offspring exactly when the walk's threshold has passed `c_j - jg`. One
  subtraction and one comparison; no second walk, no extra random number.

The walk lasts `N + j_last` clocks, `j_last` being the ancestor of the last
particle - the only data-dependent time in the design. The engine waits for
the slowest element.

### Random numbers

One Tausworthe generator (taus88) per element, seeded from the host's seed
and the element number. A Gaussian is one table lookup: the leading-zero
count of 16 uniform bits selects an octave of the tail, the next six bits a
cell, and the table holds the conditional mean of |Z| in that cell (16 x 64
entries, unit variance to 1e-5, tails to 4.8 sigma); the top bit is the sign.

### Central unit

Reductions over the elements run one element per clock. Two sequential
divisions (80-bit) turn the sums into the two result words while pass R
runs. If every weight is zero - it takes a wide prior and wildly
contradictory observations, but it can happen - the step reports zero and
counts itself in the DEGEN register; every element then continues from
copies of one of its particles, spread again by the propagation noise.

Clock cycles per observation, exactly (checked in simulation):

    2N + 2P + 31 + max(N + j_last + 21, 164)      (+ P + 6 with jumps on)         prior draw: N + 23

4155 for 4 x 1024 when some element's last ancestor is its last particle,
which is the usual case (otherwise a few clocks less), 4159 for 2 x 1024 with
jumps: 83 microseconds at 50 MHz, 12 000 observations per second. The
elements work in parallel, so more of them cost area, not time.

---

## 7. Bus, serial protocol, register maps

### Serial protocol (`rtl/top/bus_bridge.v`, 1 Mbaud 8N1, little-endian)

    'W' addr[2] count[2] data[4 x count]    write `count` words from `addr` upward
    'R' addr[2] count[2]                    read `count` words; reply 4 x count bytes
    'X' mask[1]                             wait until (busy & mask) == 0; reply 'K'
    '?'                                     reply "HST1"
    anything else                           ignored (0x00 is the filler)

`busy` bit 0 is the PDE engine, bit 1 the particle filter. A count of zero is
a command without effect. The interpreter does not read while it waits or
while it sends, and there is no flow control towards the FPGA: at most 512
bytes may be queued behind a wait (the host library queues 15). The two
engines are independent: commands for one are executed while the other runs.

The other way there is flow control when the link has it: `heston_top`'s
`tx_hold` input (and `rb_top`'s and `lsv_top`'s) stops the transmitter after
the byte it is sending, and the interpreter waits with it. The ESP-01S link
(`rtl/top/esp_link.v`, `esp01s/README.md`) drives it from the module's GPIO0;
on the UART-to-USB socket it is tied low.

### Address map (16-bit word addresses, 32-bit words)

| address | | |
|---|---|---|
| `0x0000` | W | PDE CTRL: bit 0 start, bit 1 clear error flags |
| | R | PDE STATUS: bit 0 busy, bit 1 done, bit 2 datapath overflow, bit 3 table builder clamp, bit 4 jump kernel clamp |
| `0x0001..4` | RW | `sigma^2`, `kappa theta`, `kappa`, `rho sigma` - Q5.21 |
| `0x0005` | RW | NSEG, schedule length (1..16) |
| `0x0006` | RW | NQUOTE (0..256) |
| `0x0007` | RW | J0, first v row of the interpolation window |
| `0x0008..B`, `0x000C..F` | RW | v weights, set 0 and set 1 - Q2.25 |
| `0x0010` | R | CYCLES of the last solve |
| `0x0011` | R | ID `0x48455354` |
| `0x0012` | RW | MODE: bit 0 x-grid profile (0 wide, 1 short), bit 1 jumps on, bit 2 a jump law per segment (bits 1 and 2 read 0 without the jump unit) |
| `0x0013..15` | RW | `mu_J` (Q3.24), `1/delta` (Q9.18), `delta` (Q1.24) - absent without the jump unit |
| `0x0016` | RW | JSH, block shift of the jump coefficients (0..11) |
| `0x0017` | R | CAPS: `{per-segment jump laws[8], grid profiles[7:4], log2 jump lanes[3:0]}` |
| `0x0100 + 4k` | W | segment k: `{hv[12], nsteps[11:4], e[3:0]}`, then `dt 2^e`, `th dt 2^e` (Q1.25), `lam dt 2^e / 3` (Q7.20; 0: no jumps in this segment) |
| `0x0200 + 4k` | W | segment k's jump law (MODE bit 2): `mu_J`, `1/delta`, `delta`, JSH, formats as `0x0013..16` - absent without the jump unit |
| `0x0400 + 8q` | W | quote q: `{segment[11:8], i0[6:0]}`, then four x weights (Q2.25) |
| `0x1000 + 2q + s` | R | result of quote q, weight set s - Q1.31 |
| `0x4000` | W | PF CTRL: bit 0 draw the prior, bit 1 run NOBS observations |
| | R | PF STATUS: bit 0 busy, bit 1 done |
| `0x4001` | RW | L0, prior centre of `l` - Q5.27 |
| `0x4002` | RW | S0, prior spread of `l` - Q0.32 |
| `0x4003` | RW | NOBS |
| `0x4004` | RW | SEED (applied by the prior draw) |
| `0x4005` | R | CYCLES of the last draw or run |
| `0x4006` | R | ID `0x50464C54` |
| `0x4007` | R | DEGEN, observations of the last run with zero total weight |
| `0x4008` | RW | MODE: bit 0 jumps on (reads 0 in a filter built without them) |
| `0x5000 + 2k + {0,1}` | R | result k: mean of `l` (Q5.26), mean of `l^2` (Q10.22) |
| `0x6000 + 4k + {0..3}` | W | observation k: `LY` (Q8.24), `B` (Q1.31), `C0` (units of 2^-31), `C3` (Q0.32) |
| `0x7000 + 4k + {0..2}` | W | observation k, jump words: `LJ` (Q8.24), `BJ` (Q1.31), `C3J` (Q0.32) |
| `0xC000` | R | ID `0x48535431` ("HST1") |
| `0xC001` | R | clock frequency in Hz |
| `0xC002` | R | configuration: `{grid profiles - 1 [31:29], PF_JUMPS[28], PF_LNB[27:24], PF_LNM[23:20], PF_LNP[19:16], PF_P[15:12], JUMP_LNL[11:8], LNV[7:4], LNX[3:0]}` |
| `0xC003` | R | bit 0: receive FIFO overflowed (sticky until reset) |

Quotes must be stored sorted by segment. Segment 0 is the damping segment;
expiry `k` ends segment `k + 1`. With MODE bit 1 clear, or the segment's
jump word zero, or no jump unit in the build, a solve is the Heston solve -
the same bits in the same number of clocks, whatever the jump registers hold.
With MODE bit 2 set, each segment with jumps takes its law from the table at
`0x0200` and the one-law registers are ignored.

---

## 8. The computer's side

The board has no network hardware, so the computer is its network card: it
terminates TLS, parses the feeds, turns market data into register words and
carries them over the board's UART-to-USB bridge (`host/hestonfpga/`).

### The link (`link.py`, `session.py`)

- **Finding the board.** The bridge is an FT232R (USB 0403:6001); `--port
  auto` takes the first such port that answers the identification request.
  Without one the tools run on the simulator and say so.
- **Getting back in step.** The protocol has no framing. A host that is
  killed in the middle of a write leaves the bridge waiting for the rest, and
  the next program's first bytes would be taken as data. Every connection
  therefore starts with `Link.sync()`: eight zero bytes (enough to finish a
  command header) and the identification request; if no answer comes, as many
  zeros as the longest write the library ever sends (16 kB), then as many as
  the protocol's longest (262 kB). Zeros are ignored between commands and
  harmless as data, because every program loads all it uses before it starts
  an engine.
- **Latency.** The FT232R hands received bytes to the computer when 62 have
  arrived or its latency timer expires - 16 ms by default, half a Heston
  solve. Opening the port switches it to 1 ms (no root needed on Linux);
  `setup_ubuntu.sh` also makes that the default with a udev rule.
- **One program at a time.** The port is opened exclusively; a second
  program gets an error instead of garbling the first one's commands.
- **Over Wi-Fi.** `--port tcp:HOST[:PORT]` reaches the board through an
  ESP-01S on its header (`TcpTransport`, `esp01s/README.md`): the same bytes
  over TCP. The module serves one client and turns others away with
  `BUSY`, holds the engines in reset while nobody is connected, and resets
  them for every new client, so `sync()` there finds an idle device and
  needs no filler. Wi-Fi's jitter makes the silence `sync()` waits for
  longer (0.4 s). The rough Bergomi and LSV builds' sessions open it the
  same way (`hestonfpga.session.open_tcp`).

### Three kinds of work (`live.py`)

**Fast path.** Each trade becomes an observation at once
(`bars.TickBuilder`): the return since the last observation over the time
since then. It is sent to the filter and the answer read back before the
next trade is taken off the socket. Trades closer together than `--min-dt`
(0.2 s) are folded into the next observation: at much smaller spacings the
price mostly hops between bid and ask, and the filter would read that as
volatility. `--bar N` switches to bars of N seconds, which arrive up to a bar
late.

One observation is 56 to 86 bytes out (most with jump words) and 17 back:
about 1 ms on the wire at 1 Mbaud, 0.08 ms in the filter, plus the USB
bridge's timing - 2.0 ms in all on the board (median, 3.1 ms at most,
measured by `board_check.py`). The computer's own share is 0.06 to 0.09 ms
(median, measured with a device that answers at once).

**Slow path.** A second thread fetches the option chain every
`--chain-every` seconds, calibrates, and prices the chain. Both threads use
one link, so the slow one is polite (`PdeClient(polite=True)`):

- its transfers are cut into pieces of at most 512 bytes each way (5 ms),
  and the filter's transfers go first (`link._Turns`);
- it never waits for the PDE engine with the link held. A solve is started
  and left alone; since every solve of one chain takes the same number of
  clocks, the thread sleeps exactly that long and then collects the results.

So during a calibration - which is most of the time in a continuous run - an
observation waits for at most one piece of someone else's transfer.

**Saving.** Trade records, the filter log, chain snapshots and price tables
go through `saver.Saver`: a queue and a writer thread. The fast path only
ever puts a line on the queue. A full queue drops and counts; a disk error is
kept for the summary, not raised into the fast path.

### Calibration (`calib.py`) and pricing (`pricing.py`)

Residuals are price errors divided by Black vega. The optimiser is scipy's
trust-region-reflective least squares inside a box chosen so that every
point of it is inside the engine's fixed-point ranges. A Jacobian costs one
solve per parameter except `v0`, whose column comes from the engine's second
v-weight set: four solves for Heston, seven for Bates, and one more for the
clock (below).

**The clock.** Heston's and Bates' expected variance can only move steadily
towards one long-run level. The market's at-the-money term structure does
not: on Friday 9 October the forward volatility, from the at-the-money
quotes, was 33 % to Saturday morning, 20 % from Saturday to Sunday, 30 %
from Sunday to Monday and 35 % for the rest of the week. A fit then spends its
parameters on the term structure (mean reversion 30, vol-of-vol at its
limit) and still misses the short end by 4 to 5 vol points. So the model
runs on a business-time clock B(t): expiry k is priced at B_k instead of
T_k, B piecewise linear with a speed a_j on each interval between expiries,
the last interval's speed fixed at 1 (it keeps kappa, theta and lam in
units of calendar years at the long end). Forward and variance both run on
B - a deterministic time change of the model, arbitrage-free for any
positive speeds. It is to Heston and Bates what the forward variance curve
is to rough Bergomi, and it costs the engine nothing: only the time steps
the host sends change.

- **Smooth in the clock.** A chain loaded with `clock=True` keeps its step
  counts and stretches each segment's steps to the clock, so prices are a
  smooth function of the speeds. Its damping steps are laid out for a first
  interval up to four times faster than the calendar; a clock beyond what
  the steps allow (the damping cap, eight minutes, `lam dt` above 2) is
  refused like any other point outside the engine's ranges.
- **One solve for the whole clock.** A price at expiry k depends on the clock
  through B_k alone, so one solve with every B_k moved by 1 % gives dp/dB_k
  for every quote at once, and dB_k/da_j = T_j - T_(j-1) for j <= k. That
  column agrees with a solve per speed to 0.1 % (`host/selftest.py`).
- **What it fitted.** On 9 October the clock ran at 0.27 from Saturday to
  Sunday and at 0.57 to Monday in the Bates fit - the weekend - and at 0.6 to
  1.0 elsewhere. Heston uses it differently: the first day at the speed
  limit (4) with v0 at its floor, which gives a one-day smile curvature that
  Heston's own parameters cannot. That is a fit, not a story about the
  calendar, and the summary says when a speed is at its limit.

`--clock none` restores calendar time.

**A jump term structure.** `--jumps law` gives every interval between
expiries its own jump law; `--jumps intensity` gives each only its own
intensity. `auto`, the default of `calibrate.py` and `price.py`, picks `law`
on a bitstream with per-segment laws. `calibrate_both` fits Heston, then
Bates with one law from Heston's optimum, then the term structure from that
one-law optimum. The single march stays exact (section 2). On the computer's
side it took three things:

- **The clock's columns.** With a term structure a price depends on the
  clock through `B_k` and through each interval's jump mass
  `lam_i (B_i - B_(i-1))`. The one clock solve, less the intensities' share
  (their columns times `lam_i`), gives the first; each interval's own share
  comes from its intensity's column. The clock still costs one solve, and
  its columns agree with finite differences to 0.25 % (`selftest.py`).
  Before, they were exact only for one law.
- **Fewer bumps.** A law per interval costs three solves per interval for
  each Jacobian: 33 on the live chain, against 5 for everything else. The
  laws' columns are bumped afresh only every fourth Jacobian, and after a
  step that needed a second trial. In between, Broyden's update moves them
  by the least change (in box units) that reproduces the residuals' change
  over the step just taken. A run that stops on an updated Jacobian
  continues once more from its best point with every column bumped.
- **The frame's drift.** The engine prices accurately only while the jumps'
  frame drift stays within 0.5 (section 2). Farther out, a quote sits where
  the sinh grid's nodes are 0.1 to 0.2 apart, against 0.002 at the payoff's
  kink. Unconstrained, the first board fit of 9 October went to a drift of
  1.36. It reported 0.51 vol points rms, but the same parameters priced
  exactly gave 0.66; the engine was 1.06 off at the last expiry, and the
  fit had used that. A hard limit does not help: an optimiser that runs
  into a refused point can only back away, and with a limit of 0.5 the
  search stalls at 0.69. So the optimiser's variables hold the drift at
  every expiry, boxed to +-0.5, in place of the jumps' means; `mu_i`
  follows from `lam_i`, `delta_i`, the clock and the interval's share of
  the drift. Jacobians are still bumped in `lam`, `mu_j` and `delta`, and
  the chain rule carries them over.

Not every point of the box can be priced: the moving frame of section 2
shifts a quote by `lam kbar T`, and the engine refuses parameter sets that
would carry a chain's last expiry more than 0.5 across the grid - absurd
combinations for a short chain, reachable ones for a chain of six months. A
trial point the pricer refuses gets a residual far worse than any real one,
so the optimiser rejects the step and tries a shorter one; the result says
how often that happened. With an intensity per interval the engine prices
drifts up to 1.5 while a fit searches, less accurately, and the result is
flagged if it ends beyond 0.5. A law per interval stays within 0.5 by
construction (above).

Bates has more than one basin - a few large jumps and many small ones can
fit one smile about equally well - so it is started from three jump seeds,
each run for a limited number of solves, and only the best is run to
convergence. `calibrate_both` fits Heston first and starts Bates from its
optimum, so that whatever Bates gains, it gains from the best jump-free fit.

Pricing: calls and puts of one strike are the same point of the solution,
so a chain of N options needs N/2 sampling points, and a solve takes 256 of
them; a full chain is two or three more solves after the calibration.

### The desk surface (`surface.py`)

The models above are dynamics: a handful of parameters for a year of
expiries, and none of them puts a live chain inside its bid-ask spreads
(Bates with a law per interval, the best, has 83 % of the quotes of 9
October between bid and ask). A desk books vanillas at marks from a surface
that does sit inside the spreads and allows no static arbitrage, and prices
exotics and hedges with a model. `surface.py` is that surface. It runs on
the computer: a whole chain is a few small least-squares problems, one or
two seconds from scratch and half a second from the previous snapshot, and
the Bates bitstream has no multiplier left for it.

Expiry i is total implied variance as a function of k = ln(K/F):

    w_i(k) = SVI(k; a_i, b_i, rho_i, m_i, sigma_i) + B_i(k) c_i

- **The backbone** is a raw SVI smile for every expiry, fitted to every quote
  of every expiry together. Its variables per expiry are the logs of the
  smile's minimum, of its two wing slopes far out (b (1 + rho) and
  b (1 - rho)) and of its width sigma, and its centre m; each expiry's quotes
  depend on its own five. Between neighbours there are penalties: the wing
  slopes non-decreasing in the expiry and at most 2 (Lee), the smiles not
  crossing on a coarse grid, and a weak smoothness of rho, sigma / sqrt(w(0))
  and m / sqrt(w(0)), which holds a thinly quoted expiry near its neighbours.
  Ordered slopes put the tails, where nobody quotes, in calendar order, and
  slopes below 2 keep their densities positive. The fit starts from an eSSVI
  fit (Hendriks and Martini 2019: an SSVI slice per expiry with its own theta,
  rho and psi = theta phi, theta and psi (1 +- rho) non-decreasing), which
  starts from SSVI (Gatheral and Jacquier 2014: one rho and phi(theta) for
  all expiries). Each stage is an SVI surface, so each starts the next. SSVI
  alone made a good arbitrage-free backbone but a poor one for quotes that
  are missing: with one skew for one day and one year, the smile of a hidden
  strike fell back on an average shape.
- **The correction**, local to each expiry, is a cubic B-spline with a knot
  at every quoted strike (at most 24, evenly picked), one more on either side,
  and steps growing by 1.5 out to |k| = 6, where it vanishes. Its curvature,
  integrated over k in units of the smile's own width sqrt(w), and its size,
  more so with the square of the distance from the quotes, are penalised:
  beyond its last quote a smile continues smoothly. An earlier version that
  let the correction vanish close to the quotes put bumps and shoulders into
  the tails.
- **The quotes** are the out-of-the-money option of every strike and the
  in-the-money one, its bid and ask turned into the out-of-the-money
  option's by put-call parity on the expiry's forward: a second bid-ask for
  the same implied vol, as tight as the first near the money.
- **The fit** measures each quote against its own spread: with h its
  half-spread in vol (at least 0.2 point), z = (iv - mid)/h and, 30 times
  heavier, the distance outside the band (bid..ask, 2 % of a half-spread
  inside them) over h. Each costs log(1 + z^2): quadratic while small, slowly
  growing when large, so that one wrong quote cannot pull a smile far. A
  quote without a bid has its ask as a bound and nothing else.
- **Static arbitrage** enters as penalties: g(k) >= 0.001 (Gatheral's density
  condition), w >= 0, and w_{i+1}(k) >= w_i(k) + 0.001 times the shorter
  expiry's w scale. Within one width of the smile from the money (its lowest
  quoted vol times the root of the expiry) g is held at 0.25 or more
  (G_NEAR): a hole in the
  density there is the noise between neighbouring mids followed too closely.
  On 12 October the 16 October mids zig-zagged near the money, and one smile
  came out with g = 0.010 half a width out. Dupire's local vol jumped there
  from 0.33 to 3 between neighbouring nodes, and the LSV engine's march of
  that chain failed (2 of 40 snapshots taken that afternoon). On 46 snapshots
  the floor changed 5 smiles, by at most 0.05 vol points within three widths,
  and no quote's place against its spread. They are always enforced on a coarse grid (about 230
  points of |k| <= 6) and also at the points of a fine one (18 000 points,
  0.2e-3 apart near the money) that come within ten margins of their bound;
  a violation at a fine point not yet carried means another solve.
- **The order**: the backbone; each expiry's correction alone, from a robust
  linear start (w is linear in c; the start is reweighted least squares in
  which every quote counts the same, whatever its spread - a quote far from
  where its neighbours put the smile is a suspect however narrow its spread);
  any two neighbours that cross, solved together; each expiry once more
  against its neighbours; then quotes still more than three half-spreads
  outside their spread are left out, one at a time and the worst first, and
  the fit redone. The first version weighted the start by the spreads, and
  a tight wrong quote then took the smile with it and the outlier step
  threw out its good neighbours.
- **From a previous surface** (`prev=`, what `price.py --watch` and `live.py`
  pass) the backbone and every expiry it had start where they were, the
  corrections exactly when the strikes are the same, and against their
  neighbours from the start. An unchanged chain moves by at most 0.01 vol
  points and is refitted in a quarter to a half of the time.

**The weights were chosen on quotes the fit is not given.** Marking the
quotes a surface was fitted to is the easy part; what a desk relies on is
what it says where nobody quotes. The test: every fourth strike of each
expiry hidden in turn (put and call), the surface fitted to the rest, the
hidden quotes marked, on the three whole chains (1 157 quotes). The first
surface (SSVI backbone, curvature weight 1, half-spreads floored at 0.1)
marked 1 097 of them inside their spread, 0.39 to 0.59 vol points rms from
the mid. Its misses were the deep put wings of the short expiries, where a
hidden quote fell back on the backbone's average shape, and the tightly
quoted shoulders of the long ones. Every curvature weight, ridge, mid weight
and knot count tried on that backbone stayed between 1 079 and 1 102. What
moved it: the in-the-money quotes (1 102), the SVI backbone (1 112), a
curvature weight of 10 with it (1 118; on SSVI it had made things worse) and
half-spreads floored at 0.2 (1 120), at 0.33 to 0.35 rms. Deribit's mark,
computed with those quotes, has 1 137; a straight line in total variance
between neighbouring quotes 1 052, at 1.05 to 2.13 rms.

`arbitrage()` checks the result on the fine grid, independently of the
penalties: g, the calendar steps of w, and the normalised call prices
themselves (decreasing and convex in the strike, non-decreasing in the
expiry at a fixed k). `quality()` sets the surface and Deribit's own mark
against the order book: how many out-of-the-money quotes with a bid and an
ask they put between the two, how far from the mid, how far outside. The
numbers are in the README (*Desk-ready marks*): on the quotes it was fitted
to, 99.5 to 100 % between bid and ask on five chains against 97.8 to 100 %
for Deribit's mark, at most 0.03 vol points outside a spread; on quotes it
was not given, 95 to 99 %; no arbitrage; 0.7 to 2.3 s from scratch.

Between and beyond the listed expiries, `w_at(T, k)` interpolates total
variance linearly in time at a fixed k (constant vol before the first expiry
and after the last). That keeps every calendar spread in order; the smiles
in between pass the butterfly check on all five chains (g at least 0.05).
With each interior expiry hidden in turn, it puts 58 % of the hidden quotes
inside their spread (0.38 vol points from the mid at the median, 1.06 rms).
At a fixed standardised moneyness k / sqrt(theta) instead it puts 58.0 %. The
FPGA's models priced at the hidden expiry's own time do worse (Bates with a
law per interval 48.7 %, Heston 29.5 %; README, *Desk-ready marks*).

What it does not do: the FPGA's models are fitted to it (`price.py --target
desk`), not made to reproduce it. That would take a local volatility on top
of the stochastic one, L(F, t) with L^2 = sigma_Dupire^2 / E[v | F, t], and
the engine's one march for all strikes rests on prices that scale with the
strike, which L breaks. What it would take on this chip:
- **A forward march.** The engine would march the density p(x, v, t)
  forward (the adjoint of the operator it marches now), so that one march
  still serves every strike. The ADI datapath is the same; the tables
  differ.
- **A leverage table.** L^2 per x row and segment: 128 x 16 words, six of
  the 21 free M10K blocks.
- **A reduction at every step.** E[v | x] = sum_j v_j p_ij / sum_j p_ij for
  each x row, feeding L into the next step's tables. No multiplier is left
  for it in the Bates build.
- **A new sampler mode.** Prices as sums of the density against payoffs,
  rather than interpolated values.

That is a new engine mode, more likely a bitstream of its own (as rough
Bergomi is) than a corner of this one. Until then the desk's marks carry
the levels and the model the dynamics (`desk_delta_smile`, above).

### Greeks, a book, the marks against trades (`pricing.py`, `book.py`, `check_marks.py`)

**The model's Greeks come off the engine's grid.** The sampler reads a price
as a weighted sum of a 4 x 4 patch of the field, and the host chooses the
points. `price_rows` samples every strike at x - h, x and x + h, with h a
tenth of a standard deviation (vol sqrt(T)), all in the same solve. Then
V = K p(x) with x = ln(F/K) gives dV/dF = (K/F) p'(x) and
d2V/dF2 = K/F^2 (p''(x) - p'(x)), and a call adds F - K. That costs three
times the sampling points (a full chain is six to nine pricing solves
instead of three) and nothing in the calibration. Measured against the
closed form bumped in the forward itself:

| h, standard deviations | delta, worst | gamma, median | gamma, worst |
|---|---|---|---|
| 0.25 | 0.0035 | | 5.6 % |
| 0.1 | 0.0005 | 0.1 % | 2.7 % |
| 0.05 | 0.0002 | | 7 % |

At 0.25 the error is the finite difference's own. At 0.05 it is the
interpolation inside one grid cell. Derivative weights in the quote table
would avoid the extra points, but they need a weight format that does not
sum to one, and care for the calls priced from the mirrored solve.

**The desk's Greeks** are Black-76 on the forward at the desk's vol, sticky
strike: delta, gamma, vega per vol point, theta per day with the vol held.
`desk_delta_smile` takes the smile dynamics from the FPGA model:
d sigma / dF = (model delta - Black delta at the model's vol) / Black vega
at the model's vol. The desk's delta is then Black's at its own vol plus
its vega times that. Where the desk's vol is the model's, it is the model's
delta exactly (self-test).

**Every mark says how it came about and how far it can be trusted:**
- quoted: its own half-spread;
- between quotes, beyond the quotes, between expiries: the rms that such
  marks missed by when their quotes were hidden (`surface.UNCERTAINTY`:
  0.34, 0.93, 1.06 vol points).

**The book** (`book.py`, `host/risk.py`): positions marked on the surface,
an unlisted expiry through `w_at` with its forward interpolated in time.
Greeks per position and summed. Scenarios revalue every position with the
forwards moved and the vols shifted, sticky moneyness (the smile moves with
the forward) or sticky strike. `explain()` sets the change of the book's
value between two snapshots against the first one's delta and gamma (each
expiry's forward move), vega (each option's vol move) and theta (the time).

**The marks against trades** (`check_marks.py`): Deribit's public archive
has every option trade with its implied vol and the index at the time. A
snapshot's two marks, the desk's and Deribit's, are read at each trade's
moneyness, the expiry's forward moved with the index since the snapshot.
Expiries the desk does not mark are left out: an option expiring within
half a day trades at vols that say nothing (999 % was seen). The
comparisons are in the README (*From marks to a desk*). Two saved sets of
trades (`host/data/*_option_trades_2026-10-11.csv`) make them repeatable.

---

## 9. Verification

The method is the same everywhere: an integer Python model defines every
bit; the RTL must reproduce it exactly; and the model is in turn measured
against float64 and against closed forms. Simulators: Icarus Verilog 12 and
Verilator 5.020. `python3 tb/run_all.py` runs all of it;
`docs/test_report.txt` is the output of the last complete run.

| check | compared | size |
|---|---|---|
| `check_project.py` | both Quartus revisions against each other, against `rtl/` and against the simulator's builds | no tool is run |
| `run_div3.py` | tri-divider against integer division | 4 000 operand sets, 1 461 with overflow |
| `run_pde_core.py --trace` | every array after every pass of a Douglas step, an HV step and a Bates step | 4, 6 and 8 x 8 192 words |
| `run_pde_core.py` | field after every segment; both grids; with and without the jump unit; Bates steps | 12 x 8 192 words each |
| `run_pde_jump.py` | every kernel coefficient, a whole sweep, flags, cycle counts | 16 384 coefficients; 16 and 32 lanes, both grids, a forced clamp |
| `run_pde_builder.py` | every table word of every segment, error flag | 7 parameter sets on each grid, 313 600 words or more each |
| `run_pde_engine.py` | results, final field, status, cycle count behind the register bus; Heston and Bates solves interleaved on both grids, with and without the jump unit, including a jump law per segment and one law after it | up to 99 quotes, 50 steps, 12 segments per solve |
| `run_pf_engine.py` | both result words per observation, every particle after the prior draw and after the run, DEGEN, cycle counts | 4 x 1024, 2 x 1024, 8 x 256, 3 x 128, 2 x 64; jumps on, jumps off, the zero-weight case |
| `run_top.py`, both builds | every reply byte at the serial pins for a recorded host session; a flooded link; resets while busy; both engines at once | see the report |
| `run_esp_link.py` | the link switch and ESP-01S glue alone: data paths in each mode, debouncing, the RUN filter, the pause line, restart pulses to the clock | 5 restarts, every mode change |
| `run_top.py --link esp` | the same four scenarios through `esp_link.v` from a behavioural ESP-01S (`tb/tb_esp_top.v`): boot junk while no client, random pauses, a client leaving mid-solve; `rbergomi/tb/run_rb_top.py` and `lsv/tb/run_lsv_top.py` have the same option | 789 pauses (Heston) |
| `esp01s/test/run_tests.py` | the module's settings parser (compiled on the PC) against `esp01s/scripts/flash.py` | 5 settings, 16 bad partitions |
| `host/selftest.py` | host software on the simulated device, over pyserial and a pty, over TCP through a stand-in ESP-01S (`host/virtual_board.py`), against local HTTP and websocket servers; the reference-free checks (`hestonfpga/reference_free.py`: static arbitrage, a marginal's mass and martingale, Monte Carlo errors from independent seeds) on chains made from discrete distributions, clean and with every kind of fault; the business-time clock (engine against the closed form, its one-solve Jacobian, a known clock recovered), calls from the mirrored solve, and the jump term structures (engine against the closed form, the device's state between kinds of solve, the optimiser's Jacobian in drift variables against finite differences, fits that recover known term structures); the desk surface (four real chains against their order books and Deribit's mark, static arbitrage, a warm start, quotes it was not given, a known surface recovered from noisy quotes, wrong quotes, interpolation in time); the Greeks (the engine's against the closed form, Black's against finite differences); the book (scenarios against the Greeks, a P&L explained); the marks against saved trades | 66 checks with `--quick` (22 November) |

Things the tests are known to reach: both central and upwind rows in the
builder; table words, divider quotients and K factors saturating, with the
error flag (the `raw-sat` set, which writes register words no model would
produce); the datapath saturating (the HV-step trace starts on the undamped
payoff and clips six times, identically in model and RTL); jump coefficients
saturating; results unchanged by a preceding solve of the other model; stale
jump registers ignored when jumps are off; zero returns, 40-sigma returns,
and a step where every weight is zero in the filter; the ring exchange and
the random streams (pinned down by comparing all particles); the receive
FIFO overflowing and its flag; resets while both engines run, while the jump
unit builds its kernel and while it sweeps, each followed by a session that
must match an undisturbed device; filter bursts answered while a solve is
under way.

Equivalences that are tested, not assumed:

- the wide grid in the per-row format gives the bits of the first version
  of the design;
- the engine with the jump unit, jumps off, gives the bits and the cycle
  count of the engine without it - before and after a Bates solve;
- the jump-aware filter with jumps off gives the bits and the cycle count of
  the Heston filter;
- a solve in short transfers returns the words of a solve in one transfer,
  and the filter's estimates and the fitted parameters are the same whether
  the two paths run interleaved or one after the other.

Not reached: a non-positive denominator in the table builder. It is guarded
and flagged, but it cannot occur for any register value I could construct,
so the guard itself is untested.

**On the board** the same principle holds one level up: the board must
return the simulator's words. `host/board_check.py` compares every result,
status word and cycle count of a mixed session: Heston and Bates solves on
both grids (Bates with one law, an intensity per interval and a law per
interval), filter bursts, both engines at once. When the PDE engine
differs, `host/pde_probe.py` switches the model's terms on one at a time and
`host/pde_field_probe.py` reads the whole field back through the sampler
(a quote with weights (1, 0, 0, 0) in x and in v returns one grid value)
after one and after two time steps. That is how the one build problem so
far was found and pinned to one multiplier operand: a model with exactly
that fault reproduced every value the board returned. What is still
untested is in the README under *Status*.

---

## 10. Changing things

**Builds.** The parameters of `rtl/top/c5g_top.v` - `JUMP_LNL`, `PF_P`,
`PF_JUMPS` - are set per Quartus revision (`quartus/*.qsf`); the simulator
has the same two builds (`host/hestonfpga/simdev.py`), and
`tb/check_project.py` fails if they drift apart. Any combination can be
simulated (`tb/run_top.py --lanes`, `tb/run_pf_engine.py --P`) and estimated
(`tb/yosys_estimate.py --jump-lnl --pf-p --pf-jumps`) before it is compiled.

**Grid or word lengths.** Edit `model/grid.py` or `model/fixed.py`, run
`python3 model/gen_rtl.py`, then `python3 tb/run_all.py`. `to_fix()` raises
if a ROM value no longer fits its format; the per-row shifts are computed
from the grid. NX and NV must be powers of two; the timing constants in
`model/engine_model.py` and `model/jump_fixed.py` are for 128 x 64.

**Filter size.** Parameters of `heston_top`: `PF_P` (2..15), `PF_LNP`
(up to 10: the model's 64-bit arithmetic for the resampling thresholds ends
there), `PF_LNM` (< `PF_LNP`), `PF_LNB` (burst length). The model takes the
same numbers (`pf_fixed.PfConfig`); the host reads them from the device.
Run `tb/run_pf_engine.py` with the new numbers before trusting a
configuration; 2, 3 and 4 elements of 1024 have been.

**Clock and baud rate.** `CLK_HZ` and `BAUD` are parameters of `heston_top`;
the device reports its clock so the host converts cycles to time correctly.
2 Mbaud divides 50 MHz exactly and the FT232R supports it; it would take
about 0.4 ms off an observation's round trip. The host's rate is the `baud`
argument of `session.connect`.

**Another data source.** A source has to deliver, per option: expiry,
strike, call or put, bid, ask, a mark price, its implied volatility and the
forward of the expiry (`market.OptionRow`). Everything downstream works on
`x = ln(F/K)` and the normalised price. For quotes in currency rather than
in units of the underlying, and with discounting, the forward and the
discount factor per expiry follow from put-call parity across strikes.
