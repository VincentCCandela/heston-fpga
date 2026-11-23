/* One underlying's option chain as the pipeline holds it (host/hestonfpga/equity.py EqQuote, EqChain): Cboe's
   delayed quotes in the order Cboe lists them, as the ESP-01S sends them or as recorded (sw/lib/records.h). */
#ifndef SW_LIB_CHAIN_H
#define SW_LIB_CHAIN_H
#include <stdint.h>

#define CHAIN_EXP_MAX 64

typedef struct {
    int64_t expiry;             /* 16:00 New York on the expiry date, UTC seconds (equity.expiry_time) */
    int64_t day;                /* the expiry date, days since 1970 */
    int32_t strike_milli;       /* the OCC symbol's strike, in thousandths */
    double strike;              /* strike_milli / 1000.0, as equity.parse_occ */
    int call;
    int root;                   /* 0: the underlying's own root; else an adjusted option's (a different deliverable) */
    double bid, ask;            /* 0.0: none (the Python's None) */
    double bid_size, ask_size, oi, volume;
    double last;                /* NaN: none */
    int64_t last_time;          /* 0: none */
} quote_t;

typedef struct {
    char sym[8];
    double spot;                /* the stock's last price */
    int64_t now;                /* the moment the quotes show (equity.cboe_time), UTC seconds */
    double stock_bid, stock_ask; /* NaN: none */
    int nq;
    quote_t *q;
    int nexp;
    int64_t exp[CHAIN_EXP_MAX]; /* its expiries, ascending */
} chain_t;

void chain_index(chain_t *ch);  /* the expiries, from the quotes */
#endif
