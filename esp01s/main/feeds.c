/* The feeds' parsers (feeds.h). */
#include <string.h>

#include "feeds.h"

static int eq(const char *a, const char *b) { return strcmp(a, b) == 0; }

static uint32_t to_u32(const char *t, int len)          /* a size: its integer part, 0 if none or negative */
{
    int64_t v;
    if (dec_fixed(t, len, 0, &v) || v < 0) return 0;
    return v > 0xFFFFFFFFLL ? 0xFFFFFFFFu : (uint32_t)v;
}

/* ---- the option chain: {"snapshots": {"<OCC>": {"latestQuote": {"bp", "ap", "bs", "as", "t"},
 *      "latestTrade": {"p"}, ...}, ...}, "next_page_token": ...} ---------------------------------------------- */
static void chain_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct chain_rd *c = ctx;
    if (js->depth == 1 && eq(js_key(js, 0), "next_page_token")) {
        if (kind == JS_STRING && len < JS_TEXT) memcpy(c->next_token, t, len + 1);
        return;
    }
    if (js->depth != 4 || !eq(js_key(js, 0), "snapshots")) return;
    const char *obj = js_key(js, 2), *f = js_key(js, 3);
    if (eq(obj, "latestQuote")) {
        if (eq(f, "bp")) c->have_bp = !dec_fixed(t, len, 4, &c->bp);
        else if (eq(f, "ap")) c->have_ap = !dec_fixed(t, len, 4, &c->ap);
        else if (eq(f, "bs")) c->bs = to_u32(t, len);
        else if (eq(f, "as")) c->as = to_u32(t, len);
        else if (eq(f, "t")) c->have_t = !parse_iso(t, len, &c->t);
    } else if (eq(obj, "latestTrade")) {
        if (eq(f, "p")) c->have_p = !dec_fixed(t, len, 4, &c->last);
        else if (eq(f, "t")) c->have_lt = !parse_iso(t, len, &c->lt);
    }
}

static void chain_close(void *ctx, struct jstream *js, int is_object)
{
    struct chain_rd *c = ctx;
    if (!is_object || js->depth != 3 || !eq(js_key(js, 0), "snapshots")) return;
    const char *occ = js_key(js, 1);                /* the option's object closes: one quote */
    int rl, call;
    int32_t day, k;
    if (parse_occ(occ, (int)strlen(occ), &rl, &day, &call, &k) || !c->have_t) {
        c->bad++;
    } else {
        if (c->t > c->newest) c->newest = c->t;
        if (day > c->max_day || k < c->k_lo || k > c->k_hi || c->t < c->min_t) {
            c->skipped++;
        } else {
            struct rec_quote_in q;
            memset(&q, 0, sizeof q);
            q.day = day;
            q.strike_milli = k;
            q.call = (uint8_t)call;
            q.root = !(rl == (int)strlen(c->root) && memcmp(occ, c->root, rl) == 0);
            q.bid = (c->have_bp && c->bp > 0 && c->bp < 0x7FFFFFFF) ? (int32_t)c->bp : 0;
            q.ask = (c->have_ap && c->ap > 0 && c->ap < 0x7FFFFFFF) ? (int32_t)c->ap : 0;
            q.bid_size = c->bs;
            q.ask_size = c->as;
            q.last = (c->have_p && c->last > 0 && c->last < 0x7FFFFFFF) ? (int32_t)c->last : REC_NONE;
            int64_t dt = c->lt - c->t0;
            q.last_dt = (q.last != REC_NONE && c->have_lt && dt > -0x7FFFFFFF && dt < 0x7FFFFFFF) ? (int32_t)dt : REC_NONE;
            c->kept++;
            if (c->on_quote) c->on_quote(c->ctx, &q);
        }
    }
    c->have_bp = c->have_ap = c->have_t = c->have_p = c->have_lt = 0;
    c->bs = c->as = 0;
}

void chain_rd_init(struct chain_rd *c, const char *root, int32_t max_day, int32_t k_lo, int32_t k_hi, int64_t min_t,
                   int64_t t0, quote_fn on_quote, void *ctx)
{
    memset(c, 0, sizeof *c);
    strncpy(c->root, root, sizeof c->root - 1);
    c->max_day = max_day;
    c->k_lo = k_lo;
    c->k_hi = k_hi;
    c->min_t = min_t;
    c->t0 = t0;
    c->on_quote = on_quote;
    c->ctx = ctx;
    chain_rd_page(c);
}

