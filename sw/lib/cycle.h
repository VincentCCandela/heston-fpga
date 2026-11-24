/* A cycle of the strategy from its input records (sw/lib/records.h), on either target (sw/lib/io.h): the moment,
   the clock and the curve, then each underlying's stock, closes, dividends, listed events and chain - its desk and
   book built as soon as its chain is complete - and the end of the cycle (sw/lib/strategy.c), its records out. */
#ifndef SW_LIB_CYCLE_H
#define SW_LIB_CYCLE_H
#include "desk.h"
#include "strategy.h"

#define QUOTE_MAX 696           /* the strategy's names: 300 to 700 quotes within 400 days, |ln K/S| <= 1 (more:
                                   cycle.c keeps those the book can use; the LSV build has no room for more) */

/* the configured model's pricer (st_price_fn): sw/lib/model_pde.h st_price_pde, model_lsv.h st_price_lsv */

typedef struct { const book_t *b; const uint32_t *ms; } book_msg;   /* OUT_BOOK: the book, its stages' ms */

/* one cycle: 1 after it, 0 at the end of the input, < 0 on a malformed record */
int cycle_run(strategy_t *s, st_price_fn price, void *pctx);
long cycle_resync(void);     /* after cycle_run's -1: drop the input up to the next cycle (the board) */
/* the records the strategy emits (st_init's emit) */
void cycle_emit(int type, const void *data, int len);
#endif
