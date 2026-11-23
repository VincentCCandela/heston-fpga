/* Rough Bergomi for the strategy on the board (a pricing path the computer's strategy does not have; the engine
   and its calibration: rbergomi/host/rbfpga/client.py, calib.py), the board's lighter version: the shape (H, eta,
   rho) fitted on the engine to the market's implied vols with the forward variance curve bootstrapped from the
   at-the-money vols (calib.bootstrap_xi0) and held; one solve then prices every leg at the chain's moment, with
   the stock now and either side of it (the model is homogeneous in the forward: those are the same paths at moved
   log-strikes), the chances and the ATM variances; a leg's American price is the European plus the desk's
   early-exercise premium, as on the PDE engine. */
#ifndef SW_LIB_MODEL_RB_H
#define SW_LIB_MODEL_RB_H
#include "desk.h"
#include "rb.h"
#include "strategy.h"

typedef struct {
    rb_cfg cfg;
    rb_params p;
    rb_sched sch;                /* the surface's expiries' schedule */
    double rms, worst;           /* the fit: implied vols against the market's (vol) */
    int inside, nq, solves, iters;
    uint32_t status;             /* the engine's flags, ORed over the solves */
} rb_fit_t;

typedef struct {
    double T, K; int call; int window; int64_t expiry;      /* in: a leg (window: the chances of its strike too) */
    double fair0, fair1, delta, above;                      /* out (NaN where the model has none) */
} rb_leg_t;

int rb_model_fit(const desk_t *d, const rb_params *start, rb_fit_t *fit);
int rb_model_price(const desk_t *d, const desk_t *d1, rb_fit_t *fit, rb_leg_t *legs, int nlegs, double *atm_T,
                   double *atm_w);

/* the strategy's pricer on the rough Bergomi engine (st_price_fn): the shape warm-started per name */
typedef struct {
    int ok;                      /* the engine answered (rb_init) */
    rb_cfg cfg;
    int nwarm; char warm_sym[ST_SYMBOLS][8]; double warm[ST_SYMBOLS][3]; int warm_ok[ST_SYMBOLS];
    rb_fit_t fit;
} rb_pricer;

int st_price_rb(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1);
#endif