void chain_rd_page(struct chain_rd *c)
{
    js_init(&c->js, c, chain_scalar, chain_close);
    c->next_token[0] = 0;
}

int chain_rd_feed(struct chain_rd *c, const char *p, int n) { return js_feed(&c->js, p, n); }

/* ---- the chain's open interest: {"option_contracts": [{"symbol", "open_interest", ...}, ...],
 *      "next_page_token": ...}; open_interest a string, or null when there is none ------------------------------ */
static void oi_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct oi_rd *r = ctx;
    if (js->depth == 1 && eq(js_key(js, 0), "next_page_token")) {
        if (kind == JS_STRING && len < JS_TEXT) memcpy(r->next_token, t, len + 1);
        return;
    }
    if (js->depth != 3 || !eq(js_key(js, 0), "option_contracts")) return;
    const char *f = js_key(js, 2);
    if (eq(f, "symbol")) {
        r->have_occ = kind == JS_STRING && len < (int)sizeof r->occ;
        if (r->have_occ) memcpy(r->occ, t, len + 1);
    } else if (eq(f, "open_interest")) {
        r->have_oi = kind != JS_LITERAL;
        r->oi = r->have_oi ? to_u32(t, len) : 0;
    }
}

static void oi_close(void *ctx, struct jstream *js, int is_object)
{
    struct oi_rd *r = ctx;
    if (!is_object || js->depth != 3 || !eq(js_key(js, 0), "option_contracts")) return;
    int rl, call;
    int32_t day, k;
    r->n++;
    if (!r->have_occ || parse_occ(r->occ, (int)strlen(r->occ), &rl, &day, &call, &k)) {
        r->bad++;
    } else if (r->have_oi && r->oi > 0 && day <= r->max_day && k >= r->k_lo && k <= r->k_hi) {
        r->with_oi++;
        if (r->on_oi) {
            int root = !(rl == (int)strlen(r->root) && memcmp(r->occ, r->root, rl) == 0);
            r->on_oi(r->ctx, day, k, call, root, r->oi);
        }
    }
    r->have_occ = r->have_oi = 0;
    r->oi = 0;
}

void oi_rd_init(struct oi_rd *r, const char *root, int32_t max_day, int32_t k_lo, int32_t k_hi, oi_fn on_oi,
                void *ctx)
{
    memset(r, 0, sizeof *r);
    strncpy(r->root, root, sizeof r->root - 1);
    r->max_day = max_day;
    r->k_lo = k_lo;
    r->k_hi = k_hi;
    r->on_oi = on_oi;
    r->ctx = ctx;
    oi_rd_page(r);
}

void oi_rd_page(struct oi_rd *r)
{
    js_init(&r->js, r, oi_scalar, oi_close);
    r->next_token[0] = 0;
}

int oi_rd_feed(struct oi_rd *r, const char *p, int n) { return js_feed(&r->js, p, n); }

/* ---- the stock's snapshot: {"latestTrade": {"p", "t"}, "latestQuote": {"bp", "ap"}, "dailyBar": {"c"}} ------- */
static void stock_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct stock_rd *s = ctx;
    (void)kind;
    if (js->depth != 2) return;
    const char *obj = js_key(js, 0), *f = js_key(js, 1);
    int64_t v;
    if (eq(obj, "latestTrade")) {
        if (eq(f, "p") && !dec_fixed(t, len, 4, &v)) s->price = v;
        else if (eq(f, "t")) parse_iso(t, len, &s->t);
    } else if (eq(obj, "latestQuote")) {
        if (eq(f, "bp") && !dec_fixed(t, len, 4, &v)) s->bid = v;
        else if (eq(f, "ap") && !dec_fixed(t, len, 4, &v)) s->ask = v;
    } else if (eq(obj, "dailyBar") && eq(f, "c") && !dec_fixed(t, len, 4, &v)) {
        s->close = v;
    }
}

void stock_rd_init(struct stock_rd *s)
{
    memset(s, 0, sizeof *s);
    js_init(&s->js, s, stock_scalar, 0);
}

int stock_rd_feed(struct stock_rd *s, const char *p, int n) { return js_feed(&s->js, p, n); }

