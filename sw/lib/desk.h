/* The desk's marks on the board (lsv/host/lsvfpga/equity_marks.py EquityMarks: iv, desk, moved; the strategy's
   desk_delta, desk_above, desk_atm, atm_variance, realized_vol, implied_events): the chain, its carry, its
   European equivalents and its SVI surface, and what the strategy reads off them. */
#ifndef SW_LIB_DESK_H
#define SW_LIB_DESK_H
#include "carry.h"
#include "chain.h"
#include "marks.h"
#include "surface.h"

#define DESK_TREE 50             /* the desk's American price: a tree of this many steps (the computer's 600) */
#define EVENT_MAX 16

typedef struct {
    const chain_t *ch;
    carry_t cr;
    surface_t sf;
    int nexp; int64_t exps[SEL_MAX];  /* the expiries of the surface's fit */
    row_t *rows; int nrows;
} desk_t;

/* the marks with the stock at S1, each strike keeping its vol (EquityMarks.moved: the forwards scaled, the
   smiles shifted by ln(S1 / S0)) */
void   desk_moved(desk_t *dst, const desk_t *src, double S1);
double desk_T(const desk_t *d, int64_t expiry);
double desk_iv(const desk_t *d, double T, double K);
double desk_price(const desk_t *d, double T, double K, int call);           /* American, USD per share */
double desk_delta(const desk_t *d, double T, double K, int call);           /* per share */
double desk_above(const desk_t *d, double T, double K, double h);           /* chance of ending above K */
int    desk_atm(const desk_t *d, double *T, double *w);                     /* the smiles' ATM total variances */
double atm_variance(double c);                                              /* of an ATM call in forward units */
double m_ndtri(double p);
double realized_vol(const double *closes, int n, int days);
typedef struct { double after, before, move, ratio; } event_t;
int    implied_events(const double *T, const double *w, int n, double move, double ratio, double days,
                      double first_days, event_t *out, int max_out);
#endif
