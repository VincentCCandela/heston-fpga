/* The European equivalents of a chain's quotes (host/hestonfpga/equity.py select_expiries, thin, european_rows):
   per out-of-the-money quote with an ask, its early-exercise premium at the mid's vol taken off its bid and ask,
   in units of the expiry's forward; with its implied vol at the European mid. */
#ifndef SW_LIB_MARKS_H
#define SW_LIB_MARKS_H
#include "carry.h"
#include "chain.h"

#ifndef ROW_MAX
#define ROW_MAX 384              /* the strategy's chains: 100 to 300 rows (the checks on this computer: 2048) */
#endif
#define SEL_MAX 16

typedef struct {
    const quote_t *q;           /* the quote in the chain */
    int64_t expiry;
    double T, F, unit;          /* years, the forward, D(T) F(T) */
    double k;                   /* K / F */
    double eep;                 /* the early-exercise premium (USD per share) */
    double bid_e, ask_e;        /* the European equivalent's bid (0: none) and ask, USD per share */
    double mid;                 /* its mid (or the ask alone), units of the forward */
    double iv;                  /* its implied vol at the mid (NaN without a bid) */
} row_t;

/* select_expiries: at most max_n expiries for the surface, the first `first`, the rest spread in log time, each
   with min_quotes two-sided quotes; include: expiries that must be among them */
int select_expiries(const chain_t *ch, int max_n, double min_days, double max_days, int first, int min_quotes,
                    const int64_t *include, int ninc, int64_t *out);
/* european_rows over the expiries given; keep: quotes kept whatever the thinning (pointers into the chain) */
int european_rows(const chain_t *ch, const carry_t *cr, const int64_t *exps, int nexp, double max_abs_k,
                  int max_two, int wing_asks, const quote_t *const *keep, int nkeep, int steps, row_t *rows,
                  int max_rows);
#endif