/* ---- daily bars: {"bars": [{"t", "c", ...}, ...], "next_page_token": ...} --------------------------------------- */
static void bars_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct bars_rd *b = ctx;
    if (js->depth == 1 && eq(js_key(js, 0), "next_page_token")) {
        if (kind == JS_STRING && len < JS_TEXT) memcpy(b->next_token, t, len + 1);
        return;
    }
    if (js->depth != 3 || !eq(js_key(js, 0), "bars")) return;
    const char *f = js_key(js, 2);
    if (eq(f, "t")) b->have_day = !parse_date(t, len, &b->cur_day);           /* the date of t, as the Python's */
    else if (eq(f, "c")) b->have_close = !dec_fixed(t, len, 4, &b->cur_close);
}

static void bars_close(void *ctx, struct jstream *js, int is_object)
{
    struct bars_rd *b = ctx;
    if (!is_object || js->depth != 3 || !eq(js_key(js, 0), "bars")) return;
    if (b->have_day && b->have_close && b->cur_day < b->before) {
        if (b->n == CLOSES_MAX) {                   /* the newest CLOSES_MAX */
            memmove(b->day, b->day + 1, sizeof b->day - sizeof b->day[0]);
            memmove(b->close, b->close + 1, sizeof b->close - sizeof b->close[0]);
            b->n--;
        }
        b->day[b->n] = b->cur_day;
        b->close[b->n] = b->cur_close;
        b->n++;
    }
    b->have_day = b->have_close = 0;
}

void bars_rd_init(struct bars_rd *b, int32_t before)
{
    memset(b, 0, sizeof *b);
    b->before = before;
    js_init(&b->js, b, bars_scalar, bars_close);
}

int bars_rd_feed(struct bars_rd *b, const char *p, int n) { return js_feed(&b->js, p, n); }

/* ---- cash dividends: {"corporate_actions": {"cash_dividends": [{"ex_date", "rate", "special", "foreign"}]}} --- */
static void divs_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct divs_rd *d = ctx;
    if (js->depth != 4 || !eq(js_key(js, 0), "corporate_actions") || !eq(js_key(js, 1), "cash_dividends")) return;
    const char *f = js_key(js, 3);
    if (eq(f, "ex_date")) d->have_day = !parse_date(t, len, &d->cur_day);
    else if (eq(f, "rate")) d->have_rate = !dec_fixed(t, len, 6, &d->cur_rate);
    else if (eq(f, "special")) d->special = kind == JS_LITERAL && t[0] == 't';
    else if (eq(f, "foreign")) d->foreign = kind == JS_LITERAL && t[0] == 't';
}

static void divs_close(void *ctx, struct jstream *js, int is_object)
{
    struct divs_rd *d = ctx;
    if (!is_object || js->depth != 4 || !eq(js_key(js, 1), "cash_dividends")) return;
    if (d->have_day && d->have_rate && !d->special && !d->foreign && d->n < DIVS_MAX) {
        d->ex_day[d->n] = d->cur_day;
        d->amount[d->n] = d->cur_rate;
        d->n++;
    }
    d->have_day = d->have_rate = d->special = d->foreign = 0;
}

void divs_rd_init(struct divs_rd *d)
{
    memset(d, 0, sizeof *d);
    js_init(&d->js, d, divs_scalar, divs_close);
}

int divs_rd_feed(struct divs_rd *d, const char *p, int n) { return js_feed(&d->js, p, n); }

/* ---- the clock: {"timestamp", "is_open", "next_open", "next_close"} -------------------------------------------- */
static void clock_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct clock_rd *c = ctx;
    if (js->depth != 1) return;
    const char *f = js_key(js, 0);
    if (eq(f, "is_open")) c->is_open = kind == JS_LITERAL && t[0] == 't';
    else if (eq(f, "timestamp")) {
        if (!parse_iso(t, len, &c->now) && len >= 6 && (t[len - 6] == '+' || t[len - 6] == '-') && t[len - 3] == ':') {
            int32_t off = ((t[len - 5] - '0') * 10 + (t[len - 4] - '0')) * 3600 + ((t[len - 2] - '0') * 10 + (t[len - 1] - '0')) * 60;
            c->utc_offset = t[len - 6] == '-' ? -off : off;
        }
    }
    else if (eq(f, "next_open")) parse_iso(t, len, &c->next_open);
    else if (eq(f, "next_close")) parse_iso(t, len, &c->next_close);
}

