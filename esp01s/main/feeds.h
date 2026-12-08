/* The strategy's inputs as the module reads them (esp01s/main/fetch.c), each feed's text taken as it arrives and
 * turned into what the board's records carry (recenc.h), as lsv/host/lsvfpga/strategy.py's Market and
 * host/hestonfpga/equity.py read the same feeds:
 *
 *   Alpaca's option chain       data /v1beta1/options/snapshots/<SYM>, page by page (equity.chain_from_alpaca)
 *   its open interest           trading /v2/options/contracts (equity.alpaca_open_interest)
 *   the stock's snapshot        data /v2/stocks/<SYM>/snapshot?feed=iex: the last trade, the quote
 *   its daily bars              data /v2/stocks/<SYM>/bars (Market.closes)
 *   its cash dividends          data /v1/corporate-actions (equity.alpaca_dividend_history)
 *   the market's clock          trading /v2/clock (Market.clock)
 *   the Treasury's curve        home.treasury.gov's daily par yields, CSV (equity.RateCurve.fetch)
 *
 * Nothing here depends on the SDK: esp01s/test/ compiles it on the PC.
 */
#pragma once

#include <stdint.h>

#include "jstream.h"
#include "recenc.h"

/* ---- the option chain ---------------------------------------------------------------------------------------- */
typedef void (*quote_fn)(void *ctx, const struct rec_quote_in *q);

struct chain_rd {
    struct jstream js;
    char root[8];                /* the underlying's symbol: its options are root 0 */
    int32_t max_day;             /* expiries up to this day */
    int32_t k_lo, k_hi;          /* strikes (thousandths) in this range */
    int64_t min_t;               /* quotes this recent or newer (the Python's 12 hours before the newest) */
    int64_t t0;                  /* the moment the last trades' times are told from (REC_CHAIN's) */
    /* the option being read */
    int have_bp, have_ap, have_t, have_p, have_lt;
    int64_t bp, ap, last, t, lt;
    uint32_t bs, as;
    /* the page's results */
    int64_t newest;              /* the newest quote's time of every page so far (the chain's moment) */
    char next_token[JS_TEXT];    /* "" on the last page */
    int kept, skipped, bad;
    quote_fn on_quote;
    void *ctx;
};

void chain_rd_init(struct chain_rd *c, const char *root, int32_t max_day, int32_t k_lo, int32_t k_hi, int64_t min_t,
                   int64_t t0, quote_fn on_quote, void *ctx);
void chain_rd_page(struct chain_rd *c);                         /* before each page */
int  chain_rd_feed(struct chain_rd *c, const char *p, int n);   /* 0, or -1 on malformed JSON */

/* ---- the chain's open interest: Alpaca's option contracts (the snapshots have none) -------------------------- */
typedef void (*oi_fn)(void *ctx, int32_t day, int32_t strike_milli, int call, int root, uint32_t oi);

struct oi_rd {
    struct jstream js;
    char root[8];                /* the underlying's symbol: its options are root 0 */
    int32_t max_day;             /* expiries up to this day (the chain's) */
    int32_t k_lo, k_hi;          /* strikes (thousandths) in this range (the chain's) */
    char occ[24];                /* the contract being read: its symbol, its open interest */
    int have_occ, have_oi;
    uint32_t oi;
    char next_token[JS_TEXT];    /* "" on the last page */
    int n, with_oi, bad;         /* contracts read, those with open interest within the ranges, unreadable */
    oi_fn on_oi;
    void *ctx;
};

void oi_rd_init(struct oi_rd *r, const char *root, int32_t max_day, int32_t k_lo, int32_t k_hi, oi_fn on_oi,
                void *ctx);
void oi_rd_page(struct oi_rd *r);                               /* before each page */
int  oi_rd_feed(struct oi_rd *r, const char *p, int n);         /* 0, or -1 on malformed JSON */

/* ---- the stock's snapshot ------------------------------------------------------------------------------------ */
struct stock_rd {
    struct jstream js;
    int64_t price, bid, ask, t, close;  /* ten-thousandths (0: none); t UTC seconds */
};
void stock_rd_init(struct stock_rd *s);
int  stock_rd_feed(struct stock_rd *s, const char *p, int n);

/* ---- daily bars: the closes before a day --------------------------------------------------------------------- */
#define CLOSES_MAX 64
struct bars_rd {
    struct jstream js;
    int32_t before;              /* closes of days before this one */
    int n;
    int32_t day[CLOSES_MAX];
    int64_t close[CLOSES_MAX];   /* ten-thousandths */
    int32_t cur_day;
    int64_t cur_close;
    int have_day, have_close;
    char next_token[JS_TEXT];
};
void bars_rd_init(struct bars_rd *b, int32_t before);
int  bars_rd_feed(struct bars_rd *b, const char *p, int n);

/* ---- cash dividends ------------------------------------------------------------------------------------------ */
#define DIVS_MAX 32
struct divs_rd {
    struct jstream js;
    int n;
    int32_t ex_day[DIVS_MAX];
    int64_t amount[DIVS_MAX];    /* millionths */
    int32_t cur_day;
    int64_t cur_rate;
    int have_day, have_rate, special, foreign;
};
void divs_rd_init(struct divs_rd *d);
int  divs_rd_feed(struct divs_rd *d, const char *p, int n);

/* ---- the clock ------------------------------------------------------------------------------------------------ */
struct clock_rd {
    struct jstream js;
    int is_open;
    int64_t now, next_open, next_close;     /* UTC seconds; 0: none */
    int32_t utc_offset;                     /* New York's, from the timestamp's offset (-14400 or -18000 s) */
};
void clock_rd_init(struct clock_rd *c);
int  clock_rd_feed(struct clock_rd *c, const char *p, int n);

/* ---- an asset (/v2/assets/<symbol>): its options trade early and late, the attribute
 *      "has_options_extended_hours" in its "attributes" ---------------------------------------------------------- */
struct asset_rd {
    struct jstream js;
    int extended;
};
void asset_rd_init(struct asset_rd *a);
int  asset_rd_feed(struct asset_rd *a, const char *p, int n);

/* ---- the Treasury's CSV: the newest row up to a day ---------------------------------------------------------- */
struct curve_rd {
    int32_t until;               /* the last day a row may be of */
    char line[256];
    int len, header, done, overlong;
    int col_tenor[20];           /* each column's tenor (an index into REC_TENORS), -1: none */
    int ncol;
    int32_t day;                 /* the row taken */
    int n;
    uint16_t tenor[REC_NTENOR];
    int32_t yield[REC_NTENOR];   /* ten-thousandths of a per cent, REC_NONE: blank */
};
void curve_rd_init(struct curve_rd *c, int32_t until);
void curve_rd_feed(struct curve_rd *c, const char *p, int n);
