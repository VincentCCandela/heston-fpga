/* The carry of one underlying (host/hestonfpga/equity.py RateCurve, Dividend, project_dividends, Carry): the
   discount curve from the Treasury's par yields, the dividends, the forward curve through the forwards the options
   imply (put-call parity on their European equivalents). */
#ifndef SW_LIB_CARRY_H
#define SW_LIB_CARRY_H
#include <stdint.h>
#include "chain.h"

#define CURVE_MAX 16
#define DIV_MAX   24
#define KNOT_MAX  64                                      /* = CHAIN_EXP_MAX */

typedef struct { int n; double T[CURVE_MAX], r[CURVE_MAX]; } rate_curve;

typedef struct { int64_t ex; double amount; int projected; } dividend;

typedef struct {
    int64_t now;
    double spot, quoted_spot;
    const rate_curve *curve;
    int ndiv; dividend div[DIV_MAX];
    int nk; double knots[KNOT_MAX], c[KNOT_MAX];           /* the growth rate of each interval, the last one on */
    int ndrop; double drop_t[DIV_MAX], drop_lj[DIV_MAX];  /* _drops(), kept up to date */
    int nimp; int64_t imp_e[KNOT_MAX]; double imp_F[KNOT_MAX];
} carry_t;

/* RateCurve: np.interp in T, flat beyond the nodes */
double curve_rate(const rate_curve *c, double t);
double curve_D(const rate_curve *c, double t);
/* from one day of the Treasury's par yields (per cent; NaN where a tenor has none), tenors in years */
int curve_from_treasury(rate_curve *c, const double *tenor, const double *yield_pct, int n);
void curve_flat(rate_curve *c, double r);

/* project_dividends: those declared (ex after now), then the last ones' rhythm carried on (days, amounts) */
int project_dividends(const int64_t *hist_day, const double *hist_amount, int n, int64_t now, double years_ahead,
                      dividend *out, int max_out);

void   carry_init(carry_t *cr, int64_t now, double spot, const rate_curve *curve, const dividend *divs, int ndiv);
void   carry_drops(carry_t *cr);                       /* after a change of spot */
double carry_lnF(const carry_t *cr, double t);
double carry_F(const carry_t *cr, double t);
double carry_D(const carry_t *cr, double t);
double carry_yield_to(const carry_t *cr, double T);
/* factors(T, t): a = D(t)/D(T), b = e^(q_T (T - t)) over the drops between (equity.Carry.factors) */
void   carry_factors(const carry_t *cr, double T, double t, double *a, double *b);
/* Carry.fit: the forwards of the chain's expiries (all of them, or those given), the tree of `steps` steps for the
   premiums (the computer's 200; the board's lighter 50) */
int    carry_fit(carry_t *cr, const chain_t *ch, const rate_curve *curve, const dividend *divs, int ndiv,
                 const int64_t *expiries, int nexp, int steps);
#endif
