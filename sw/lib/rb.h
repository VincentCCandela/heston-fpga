/* The rough Bergomi engine (rbergomi/rtl/rb_engine.v) from the board's processor: a solve's words
   (rbergomi/model/rb_fixed.py make_words, the forward's histogram at every expiry; rbergomi/model/kernel.py
   make_schedule, soe_fit, scheme_coefs, scheme_variance), the histograms read back and the prices at the quotes'
   strikes (rbergomi/host/rbfpga/client.py solve, plan_hist, edge_interp).  The board's lighter version: no
   kernel cutoff, no jumps, no path statistics; the kernel's exponentials fitted on fewer samples (RB_SOE_*), vols
   by Newton's method (sw/lib/black.c) instead of 80 bisections. */
#ifndef SW_LIB_RB_H
#define SW_LIB_RB_H
#include <stdint.h>

#define RB_NB 256                 /* bins per histogram */
#define RB_NSEG_MAX 16            /* expiries in a solve */
#define RB_NSTEP_MAX 1024         /* steps in a solve */
#define RB_NF_MAX 16
#define RB_Q_MAX 800              /* quotes in a solve (a book's 128 legs: at most 6 each, and the ATM calls) */

typedef struct { int P, NF, LNM; } rb_cfg;                                /* a build: rbergomi/model RbConfig */
typedef struct { int nseg; double T[RB_NSEG_MAX]; int nsteps[RB_NSEG_MAX]; } rb_sched;
typedef struct { double H, eta, rho; double xi0[RB_NSEG_MAX]; } rb_params; /* xi0: a level per segment */
typedef struct { int sh; double x0; } rb_hist;                              /* bins 2^-sh wide from x0 (log2) */
typedef struct { uint32_t status, cycles; int npaths; } rb_result;

/* the engine's configuration and identification: 0, or -1 (not the rough Bergomi engine) */
int  rb_init(rb_cfg *cfg);
/* kernel.make_schedule: segment s gets max(min_steps, ceil(per_expiry (T_s - T_(s-1)) / T_s)) steps; -1 if
   more than RB_NSTEP_MAX in all */
int  rb_schedule(const double *T, int n, int per_expiry, int min_steps, rb_sched *s);
/* client.plan_hist: each segment's bins over [-9, +7] standard deviations of its mean and every quote of it */
void rb_plan_hist(const rb_sched *sch, const double *xi0, const double *k, const int *seg, int nq, rb_hist *hist);
/* one solve (client.solve): npaths rounded up to whole batches; the quotes (k = ln(K/F), their segment, a call or
   a put, out of the money) priced in units of the forward (price) and as implied vols (iv: NaN where none);
   returns 0, or -1 (a word out of range), -2 (a quote outside its histogram), -3 (the engine did not finish) */
int  rb_solve(const rb_cfg *cfg, const rb_sched *sch, const rb_params *p, int npaths, uint32_t seed, int anti,
              const rb_hist *hist, const double *k, const int *seg, const int *call, int nq, double *price,
              double *iv, rb_result *res);
/* the kernel's exponentials of the last solve (its rates, weights, worst relative error): for the checks */
void rb_last_soe(double *lam, double *w, int *nf, double *err);
#endif
