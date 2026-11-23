/* Heston and Bates on the PDE engine for the strategy (lsv/host/lsvfpga/strategy.py _pde_fit, _price_pde;
   host/hestonfpga/market.py build_calib_set; host/hestonfpga/calib.py calibrate; host/hestonfpga/pricing.py
   price_rows), the lighter board version: the calendar clock (no business-time clock), one jump law, least squares
   in a box (sw/lib/lm.c) with fewer evaluations. */
#ifndef SW_LIB_MODEL_PDE_H
#define SW_LIB_MODEL_PDE_H
#include "desk.h"
#include "pde.h"
#include "strategy.h"

enum { MODEL_HESTON = 0, MODEL_BATES = 1 };
#define PDE_FIT_EXP 12
#define PDE_DAYS_LO 3.0
#define PDE_DAYS_HI 120.0

typedef struct {
    int nexp; double T[PDE_FIT_EXP]; int64_t exp[PDE_FIT_EXP];
    int nq; double x[PDE_NQ_MAX], p[PDE_NQ_MAX], vega[PDE_NQ_MAX], iv[PDE_NQ_MAX], spread_vol[PDE_NQ_MAX];
    int ei[PDE_NQ_MAX];
} calib_set_t;

typedef struct {
    int model;
    double par[8];               /* kappa, theta, sigma, rho, v0, lam, mu_j, delta */
    double rms_vol, max_vol;     /* the fit's residuals (implied vol, to first order) */
    int inside, nq, solves, iters, at_bound;
    calib_set_t cs;
} pde_fit_t;

typedef struct {
    double T, K; int call; int window; int64_t expiry;      /* in: a leg (window: the chances of its strike too) */
    double fair0, fair1, delta, above;                      /* out (NaN where the model has none) */
} pde_leg_t;

int pde_calib_set(const desk_t *d, double min_days, double max_days, double max_abs_x, calib_set_t *cs);
/* start: the model's parameters to start from (NULL: the default; Bates: Heston's optimum and the jump seeds) */
int pde_model_fit(pde_client *cl, const desk_t *d, int model, const double *start, pde_fit_t *fit);
/* the legs at the chain's moment and with the stock moved by x (S1 / S0), the chances, the expiries' ATM variances
   (atm_T, atm_w: the fit's expiries; returns how many, or a negative error) */
int pde_model_price(pde_client *cl, const desk_t *d, const pde_fit_t *fit, double x, pde_leg_t *legs, int nlegs,
                    double *atm_T, double *atm_w);
/* the strategy's pricer on the PDE engine (st_price_fn; strategy._pde_fit, _price_pde) */
typedef struct {
    pde_client cl;
    int model;                                 /* MODEL_HESTON, MODEL_BATES */
    int nwarm; char warm_sym[ST_SYMBOLS][8]; double warm[ST_SYMBOLS][8]; int warm_n[ST_SYMBOLS];
    pde_fit_t fit;
} pde_pricer;

int st_price_pde(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1);
#endif
