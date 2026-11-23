/* The LSV engine on the board-only build (lsv/rtl/lsv_engine.v, FWD_ONLY: forward marches alone): the marches' plan
   and schedule (lsv/model/lsv_float.py plan, schedule, damping_cap), their words (lsv/model/lsv_fixed.py
   make_program, lsv/host/lsvfpga/program.py program_words: the leverage fitted to the desk's SVI smiles, as
   lsv/model/lfp.py smile_words writes them with no correction) and a march run on the bus (client.py run), the
   same bits as the computer's for the same inputs (tools/check_lsv_c.py). */
#ifndef SW_LIB_LSV_H
#define SW_LIB_LSV_H
#include <stdint.h>

#define LSV_SEG_MAX 64            /* the engine's segments */
#define LSV_QUOTE_MAX 512         /* its quotes per march */
#define LSV_SMILE_MAX 16          /* its smiles */
enum { LSV_COARSE = 0, LSV_FINE = 1 };                                  /* lsv_float.PROFILE_NAMES */
enum { LSV_ST_BUSY = 1, LSV_ST_DONE = 2, LSV_ST_SAT = 4, LSV_ST_BERR = 8, LSV_ST_LEV = 16, LSV_ST_PSAT = 32 };

typedef struct { double kappa, theta, xi, rho, v0; } lsv_sv;           /* lsv_float.SvParams */
typedef struct { double dt; int nsteps; int hv; double theta; } lsv_seg;    /* adi_float.Segment: hv or douglas */

/* the smiles the leverage is fitted to (smiles.Surface with raw SVI and no correction): expiries in years */
typedef struct { int n; double T[LSV_SMILE_MAX]; double svi[LSV_SMILE_MAX][5]; } lsv_smiles;

typedef struct {                  /* lsv_float.March */
    int profile;
    int name;                     /* 0 short, 1 fine, 2 coarse */
    int first;                    /* its smiles and segments start at this expiry */
    int nexp, exps[LSV_SMILE_MAX];   /* the expiries it prices (indices into the surface) */
    int nseg; lsv_seg seg[LSV_SEG_MAX];
    int extrapolate;
} lsv_march;

typedef struct { int i0; int32_t w[4]; int call; } lsv_quote;           /* lsv_fixed.QuoteFix */
typedef struct { uint32_t status, cycles, steps; } lsv_result;

/* the engine's identification: 0 (an LSV engine: "LSVF", or "LSV3" whose forward marches are the same), -1 */
int    lsv_check(void);
/* lsv_float.schedule (damp_dt_max: NaN for none); the segments, or -1: a step under the engine's shortest */
int    lsv_schedule(const double *T, int n, int total_steps, int damping, int min_steps, int first_min,
                    double damp_dt_max, double damp_over, lsv_seg *out);
/* lsv_float.damping_cap from the start at x = 0: sm NULL for no leverage, else its smiles from expiry `first` */
double lsv_damping_cap(int profile, const lsv_sv *p, const lsv_smiles *sm, int first);
/* lsv_float.plan: the marches of a chain with expiries T (the smiles' when leverage is on: sm); returns how many */
int    lsv_plan(const double *T, int n, const lsv_sv *p, const lsv_smiles *sm, int fine_steps, int coarse_steps,
                double cut_days, lsv_march *out);
void   lsv_make_quote(int profile, double k, int call, lsv_quote *q);
/* the fit's march (calib.heston_program): coarse, no leverage, its segments through the expiries idx (ascending),
   at least `steps` steps (lsv/host/lsvfpga/calib.py FIT_STEPS) */
int    lsv_fit_march(const double *T, int n, const lsv_sv *p, const int *idx, int nidx, int steps, lsv_march *mr);
/* one march (lsv_fixed.make_program, program_words, client.run): T the surface's expiries (the march's start at
   mr->first), sm its smiles (NULL: the leverage off, lam_unit in every row); quotes[r] (nq[r] of them) priced at
   the march's expiry mr->exps[r]; prices: Q0.32, in turn; returns 0, or -1 (more quotes than the engine holds), -2
   (the engine did not finish), -3 (a step outside the engine's range) */
int    lsv_run(const lsv_march *mr, const lsv_sv *p, const double *T, const lsv_smiles *sm,
               const lsv_quote *const *quotes, const int *nq, double lam_unit, uint32_t *prices, lsv_result *res);
/* the host word (lfloat.host_word of lfloat.from_float_host) */
uint32_t lsv_host_word(double v);
#endif
