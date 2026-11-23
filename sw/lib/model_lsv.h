/* LSV for the strategy on the board-only build's engine (lsv/host/lsvfpga/equity_marks.py fit, european, moved;
   calib.py fit_heston; strategy.py _price_lsv), the board's lighter version: the leverage fitted to the board's SVI
   surface (no correction); forward marches alone (sw/lib/lsv.h: no backward march), so a leg's American price is
   the LSV's European price plus the desk's early-exercise premium (as the PDE path's), its delta from European
   prices with the stock either side; the stochastic part by least squares in a box (sw/lib/lm.c). */
#ifndef SW_LIB_MODEL_LSV_H
#define SW_LIB_MODEL_LSV_H
#include "desk.h"
#include "lsv.h"
#include "strategy.h"

typedef struct {
    lsv_sv sv;                   /* the stochastic part, in the variance scaled by c */
    double scale;                /* c (calib.variance_scale) */
    double rms, worst;           /* the fit: implied vols against the desk surface's at its quotes (vol) */
    int nq, marches, iters;
    int fine_steps;              /* the pricing marches' (equity_marks.FINE_STEPS, doubled while one saturates) */
    int narrowed;                /* refitted in calib.EQUITY_BOX_NARROW (a march saturated at every step count) */
    /* the surface's quotes priced by the marches with the leverage (EquityMarks.european) */
    double eu_rms, eu_worst;     /* against the desk surface (vol) */
    int eu_inside, eu_n;         /* the LSV inside the quotes' bid-ask, of the two-sided ones */
    uint32_t status;             /* the engine's flags, ORed over the pricing marches */
} lsv_fit_t;

typedef struct {
    double T, K; int call; int window; int64_t expiry;      /* in: a leg (window: the chances of its strike too) */
    double fair0, fair1, delta, above;                      /* out (NaN where the LSV gives none) */
} lsv_leg_t;

/* the stochastic part on the engine (start NULL: calib.EQUITY_START; else a warm start) */
int lsv_model_fit(const desk_t *d, const lsv_sv *start, lsv_fit_t *fit);
/* the surface's quotes priced (the fit's statistics), with the fine march's steps doubled while it saturates and,
   past MAX_FINE_STEPS, the stochastic part refitted in the narrow box */
int lsv_model_european(const desk_t *d, lsv_fit_t *fit);
/* the legs at the chain's moment (d), with the stock now (d1) and either side of it; the ATM variances of the
   expiries from EVENT_FIRST_DAYS on (how many, or a negative error) */
int lsv_model_price(const desk_t *d, const desk_t *d1, lsv_fit_t *fit, lsv_leg_t *legs, int nlegs, double *atm_T,
                    double *atm_w);
/* the strategy's pricer on the LSV engine (st_price_fn; strategy._price_lsv): the stochastic part warm-started from
   the last cycle's per name */
typedef struct {
    int nwarm; char warm_sym[ST_SYMBOLS][8]; lsv_sv warm[ST_SYMBOLS]; int warm_ok[ST_SYMBOLS];
    lsv_fit_t fit;
} lsv_pricer;

int st_price_lsv(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1);
#endif