void clock_rd_init(struct clock_rd *c)
{
    memset(c, 0, sizeof *c);
    js_init(&c->js, c, clock_scalar, 0);
}

int clock_rd_feed(struct clock_rd *c, const char *p, int n) { return js_feed(&c->js, p, n); }

/* ---- an asset: {"symbol", ..., "attributes": ["has_options", "has_options_extended_hours", ...]} -------------- */
static void asset_scalar(void *ctx, struct jstream *js, const char *t, int len, int kind)
{
    struct asset_rd *a = ctx;
    (void)len;
    if (js->depth == 2 && kind == JS_STRING && eq(js_key(js, 0), "attributes") && eq(t, "has_options_extended_hours"))
        a->extended = 1;
}

void asset_rd_init(struct asset_rd *a)
{
    memset(a, 0, sizeof *a);
    js_init(&a->js, a, asset_scalar, 0);
}

int asset_rd_feed(struct asset_rd *a, const char *p, int n) { return js_feed(&a->js, p, n); }

/* ---- the Treasury's CSV ------------------------------------------------------------------------------------------ */
static const char *const TENOR_NAMES[REC_NTENOR] = {"1 Mo", "1.5 Month", "2 Mo", "3 Mo", "4 Mo", "6 Mo", "1 Yr",
                                                    "2 Yr", "3 Yr", "5 Yr", "7 Yr", "10 Yr", "20 Yr", "30 Yr"};

/* the line's fields, quotes removed, one at a time: its start and length */
static int field(const char *line, int len, int *pos, const char **f, int *flen)
{
    int i = *pos;
    if (i > len) return 0;
    int q = i < len && line[i] == '"';
    int a = i + q, b = a;
    while (b < len && (q ? line[b] != '"' : line[b] != ',')) b++;
    *f = line + a;
    *flen = b - a;
    i = b + q;
    while (i < len && line[i] != ',') i++;
    *pos = i + 1;
    return 1;
}

static void curve_line(struct curve_rd *c)
{
    const char *f;
    int fl, pos = 0, col = 0;
    if (!c->header) {
        c->header = 1;
        while (field(c->line, c->len, &pos, &f, &fl) && col < 20) {
            c->col_tenor[col] = -1;
            for (int k = 0; k < REC_NTENOR; k++)
                if ((int)strlen(TENOR_NAMES[k]) == fl && memcmp(f, TENOR_NAMES[k], fl) == 0) c->col_tenor[col] = k;
            col++;
        }
        c->ncol = col;
        return;
    }
    int mo, d, y;
    if (!field(c->line, c->len, &pos, &f, &fl) || fl != 10 || f[2] != '/' || f[5] != '/') return;
    mo = (f[0] - '0') * 10 + (f[1] - '0');
    d = (f[3] - '0') * 10 + (f[4] - '0');
    y = (f[6] - '0') * 1000 + (f[7] - '0') * 100 + (f[8] - '0') * 10 + (f[9] - '0');
    int32_t day = (int32_t)days_from_civil(y, mo, d);
    if (day > c->until || (c->done && day <= c->day)) return;       /* the newest row up to the day */
    c->day = day;
    c->done = 1;
    c->n = 0;
    col = 1;
    while (field(c->line, c->len, &pos, &f, &fl) && col < c->ncol) {
        int k = c->col_tenor[col++];
        int64_t v;
        if (k < 0 || !fl || dec_fixed(f, fl, 4, &v)) continue;     /* a blank tenor is left out (board_records) */
        c->tenor[c->n] = (uint16_t)k;
        c->yield[c->n] = (int32_t)v;
        c->n++;
    }
}

void curve_rd_init(struct curve_rd *c, int32_t until)
{
    memset(c, 0, sizeof *c);
    c->until = until;
}

void curve_rd_feed(struct curve_rd *c, const char *p, int n)
{
    for (int i = 0; i < n; i++) {
        char ch = p[i];
        if (ch == '\n') {
            if (!c->overlong) curve_line(c);
            c->len = 0;
            c->overlong = 0;
        } else if (ch != '\r') {
            if (c->len < (int)sizeof c->line) c->line[c->len++] = ch;
            else c->overlong = 1;
        }
    }
}
