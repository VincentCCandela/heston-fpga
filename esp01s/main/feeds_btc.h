/* The bitcoin build's feeds (esp01s/main/fetch.c with HFT_BTC): Deribit's public data, each reply's text taken as it
 * arrives and turned into what the board's records carry (recenc.h), as feeds.h does for Alpaca's:
 *
 *   the server's time           public/get_time: the cycle's moment
 *   the BTC index               public/get_index_price?index_name=btc_usd: the underlying's price
 *   its daily closes            public/get_tradingview_chart_data, BTC-PERPETUAL, 1D: Deribit's days run from 08:00
 *                               to 08:00 UTC (its settlement); a close is dated by the day it is made on, so an
 *                               expiry's settlement is that day's close
 *   every BTC option            public/get_book_summary_by_currency?currency=BTC&kind=option: one summary per option
 *
 * Deribit quotes its options in BTC.  A quote's dollars are its BTC price times its own expiry's forward
 * (underlying_price): Deribit's convention, with an interest rate of 0, so the board sees the undiscounted prices that
 * Deribit's implied volatilities belong to.  The module does nothing else to them.
 * Nothing here depends on the SDK: esp01s/test/ compiles it on the PC.
 */
#pragma once

#include <stdint.h>

#include "feeds.h"

/* ---- the server's time: {"result": <ms>, ...} ---------------------------------------------------------------- */
struct dtime_rd {
    struct jstream js;
    int64_t now;                 /* UTC seconds; 0: none */
};
void dtime_rd_init(struct dtime_rd *r);
int  dtime_rd_feed(struct dtime_rd *r, const char *p, int n);

/* ---- the index: {"result": {"index_price": <USD>, ...}} ------------------------------------------------------ */
struct dindex_rd {
    struct jstream js;
    int64_t price;               /* ten-thousandths of a dollar; 0: none */
};
void dindex_rd_init(struct dindex_rd *r);
int  dindex_rd_feed(struct dindex_rd *r, const char *p, int n);

/* ---- daily closes: {"result": {"ticks": [<ms>, ...], "close": [<USD>, ...], ...}} ---------------------------- */
#define DCANDLES_MAX 70
struct dcloses_rd {
    struct jstream js;
    int64_t until;               /* closes made by this moment (UTC seconds): the day under way has none yet */
    int nt, nc;
    int64_t tick[DCANDLES_MAX];  /* a day's start, UTC seconds */
    int64_t value[DCANDLES_MAX]; /* its close, ten-thousandths */
    int bad;
    /* after dcloses_rd_finish: the newest CLOSES_MAX closes made, oldest first */
    int n;
    int32_t day[CLOSES_MAX];
    int64_t close[CLOSES_MAX];
};
void dcloses_rd_init(struct dcloses_rd *r, int64_t until);
int  dcloses_rd_feed(struct dcloses_rd *r, const char *p, int n);
void dcloses_rd_finish(struct dcloses_rd *r);

/* ---- the options: {"result": [{"instrument_name": "BTC-5DEC26-59500-P", "bid_price", "ask_price", "last",
 *      "underlying_price", "open_interest", "volume", "creation_timestamp", ...}, ...]} ------------------------- */
struct dbook_rd {
    struct jstream js;
    int32_t max_day;             /* expiries up to this day */
    int32_t k_lo, k_hi;          /* strikes (thousandths) in this range */
    /* the option being read */
    char name[JS_TEXT];
    int have_name, have_bid, have_ask, have_last, have_fwd, have_t;
    int64_t bid, ask, last;      /* ten-thousandths of a BTC */
    int64_t fwd;                 /* its expiry's forward, ten-thousandths of a dollar */
    int64_t oi, volume;          /* contracts (1 BTC each), whole */
    int64_t t;                   /* the summary's time, ms */
    /* the results */
    int64_t newest;              /* the newest summary's time, UTC seconds (the chain's moment) */
    int kept, skipped, bad;
    quote_fn on_quote;
    void *ctx;
};
void dbook_rd_init(struct dbook_rd *b, int32_t max_day, int32_t k_lo, int32_t k_hi, quote_fn on_quote, void *ctx);
int  dbook_rd_feed(struct dbook_rd *b, const char *p, int n);

/* a Deribit option's name "BTC-5DEC26-59500-P" -> expiry day (days since 1970), call (1) or put (0), strike in
 * thousandths; -1 if it is not one */
int  parse_deribit(const char *t, int len, int32_t *day, int *call, int32_t *strike_milli);
/* a price in ten-thousandths of a BTC times a forward in ten-thousandths of a dollar -> ten-thousandths of a dollar,
 * rounded half up; 0 if either is not positive or the result does not fit a quote's 31 bits */
int32_t btc_dollars(int64_t btc, int64_t fwd);
