/* A cycle of the strategy from its input records (sw/lib/records.h), on either target (sw/lib/io.h): the moment,
   the clock and the curve, then each underlying's stock, closes, dividends, listed events and chain - its desk and
   book built as soon as its chain is complete - and the end of the cycle (sw/lib/strategy.c), its records out. */
#ifndef SW_LIB_CYCLE_H
#define SW_LIB_CYCLE_H
#include "model_pde.h"
#include "strategy.h"

#define QUOTE_MAX 720           /* the strategy's names: 300 to 700 quotes within 400 days, |ln K/S| <= 1 */

/* the pricer of the configured model: Heston or Bates on the PDE engine */
typedef struct {
    pde_client cl;
    int model;                                 /* MODEL_HESTON, MODEL_BATES */
    int nwarm; char warm_sym[ST_SYMBOLS][8]; double warm[ST_SYMBOLS][8]; int warm_n[ST_SYMBOLS];
    pde_fit_t fit;
} pde_pricer;

int st_price_pde(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1);

typedef struct { const book_t *b; const uint32_t *ms; } book_msg;   /* OUT_BOOK: the book, its stages' ms */

/* one cycle: 1 after it, 0 at the end of the input, < 0 on a malformed record */
int cycle_run(strategy_t *s, st_price_fn price, void *pctx);
/* the records the strategy emits (st_init's emit) */
void cycle_emit(int type, const void *data, int len);
#endif
