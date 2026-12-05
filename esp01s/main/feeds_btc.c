/* The bitcoin build's feeds (feeds_btc.h). */
#include <string.h>

#include "feeds_btc.h"

static int eq(const char *a, const char *b) { return strcmp(a, b) == 0; }

static uint32_t clamp_u32(int64_t v) { return v < 0 ? 0 : v > 0xFFFFFFFFLL ? 0xFFFFFFFFu : (uint32_t)v; }

int32_t btc_dollars(int64_t btc, int64_t fwd)
{
    if (btc <= 0 || fwd <= 0 || btc > 1000000 || fwd > 100000000000LL) {    /* 100 BTC, $10 million: no overflow */
        return 0;
    }
    int64_t v = (btc * fwd + 5000) / 10000;
    return v > 0x7FFFFFFF ? 0 : (int32_t)v;
}

int parse_deribit(const char *t, int len, int32_t *day, int *call, int32_t *strike_milli)
{
    static const char MON[] = "JANFEBMARAPRMAYJUNJULAUGSEPOCTNOVDEC";
    int i = 0;
    while (i < len && t[i] != '-') i++;             /* the currency */
    if (i == 0 || i >= len) return -1;
    i++;
    int d = 0, nd = 0;                              /* the expiry: D or DD, MMM, YY */
    while (i < len && nd < 2 && t[i] >= '0' && t[i] <= '9') {
        d = d * 10 + (t[i] - '0');
        i++;
        nd++;
    }
    if (!nd || d < 1 || d > 31 || i + 6 > len) return -1;
    int m = 0;
    for (int j = 0; j < 12 && !m; j++) {
        if (memcmp(t + i, MON + 3 * j, 3) == 0) m = j + 1;
    }
    if (!m) return -1;
    i += 3;
    if (t[i] < '0' || t[i] > '9' || t[i + 1] < '0' || t[i + 1] > '9' || t[i + 2] != '-') return -1;
    int y = 2000 + (t[i] - '0') * 10 + (t[i + 1] - '0');
    i += 3;
    int k0 = i;                                     /* the strike, then -C or -P at the end */
    while (i < len && t[i] != '-') i++;
    if (i == k0 || i + 2 != len || (t[i + 1] != 'C' && t[i + 1] != 'P')) return -1;
    int64_t k;
    if (dec_fixed(t + k0, i - k0, 3, &k) || k <= 0 || k > 0x7FFFFFFF) return -1;
    *day = (int32_t)days_from_civil(y, m, d);
    *call = t[i + 1] == 'C';
    *strike_milli = (int32_t)k;
    return 0;
}

/* ---- the server's time: {"result": <ms>} ---------------------------------------------------------------------- */
static void dtime_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct dtime_rd *r = ctx;
    int64_t ms;
    if (js->depth == 1 && kind == JS_NUMBER && eq(js_key(js, 0), "result") && !dec_fixed(t, len, 0, &ms) && ms > 0) {
        r->now = ms / 1000;
    }
}

void dtime_rd_init(struct dtime_rd *r)
{
    memset(r, 0, sizeof *r);
    js_init(&r->js, r, dtime_scalar, 0);
}

int dtime_rd_feed(struct dtime_rd *r, const char *p, int n) { return js_feed(&r->js, p, n); }

/* ---- the index: {"result": {"index_price": <USD>}} ------------------------------------------------------------ */
static void dindex_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct dindex_rd *r = ctx;
    int64_t v;
    if (js->depth == 2 && kind == JS_NUMBER && eq(js_key(js, 0), "result") && eq(js_key(js, 1), "index_price") &&
        !dec_fixed(t, len, 4, &v) && v > 0) {
        r->price = v;
    }
}

void dindex_rd_init(struct dindex_rd *r)
{
    memset(r, 0, sizeof *r);
    js_init(&r->js, r, dindex_scalar, 0);
}

int dindex_rd_feed(struct dindex_rd *r, const char *p, int n) { return js_feed(&r->js, p, n); }

/* ---- daily closes: {"result": {"ticks": [<ms>, ...], "close": [<USD>, ...]}}, the arrays element by element ---- */
static void dcloses_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct dcloses_rd *r = ctx;
    if (js->depth != 3 || !eq(js_key(js, 0), "result")) return;
    const char *f = js_key(js, 1);
    int64_t v = 0;
    int bad = kind != JS_NUMBER;
    if (eq(f, "ticks")) {
        bad = bad || dec_fixed(t, len, 0, &v) || v <= 0;
        if (r->nt < DCANDLES_MAX) r->tick[r->nt++] = bad ? 0 : v / 1000;
    } else if (eq(f, "close")) {
        bad = bad || dec_fixed(t, len, 4, &v) || v <= 0;
        if (r->nc < DCANDLES_MAX) r->value[r->nc++] = bad ? 0 : v;
    } else {
        return;
    }
    r->bad += bad;
}

