# Rough Bergomi engine: design notes

How the engine works, why it is built the way it is, what else could have
been built instead, and what exactly has been checked. `rbergomi/README.md`
has the overview and the commands. Section numbers are referred to from the
code.

Contents

1. [The model and why it needs Monte Carlo](#1-the-model-and-why-it-needs-monte-carlo)
2. [The scheme the engine runs](#2-the-scheme-the-engine-runs)
3. [Design choices and the alternatives](#3-design-choices-and-the-alternatives)
4. [Fixed point](#4-fixed-point)
5. [The hardware](#5-the-hardware)
6. [The computer's side](#6-the-computers-side)
7. [Results](#7-results)
8. [Strengths and weaknesses](#8-strengths-and-weaknesses)
9. [Verification](#9-verification)
10. [Changing things](#10-changing-things)

---

## 1. The model and why it needs Monte Carlo

Rough Bergomi (Bayer, Friz and Gatheral 2016), on the forward F of an expiry:

    dF / F = sqrt(V_t) dW_t
    V_t    = xi0(t) exp(eta Y_t - eta^2/2 Var Y_t)
    Y_t    = int_0^t K(t - s) dZ_s,      K(tau) = sqrt(2H) tau^(H - 1/2),      Var Y_t = t^(2H)
    W      = rho Z + sqrt(1 - rho^2) Z_perp

Three parameters shape the smile (H, the roughness; eta, the vol-of-vol; rho,
the leverage), and the forward variance curve xi0(t) carries the level of
every expiry. For H < 1/2 the kernel is singular at 0, so the variance
reacts strongly to the most recent shocks. That gives the model its best-known
feature: the at-the-money skew grows like T^(H - 1/2) as the expiry shrinks.
Classical stochastic volatility models give a flat skew there (section 7.3).

Y is a fractional Brownian motion of the Riemann-Liouville type. It is not
Markov: its future depends on its whole past, not on a finite state. That
rules out the two methods the rest of this repository uses:

- **No PDE.** The Heston/Bates engine marches a two-dimensional PDE in
  (log-moneyness, variance). Rough Bergomi has no finite-dimensional state to
  write a PDE in. A Markovian lift (section 3.2) gives one with 10 or more
  dimensions, far beyond a grid.
- **No characteristic function.** Rough Heston has one (via a fractional
  Riccati equation); rough Bergomi does not.

So the engine is a Monte Carlo simulator. It returns, for every expiry of a
chain, the distribution of X = log2(F_T / F_0) in a form that prices every
strike exactly (section 3.6). Instead of X it can return a statistic of the
path: its maximum, minimum or average, or its return since an earlier
expiry. That prices barriers, touches, lookbacks, Asian and forward-start
options in the same way (section 3.8).

---

## 2. The scheme the engine runs

### Time grid

The expiries cut time into *segments* (up to 16). Each segment has its own
number of equal steps (at least P, the number of lanes; at most 1023, the
10-bit field of the segment's word; 1024 steps in all at most). `kernel.make_schedule` gives segment s
`ceil(per_expiry (T_s - T_{s-1}) / T_s)` steps, so every expiry is reached
with steps no longer than `T_s / per_expiry`. A chain of expiries a factor r
apart costs about `per_expiry (1 - 1/r)` steps per expiry. One solve prices
every expiry. The PDE engine works the same way.

### Y: hybrid near field, exponential far field

Cell i is (t_{i-1}, t_i], of length h, with three standard Gaussians:

    dZ_i = sqrt(h) xi1
    I_i  = int_cell K(t_i - s) dZ_s = c1 xi1 + c2 xi2                 exact, jointly with dZ_i
           c1 = sqrt(2H) h^H / (H + 1/2),   c2 = h^H sqrt(1 - 2H / (H + 1/2)^2)
    Y_i  = I_i + sum_l d_l G_l,             d_l = exp(-lam_l h)
    G_l <- d_l G_l + a_l xi1,               a_l = w_l (1 - exp(-lam_l h)) / (lam_l h) sqrt(h)

The most recent cell, where the kernel is singular, is simulated exactly (the
hybrid scheme of Bennedsen, Lunde and Pakkanen 2017 with kappa = 1). Older
cells use the kernel's cell average (also BLP's choice). That average is
computed through a sum of exponentials

    K(tau) ~ sum_l w_l exp(-lam_l tau),       tau in [shortest step, last expiry]

so the whole past is NF numbers G_l per path. a_l xi1 is the L2 projection of
the cell's contribution to factor l on dZ_i: factor by factor, the hybrid
scheme's cell average, on any grid. The fit (`kernel.soe_fit`) uses one node
at zero decay and NF - 1 rates spaced geometrically, with weights from
non-negative least squares on the relative error. It is computed on the host
for every H (milliseconds).

### Variance and forward, in log2 units

The engine carries `Yh = (eta / ln 2) Y` and `X = log2(F_t / F_0)`, so that
`V h = 2^(B_i + Yh)` with one word per step from the host:

    B_i = log2(xi0bar_i h_i / N_s) - (ln 2 / 2) Var(Yh at t_{i-1})

xi0bar_i is the forward variance curve averaged over cell i, so E[sum V h] is
the variance swap exactly. Var(Yh) is the variance of the scheme the engine
actually runs, computed on the host from the rounded coefficients it sends
(`kernel.scheme_variance`). E[V_t] = xi0(t) therefore holds for the engine's
own arithmetic, not only for the continuous model. Per step:

    e = 2^(L/2) = sqrt(V h / N),   q = 2^(L - CQ_s) = V h / (2 ln 2),     L = B_i + Yh
    g = (rho xi1 + rho' xi3 + rho beta_s (xi1^2 - 1)) / ln 2
    X <- X + e g - q

The term with beta_s is the leverage correction of section 3.4, and N_s
keeps the step's variance at exactly V h. The left-point (Ito) step is the
same with beta_s = 0, a host choice.

### Path statistics

Every path also keeps four numbers over a *window*. A window starts at
t = 0 and, if the host marks a segment, again at that segment's start
(section 3.8):

    at a window's first step     Xw, Mx, Mn <- X before the step,   S <- 0
    every step                   Mx <- max(Mx, X),  Mn <- min(Mn, X),  S <- S + 2^(X - Xw)

At the end of segment s the histogram receives the segment's choice of
X - Xw, Mx - Xw, Mn - Xw or the average 2^-ms S, and a flag: the window has
reached a barrier (Mx - Xw >= bu_s or Mn - Xw <= bd_s).

---

## 3. Design choices and the alternatives

### 3.1 Monte Carlo, and on an FPGA

| approach | for rough Bergomi | verdict |
|---|---|---|
| PDE | needs a Markovian state; the lift has 10+ dimensions | not possible on a grid |
| Fourier / characteristic function | none exists (rough Heston has one) | not possible |
| asymptotic expansions (small time, small vol-of-vol) | closed forms for the skew and curvature at short expiries | not prices for a whole chain; used here as a check (7.3) |
| **Monte Carlo** | any payoff, any expiry, any parameters | chosen |
| neural network trained on Monte Carlo prices (Horvath, Muguruza, Tomas 2019) | microseconds per smile after training | needs millions of Monte Carlo prices first, and is only as good as its training range |

What the FPGA buys for Monte Carlo is the same as for the PDE engine:
determinism (a solve's clock count depends on the schedule alone) and a
fixed, known cost. What it does not buy is raw speed (section 7.4).

### 3.2 How Y is simulated

| method | multiplies per path-step | state per path | fits a streaming datapath? |
|---|---|---|---|
| Cholesky factor of the joint law on the grid (exact) | O(n), up to 2n | the whole path, plus an n x 2n factor | no: the factor alone is 2 million words for n = 1024 |
| hybrid scheme, far field as a convolution (BLP 2017) | i at step i, n/2 on average | the whole history of dZ | at n = 128 about 4x the multiplies below, and M x n words of history per lane |
| hybrid scheme, far field by FFT | O(log n) amortised | the whole path, two passes | no: needs the path before it starts |
| Markovian lift of the whole kernel (Abi Jaber and El Euch 2019; Bayer and Breneis 2023) | ~2 per factor | the factors | yes, but the singularity at 0 needs many factors (20+ for 1e-3) |
| **exact near field + exponential far field (chosen)** | 2 per factor + 6 | NF + 2 words | yes: constant work and memory per step |

The chosen scheme keeps the hybrid scheme's exact last cell, which takes the
singularity, so the exponentials only have to fit a smooth function on
[h_min, T_max]. The cost of the approximation was measured with the same
Gaussians against the textbook convolution (`model/rb_float.py`,
`model/exp_schemes.py`). With 8 factors the two agree to < 0.001 vol pts, an
rms difference in ln F_T of 7e-6. With 4 factors it is 0.02 vol pts; with 2
or 3, up to 0.6. The fit's worst relative error (`model/exp_kernel.py`):

| factors | range 1e2 | range 1e3 | range 1e4 |
|---|---|---|---|
| 6 | 3e-3 | 1e-2 | 4e-2 |
| 8 | 3e-4 | 2e-3 | 1e-2 |
| 10 | 2e-4 | 3e-4 | 2e-3 |
| 12 | 2e-5 | 1e-4 | 3e-4 |

The prices are far less sensitive than these numbers suggest. The compensator
uses the scheme's own variance, so a fit error changes only the shape of the
kernel at long lags, not the level of V.

### 3.3 Segments ending on expiries

The alternatives were one uniform grid for the whole chain or a separate solve
per expiry. A uniform grid cannot put a 0.8-day and a 350-day expiry both on
grid points with enough steps for the first. Separate solves cost a solve per
expiry. Segments of equal steps that end on the expiries give one solve for
the chain, steps that grow with the expiry, and the expiries exactly on the
grid. The convolution form of the hybrid scheme needs a uniform grid;
the exponential form does not (G_l simply decays by exp(-lam_l h_s)).

### 3.4 The forward's time step: a leverage correction

This was the largest surprise of the project, and the one choice that is
not taken from the literature.

The textbook step is X += sqrt(V_{i-1}) dW - V_{i-1} h / 2. It holds the
variance at its value at the start of the cell. With a rough kernel the
variance reacts within the cell to the very shock that moves the price, and
the left-point step leaves that leverage out. Its skew then converges like
h^(2H) (Bayer, Fukasawa and Nakahara 2022 show that 2H is the general weak
rate), i.e. hardly at all for H ~ 0.1.

`model/exp_euler.py` simulates the variance process once on a fine grid
(2048 steps) and runs coarser schemes on the same Brownian paths, so that
differences between them are bias, not noise. For H = 0.07, eta = 1.9,
rho = -0.9 and three months, the left-point step is still 4.8 vol pts off at
+2 standard deviations with 32 steps, and 3.2 off with 64.

The correction: over the cell, int sqrt(V) dZ = sqrt(V_{i-1}) (dZ + (eta/2)
int J dZ + ...), where J is the new part of Y within the cell. The projection
of the iterated integral on xi1^2 - 1 is beta sqrt(h), with
beta = (eta/2) sqrt(2H) h^H / ((H + 1/2)(H + 3/2)), the same constant as the
short-time skew. Adding rho beta (xi1^2 - 1) puts the leverage inside each
cell back, to first order.

One detail matters. The first-order expansion of sqrt(V) leaves out the
second-order term that keeps E[V] fixed, so the plain correction adds
rho^2 beta^2 of variance per step. It then converges to a different limit,
about 0.4 vol pts high at the money even at 2048 steps. Dividing by
N = sqrt(1 + 2 rho^2 beta^2) keeps every step's variance at V h, and the
variants then converge to the same limit (at 2048 steps the textbook and
the corrected step agree to 0.06 to 0.13 vol pts).

Worst error over -2..+2 standard deviations, against the corrected step on
2048 steps (vol pts):

| case | steps | left-point (textbook) | leverage-corrected (engine) |
|---|---|---|---|
| H 0.07, eta 1.9, rho -0.9, 91 days | 32 | 4.8 | 1.2 |
| | 64 | 3.2 | 0.8 |
| H 0.1, eta 1.6, rho -0.7, 7 days | 32 | 1.8 | 0.7 |
| | 64 | 0.8 | 0.7 |
| H 0.1, eta 1.6, rho -0.3, 7 days | 32 | 0.4 | 0.3 |
| H 0.3, eta 1.2, rho -0.7, 91 days | 16 | 0.4 | 0.2 |

On a whole chain from a day to a year (`model/exp_schemes.py`), 32 steps per
expiry (172 steps in all) is within 0.9 vol pts of a schedule four times as
fine at every expiry. With the textbook step it was 1.75.

Also tried: the full projection, which also moves the perpendicular
component (beta (xi1 w - rho)). It over-corrects at practical step counts.
The cost in hardware is a second table at xi1's address (xi1^2 - 1) and one
18 x 18 multiply per lane. beta is a host word per segment, so the textbook
step remains available (`--lev 0`) and is tested.

This is a weakness as much as a choice. Even corrected, the scheme converges
slowly for H < 0.15, and prices at practical step counts carry a bias of a
few tenths of a vol point. A calibration absorbs it into slightly
scheme-dependent parameters, as it would for any discretisation.

### 3.5 Random numbers

Each lane has three Tausworthe generators (taus88, L'Ecuyer 1996), as in the
particle filter. A 32-bit word becomes a Gaussian by one table look-up: the
sign, the octave of the tail (leading zeros) and a cell (six bits) select the
conditional mean of |Z|. The table is deeper than the filter's: 24 octaves
instead of 16, tails to P = 2^-24, |Z| = 5.85.

The reason is E[exp(c Z)]. V is an exponential of a Gaussian, and the 16-octave
table biases E[V] by -1e-3 at c = 2 and -2.6e-2 at c = 3. The 24-octave table
gives -1.8e-5 at c = 2 (`rb_fixed.py` self-check). Antithetic pairs reuse a
slot's draws, negated, in the next slot. That halves the generator rate and
cuts the variance of prices 2 to 4 times (`host/selftest_rb.py`).

Alternatives considered:

- **Box-Muller, or the inverse CDF with interpolation.** Exact tails, but
  logarithms, square roots and sines, or a multiply per Gaussian. DSPs are
  this design's limit (5.4).
- **Counter-based generators (Philox, Threefry).** They would make the
  bit-accurate model trivial to vectorise, but cost multipliers or many
  ALMs per Gaussian.
- **Quasi-Monte Carlo (Sobol with a Brownian bridge).** Would help most, but
  it does not stream: it needs the whole path's dimensions at once, and the
  scrambling for error estimates needs extra randomisation.

The Python model reproduces the hardware generators exactly. It does this
fast because each Tausworthe component is linear over GF(2): 8192 consecutive
outputs of any number of generators are 32 vectorised XORs of tabulated
columns per component (`rb_fixed.Taus88Bank`), bit-identical to the scalar
generator. The tables are built by doubling: rows m to 2m-1 are A^m applied
to rows 0 to m-1. This takes a few thousand numpy operations instead of
786 432 calls of the scalar step (section 9, "an interpreter error").

### 3.6 Output: histograms with exact edges

Each path's X at a segment end goes into one of 256 bins of width 2^-sh
(log2 units). The host picks the width and the origin per expiry. A bin keeps
the number of paths and the sum of f = 2^X. After the last path every
histogram becomes running sums, and for every edge k_j

    put(k_j)  = (cnt[j-1] - 2^-k_j S[j-1]) / N
    call(k_j) = (2^-k_j (S_tot - S[j-1]) - (N - cnt[j-1])) / N

This is exact: the average payoff of the simulated paths, with no binning
error, for every strike and expiry in one solve (checked to 1e-16,
`host/selftest_rb.py`). For a strike between two edges the host interpolates
the implied vol. Bins are about 1/16 standard deviation wide, and the
interpolation differs from direct Monte Carlo on the same paths by at most
0.06 standard errors of that Monte Carlo price.

| alternative | cost | why not |
|---|---|---|
| a payoff accumulator per strike | P x (number of strikes) multiply-adds per path at each expiry | 256 quotes would need 256 accumulators per lane |
| stream every path's X to the host | 4 bytes per path and expiry over a 1 Mbaud link | 2^16 paths x 12 expiries = 3 MB, 30 s per solve |
| conditional Monte Carlo (Romano-Touzi, "turbocharging", McCrickerd and Pakkanen 2018) | a Black-Scholes price per path and strike | lower variance (the Z_perp part is integrated out), but needs Phi and exp per path and strike in hardware |

The histogram needs one read-modify-write per path. Its weakness is that one
unit serves P lanes: an emission (P x M paths) takes P x M clocks, so every
segment needs at least P steps. The host's schedules respect that. A segment
that does not raises the overrun flag (tested); it never yields a silent
error.

### 3.7 Determinism and the absence of stalls

Every lane handles one path-step per clock. M = 32 paths take turns, each
with its state in a small RAM, so a path comes round again after M clocks,
longer than the 10-clock pipeline. Nothing waits for anything, and the clock
count of a solve is a formula in the schedule (5.5). The host predicts it,
and the CYCLES register is compared with it in every test. The same
principle as the PDE engine.

### 3.8 Path-dependent payoffs

A histogram prices every strike of a payoff that depends on one number per
path. A path-dependent payoff depends on more: the path's maximum, its
minimum, its average, or its return since an earlier date. So each path
keeps a few more numbers (section 2, "Path statistics"), and for each
expiry the host chooses which one the histogram receives:

| key | the statistic R, as a ratio to F_w (the forward at the window's start) | priced at every strike and level |
|---|---|---|
| 0: X - Xw | F_T / F_w: the forward, or with a window the forward-start return | calls, puts, digitals; forward-start options and the forward smile |
| 1: Mx - Xw | the largest value on the window's dates | one-touches up, lookback calls, the floating-strike lookback put E[max] - 1 |
| 2: Mn - Xw | the smallest | one-touches down, lookback puts, the floating-strike lookback call 1 - E[min] |
| 3: 2^-ms S | the arithmetic average over the window's steps | Asian (average-price) calls and puts |

A path whose window reached the segment's up or down barrier is knocked
out. Knocked paths go to a second histogram per expiry (histogram nseg + s,
MODE bit 1, at most 8 expiries) or are left out. The histogram unit is the
European one, so every price is again exact for the simulated paths at
every edge. That holds separately for the surviving paths (knock-out
options) and the knocked ones (knock-in). Both together are the vanilla,
a check that comes with every solve. Barrier levels are exact to 2^-26 in
log2 units.

One solve gives one statistic and one pair of barriers per expiry, at every
strike. A menu of products takes a few solves with the same seed. Common
random numbers make them consistent: the paths are the same in every one.
`host/exotics_rb.py` makes seven solves per model.

| approach | for path-dependent payoffs | verdict |
|---|---|---|
| an accumulator per product (sum of payoffs) | any payoff, but one strike and one barrier per accumulator, in every lane | the problem of 256 quotes again (3.6) |
| stream every path's statistics to the host | any payoff on the host | 4 bytes per path, expiry and statistic over a 1 Mbaud link: seconds per solve |
| a two-dimensional histogram, (X_T, max) per expiry | knock-outs at every barrier and every strike in one solve | 256 x 256 entries per expiry: 64 times the RAM |
| continuous monitoring by the Brownian bridge | the crossing probability exp(-2 (b - x)(b - x') / (V h)) per step and path | an exponential, a uniform and a multiply per path-step: DSP blocks, the design's limit |
| Longstaff-Schwartz (American and Bermudan exercise) | continuation values regressed on the paths' states, backwards in time | every path's state at every date on the host, and a second pass: not a streaming datapath; not done |
| **one statistic per expiry, a barrier pair per expiry, the knocked paths in a second histogram (chosen)** | every strike and level exactly, monitoring on the grid | adds, compares, shifts and one more 2^x table per lane; no multiplier |

The choices in more detail:

- **Extremes, not a knock-out flag.** The knock-out is decided at the
  expiry, from Mx and Mn, not during the path. Each expiry is then a barrier
  product of its own, with a constant barrier from its window's start to it,
  and the same state also gives the maxima and minima. A flag set during the
  path would make the barrier a function of time, shared by every later
  expiry.
- **Windows.** A forward-start option pays on F_T / F_{T_{s-1}}, and its
  strike and barriers are set relative to F_{T_{s-1}}. So all four statistics
  are relative to the window's start, which is t = 0 when the host restarts
  no window. A window restarts at a segment's start, so a forward-start date
  must be an expiry of the schedule. Any date can be made one.
- **Discrete monitoring, on the grid.** A window's dates are its start and
  every step's end, and its fixings every step's end. The schedule is
  therefore also the product's calendar. A daily fixing is a segment with one
  step per day. A continuously monitored barrier is close to a discrete one
  moved away by exp(0.5826 sigma sqrt(h)) (Broadie, Glasserman and Kou 1997).
  `model/exp_paths.py` checks that shift on a one-touch (7.6).
- **The average without a division.** The lanes add f = 2^(X - Xw) at every
  step, with the same table and shift as the histogram unit's f (a third
  2^x table per lane). The key is 2^-ms S in linear units. The host chooses
  ms = ceil(log2 n), so that the key lies between A/2 and A, and turns an
  edge e into the strike e 2^ms / n. The bins are linear in the average, and
  f is the key itself. A division by n would cost a multiplier and the
  exactness of the edges.
- **2^0 = 1 exactly.** The 2^x table holds each cell's midpoint: 1 + 1.7e-4
  for the first cell. For a continuous X that error averages out (to 5e-9).
  The running maximum, however, is exactly 0 on every path that never rose
  above its window's start, 5 to 15 % of the paths. There the error would be a
  bias, so the f unit returns exactly 1 at 0. This was found when a call on
  the minimum at strike 1, worth 0, priced at 4e-5.
- **Strikes between edges.** The host takes the bin's paths as a linear
  density with the bin's count and mean. That keeps both edge prices exact.
  Against direct Monte Carlo on the same paths, the result is within
  0.16 standard errors for calls and puts and within 0.34 for digitals
  (`host/selftest_rb.py`). The worst put is just above a barrier, where the
  density rises from nothing. A digital's payoff jumps inside the bin, where
  the paths form a staircase the histogram cannot see. That costs about
  sqrt(bin share / p(1 - p)) standard errors, whatever the number of paths.
  At an edge there is none, and a barrier level is exact.

Not done:
- **American and Bermudan exercise** (the table above).
- **Payoffs that combine several dates of one path**, such as a cliquet
  with a global cap. The histograms keep one statistic per expiry, so they
  give the joint law of no two. A cliquet without a global cap is a sum of
  forward-start options, and those are priced.

---

## 4. Fixed point

`model/rb_fixed.py` is the single source of every binary point;
`model/gen_rtl.py` writes them into `rtl/gen/rb_defs.vh`. A w-bit word with F
fraction bits stands for n / 2^F. Every narrowing rounds half up, and every
value that can overflow saturates and raises a status flag.

| quantity | word | why |
|---|---|---|
| xi (Gaussian) | 16 bits, Q3.12 | table values, max 5.85 |
| c1, c2, a_l (eta/ln2 included) | 27 bits, Q4.23 | small a_l (5e-4) still have 2e-4 relative precision |
| d_l | 27 bits, Q1.25 | 1000 steps of decay drift by 3e-5 at most |
| G_l | 27 bits, Q6.21 | a 27 x 27 multiplier operand |
| Yh | 30 bits, Q9.21 | an adder only |
| B, L = B + Yh | 28 / 31 bits, Q.21 | L clamped to [-64, 5] (V h <= 32) |
| r1, r3 (rho/ln2, rho'/ln2), m_s (rho beta/ln2) | 18 bits, Q2.16 | 18 x 18 multiplies |
| xi1^2 - 1 | 18 bits, Q6.11 | from its own table |
| g | 27 bits, Q7.19 | |
| X = log2(F/F_0) | 36 bits, Q6.30 | drift terms down to 1e-8 per step |
| 2^x | 2048-entry mantissa table (18 bits) + shift | as the particle filter |
| f = 2^X (histogram) | 32 bits, Q8.24 | saturates above F = 256 F_0 (flagged); exactly 1 at X = 0 (3.8) |
| bin counts / sums of f | 32 / 56 bits | 2^24 paths per bin |
| Xw, Mx, Mn | 36 bits, Q6.30 (as X) | values X took |
| D = X - Xw, Mx - Xw, Mn - Xw | 36 bits, saturated (status bit 5 when a key) | differences of two values in [-32, 32) |
| S = sum of 2^D | 42 bits unsigned, units 2^-24 | 1024 fixings below 2^8 cannot overflow it |
| the Asian key 2^-ms S | 36 bits, Q6.30, linear | saturated at 32 (bit 5); its f is the key in Q8.24 |
| barriers bu, bd | 32 bits, Q6.26 (as x0) | relative to the window's start |

Error budget: the integer model against float64 with the same Gaussians
differs by 1e-5 rms in ln F_T per path (2e-4 at worst). It is dominated by
the 2048-entry 2^x table and is random and unbiased (the table's bias is
5e-9), so prices are unaffected. The compensator is computed from the rounded
words, so the rounding of the coefficients does not move E[V].

The path statistics have the same budget (`model/exp_paths.py`, 7.6). The
keys of the maximum and minimum differ from float64 by 3e-6 to 1.1e-5 rms
in ln R, the forward-start return by up to 1.4e-5, the Asian average by
2.4e-5 to 3.1e-5. The average adds one table value per fixing. Valued
through the 2^x table, as the histogram values them, the extremes and
returns are off by 9e-5 rms, with a mean below 4e-6. Not one knock-out
decision differed from float64.

---

## 5. The hardware

### 5.1 A lane (`rtl/rb_lane.v`)

    c0  three taus88 words -> table addresses; state read (slot m)
    c1  state, or zero on a batch's first step; L = B + Yh, clamped; table reads
    c2  xi1, xi2, xi3, xi1^2 - 1 (odd slots: the previous slot's, negated); 2^x addresses;
        every multiply starts: r1 xi1 + r3 xi3 + m (xi1^2 - 1), c1 xi1, c2 xi2, d_l G_l, a_l xi1
    c3  q in X units
    c5  products: g, near field, H_l, injections
    c6  e g starts; G_l <- H_l + a_l xi1; partial sums of Yh
    c7  Yh
    c9  X <- X + e g - q; the path statistics' RAM read (slot m)
    c10 state written back; the window starts (Xw, Mx, Mn <- X before the step, S <- 0) or
        carries on; Mx, Mn updated; D = X - Xw; the address of 2^D
    c11 f = 2^D, S <- S + f; Mx - Xw, Mn - Xw
    c12 path statistics written back; the segment's key and its knock-out
    c13 on a segment's last step, {knocked, key} to the expiry buffer

Multipliers per lane: 2 NF (decay 27 x 27, injection 27 x 16) + 2 (near field)
+ 1 (e g) + 3 small ones. Quartus maps that to 2 NF + 5 DSP blocks: 21 for
NF = 8. The segment coefficients must hold still while a segment's
path-steps pass c2. The sequencer changes them two clocks after a segment's
last issue and issues again one clock later: 3 clocks per segment.

The path statistics (151 bits per slot: Xw, Mx, Mn, S and a flag for a
saturated fixing) have a RAM of their own. It is read at c9 and written at
c12, so a slot's next read comes M - 3 clocks after its write. The state
RAM is read at c0 and written at c10. Neither changed the forward's
pipeline. The segment's path words (key, barriers, ms) are needed only at
c12, eleven clocks after the coefficients. The engine delays them once,
for all lanes, by 13 clocks, so that every path-step meets its own
segment's words there.

### 5.2 The histogram unit (`rtl/rb_acc.v`)

One RAM of 16 x 256 entries {count, sum of f} and three passes: clear, then
accumulate (once per segment end), then prefix. Accumulation is a 4-stage
read-modify-write, one path per clock. A lane's paths arrive in a run and
often hit the same bin, so the previous path's result is forwarded when the
bins are equal. That is the only conflict, because the RAM read in stage 2
sees every write before the previous clock edge.

A path arrives as {knocked, key}. A knocked path goes to histogram
nseg + s (with MODE bit 1) or is not written at all, and then it is not
forwarded either. For the Asian key, f is the key itself (Q6.30 to Q8.24)
instead of 2^key. Clear and prefix cover nslot histograms: nseg, or 2 nseg
with knocked-path histograms.

### 5.3 The engine (`rtl/rb_engine.v`) and the top level

The engine has its registers, the segment words (one 16-word RAM per word
type, all read at once), the step words (1024 x 32), the lanes, the histogram
unit and the sequencer. The top level (`rtl/rb_top.v`) is the Heston
design's UART and command interpreter, unchanged, in front of the engine. The
host's link layer therefore works unchanged too. The register map is at the
top of `rb_engine.v` and `rb_top.v`.

The path statistics added three words per segment and one mode bit:
- word 6: {ms, down, up, window, key};
- words 7 and 8: the barriers;
- MODE bit 1: the knocked-path histograms;
- STATUS bit 5: an emitted key saturated.

The build's identification changed from "RBG1" to "RBG2" (0x52424732).
The first build would accept the new words and ignore them, so the host
refuses it rather than return European histograms as if they were path
statistics.

### 5.4 Resources

Quartus Prime Lite 24.1, 5CGXFC5C6F27C7, P = 6 lanes, NF = 8 factors, M = 32.
The compile takes 9 minutes with one fitter processor, as the Bates build is
set up, and ends with no critical warnings. No DSP block uses the dedicated
input chain that Quartus built wrongly in the Bates build
(`quartus/README.txt`). The check command there prints 0 for this fit.

| | used | device | the first build (European payoffs only) |
|---|---|---|---|
| ALMs | 15 859 (55 %) | 29 080 | 12 526 (43 %) |
| M10K blocks | 316 (71 %) | 446 | 264 (59 %) |
| DSP blocks | 126 (84 %) | 150 | 126 (84 %) |
| registers | 18 207 | | 13 688 |
| worst setup slack at 50 MHz | 5.24 ns (slow, 0 C): about 68 MHz at most; hold met | | 5.57 ns |

The path statistics (3.8) cost 3 300 ALMs and 52 M10K blocks, mostly each
lane's statistics RAM and its third 2^x table, and no DSP block.

DSPs are the limit. Two ways to more lanes, neither done:

- Give the injection coefficients an 18-bit mantissa and a per-factor shift.
  Quartus would then pack two injections per DSP block (as it does with
  the 18 x 18 products), for about 8 lanes.
- Fewer factors. 6 factors cost 0.001 vol pts (3.2) and free 4 blocks per
  lane: 7 lanes.

### 5.5 Clock cycles

    cycles = 2 * nslot * 256 + nbatch * sum over segments (3 + nsteps * M) + (P - 1) M + 26

This is the clear and prefix passes over nslot histograms (nseg, or 2 nseg
with knocked-path histograms), the segments of every batch, and the drain
of the last emission. It is checked against the RTL's CYCLES register in
every test. The path statistics put the key into the expiry buffer at c13
instead of c10, which made the drain 3 clocks longer (23 before).

---

## 6. The computer's side

`host/rbfpga/` reuses `host/hestonfpga/link.py` (the serial protocol, the
transports, getting back in step) unchanged and adds:

- **`simdev`.** The build's address map executed by the bit-accurate model,
  so everything runs without a board, and the serial-pin test compares the
  RTL against it.
- **`client`.** A solve sends:
  - the words, start, wait, status and cycles;
  - exactly the histogram entries the quotes need (two per quote);
  - the engine's ID and the link's overflow flag, as a check.

  That is one USB round trip, or more for a chain whose reads do not fit the
  board's receive FIFO (6.1). Then edge prices, implied vols and
  interpolation. `plan_hist` chooses each expiry's bins to cover the bulk of
  the paths and every quote.
- **`chain`.** Deribit chains to quotes: saved snapshots, or live
  (`fetch_deribit`: one public HTTPS request, the PDE host's request, and
  its snapshot format, so either host reads what the other saved). It is a
  numpy-only port of the PDE host's selection: out of the money, re-checked
  against their own implied vol, moved to a common time. One difference: a
  chain with more than 256 quotes is thinned evenly over each expiry's
  strikes. The PDE host cuts its sorted list instead, which on the full live
  chain of 9 October dropped the 259- and 350-day expiries whole and half
  of the 168-day one. The partial saved chains never reach the limit, so
  both hosts select the same quotes from them.
- **`calib`.** Fits H, eta, rho and one forward variance level per expiry by
  bounded Levenberg-Marquardt, written out (no scipy), with a trust radius
  (see below).

Every solve of a fit uses the same seed, schedule and bin edges (common random
numbers). The Monte Carlo prices are then a smooth function of the parameters,
and finite differences measure the parameters, not noise.

The trust radius limits a step to 0.1 of each parameter's box width at first.
Without it, the first Gauss-Newton step from a poor start landed at
H = 0.01, eta = 0.1 and the fit stayed in that basin; the self-test that
recovers known parameters found this.

A parameter on a face of its box is held there while the gradient pushes it
outwards. The step is solved for the other parameters alone. The first
version clipped the full step instead, so the other parameters kept their
share of a move H could not make. That step failed, the damping grew, and
the fit crawled along the face. The BTC fits put H on its floor, so this
mattered. The seeds study on the board (7.5) found it: most fits used
their whole budget of 200 solves. With H held, the same 262 144-path fit of
the live chain converged in 99 solves (rms 1.23 against 1.26).

That common random numbers make the objective smooth does not make it
seed-independent. Each seed is a different smooth function, and with too
few paths their minima lie far apart (7.5).

`host/price_rb.py` loads a chain, fits, and prints the error by expiry and how
many quotes land inside their bid-ask spread. `host/board_check_rb.py`
compares the board with the simulator (section 9).

Path-dependent payoffs (3.8) have a solve of their own.
`client.solve_paths(sch, params, npaths, [PathSpec(...)] per expiry, ki)`
writes the path words and reads back every histogram, the knocked paths'
too, in one transfer: one read command per histogram, 5 bytes each in the
receive FIFO. A `PathSolve` then prices from them, per expiry and for
"out" (surviving), "in" (knocked) or "all" paths:
- calls and puts: `call`, `put`;
- digitals and one-touches: `prob_above`, `prob_below`;
- the share of surviving paths, which is a double no-touch: `fraction`;
- the statistic's mean, which gives the floating-strike lookbacks: `mean`.

`rb_fixed.path_hist_range` sets the bins for each statistic:
- the extremes put 0 on an edge, because their atom is there;
- the Asian average is binned linearly, around 1 with the window's spread.

`host/exotics_rb.py` fits a chain, or takes H, eta and rho, and prices a
menu at chosen expiries. It does so under rough Bergomi and under
Black-Scholes at the market's at-the-money vols, which is the engine with
eta = 0 and the forward variance bootstrapped from those vols. The
standard errors come from repeating everything with several seeds (7.6).

### 6.1 The link has no flow control

The board's UART has no handshake, and the command interpreter
(`rtl/top/bus_bridge.v`, the Heston design's) reads no command while a wait
runs or while it sends a reply. Bytes that arrive meanwhile wait in a
512-byte FIFO (`rtl/rb_top.v`), and bytes that do not fit are lost. A read
command is 5 bytes and its reply at least 12, so commands arrive faster than
the interpreter gets through them. Every command a transfer sends behind its
first wait or read can therefore be in the FIFO at once.
`host/hestonfpga/link.py` states the rule for its own batches: at most 15
bytes behind a wait.

The first client sent all of a solve's histogram reads behind the wait.
That was 275 bytes for the short-dated chain and 230 for the 4 October chain,
both within the limit. A chain of about 100 quotes, however, puts more than
512 bytes there. This was found while preparing the first board run, before
the board ever saw such a chain. Then it was confirmed twice:

- **In the RTL at its serial pins.** `tb/run_rb_top.py --queue 100000`
  sends a 144-quote solve's 810 bytes of reads in one transfer, and the
  reply bytes go wrong from byte 3 791.
- **On the board.** The same kind of solve with 975 bytes behind the wait
  set the overflow flag. The reply still had the expected number of bytes,
  out of step, so the client returned garbage prices without an error.

Two changes followed:

- **At most `client.QUEUE` = 320 bytes per transfer.** The client puts no
  more than that behind a wait or read and sends the remaining reads in
  further transfers. A solve of the saved chains is still one round trip;
  192 quotes take four. `client.queued_bytes` measures it from the bytes
  sent.
- **A check at the end of every solve.** Each solve ends by reading the
  engine's constant ID (0x52425247) and the overflow flag (0xC003 bit 0). A
  reply out of step cannot return the ID in its place, so the client raises
  an error rather than return prices. On the board the 975-byte transfer now
  fails with "the device's replies are out of step".

The flag stays set until CPU_RESET (or reprogramming). If it is already set
when a client starts, only the ID check can catch a new overflow.

Over Wi-Fi (`--port tcp:HOST`, the ESP-01S on JP9 with SW0 up,
`esp01s/README.md`) the same rule holds: the module writes the client's
bytes to the FPGA at the same 1 Mbaud, with no flow control towards it.
The other way the module can pause the FPGA (`rb_top`'s `tx_hold`,
`rtl/top/esp_link.v`) when Wi-Fi stalls. Each new client starts with the
engine reset, which also clears the overflow flag.

---

## 7. Results

### 7.1 Scheme accuracy

- **Against the textbook hybrid scheme, same Gaussians.** Exponential far
  field, 8 factors: < 0.001 vol pts.
- **Against the exact variance process** (Cholesky, 4 x 40 000 paths,
  48 steps, 6 months): 0.01 vol pts.
- **Fixed point against float64, same Gaussians:** 1e-5 rms in ln F_T.
- **Martingale and variance swap.** E[F_T / F_0] = 1 within Monte Carlo error
  at every expiry. With eta = 0 the engine is Black-Scholes on the integrated
  curve (`model/rb_float.py`).
- **Time step:** section 3.4.

### 7.2 Calibration to BTC options

16 384 paths per solve and 32 steps per expiry throughout. For the two
partial chains saved in `host/data/`, the fits were first made on the
simulator; the board gives the same fits to the last bit (section 9). Their
Heston and Bates numbers are from the top-level README (the PDE engine, the
same quotes). The full live chain of 9 October was fitted on the board,
with all three models.

**6 October, short-dated** (55 quotes, 6 expiries from 0.8 to 17 days,
median half-spread 0.86 vol pts). Schedule 105 steps:

| | parameters | rms / worst, vol pts | inside the bid-ask spread |
|---|---|---|---|
| Heston | 5 | 1.86 / 5.24 | 26 of 58 options |
| Bates | 8 | 0.76 / 2.05 | 44 of 58 options |
| **rough Bergomi**, 16 384 paths | 3 + 6 curve levels | **0.81 / 2.30** | 40 of 55 quotes |
| **rough Bergomi**, 262 144 paths (board) | 3 + 6 curve levels | **0.83 / 2.41** | 39 of 55 quotes |

| rms by expiry, vol pts | 0.8 d | 1.8 d | 2.8 d | 3.8 d | 9.8 d | 16.8 d |
|---|---|---|---|---|---|---|
| Heston | 3.05 | 1.61 | 1.70 | 0.72 | 0.94 | 1.19 |
| Bates | 1.02 | 0.64 | 0.87 | 0.40 | 0.20 | 0.98 |
| rough Bergomi, 16 384 paths | 0.79 | 1.04 | 0.81 | 0.57 | 0.56 | 0.77 |
| rough Bergomi, 262 144 paths | 0.96 | 1.00 | 0.77 | 0.52 | 0.63 | 0.72 |

The 16 384-path fit is H = 0.01 (the floor of the search box), eta = 2.52,
rho = +0.01, with forward vols from 31 to 37 %. Refitting with two other
seeds gives rms 0.79 and 0.83, eta 2.54 and 2.55, and rho -0.06 and -0.09.
With 262 144 paths the fit is eta 2.55, rho -0.04, so this chain's fit is
stable at the smaller path count too (it has few, short expiries; compare
7.5). With rho ~ 0 the leverage correction (3.4) has nothing to correct, and
the textbook step gives the same fit (`--lev 0`: rms 0.81).

Rough Bergomi matches Bates at the shortest expiry, where Heston fails, and
does a little worse in the middle. With rho ~ 0 the short end's curvature
must come from eta and H alone. H at its floor says the model buys that
curvature with extreme roughness, where Bates uses jumps, so a rough
volatility model with jumps would be the natural next step.

**4 October, out to six months** (44 quotes, 8 expiries from 2 to 173 days,
median half-spread 0.47 vol pts). Schedule 136 steps:

| | rms / worst, vol pts |
|---|---|
| Heston | 1.55 / 5.22 |
| Bates (at the PDE engine's limit on the jumps' drift) | 0.93 / 4.18 |
| rough Bergomi, 16 384 paths | 1.44 / 4.69 |
| **rough Bergomi, 262 144 paths (board)** | **1.13 / 2.82** |

Here the path count matters:
- **16 384 paths:** the fit stops at H = 0.077, eta = 2.28, rho = -0.13, a
  little better than Heston.
- **262 144 paths:** it reaches H = 0.01, eta = 2.43, rho = -0.39 and rms
  1.13, between Heston and Bates.

That is the seed-dependent basin of 7.5 again. The larger fit's optimum
raises the saturation flag: a few path-steps at the edge of the datapath,
which do not change prices (7.5). One forward variance level per expiry
lets the curve wiggle (27 to 44 %) rather than explain the term structure.
A parametric curve would be the next thing to try.

**9 October, the full live chain** (`data/deribit_btc_options_2026-10-09.csv`).
`price_rb.py --live BTC` fetched 960 options at 06:59 UTC. The fit used 255
out-of-the-money quotes in 11 expiries from 1 to 350 days (at most 27 per
expiry, thinned evenly; median half-spread 0.47 vol pts) and a schedule of
175 steps. With 262 144 paths per solve it took 99 solves, 26 s on the
board. That many paths are needed here; with 16 384 the fitted H depends on
the seed (7.5).

Heston and Bates were fitted by the PDE host (`host/calibrate.py --model
both`) on the Bates build of the same board. They used the same 255 quotes
(`data/deribit_btc_options_2026-10-09_255.csv`), because that host would
otherwise cut the longest expiries (section 6).

| | parameters | rms / worst, vol pts | inside the spread | solves, time |
|---|---|---|---|---|
| Heston | 5 | 2.06 / 7.68 | | 66, 4.0 s |
| Bates (sigma at its bound) | 8 | 1.62 / 6.10 | | 211, 59.6 s |
| **rough Bergomi** (H at its floor) | 3 + 11 curve levels | **1.23 / 8.19** | 76 of 255 | 99, 26 s |

| rms by expiry, vol pts | 1 d | 2 d | 3 d | 7 d | 14 d | 21 d | 49 d | 77 d | 168 d | 259 d | 350 d |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Heston | 4.90 | 2.69 | 2.41 | 1.64 | 1.29 | 1.83 | 1.82 | 2.15 | 1.02 | 0.96 | 1.06 |
| Bates | 3.64 | 2.14 | 2.24 | 1.44 | 0.67 | 1.15 | 1.68 | 1.56 | 0.54 | 0.84 | 1.17 |
| rough Bergomi | 1.59 | 1.24 | 1.06 | 0.79 | 0.84 | 1.13 | 1.13 | 2.43 | 0.95 | 0.68 | 0.58 |

The fit is H = 0.01 (the floor of the search), eta = 2.36, rho = -0.45. Rough
Bergomi is best at 8 of the 11 expiries, by the widest margin at the short
end: 1.6 vol pts at one day against 3.6 for Bates and 4.9 for Heston. Bates
is better at 14, 77 and 168 days.

The worst quotes are all at 77 days (25 December, the quarterly expiry).
There the market's smile is steeper on the downside and flatter on the
upside than the model's:
- the 35 000 put (k = -0.87): market 80.8 %, model 72.6 %;
- the 170 000 call (k = +0.71): market 57.3 %, model 61.4 %.

One rho and one eta for all expiries cannot give that expiry its own skew;
Heston and Bates miss the same quotes, by less.

The comparison favours rough Bergomi in one respect. Its forward variance
curve has a level per expiry, 14 parameters against Bates' 8, and on a
chain with 11 expiries that curve absorbs much of the term structure that
Heston and Bates must explain with kappa and theta. Rough Bergomi's numbers
also carry Monte Carlo error: about +-0.03 in the rms over seeds at this
path count (7.5). The PDE engine's do not.

### 7.3 The signature of rough volatility

`model/exp_skew.py` uses the bit-accurate engine, seven expiries in one
solve, and the skew from the edges at +-0.2 standard deviations:

98 304 paths, 139 steps; skew d sigma / dk:

| H, eta, rho | | 1 d | 3 d | 7 d | 14 d | 30 d | 60 d | 120 d | slope, 1 to 14 d |
|---|---|---|---|---|---|---|---|---|---|
| 0.10, 0.4, -0.7 | engine | -0.721 | -0.454 | -0.334 | -0.251 | -0.183 | -0.139 | -0.102 | -0.397 |
| | first order | -0.691 | -0.445 | -0.317 | -0.240 | -0.177 | -0.134 | -0.102 | -0.400 |
| 0.05, 0.4, -0.7 | engine | -0.782 | -0.463 | -0.331 | -0.238 | -0.163 | -0.122 | -0.086 | -0.446 |
| | first order | -0.739 | -0.451 | -0.308 | -0.225 | -0.160 | -0.117 | -0.086 | -0.450 |
| 0.30, 0.4, -0.7 | engine | -0.245 | -0.196 | -0.167 | -0.145 | -0.127 | -0.108 | -0.092 | -0.197 |
| | first order | -0.245 | -0.197 | -0.166 | -0.145 | -0.124 | -0.108 | -0.094 | -0.200 |
| 0.10, 1.9, -0.9 | engine | -4.372 | -2.740 | -1.904 | -1.418 | -1.017 | -0.745 | -0.554 | -0.427 |
| | first order | -4.218 | -2.718 | -1.937 | -1.468 | -1.082 | -0.820 | -0.622 | -0.400 |

The skew follows the first-order formula (Bergomi-Guyon) and its T^(H - 1/2)
power law. The slope over a day to two weeks is within about 0.03 of H - 1/2,
also at eta = 1.9, where the formula is only the short-time limit.

### 7.4 Speed, honestly

At 50 MHz with 6 lanes the engine does 3e8 path-steps per second. Measured
on the board (`host/board_check_rb.py`), for the short BTC chain (6 expiries,
105 steps, 16 384 paths):

| | time |
|---|---|
| one solve in the engine (293 766 clocks, as predicted) | 5.9 ms |
| the same solve there and back | 35 ms (median) |
| one register read there and back (the USB bridge's latency) | 1.0 ms |
| the whole fit, 71 solves (0.42 s of it in the engine) | 3.1 s; 16 s on the simulator |
| the 4 October chain's fit, 109 solves | 4.8 s; 32 s on the simulator |

The link takes most of each solve. It moves about 1.4 KB out (words) and
1.7 KB back (histogram entries) at 1 Mbaud: 29 of the 35 ms. A faster
calibration would have to change the link, not the engine. Options:
- send only the words that changed since the last solve (a step in one
  forward variance level, which is most of a Jacobian's columns, changes
  only the step words);
- read fewer words per entry;
- raise the baud rate (the FT232R goes to 3 Mbaud).

The engine itself is about what one well-vectorised CPU core does with the
same scheme, and far below a GPU. What the FPGA adds is a clock count that is
known in advance and a datapath that is checked bit for bit, not throughput.

With 16 times the paths (262 144), a solve of the full live chain (255
quotes, 175 steps) takes 154 ms in the engine and about 0.26 s there and
back. A whole fit takes 15 to 26 s on the board. On the simulator, each
solve takes about 6 s, so the same fit takes 6 to 10 minutes.

A path solve (3.8) reads back whole histograms, 4 KB each, so there the
link matters even more. The board check's path solve has 8 expiries and
their knocked paths, 16 histograms: 4.4 ms in the engine, 0.68 s there and
back. The exotics of 7.6 took 56 solves of 262 144 paths in 17.6 s, of
which 4.7 s were in the engine; the link carried about 1.2 MB back. Reading
only the bins a menu needs, as `client.solve` does for quotes, would cut
that.

### 7.5 The Monte Carlo error of a fit, measured on the board

`host/mc_spread_rb.py` fits one chain with several seeds at several path
counts; the board makes this affordable. On the live chain of 9 October,
with 8 seeds per path count (± is the standard deviation over the seeds):

| paths per solve | H | eta | rho | rms, vol pts | solves, time per fit |
|---|---|---|---|---|---|
| 16 384 | 0.023 ± 0.020 | 2.33 ± 0.12 | -0.34 ± 0.10 | 1.27 ± 0.14 | 95, 11 s |
| 65 536 | 0.013 ± 0.006 | 2.36 ± 0.04 | -0.41 ± 0.08 | 1.23 ± 0.09 | 69, 10 s |
| 262 144 | 0.012 ± 0.005 | 2.369 ± 0.017 | -0.44 ± 0.06 | 1.225 ± 0.032 | 57, 15 s |

At 262 144 paths, seven of the eight fits agree closely: H at its floor,
eta 2.37 ± 0.01, rho -0.46 ± 0.01. The eighth stops in a second, worse
basin (H 0.024, rho -0.30, rms 1.29). At 16 384 paths the seed decides the
basin: the fitted H ranges from the floor to 0.063. The eta scatter shrinks
as 1/sqrt(paths) predicts (2.7 and 2.6 for each fourfold increase, against
2). The scatter in H is cut off by the floor, and the scatter in rho is
dominated by the second basin.

The noise of single prices, at one fixed parameter point and 8 seeds,
behaves as expected (`client.solve`, median over the 255 quotes):

| point | 16 384 paths | 262 144 paths |
|---|---|---|
| H 0.063, eta 2.07 | 0.41 vol pts; rms over seeds 1.53 ± 0.05 | 0.11; 1.44 ± 0.03 |
| H 0.010, eta 2.38 | 0.51 vol pts; rms over seeds 1.50 ± 0.18 | 0.12; 1.31 ± 0.05 |

Why so many paths are needed is the second row. Near H = 0 rough Bergomi
approaches a log-correlated (multifractal) model. Var Y_t = t^(2H) is close
to 1 at every horizon, so log V has a standard deviation of eta (2.4) at
all scales. A few extreme paths then move many quotes at once, and the rms
of one seed at a fixed point varies by 0.18 vol pts, enough to move the
optimum. So:
- fits that put H near its floor, as the BTC chains do, need about 262 144
  paths;
- `price_rb.py` uses that many on the board (15 to 26 s a fit) and 16 384
  on the simulator.

The same regime reaches the edge of the datapath. Status bit 2 then counts
two kinds of path-step:
- a step whose variance V h exceeds 32, a standard deviation of 5.7 in
  ln F over one step, which the lane clamps (L at most 5, section 4);
- a forward that falls below 2^-32 F_0, where X saturates.

At H = 0.01 and eta 2.6, 8 of 262 144 paths x 175 steps did one of these (6
clamps, 2 floors); at eta 3.0 it was 39 (24 and 15), one path in 7 000.
Either way the step leaves the path's forward close to nothing (a variance
of 32 brings a drift of -16 in ln F), so the clamp changes little. The fitted
point (eta 2.36) has none with this seed and schedule. The exotics of 7.6
(another schedule, four seeds) have 0 to 2 clamps per solve and no floor:
one path in 200 000, far below their Monte Carlo error. The calibrator
reports the flag of the optimum apart from that of its trial points, and
`exotics_rb.py` names the seeds whose solves raised it. These counts come
from the model, whose counters tell the two kinds apart; the status word
does not.

### 7.6 Path-dependent payoffs

**Accuracy.** `model/exp_paths.py` (in `run_all.py`, 4 s) checks the path
statistics three ways.

- **Integer against float64, path by path.** The engine's own Gaussians
  go through `rb_float`'s scheme, 4 096 paths for each of three parameter
  sets (BTC-like, H = 0.01, equity-like) and every statistic. The keys
  differ from float64 by 3e-6 to 3e-5 rms in ln R. The Asian average
  differs most, because it adds a table value per fixing. As the histograms
  value them, through the 2^x table, the extremes and returns are off by
  9e-5 rms with a mean below 3e-6, the forward's own budget (section 4).
  Not one knock-out decision differed.
- **Black-Scholes on the engine's grid** (eta = 0, vol 60 %): 98 304 engine
  paths against 1 000 000 float64 paths on the same 75 dates.

  | product | engine | float64 | z |
  |---|---|---|---|
  | one-touch at 1.1, 30 days | 0.48298 ± 0.00096 | 0.48500 ± 0.00050 | -1.87 |
  | lookback call, strike 1.05, 30 days | 0.08644 ± 0.00025 | 0.08666 ± 0.00011 | -0.81 |
  | Asian call, 30 to 60 days (a window) | 0.04165 ± 0.00016 | 0.04144 ± 0.00007 | +1.17 |
  | forward-start call, 60 to 91 days, double knock-out 0.92 / 1.1 | 0.00203 ± 0.00003 | 0.00200 ± 0.00001 | +0.97 |
  | the same, knock-in | 0.06796 ± 0.00029 | 0.06755 ± 0.00011 | +1.31 |
  | lookback put on the minimum, 60 to 182 days, strike 0.95 | 0.17612 ± 0.00023 | 0.17594 ± 0.00015 | +0.64 |

  Forward-start calls and puts (strikes 0.85 to 1.2) agree with the Black
  formula, which is exact for them, within 2.2 standard errors. A date too
  many or too few would show: on its 32 dates the one-touch is worth
  0.4850, monitored continuously 0.5518. The Broadie-Glasserman-Kou shift
  brings the continuous formula to 0.4823, within 0.6 %.
- **The scheme against the exact variance process** (Cholesky; H = 0.1,
  eta = 1.5, rho = -0.8; 4 x 40 000 paths, 48 steps to 6 months), as 7.1
  does for European payoffs:

  | product | exact | scheme - exact |
  |---|---|---|
  | one-touch at 1.1, first 3 months | 0.3562 | +0.0002 ± 0.0001 |
  | lookback call, strike 1.05, the same | 0.0439 | +0.00003 |
  | no-touch at 1.15, the same | 0.8457 | -0.0002 ± 0.0001 |
  | Asian call, months 3 to 6 | 0.0301 | +0.00001 |

**On the live chain, on the board.** `host/exotics_rb.py --port auto`
fitted the full chain of 9 October as in 7.2, to the same fit (99 solves,
26 s). It then priced a menu at the chain's expiries nearest 7, 21, 77 and
168 days, with 262 144 paths per solve, four seeds, and the same random
numbers for both models. Black-Scholes is the engine at eta = 0 with the
forward variance bootstrapped from the market's at-the-money vols. The
monitoring dates are the schedule's 96 steps (32, 22, 24 and 18 per expiry:
every 5 hours in the first week, every 5 days after 77 days). Levels are in
units of each expiry's sd, from the model's variance swap: 0.050 at 7
days, 0.193 at 77. At 7 days the forward-start window starts at 0, so
those vols are the 7-day smile; at 77 days the window runs from 21 days.
Prices are in units of the forward:

| product | 7 days: rough Bergomi | Black-Scholes | 77 days: rough Bergomi | Black-Scholes |
|---|---|---|---|---|
| call, strike 1 | 0.01746 | 0.01787 | 0.06703 | 0.06759 |
| up-and-out call, strike 1, barrier e^1.5sd | 0.01190 | 0.01175 | 0.04600 | 0.04553 |
| up-and-in call, the same | 0.00556 | 0.00612 | 0.02103 | 0.02206 |
| put, strike 1 | 0.01745 | 0.01788 | 0.06705 | 0.06759 |
| down-and-out put, strike 1, barrier e^-1.5sd | 0.00978 | 0.01175 | 0.03789 | 0.04553 |
| down-and-in put, the same | 0.00767 | 0.00613 | 0.02916 | 0.02206 |
| double no-touch, e^-1.5sd and e^1.5sd | 0.8629 | 0.8456 | 0.8599 | 0.8552 |
| one-touch up, e^sd | 0.1449 | 0.2190 | 0.1324 | 0.1952 |
| one-touch down, e^-sd | 0.1774 | 0.2315 | 0.1960 | 0.2406 |
| floating-strike lookback call, E[F_T - min] | 0.02727 | 0.03101 | 0.1052 | 0.1166 |
| floating-strike lookback put, E[max - F_T] | 0.02637 | 0.03171 | 0.1073 | 0.1275 |
| lookback call on the maximum, strike e^sd | 0.00444 | 0.00505 | 0.01838 | 0.02010 |
| lookback put on the minimum, strike e^-sd | 0.00582 | 0.00474 | 0.02003 | 0.01570 |
| Asian call, strike 1 (every step a fixing) | 0.00977 | 0.00985 | 0.02162 | 0.02140 |
| Asian put, strike 1 | 0.00976 | 0.00985 | 0.02166 | 0.02140 |
| forward-start vol %, strike e^-sdf/2 | 33.42 | 32.26 | 39.59 | 38.46 |
| forward-start vol %, at the money | 31.51 | 32.25 | 36.84 | 38.43 |
| forward-start vol %, strike e^sdf/2 | 31.40 | 32.25 | 37.29 | 38.45 |

Standard errors over the seeds are at most 0.0008 for the touches, 0.00014
for the other prices and 0.05 vol pts. All 56 solves took 17.6 s, 4.7 s of
it in the engine (7.4). Three of the four seeds raised status bit 2 in their
rough Bergomi solves: 0 to 2 variance clamps per solve, one path in 200 000
(7.5).

Rough Bergomi against Black-Scholes, at all four expiries
(`docs/exotics_report.txt` is the run's output, with every number):
- **At the money, vanillas and Asians agree within 2 %.** Both models price
  at-the-money variance about alike.
- **Touches are rarer.** One-touches at one sd are worth 18 to 34 % less
  under rough Bergomi, the up-touch about 32 % less. With H at its floor
  and eta 2.36, the variance is concentrated in few paths, so the typical
  path moves less than a Black-Scholes path with the same at-the-money vol.
  Further out the heavy tails catch up: the chance of touching e^1.5sd on
  either side is 11 % lower at 7 days, and 3 % at 77 and 168 days.
- **The downside is heavier.** Down-and-in puts are worth 23 to 32 % more,
  lookback puts on the minimum 21 to 28 % more, and down-and-out puts 16 to
  17 % less. With rho = -0.45, falls come with high variance.
- **The upside is lighter.** Up-and-in calls are worth 5 to 12 % less,
  lookback calls on the maximum 9 to 14 % less, and floating-strike
  lookbacks 10 to 17 % less.
- **The forward smile.** Black-Scholes' is flat at its forward vol. Rough
  Bergomi's is 1.6 to 3.3 vol pts lower at the money, and skewed: from 7 to
  21 days it is 32.6 % at e^-sdf/2, 30.1 % at the money and 30.5 % at
  e^sdf/2.

These are the two models' prices; the chain has no exotic quotes to judge
them by. They show how much the smile's dynamics move path-dependent
prices. Both models have about the same at-the-money vols, and they differ
by up to a third on touches.

### 7.7 Two extensions: a cutoff in the kernel, and jumps

The fits of 7.2 have two signs that rough Bergomi is short of something.
H goes to the floor of its search on every BTC chain, so the model buys the
short end's smile curvature with extreme roughness. And one power law,
skew ~ T^(H - 1/2), has to serve one day and one year at once, so the
quarterly expiry's wings miss by 8 vol points. Neither extension below
changes the engine; both are host words or host arithmetic.

**A cutoff in the kernel.** K(tau) = sqrt(2H) tau^(H - 1/2) exp(-lg tau),
lg >= 0 (the "gamma kernel"). Shocks older than about 1/lg fade, so the
skew keeps its power law at short expiries and falls off faster beyond, and
Var Y_t levels off at Gamma(2H + 1)/(2 lg)^(2H) instead of growing like
t^(2H). For the engine it is the same scheme with other coefficients
(`kernel.py`):

- the exact last cell takes incomplete gamma functions instead of powers
  (`kernel.gamma_integral`, a positive series, numpy only);
- the sum of exponentials is the power law's, every rate moved up by lg
  (exp(-lg tau) multiplies each term), so its relative error is the same;
- the compensator is the scheme's own variance from the rounded words, as
  before, so E[V] = xi0 still holds for the engine's arithmetic.

The scheme's Var Y matches the closed form to the sum of exponentials' fit
(3.5e-3 at worst), and lg = 0 gives the old words exactly. One parameter.

**Jumps in the forward.** F_T = F_T^rB J_T with J_T Merton's: N_T jumps
with log sizes N(mu_j, delta^2), compensated so that E[J_T] = 1, independent
of the variance - rough Bergomi with jumps, as Bates is Heston with them.
The jumps keep the forward variance curve's clock: their rate is
proportional to xi0(t), lam on average over the schedule, so N_T is Poisson
with mean Lam_T = lam T_last W(T) / W(T_last), W the curve's integral (a flat
curve gives lam T). A weekend with little variance then has few jumps too;
at a constant rate the fit had to take the weekend's variance out of the
diffusion instead (below). The engine does not simulate the jumps. A
European price is an average over J_T of the rough Bergomi price, and the
histograms of 3.6 hold everything that average needs. Condition on the
number of jumps n (probability P_n):

- **n = 0:** J_T = exp(-Lam_T kbar), so the price is the engine's own price
  at the strike moved by the compensator, k + Lam_T kbar: exact edges and
  interpolated vols, as for a quote.
- **n >= 1:** every bin's paths are taken at the bin's mean forward
  (count and sum of f are exact), and the jumps' part is a Black price with
  total variance n delta^2. The normal distribution function is a cubic
  Hermite table, numpy only, to 1e-10.

The price at a strike is exact for the simulated paths up to that binning.
Against the exact average over the engine's own paths (the model keeps them)
it is within 0.07 standard errors of the Monte Carlo price, and the paths
with eta = 0 agree with Merton's formula within 1.7 standard errors
(`host/selftest_rb.py`). In float64 on 200 000 skewed samples the binning
costs at most 0.017 vol points.

Two consequences:

- **A solve with jumps reads every histogram entry**, 4 KB per expiry,
  instead of two per quote. On the live chain that is 45 KB a solve, about
  0.45 s at 1 Mbaud.
- **The jumps' Jacobian columns are free:** a change of lam, mu_j or delta
  prices the same paths again (`client.RbSolve.reprice`), with no new
  solve. Three parameters for no engine time.

Path-dependent payoffs are not priced with jumps: a barrier or a maximum
would need the jumps on the paths, which the engine does not simulate.
`client.solve_paths` refuses parameters with lam > 0. `host/exotics_rb.py`
fits rough Bergomi without the extensions, as before.

**Which helps.** Before building either, the four combinations were fitted
to the live chain of 9 October in float64 (the engine's scheme, 65 536
paths, the same random numbers for every variant, two seeds):

| variant | rms, seed 1 | rms, seed 2 | H | parameters |
|---|---|---|---|---|
| rough Bergomi | 1.44 | 1.10 | 0.01 to 0.015 (floor) | 3 + 11 |
| + cutoff | 1.36 | 1.10 | 0.02 to 0.15 | 4 + 11 |
| + jumps | 0.99 | 0.93 | 0.05 to 0.09 | 6 + 11 |
| + cutoff and jumps at a constant rate | 0.82 | 0.81 | 0.21 to 0.27 | 7 + 11 |
| + cutoff and jumps on the curve's clock | **0.72** | **0.64** | 0.20 to 0.27 | 7 + 11 |
| (eta per segment instead) | 1.09 | 0.87 | 0.05 to 0.10 | 3 + 10 + 11 |

The jumps take over the short end's curvature, which lets H come off its
floor; the cutoff then lets the long end's skew fall off faster; and jumps
on the curve's clock let the weekend's diffusion keep its share (the
Saturday-to-Sunday forward vol came out at 11 % with jumps at a constant
rate, 18 % on the clock). Both seeds tell the same story: about 15 to 30
jumps a year of about 5 % (mu_j near 0), H 0.2 to 0.3 and the kernel fading
over two to six months (lg 1.8 to 6.2 a year). A vol-of-vol per segment
(possible: eta is in the per-segment words) helps less and puts most
segments at the bound of its range.

`calib.calibrate(..., cutoff=True, jumps=True)` fits them; `price_rb.py`
does by default (`--plain` for rough Bergomi alone).

**On the board** (262 144 paths, the quotes of 7.2, the same seed):

| chain | rough Bergomi | with cutoff and jumps | inside the spread | solves, time |
|---|---|---|---|---|
| 9 October, live (255 quotes, 1 to 350 days) | 1.23 / 8.19 | **0.57 / 2.34** | 76 -> 185 of 255 | 99 -> 354, 26 -> 288 s |
| 6 October (55 quotes, 0.8 to 17 days) | 0.83 / 2.41 | **0.54 / 1.56** | 39 -> 48 of 55 | 82 -> 253, 11 -> 97 s |
| 4 October (44 quotes, 2 to 173 days) | 1.13 / 2.82 | **0.32 / 1.12** | 14 -> 41 of 44 | 79 -> 209, 13 -> 108 s |

(rms / worst, vol points.) On the live chain the fit is H = 0.12,
eta = 3.15, rho = -0.31 and 100 jumps a year of about 3 % - the top of the
range for lam. So many small jumps act like a second, steadier diffusion
next to the rough one, and the cutoff is not used there (0). The 77-day
expiry, 2.43 rms before, is 0.71; its 35 000 put misses by 2.3 instead of
8.2. On 4 October: H = 0.14, a cutoff of 2.1 a year, 57 jumps a year of
about 2 %. On the 17-day chain of 6 October H stays at its floor and the
cutoff goes to the top of its range (30 a year) - a chain that short asks
for a kernel both rough and short-lived - with 4.3 jumps a year of about
-4 %.

The first board runs had the jumps at a constant rate: 0.76 on the live
chain, 0.50 and 0.27 on the two others. On the live chain that version put
the forward vol from Saturday to Sunday at 6.9 %, the diffusion giving up
the weekend's variance to jumps that cannot slow down; on the curve's clock
it is 17.8 %. On the two small chains the clocked version ends 0.05 vol
points higher, within the spread of fits over seeds (7.5; on 6 October the
curve is nearly flat, so the two versions are nearly one model and the
difference is where the search stopped).

A solve takes longer: every histogram comes back (0.45 s of link time on
the live chain), and there are four more parameters. A few path-steps hit
the variance clamp at the optima (status bit 2): two of 46 million at a live
chain fit of the same shape, far below the Monte Carlo error.

---

## 8. Strengths and weaknesses

Strengths

- **One solve prices a whole chain.** Every strike at every expiry, exactly
  for the simulated paths (the histogram method).
- **Path-dependent payoffs the same way** (3.8). Barriers come with their
  knock-ins and knock-outs from one solve, and every strike and barrier level
  is exact; so are touches, lookbacks, Asians and forward-start options. That
  took no new multiplier.
- **Constant work and memory per step.** The exponential far field is what
  makes a streaming datapath possible; the convolution and Cholesky schemes
  are not.
- **E[V] = xi0 for the engine's own arithmetic.** The compensator comes from
  the rounded coefficients.
- **A forward step that converges much faster** than the textbook one at
  practical step counts (3.4). The textbook step stays available.
- **Deterministic.** The clock count is a formula, and saturation and
  overrun are flagged, never silent.
- **Verified bit for bit, also on the board.** Every RTL block against the
  integer model, the model against float64 and against theory, the whole
  design at its serial pins against the host software, and the board
  against the simulator, down to a whole calibration (section 9).
- **Separate.** Nothing of the Heston/Bates design changed. The shared
  blocks and the host's link layer are used as they are.

Weaknesses

- **Discretisation bias.** Rough volatility converges slowly in the step
  count (h^(2H) for the textbook step). The correction helps, but a few
  tenths of a vol point remain at 32 steps per expiry for H < 0.15.
- **Monte Carlo error, worst where BTC needs the model.** On the live chain
  a price's noise is 0.4 to 0.5 vol pts at 16 384 paths and 0.1 at 262 144,
  falling as 1/sqrt(paths) (7.5). Common random numbers make each fit
  smooth, but each seed is a different function. Near H = 0 a few extreme
  paths move many quotes, and at 16 384 paths the seed decided where H
  ended up (0.01 to 0.063). Fits there need about 262 144 paths, which takes
  seconds on the board but minutes on the simulator.
- **Throughput is DSP-bound and modest** (7.4), and in a calibration the
  1 Mbaud link costs more than the engine: 29 of the 35 ms per solve. Path
  solves read whole histograms back, so there the link takes about three
  times the engine's time even at 262 144 paths.
- **No flow control on the link** (6.1). The client keeps within the
  receive FIFO and checks every solve, but a host program that builds its
  own batches must do the same.
- **One histogram unit** forces at least P steps per segment.
- **BTC smiles push H to the floor of the search (0.01).** That happened on
  the partial 6 October chain, and on the full live chain with enough paths
  (7.5). The model then buys short-end curvature with extreme roughness,
  which may be jumps in disguise (the Bates fit says the same). With the
  extensions of 7.7 the jumps take that part and H comes off the floor on
  both longer chains; on the 17-day chain it stays there. On the live chain
  the jump rate then ends at the top of its range instead.
- **One rho and one eta for all expiries.** They cannot give one expiry its
  own skew. On the live chain the quarterly expiry at 77 days has a steeper
  downside and a flatter upside than the model's smile: 8 vol pts off at
  k = -0.87 (7.2). With the extensions of 7.7 it is 2.3.
- **The jumps of 7.7 are for European payoffs**, priced on the host from
  the histograms. A path-dependent payoff would need them on the paths.
- **One statistic and one pair of barriers per expiry and solve.** A menu of
  products takes several solves (seven in `host/exotics_rb.py`), and with
  knock-in histograms a solve has at most 8 expiries. A payoff that combines
  several dates of one path, such as a cliquet with a global cap, cannot be
  priced at all.
- **Discrete monitoring.** The dates are the schedule's steps. A
  continuously monitored barrier needs the Broadie-Glasserman-Kou shift on
  the host, an approximation (7.6).
- **Digitals between edges** carry the histogram's resolution: up to a third
  of a standard error (3.8). At the edges and at the barriers there is none.
- **No American or Bermudan exercise.** Longstaff-Schwartz does not stream
  (3.8).

---

## 9. Verification

The method is the PDE engine's. An integer Python model defines every bit;
the RTL must reproduce it exactly; and the model is measured against float64,
against closed forms and against theory. `python3 rbergomi/tb/run_all.py`
runs all of it. `docs/test_report.txt` is its last output.

| check | compared |
|---|---|
| `tb/check_project.py` | Quartus sources, build parameters, pins and generated files against the simulator's build |
| `model/rb_float.py` | near-field covariance; scheme variance against t^(2H); exponential = hybrid (same Gaussians); E[F_T] = F_0; eta = 0 against Black-Scholes; hybrid and exponential against the exact Cholesky simulation |
| `model/rb_fixed.py` | Gaussian table moments; 2^x table; the vectorised generator bank = the scalar taus88 |
| `model/exp_paths.py` | path statistics (7.6): integer against float64 path by path, every statistic and every knock-out decision; eta = 0 against the Black formula (forward-start options) and against an independent float64 simulation of the same dates; the Broadie-Glasserman-Kou shift on a one-touch; the scheme against the exact variance process for path products |
| `tb/run_rb_engine.py`, 23 configurations | **every histogram word, every lane's final path state (X, Yh, all factors) and path statistics (window start, extremes, Asian sum), status flags and CYCLES, RTL = model.** 1 to 4 lanes and the shipped 6, 1 to 12 factors, M = 16, 32 and 64, 1 to 16 segments, antithetic on and off, the left-point step, H = 1/2, eta = 0, clamped bins, realistic and crafted saturation, the overrun flag, and a solve after another solve. Path statistics: every statistic, windows, up and down barriers, knocked paths in their own histograms or left out, crafted words that saturate the keys (status bit 5), one step per segment with a different statistic in each (the path words' timing: their delay one clock longer fails), and a European solve after a path solve |
| `model/exp_skew.py --quick` | the engine's skew against T^(H - 1/2), four parameter sets |
| `tb/run_rb_top.py` | every reply byte at the serial pins of a recorded host session: five solves (one with 144 quotes, its reads in three transfers because of the receive FIFO; one with path statistics and knocked-path histograms), a reset while busy. With `--queue 100000` the reads go in one transfer, the FIFO overflows and the test fails, as it should |
| `host/selftest_rb.py` | registers; the byte protocol = the model; the receive FIFO (192 quotes: every transfer within `client.QUEUE`, the same prices as one transfer); edge prices exact; interpolation against direct Monte Carlo; recovery of known parameters; chain loading; live chains without the network (a local stand-in for Deribit serves a saved chain: the same rows, the snapshot format, an error response refused, a 432-quote chain thinned to 256 with every expiry and both wings kept); antithetic variance reduction. Path solves: through the byte protocol = the model, every histogram; edge prices = the average payoff of the engine's own paths for every statistic, surviving and knocked; knock-in + knock-out = all; knocked paths left out change no surviving path's histogram; prices between edges against direct Monte Carlo (3.8) |
| `host/board_check_rb.py --port sim` | the board check's session on the simulator against itself: keeps the script working |
| `host/mc_spread_rb.py --port sim` (two small fits) | keeps the Monte Carlo spread study's script working; the study itself (7.5) runs on the board |
| `host/exotics_rb.py --port sim` (a small fit, two expiries) | keeps the exotics program working; its board run is in 7.6 |

**Reference-free checks.** Everything above compares with something: the
model, float64, a closed form, Black-Scholes in a limit, theory. These need
nothing but the solve's own output (`client.reference_free`,
`host/hestonfpga/reference_free.py`; no closed form, no Black-Scholes, no
implied vol, no market). `price_rb.py` ends with them, at the parameters it
priced with:

- **Static arbitrage of the prices**, in units of the forward: every price
  within its bounds, call spreads between nothing and their width,
  butterflies worth nothing or more, a later expiry's call worth at least an
  earlier one's at the same K/F. The histograms are the paths' own empirical
  measure, so the edge prices are free of all of these exactly; what can
  break them is the interpolation between edges.
- **The martingale**: E[F_T/F_0] - 1 per expiry, in standard errors.
- **The Monte Carlo error of every price**: the solve repeated with
  independent seeds (`--replicates`, default 6), the standard error of each
  price and of E[F_T/F_0] from the spread of the repeats alone, with no
  assumption about their distribution. The first repeat is the solve itself,
  path for path.

On the saved short-dated chain with 16 512 paths: no violation beyond 1e-6
of the forward, E[F_T/F_0] within 1.6 standard errors of 1 at every expiry,
and a median standard error of 2.5 % of the price.

**On the board** (2026-10-09, the bitstream of section 5.4, "RBG2"),
`host/board_check_rb.py` runs one session on the board and on the simulator
and compares every word (`docs/board_report.txt` is its output). All of these were identical:

- the identification and capability registers;
- seventeen solves:
  - both BTC chains with their fitted parameters;
  - the kernel with a cutoff (7.7), on the live chain's dates (added on 9
    October, after the rest of this check had passed: the RTL did not change,
    only the words);
  - an equity-like set with the textbook step and no antithetic pairs;
  - 16 expiries; 1024 steps; one batch;
  - every path in the end bins;
  - a saturated datapath (status 0x06);
  - crafted words that drive every clamp (0x16);
  - an overrun (0x0a; status and cycles only, the histograms being
    undefined by design);
  - path statistics: every statistic, windows, up and down barriers, the
    knocked paths in their own histograms;
  - 16 expiries of path statistics with the knocked paths left out;
  - crafted words that saturate the keys (0x36);
  - the first solve again;
  - 192 quotes through the client in four transfers;
  - a path solve through the client, all 16 histograms in one transfer;
- for each solve, the whole histogram of every expiry (about 95 000 words),
  the status word, the cycle counter and the registers read back.

The receive FIFO's overflow flag stayed clear.

With `--fit` it then calibrates the short-dated chain on both: 71 solves,
identical parameters, residuals and solve counts, 3.1 s on the board against
16 s on the simulator. Eight of the exotics' solves of 7.6 (262 144 paths,
in the regime that raises status bit 2) were replayed through the model:
identical histograms and status words. A difference in any of this would be
a build problem (timing, memory inference, the tools), since the RTL and
the simulator agree bit for bit.

The first build ("RBG1", European payoffs only) passed the same check
without the path solves, together with `price_rb.py --port auto --paths
16384` on the 4 October chain, which wrote the same CSV as `--port sim`.
The intermediate build with the extra DSP block (below) passed this one.

Bugs and hazards the tests caught:

- **The sequencer's step index** was not reset at the start of a solve, so a
  second solve read its per-step words from the wrong place. Single-solve
  engine tests could not see it. The serial-pin session found it, and
  `run_rb_engine.py --twice` now covers it at the engine level (it fails
  without the fix).
- **The calibrator** left the right basin from a poor start (section 6).
- **The receive FIFO** (6.1). Large chains would have overflowed it, and the
  board returned garbage without an error. It was found by reading the link
  layer's notes before the first board run, then reproduced in the RTL
  simulation and on the board. The client now keeps every transfer within
  the FIFO and checks every solve.
- **A segment of 1024 steps** fits the step store but not the 10-bit step
  count in the segment's word. It would have been sent as 0. The model and
  the host now refuse more than 1023 steps per expiry (found while writing
  the board check; no schedule the host makes by default comes near it).
- **2^0 was not 1.** The 2^x table holds each cell's midpoint, 1 + 1.7e-4
  at 0. The running extremes are exactly 0 on every path that never rose
  (or fell) from its window's start, so for them that error was a bias. A
  call on the minimum at strike 1, worth nothing, priced at 4e-5. The first
  end-to-end path solve against direct prices on the same paths found it,
  and the f unit now returns exactly 1 at 0 (3.8).
- **A multiplier made of an index.** The histogram unit picked a lane's
  37-bit word with an indexed part-select, and Quartus built the index
  times 37 in a DSP block, the device's scarcest resource (127 blocks
  instead of 126). The DSP table of the fit report showed it, and a P-way
  mux replaced it. The bitstream with the extra block passed the board
  check too, so this cost resources, not results.

**An interpreter error.** Twice in many runs, building the generator's jump
tables (786 432 calls of a pure-Python step function) failed with
"SystemError: error return without exception set". That was under Python
3.12.3 with numpy 2.5.1 from `~/.local`. It could not be reproduced (24
fresh builds under both numpy versions passed), and the code involved is
plain integer arithmetic, so it is an interpreter or extension problem, not
a fault of this code. The tables are now built by doubling (3.5): the same
tables, checked bit for bit against the old build and the scalar generator,
with a few thousand numpy operations. It has not recurred, but it was rare,
so that proves little.

Not reached:

- **The 100 MHz option.**

---

## 10. Changing things

- **Build parameters.** P, NF and LNM are parameters of `rb_c5g_top`
  (`quartus/rbergomi_c5g.qsf`) and of the simulator's build
  (`host/rbfpga/simdev.py`); `tb/check_project.py` fails if they drift
  apart. `tb/run_rb_engine.py --P --nf --lnm` simulates any combination (LNM
  at least 4).
- **Word lengths and tables.** Edit `model/rb_fixed.py`, run
  `python3 rbergomi/model/gen_rtl.py`, then `python3 rbergomi/tb/run_all.py`.
- **Schedules.** `kernel.make_schedule(per_expiry=...)`. More steps per
  expiry buy accuracy (3.4) linearly in time. The build takes at most 16
  expiries, 1024 steps and 1023 steps per expiry (`rb_fixed.make_words`
  refuses more).
- **Host programs that talk to the board directly.** Keep at most
  `client.QUEUE` bytes of commands behind any wait or read in one transfer
  (6.1), or use `client.RbClient`, which does.
- **The forward step.** `lev` in `rb_fixed.make_words` (1: the engine's
  leverage-corrected step, 0: the textbook step); it is a host word, no
  rebuild.
- **Path statistics.** These are host words too: one `rb_fixed.PathSpec`
  per expiry (statistic, window, barriers) and `ki` for the knocked-path
  histograms, in `make_words` or `client.solve_paths`. A new statistic needs
  the lane (c10 to c12), the model's emission and its float64 reference
  (`rb_float.path_statistics`), and a set in `tb/run_rb_engine.py`. The key
  field has no free value left: four statistics fill its two bits.