void dcloses_rd_init(struct dcloses_rd *r, int64_t until)
{
    memset(r, 0, sizeof *r);
    r->until = until;
    js_init(&r->js, r, dcloses_scalar, 0);
}

int dcloses_rd_feed(struct dcloses_rd *r, const char *p, int n) { return js_feed(&r->js, p, n); }

void dcloses_rd_finish(struct dcloses_rd *r)
{
    r->n = 0;
    if (r->nt != r->nc) {                           /* the two arrays must pair up */
        r->bad++;
        return;
    }
    for (int i = 0; i < r->nt; i++) {
        int64_t made = r->tick[i] + 86400;          /* a day's close is made at its end */
        if (!r->tick[i] || !r->value[i] || made > r->until) continue;
        if (r->n == CLOSES_MAX) {                   /* the newest CLOSES_MAX */
            memmove(r->day, r->day + 1, sizeof r->day - sizeof r->day[0]);
            memmove(r->close, r->close + 1, sizeof r->close - sizeof r->close[0]);
            r->n--;
        }
        r->day[r->n] = (int32_t)(made / 86400);
        r->close[r->n] = r->value[i];
        r->n++;
    }
}

/* ---- the options: {"result": [{"instrument_name", "bid_price", "ask_price", ...}, ...]} ----------------------- */
static void dbook_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct dbook_rd *b = ctx;
    if (js->depth != 3 || !eq(js_key(js, 0), "result")) return;
    const char *f = js_key(js, 2);
    int num = kind == JS_NUMBER;
    if (eq(f, "instrument_name")) {
        b->have_name = kind == JS_STRING && len < JS_TEXT;
        if (b->have_name) {
            memcpy(b->name, t, (size_t)len);
            b->name[len] = 0;
        }
    } else if (eq(f, "bid_price")) {
        b->have_bid = num && !dec_fixed(t, len, 4, &b->bid);           /* null: no bid */
    } else if (eq(f, "ask_price")) {
        b->have_ask = num && !dec_fixed(t, len, 4, &b->ask);
    } else if (eq(f, "last")) {
        b->have_last = num && !dec_fixed(t, len, 4, &b->last);
    } else if (eq(f, "underlying_price")) {
        b->have_fwd = num && !dec_fixed(t, len, 4, &b->fwd);
    } else if (eq(f, "open_interest")) {
        if (!num || dec_fixed(t, len, 0, &b->oi)) b->oi = 0;
    } else if (eq(f, "volume")) {
        if (!num || dec_fixed(t, len, 0, &b->volume)) b->volume = 0;
    } else if (eq(f, "creation_timestamp")) {
        b->have_t = num && !dec_fixed(t, len, 0, &b->t);
    }
}

static void dbook_close(void *ctx, struct jstream *js, int is_object)
{
    struct dbook_rd *b = ctx;
    if (!is_object || js->depth != 3 || !eq(js_key(js, 0), "result")) return;
    int32_t day, k;
    int call;
    if (!b->have_name || parse_deribit(b->name, (int)strlen(b->name), &day, &call, &k) || !b->have_fwd || b->fwd <= 0) {
        b->bad++;
    } else {
        int64_t ts = b->have_t && b->t > 0 ? b->t / 1000 : 0;
        if (ts > b->newest) b->newest = ts;
        if (day > b->max_day || k < b->k_lo || k > b->k_hi) {
            b->skipped++;
        } else {
            struct rec_quote_in q;
            memset(&q, 0, sizeof q);
            q.day = day;
            q.strike_milli = k;
            q.call = (uint8_t)call;
            q.root = 0;
            q.bid = b->have_bid ? btc_dollars(b->bid, b->fwd) : 0;
            q.ask = b->have_ask ? btc_dollars(b->ask, b->fwd) : 0;
            q.oi = clamp_u32(b->oi);
            q.volume = clamp_u32(b->volume);
            int32_t last = b->have_last ? btc_dollars(b->last, b->fwd) : 0;
            q.last = last > 0 ? last : REC_NONE;
            q.last_dt = REC_NONE;                   /* the summary has no time for its last trade */
            b->kept++;
            if (b->on_quote) b->on_quote(b->ctx, &q);
        }
    }
    b->have_name = b->have_bid = b->have_ask = b->have_last = b->have_fwd = b->have_t = 0;
    b->oi = b->volume = 0;
}

void dbook_rd_init(struct dbook_rd *b, int32_t max_day, int32_t k_lo, int32_t k_hi, quote_fn on_quote, void *ctx)
{
    memset(b, 0, sizeof *b);
    b->max_day = max_day;
    b->k_lo = k_lo;
    b->k_hi = k_hi;
    b->on_quote = on_quote;
    b->ctx = ctx;
    js_init(&b->js, b, dbook_scalar, dbook_close);
}

int dbook_rd_feed(struct dbook_rd *b, const char *p, int n) { return js_feed(&b->js, p, n); }
