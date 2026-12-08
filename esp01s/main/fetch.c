/* The module as the board's fetcher (docs/all_on_board.md, phase 3).  With fetch=1 in its settings it reads the
 * strategy's inputs every `every` minutes while the options trade, or at once when asked (fetch_now: the status
 * page's /fetch), and sends them to the board's processor as records (sw/lib/records.h;
 * feeds.h has the sources and their parsers), never more than the processor has room for (credit.h).  A chain
 * streams as it arrives, so that no more of it is held here than a record's worth; and before each chain the module
 * sends a REC_SYNC and waits for the processor's answer: the processor works through the symbol before - its fit, its
 * prices - for a minute or more after that symbol's chain has ended, and a download left waiting that long would be
 * closed by its server.
 *
 * The module has some 40 KB of RAM for this (main.c starts neither the relay nor mDNS with fetch=1) and a TLS
 * connection takes most of it (tls_mem.c).  The Alpaca keys are the settings' (apca_key, apca_secret) and are never
 * logged.  Every server's certificate is checked against ISRG's roots (isrg_roots.h), which every source here chains
 * to but the Treasury (treasury_roots.h: Amazon's).  Nothing of the log goes out on the processor's line (uart_link.c).
 *
 * The options trade in the regular session, 09:30-16:00 New York (Alpaca's clock: its is_open, and its next_close on
 * a day that closes early), and since 19 October 2026 (Alpaca's since 7 December) those of some names also early,
 * 07:30-09:25, and late, from the regular close for 15 minutes: the names whose asset at Alpaca has the attribute
 * "has_options_extended_hours" (F, INTC and PFE of ours on 7 December), read once a day.  In the early and late
 * sessions a cycle reads only those names.  Each name's hours go to the board in a REC_HOURS; the session in the
 * REC_CLOCK (records.h).  A module started in a late session does not know that day's close: no late session then.
 *
 * The bitcoin build (HFT_BTC: HFT_FEED=btc esp01s/scripts/build.sh) reads Deribit's public data instead (feeds_btc.h):
 * one underlying, BTC, its options European and quoted in BTC, its market never closed.  Its records are a stock's,
 * so the board's program reads them the same way: the index for the stock, the perpetual's daily closes, no
 * dividends, a flat curve at 0 (Deribit's dollar prices are undiscounted), the options streamed.  A cycle follows the
 * last as soon as it is sent; the processor's sync before the chain paces them.  No keys; Deribit's roots
 * (deribit_roots.h).
 */
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "config.h"
#include "credit.h"
#include "feeds.h"
#include "hft.h"
#include "https.h"
#include "isrg_roots.h"
#ifdef HFT_BTC
#include "deribit_roots.h"
#include "feeds_btc.h"
#else
#include "treasury_roots.h"
#endif

static const char *TAG = "fetch";
#define TRADING "https://paper-api.alpaca.markets"
#define DATA "https://data.alpaca.markets"
#define TREASURY "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/" \
                 "%d/all?type=daily_treasury_yield_curve&field_tdr_date_value=%d&page&_format=csv"
#define CHAIN_DAYS 400           /* equity.ALPACA_DAYS */
#define STALE_S (12 * 3600)      /* equity.ALPACA_STALE */
#define QUOTES_PER_REC 24        /* 24 x 42 bytes a REC_QUOTES */
#define SYNC_WAIT_MS (15u * 60 * 1000)   /* the longest the processor may take over a symbol: then on regardless */
#define STREAM_WAIT_MS 120000u   /* the longest it may take over a record while a download is open */
#define CLOCK_FAILS_MAX 30       /* the clock unreadable this many times in a row, a minute apart, Wi-Fi up: restart */
#define PROC_WAIT_MS 180000u     /* the longest to wait for the processor at a cycle's start */
#define NO_PROCESSOR_WAIT_S 300  /* the market open and no processor in step: look again this much later */
#define EARLY_FROM_S (120 * 60)  /* the options' early session: from 2 h before the regular open (07:30 New York) ... */
#define EARLY_TO_S (5 * 60)      /* ... to 5 min before it (09:25) */
#define LATE_S (15 * 60)         /* the late session: from the regular close for 15 min (16:00-16:15) */
#define STACK 8192

static struct hft_config S;
static struct credit K;
static uint32_t heard;           /* ms_now() of the processor's last word */
static volatile bool force;
struct fetch_state g_fetch;

static void doing(const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    vsnprintf(g_fetch.doing, sizeof g_fetch.doing, fmt, a);
    va_end(a);
}

void fetch_now(void)
{
    force = true;
}

/* ---- the link: the processor's counts in, records out ------------------------------------------------------------- */
static void take_commands(void)
{
    const uint8_t *p;
    size_t n;
    while ((n = link_rx_peek(&p)) > 0) {
        credit_feed(&K, p, n);
        link_rx_take(n);
        heard = ms_now();
    }
}

static void wait_counts(TickType_t ticks)     /* until the processor says something, or ticks */
{
    take_commands();
    if (link_rx_wait(ticks)) {
        take_commands();
    }
}

/* The bytes to the processor as it has room: 0; -1 the cycle is lost (the processor restarted, or another feeds it);
 * -2 no room for wait_ms (0: no limit). */
static int send_bytes(const uint8_t *p, size_t n, uint32_t wait_ms)
{
    uint32_t t0 = ms_now();
    while (n) {
        take_commands();
        if (K.abort) {
            return -1;
        }
        uint32_t room = credit_room(&K);
        if (room == 0) {
            if (wait_ms && ms_now() - t0 > wait_ms) {
                return -2;
            }
            wait_counts(pdMS_TO_TICKS(100));
            continue;
        }
        size_t m = n < room ? n : room;
        link_write(p, m);
        credit_sent(&K, (uint32_t)m);
        p += m;
        n -= m;
        g_fetch.bytes += (uint32_t)m;
        t0 = ms_now();
    }
    return 0;
}

static uint8_t rec[4 + QUOTES_PER_REC * REC_QUOTE_SIZE + 64];

static int send_rec(int type, size_t payload, uint32_t wait_ms)        /* the payload is at rec + 4 */
{
    size_t n = rec_head(rec, sizeof rec, type, payload);
    return n ? send_bytes(rec, n, wait_ms) : -2;
}

/* A REC_SYNC, then the processor's answer: 0; -1 the cycle is lost; 1 no answer in SYNC_WAIT_MS (an older program,
 * which skips the record): on all the same. */
static int sync_processor(const char *sym)
{
    uint32_t yes = K.yes;
    int r = send_rec(REC_SYNC, 0, 0);
    if (r) {
        return -1;
    }
    doing("cycle: %s: waiting for the processor", sym);
    uint32_t t0 = ms_now();
    while (K.yes == yes) {
        if (K.abort) {
            return -1;
        }
        if (ms_now() - t0 > SYNC_WAIT_MS) {
            ESP_LOGW(TAG, "%s: no answer to the sync in %u min: an older program on the processor?", sym,
                     SYNC_WAIT_MS / 60000);
            return 1;
        }
        wait_counts(pdMS_TO_TICKS(200));
    }
    return 0;
}

/* ---- HTTPS GET, the body fed to a parser as it arrives ------------------------------------------------------------ */
typedef int (*feed_fn)(void *rd, const char *p, int n);
#ifndef HFT_BTC
static int feed_curve(void *rd, const char *p, int n) { curve_rd_feed(rd, p, n); return 0; }
#endif

static void path_of(char *dst, size_t cap, const char *url)       /* the path only: no query, no keys */
{
    const char *q = strchr(url, '?');
    snprintf(dst, cap, "%.*s", q ? (int)(q - url) : (int)strlen(url), url);
}

static int last_status;                         /* the last response's HTTP status (0: none) */

/* 0: the whole of a response has gone to feed; -1 no connection, a status other than 200, or the response cut off;
 * -2 malformed; -3 the link to the processor is lost */
static int get(const char *url, int alpaca, feed_fn feed, void *rd)
{
    char host[40];
    static char keys[240];
    const char *path = strchr(url + 8, '/');                        /* https://<host>/<path> */
    snprintf(host, sizeof host, "%.*s", (int)(path - (url + 8)), url + 8);
    keys[0] = 0;
    if (alpaca) {
        snprintf(keys, sizeof keys, "APCA-API-KEY-ID: %s\r\nAPCA-API-SECRET-KEY: %s\r\n", S.apca_key, S.apca_secret);
    }
    g_fetch.requests++;
    int status, stopped;
#ifdef HFT_BTC
    int e = https_get(host, path, keys, strcmp(host, "www.deribit.com") ? ISRG_ROOTS_PEM : DERIBIT_ROOTS_PEM, 30000,
                      feed, rd, &status, &stopped);
#else
    int e = https_get(host, path, keys, strcmp(host, "home.treasury.gov") ? ISRG_ROOTS_PEM : TREASURY_ROOTS_PEM,
                      30000, feed, rd, &status, &stopped);
#endif
    tls_mem_release();
    last_status = e == HTTPS_OK ? status : 0;
    int r = e == HTTPS_OK && status == 200 ? 0 : e == HTTPS_STOPPED ? (stopped == -1 ? -2 : -3) : e == HTTPS_BAD ? -2 : -1;
    if (r) {
        char what[80];
        path_of(what, sizeof what, url);
        ESP_LOGW(TAG, "GET %s: HTTP %d, %d (%d)", what, status, r, e);
        snprintf(g_fetch.last_error, sizeof g_fetch.last_error, "%.40s: HTTP %d, %d", what + 8, status, r);
        g_fetch.errors++;
    }
    return r;
}

#ifndef HFT_BTC
static void url_token(char *dst, size_t cap, const char *tok)  /* percent-encodes a page token */
{
    size_t j = 0;
    for (const char *s = tok; *s && j + 4 < cap; s++) {
        char c = *s;
        if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-' || c == '_' ||
            c == '.' || c == '~') {
            dst[j++] = c;
        } else {
            j += (size_t)snprintf(dst + j, cap - j, "%%%02X", (unsigned char)c);
        }
    }
    dst[j] = 0;
}

static void cents_text(char *dst, size_t cap, double v)       /* v >= 0 to the cent: the SDK's C library (newlib nano)
                                                               * has no floats in its printf, %.2f gives nothing */
{
    long c = (long)(v * 100.0 + 0.5);
    snprintf(dst, cap, "%ld.%02ld", c / 100, c % 100);
}
#endif

static void date_text(char *dst, int32_t day)                  /* days since 1970 -> YYYY-MM-DD */
{
    int64_t z = (int64_t)day + 719468, era = (z >= 0 ? z : z - 146096) / 146097;
    int64_t doe = z - era * 146097, yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = yoe + era * 400, doy = doe - (365 * yoe + yoe / 4 - yoe / 100), mp = (5 * doy + 2) / 153;
    int64_t d = doy - (153 * mp + 2) / 5 + 1, m = mp + (mp < 10 ? 3 : -9);
    sprintf(dst, "%04d-%02d-%02d", (int)(y + (m <= 2)), (int)m, (int)d);
}

/* ---- one symbol's records --------------------------------------------------------------------------------------- */
static int nq_batch, link_lost;
static char url[512];

static void on_quote(void *ctx, const struct rec_quote_in *q)
{
    (void)ctx;
    if (link_lost) {
        return;
    }
    put_quote(rec + 4 + nq_batch * REC_QUOTE_SIZE, q);
    if (++nq_batch == QUOTES_PER_REC) {
        if (send_rec(REC_QUOTES, (size_t)nq_batch * REC_QUOTE_SIZE, STREAM_WAIT_MS)) {
            link_lost = 1;                                          /* the chain's download stops at the next read */
        }
        nq_batch = 0;
    }
}

#ifndef HFT_BTC
static int chain_feed(void *rd, const char *p, int n)
{
    int r = chain_rd_feed(rd, p, n);
    return r ? -1 : link_lost ? -3 : 0;
}

#define OI_PER_REC 64            /* 64 x 14 bytes a REC_OI */
static int no_batch;

static void on_oi(void *ctx, int32_t day, int32_t strike_milli, int call, int root, uint32_t oi)
{
    (void)ctx;
    if (link_lost) {
        return;
    }
    put_oi(rec + 4 + no_batch * REC_OI_SIZE, day, strike_milli, call, root, oi);
    if (++no_batch == OI_PER_REC) {
        if (send_rec(REC_OI, (size_t)no_batch * REC_OI_SIZE, STREAM_WAIT_MS)) {
            link_lost = 1;
        }
        no_batch = 0;
    }
}

static int oi_feed(void *rd, const char *p, int n)
{
    int r = oi_rd_feed(rd, p, n);
    return r ? -1 : link_lost ? -3 : 0;
}

/* the downloads but the stock's and the clock's, one at a time: they share the room */
static union {
    struct bars_rd bars;
    struct divs_rd divs;
    struct chain_rd ch;
    struct oi_rd oi;
    struct stock_rd st1;
    struct asset_rd asset;
} u;

/* a symbol's options' hours that day, UTC seconds (REC_HOURS) */
struct hours { int64_t open, until, close; };

/* 0; -1 the symbol is skipped (its stock could not be read); -2 the link (the cycle is lost).  hours: its options'
 * hours, in a session (NULL: none sent) */
static int symbol_records(const char *sym, int64_t now, int32_t today, const struct hours *hours)
{
    static char tok[200], d0[16], d1[16];
    static struct stock_rd st;
    struct bars_rd *const bars = &u.bars;
    struct divs_rd *const divs = &u.divs;
    struct chain_rd *const ch = &u.ch;
    struct oi_rd *const oi = &u.oi;
    struct stock_rd *const st1 = &u.st1;
    /* the stock: its last trade (the S of the strike filter and the chain's end), its quote */
    doing("cycle: %s: the stock", sym);
    stock_rd_init(&st);
    snprintf(url, sizeof url, DATA "/v2/stocks/%s/snapshot?feed=iex", sym);
    if (get(url, 1, (feed_fn)stock_rd_feed, &st)) {
        return -1;
    }
    int64_t S0 = st.price ? st.price : st.close;
    if (!S0) {
        return -1;
    }
    size_t n = 0;
    uint8_t *p = rec + 4;
    n += put_sym8(p + n, sym);
    n += put_i64(p + n, st.price);
    n += put_i64(p + n, st.t ? st.t : now);
    if (send_rec(REC_STOCK, n, 0)) {
        return -2;
    }
    if (hours) {                                                    /* after REC_STOCK: it begins the symbol's */
        n = put_sym8(p, sym);
        n += put_i64(p + n, hours->open);
        n += put_i64(p + n, hours->until);
        n += put_i64(p + n, hours->close);
        if (send_rec(REC_HOURS, n, 0)) {
            return -2;
        }
    }
    /* its closes before today (Market.closes: 60 days of daily bars) */
    doing("cycle: %s: daily bars", sym);
    bars_rd_init(bars, today);
    date_text(d0, today - 60);
    tok[0] = 0;
    for (int page = 0; page < 4; page++) {
        snprintf(url, sizeof url, DATA "/v2/stocks/%s/bars?timeframe=1Day&start=%s&feed=iex&adjustment=all&limit=1000%s%s",
                 sym, d0, tok[0] ? "&page_token=" : "", tok);
        bars->next_token[0] = 0;
        js_init(&bars->js, bars, bars->js.on_scalar, bars->js.on_close);
        if (get(url, 1, (feed_fn)bars_rd_feed, bars)) {
            bars->n = 0;                                            /* none, as the Python's */
            break;
        }
        if (!bars->next_token[0]) {
            break;
        }
        url_token(tok, sizeof tok, bars->next_token);
    }
    n = put_sym8(p, sym);
    n += put_u16(p + n, (uint16_t)bars->n);
    for (int i = 0; i < bars->n; i++) {
        n += put_i32(p + n, bars->day[i]);
        n += put_i64(p + n, bars->close[i]);
    }
    if (send_rec(REC_CLOSES, n, 0)) {
        return -2;
    }
    /* its cash dividends (equity.alpaca_dividend_history: 800 days back, 200 ahead) */
    doing("cycle: %s: dividends", sym);
    divs_rd_init(divs);
    date_text(d0, today - 800);
    date_text(d1, today + 200);
    snprintf(url, sizeof url, DATA "/v1/corporate-actions?symbols=%s&types=cash_dividend&start=%s&end=%s&limit=1000",
             sym, d0, d1);
    if (get(url, 1, (feed_fn)divs_rd_feed, divs)) {
        divs->n = 0;                                                /* none, as the Python's */
    }
    n = put_sym8(p, sym);
    n += put_u16(p + n, (uint16_t)divs->n);
    for (int i = 0; i < divs->n; i++) {
        n += put_i32(p + n, divs->ex_day[i]);
        n += put_i64(p + n, divs->amount[i]);
    }
    if (send_rec(REC_DIVS, n, 0)) {
        return -2;
    }
    /* the chain, streamed: expiries to CHAIN_DAYS, strikes within e^-1.2 .. e^1.2 of the stock (chain_from_alpaca) */
    double s = (double)S0 / 10000.0;
    double lo = s * 0.30119421191220214, hi = s * 3.3201169227365472;          /* e^-1.2, e^1.2 */
    char los[24], his[24];
    cents_text(los, sizeof los, lo);
    cents_text(his, sizeof his, hi);
    int32_t klo = (int32_t)(lo * 1000.0 + 0.5), khi = (int32_t)(hi * 1000.0 + 0.5);
    n = put_sym8(p, sym);
    n += put_i64(p + n, now);
    n += put_i64(p + n, 0);
    n += put_i64(p + n, 0);
    n += put_i64(p + n, 0);
    n += put_u32(p + n, REC_STREAMED);
    if (send_rec(REC_CHAIN, n, 0)) {
        return -2;
    }
    if (sync_processor(sym) < 0) {                                  /* the symbol before is done: now the download */
        return -2;
    }
    chain_rd_init(ch, sym, today + CHAIN_DAYS, klo, khi, now - STALE_S, now, on_quote, NULL);
    date_text(d0, today + CHAIN_DAYS);
    nq_batch = 0;
    link_lost = 0;
    tok[0] = 0;
    int ok = 1;
    for (int page = 0; page < 20; page++) {
        doing("cycle: %s: the chain, page %d (%d quotes)", sym, page + 1, ch->kept);
        snprintf(url, sizeof url, DATA "/v1beta1/options/snapshots/%s?expiration_date_lte=%s&strike_price_gte=%s"
                 "&strike_price_lte=%s&limit=1000%s%s", sym, d0, los, his, tok[0] ? "&page_token=" : "", tok);
        chain_rd_page(ch);
        if (get(url, 1, chain_feed, ch)) {
            ok = 0;
            break;
        }
        if (!ch->next_token[0]) {
            break;
        }
        url_token(tok, sizeof tok, ch->next_token);
    }
    if (link_lost) {
        return -2;
    }
    if (nq_batch && send_rec(REC_QUOTES, (size_t)nq_batch * REC_QUOTE_SIZE, STREAM_WAIT_MS)) {
        return -2;
    }
    nq_batch = 0;
    int64_t newest = ch->newest;                                    /* the chain's: its room goes to the next */
    int kept = ch->kept, skipped = ch->skipped, bad = ch->bad, with_oi = 0;
    /* its open interest, after the quotes it belongs to: the snapshots have none, and the strategy wants each leg's
       (min_oi); from Alpaca's contracts, the chain's expiries and strikes.  Without it the legs fail min_oi. */
    if (ok) {
        oi_rd_init(oi, sym, today + CHAIN_DAYS, klo, khi, on_oi, NULL);
        no_batch = 0;
        tok[0] = 0;
        for (int page = 0; page < 10; page++) {
            doing("cycle: %s: open interest, page %d", sym, page + 1);
            snprintf(url, sizeof url, TRADING "/v2/options/contracts?underlying_symbols=%s&expiration_date_lte=%s"
                     "&strike_price_gte=%s&strike_price_lte=%s&limit=10000%s%s", sym, d0, los, his,
                     tok[0] ? "&page_token=" : "", tok);
            oi_rd_page(oi);
            if (get(url, 1, oi_feed, oi)) {
                break;
            }
            if (!oi->next_token[0]) {
                break;
            }
            url_token(tok, sizeof tok, oi->next_token);
        }
        with_oi = oi->with_oi;
        if (link_lost) {
            return -2;
        }
        if (no_batch && send_rec(REC_OI, (size_t)no_batch * REC_OI_SIZE, STREAM_WAIT_MS)) {
            return -2;
        }
        no_batch = 0;
    }
    /* the stock again: since its first reading the processor may have worked for a minute on the symbol before, and
       its price now is what the book is valued at (strategy.Market.stock_now) */
    int64_t spot = S0, bid = st.bid, ask = st.ask;
    if (ok) {
        doing("cycle: %s: the stock now", sym);
        stock_rd_init(st1);
        snprintf(url, sizeof url, DATA "/v2/stocks/%s/snapshot?feed=iex", sym);
        if (!get(url, 1, (feed_fn)stock_rd_feed, st1) && st1->price) {
            spot = st1->price;
            bid = st1->bid;
            ask = st1->ask;
        }
    }
    n = put_sym8(p, sym);
    n += put_i64(p + n, newest ? newest : now);
    n += put_i64(p + n, ok ? spot : 0);                             /* 0: the chain is not whole, no book */
    n += put_i64(p + n, bid);
    n += put_i64(p + n, ask);
    if (send_rec(REC_CHAIN_END, n, 0)) {
        return -2;
    }
    ESP_LOGI(TAG, "%s: %d quotes (%d left out, %d unreadable), %d with open interest%s", sym, kept, skipped, bad,
             with_oi, ok ? "" : "; the chain was cut off: no book this cycle");
    return 0;
}

/* ---- the sessions ----------------------------------------------------------------------------------------------- */
static uint32_t ext_mask;                       /* the symbols whose options trade early and late (bit i: S.sym[i]) */
static int32_t ext_day = -1;                    /* the New York day ext_mask is of (-1: not read) */
static int64_t close_today;                     /* the regular session's close on close_day (Alpaca's next_close) */
static int32_t close_day = -1;
static int hours_unread;                        /* an early or late session, the names' hours not read: soon again */

static int32_t ny_day(int64_t t, int32_t utc_offset) { return (int32_t)((t + utc_offset) / 86400); }

/* which symbols' options trade early and late: each one's asset (the attribute "has_options_extended_hours"), once a
 * New York day; one that cannot be read counts as not, and all are read again next time */
static void read_extended(int32_t day)
{
    if (day == ext_day) {
        return;
    }
    uint32_t mask = 0;
    int failed = 0;
    for (int i = 0; i < S.nsym; i++) {
        doing("reading %s's hours", S.sym[i]);
        asset_rd_init(&u.asset);
        snprintf(url, sizeof url, TRADING "/v2/assets/%s", S.sym[i]);
        if (get(url, 1, (feed_fn)asset_rd_feed, &u.asset)) {
            failed = 1;
        } else if (u.asset.extended) {
            mask |= 1u << i;
        }
    }
    if (mask != ext_mask || ext_day < 0) {
        char t[80];
        size_t k = 0;
        t[0] = 0;
        for (int i = 0; i < S.nsym && k < sizeof t - 1; i++) {
            if (mask >> i & 1) {
                int w = snprintf(t + k, sizeof t - k, " %s", S.sym[i]);
                k += w > 0 ? (size_t)w : 0;
            }
        }
        ESP_LOGI(TAG, "options early and late:%s", mask ? t : " none");
    }
    ext_mask = mask;
    ext_day = failed ? -1 : day;
    g_fetch.ext_mask = mask;
}

/* the session under way (REC_SESSION_*), from Alpaca's clock and the names' hours */
static int session_now(const struct clock_rd *clk)
{
    int32_t today = ny_day(clk->now, clk->utc_offset);
    if (clk->next_close > clk->now && ny_day(clk->next_close, clk->utc_offset) == today) {
        close_today = clk->next_close;                              /* (in a late session it is the next day's) */
        close_day = today;
    }
    if (clk->is_open) {
        read_extended(today);
        g_fetch.session_end = clk->next_close;
        return REC_SESSION_OPEN;
    }
    int64_t to_open = clk->next_open - clk->now;
    int early = to_open > EARLY_TO_S && to_open <= EARLY_FROM_S;
    int late = close_day == today && clk->now >= close_today && clk->now < close_today + LATE_S;
    hours_unread = 0;
    if (!early && !late) {
        return REC_SESSION_CLOSED;
    }
    read_extended(today);
    hours_unread = ext_day != today;
    if (!ext_mask) {
        return REC_SESSION_CLOSED;
    }
    g_fetch.session_end = early ? clk->next_open - EARLY_TO_S : close_today + LATE_S;
    return early ? REC_SESSION_EARLY : REC_SESSION_LATE;
}

/* ---- a cycle ------------------------------------------------------------------------------------------------------ */
static int run_cycle(const struct clock_rd *clk, int session)
{
    int64_t now = clk->now;
    int32_t today = ny_day(now, clk->utc_offset);                   /* New York's date */
    uint8_t *p = rec + 4;
    K.abort = false;
    if (send_rec(REC_CYCLE, put_i64(p, now), 0)) {
        return -1;
    }
    int64_t open = (int64_t)today * 86400 + 9 * 3600 + 30 * 60 - clk->utc_offset;     /* 09:30 New York */
    int64_t close = session == REC_SESSION_LATE ? close_today : clk->next_close;        /* the regular close */
    size_t n = 0;
    p[n++] = (uint8_t)session;
    n += put_i64(p + n, clk->next_open);
    n += put_i64(p + n, close);
    if (send_rec(REC_CLOCK, n, 0)) {
        return -1;
    }
    /* the Treasury's curve: the newest row up to today, this year's file or last year's */
    doing("cycle: the Treasury's curve");
    static struct curve_rd cv;
    static char turl[320];
    char d[16];
    date_text(d, today);
    int year = (d[0] - '0') * 1000 + (d[1] - '0') * 100 + (d[2] - '0') * 10 + (d[3] - '0');
    curve_rd_init(&cv, today);
    for (int y = year; y >= year - 1 && !cv.done; y--) {
        snprintf(turl, sizeof turl, TREASURY, y, y);
        if (get(turl, 0, feed_curve, &cv) == 0) {
            curve_rd_feed(&cv, "\n", 1);                            /* the last line may have no end */
        }
    }
    n = put_i32(p, cv.done ? cv.day : today);
    n += put_u16(p + n, (uint16_t)cv.n);
    for (int i = 0; i < cv.n; i++) {
        n += put_u16(p + n, cv.tenor[i]);
        n += put_i32(p + n, cv.yield[i]);
    }
    if (send_rec(REC_CURVE, n, 0)) {
        return -1;
    }
    for (int i = 0; i < S.nsym; i++) {
        int ext = (int)(ext_mask >> i & 1);
        if ((session == REC_SESSION_EARLY || session == REC_SESSION_LATE) && !ext) {
            continue;                                               /* its options do not trade now */
        }
        struct hours h;
        h.open = ext ? open - EARLY_FROM_S : open;
        h.close = ext ? close + LATE_S : close;
        h.until = session == REC_SESSION_EARLY ? open - EARLY_TO_S : h.close;
        if (symbol_records(S.sym[i], now, today, session != REC_SESSION_CLOSED ? &h : NULL) == -2) {
            return -1;                                              /* the link: the processor restarted, or another */
        }
    }
    doing("cycle: the end");
    if (send_rec(REC_END, 0, 0)) {
        return -1;
    }
    return 0;
}
#else
/* ---- the bitcoin build: Deribit's BTC options (feeds_btc.h) ------------------------------------------------------- */
#define DERIBIT "https://www.deribit.com/api/v2/public"
#define BTC_SETTLE_S (8 * 3600)          /* Deribit's daily settlement, and its options' expiry: 08:00 UTC */

/* Deribit's time as the market's clock: always open, the day's close its settlement.  0, or -1 */
static int btc_clock(struct clock_rd *clk)
{
    static struct dtime_rd tr;
    dtime_rd_init(&tr);
    if (get(DERIBIT "/get_time", 0, (feed_fn)dtime_rd_feed, &tr) || !tr.now) {
        return -1;
    }
    clk->now = tr.now;
    clk->is_open = 1;
    clk->next_open = tr.now;
    clk->next_close = (tr.now - BTC_SETTLE_S) / 86400 * 86400 + 86400 + BTC_SETTLE_S;
    clk->utc_offset = 0;
    return 0;
}

static int book_feed(void *rd, const char *p, int n)
{
    int r = dbook_rd_feed(rd, p, n);
    return r ? -1 : link_lost ? -3 : 0;
}

/* BTC's records, as a stock's: 0; -1 skipped (the index could not be read); -2 the link (the cycle is lost) */
static int btc_records(int64_t now, int32_t today)
{
    static union {                              /* one download at a time: they share the room */
        struct dindex_rd ix;
        struct dcloses_rd cl;
        struct dbook_rd bk;
    } u;
    static const char sym[] = "BTC";
    uint8_t *p = rec + 4;
    size_t n;
    /* the index, the underlying's price */
    doing("cycle: BTC: the index");
    dindex_rd_init(&u.ix);
    if (get(DERIBIT "/get_index_price?index_name=btc_usd", 0, (feed_fn)dindex_rd_feed, &u.ix) || !u.ix.price) {
        return -1;
    }
    int64_t S0 = u.ix.price;
    n = put_sym8(p, sym);
    n += put_i64(p + n, S0);
    n += put_i64(p + n, now);
    if (send_rec(REC_STOCK, n, 0)) {
        return -2;
    }
    /* its closes: the perpetual's days, 61 back */
    doing("cycle: BTC: daily closes");
    dcloses_rd_init(&u.cl, now);
    snprintf(url, sizeof url, DERIBIT "/get_tradingview_chart_data?instrument_name=BTC-PERPETUAL&start_timestamp=%ld000"
             "&end_timestamp=%ld000&resolution=1D", (long)(now - 61 * 86400), (long)now);
    if (get(url, 0, (feed_fn)dcloses_rd_feed, &u.cl)) {
        u.cl.n = 0;                                                 /* none, as for a stock */
    } else {
        dcloses_rd_finish(&u.cl);
    }
    n = put_sym8(p, sym);
    n += put_u16(p + n, (uint16_t)u.cl.n);
    for (int i = 0; i < u.cl.n; i++) {
        n += put_i32(p + n, u.cl.day[i]);
        n += put_i64(p + n, u.cl.close[i]);
    }
    if (send_rec(REC_CLOSES, n, 0)) {
        return -2;
    }
    /* no dividends */
    n = put_sym8(p, sym);
    n += put_u16(p + n, 0);
    if (send_rec(REC_DIVS, n, 0)) {
        return -2;
    }
    /* the chain, streamed: expiries to CHAIN_DAYS, strikes within e^-1.2 .. e^1.2 of the index, as a stock's */
    double s = (double)S0 / 10000.0;
    double lo = s * 0.30119421191220214 * 1000.0 + 0.5, hi = s * 3.3201169227365472 * 1000.0 + 0.5;
    int32_t klo = lo < 2.0e9 ? (int32_t)lo : 2000000000, khi = hi < 2.0e9 ? (int32_t)hi : 2000000000;
    n = put_sym8(p, sym);
    n += put_i64(p + n, now);
    n += put_i64(p + n, 0);
    n += put_i64(p + n, 0);
    n += put_i64(p + n, 0);
    n += put_u32(p + n, REC_STREAMED);
    if (send_rec(REC_CHAIN, n, 0)) {
        return -2;
    }
    if (sync_processor(sym) < 0) {                                  /* the cycle before is done: now the download */
        return -2;
    }
    dbook_rd_init(&u.bk, today + CHAIN_DAYS, klo, khi, on_quote, NULL);
    nq_batch = 0;
    link_lost = 0;
    doing("cycle: BTC: the options");
    int ok = get(DERIBIT "/get_book_summary_by_currency?currency=BTC&kind=option", 0, book_feed, &u.bk) == 0;
    if (link_lost) {
        return -2;
    }
    if (nq_batch && send_rec(REC_QUOTES, (size_t)nq_batch * REC_QUOTE_SIZE, STREAM_WAIT_MS)) {
        return -2;
    }
    nq_batch = 0;
    int64_t newest = u.bk.newest;                                   /* the chain's: its room goes to the index */
    int kept = u.bk.kept, skipped = u.bk.skipped, bad = u.bk.bad;
    /* the index again: the book is valued at its price after the download, as a stock's at "the stock now" */
    int64_t spot = S0;
    if (ok) {
        doing("cycle: BTC: the index now");
        dindex_rd_init(&u.ix);
        if (!get(DERIBIT "/get_index_price?index_name=btc_usd", 0, (feed_fn)dindex_rd_feed, &u.ix) && u.ix.price) {
            spot = u.ix.price;
        }
    }
    n = put_sym8(p, sym);
    n += put_i64(p + n, newest ? newest : now);
    n += put_i64(p + n, ok ? spot : 0);                             /* 0: the chain is not whole, no book */
    n += put_i64(p + n, 0);
    n += put_i64(p + n, 0);
    if (send_rec(REC_CHAIN_END, n, 0)) {
        return -2;
    }
    ESP_LOGI(TAG, "BTC: %d quotes (%d left out, %d unreadable)%s", kept, skipped, bad,
             ok ? "" : "; the chain was cut off: no book this cycle");
    return 0;
}

static int session_now(const struct clock_rd *clk)                 /* never closed */
{
    g_fetch.session_end = clk->next_close;
    return REC_SESSION_OPEN;
}

static int run_cycle(const struct clock_rd *clk, int session)
{
    (void)session;
    int64_t now = clk->now;
    int32_t today = (int32_t)(now / 86400);                         /* the UTC date */
    uint8_t *p = rec + 4;
    K.abort = false;
    if (send_rec(REC_CYCLE, put_i64(p, now), 0)) {
        return -1;
    }
    size_t n = 0;
    p[n++] = (uint8_t)clk->is_open;
    n += put_i64(p + n, clk->next_open);
    n += put_i64(p + n, clk->next_close);
    if (send_rec(REC_CLOCK, n, 0)) {
        return -1;
    }
    /* the rates: Deribit's dollar prices are undiscounted (feeds_btc.h), so the board's curve is flat at 0 */
    n = put_i32(p, today);
    n += put_u16(p + n, (uint16_t)REC_NTENOR);
    for (int i = 0; i < REC_NTENOR; i++) {
        n += put_u16(p + n, (uint16_t)i);
        n += put_i32(p + n, 0);
    }
    if (send_rec(REC_CURVE, n, 0)) {
        return -1;
    }
    if (btc_records(now, today) == -2) {
        return -1;                                                  /* the link: the processor restarted, or another */
    }
    doing("cycle: the end");
    if (send_rec(REC_END, 0, 0)) {
        return -1;
    }
    return 0;
}
#endif

static void fmt_utc(char *dst, size_t cap, int64_t t)
{
    if (t <= 0) {
        snprintf(dst, cap, "-");
        return;
    }
    int32_t day = (int32_t)(t / 86400);
    int s = (int)(t % 86400);
    char d[16];
    date_text(d, day);
    snprintf(dst, cap, "%s %02d:%02d UTC", d, s / 3600, s / 60 % 60);
}

#ifndef HFT_BTC
/* Alpaca refused the keys (the clock: HTTP 401 or 403), or the settings have none: nothing more is asked of it.  The
 * Wi-Fi side leaves the network for the setup network, where new keys are saved; that restarts the module. */
static void keys_refused(int status)
{
    g_fetch.keys_refused = status;
    if (status > 0) {
        ESP_LOGW(TAG, "Alpaca refused the keys (HTTP %d): new ones on the setup network", status);
        doing("Alpaca refused the keys (HTTP %d): new ones on HFT-C5G-SETUP's page", status);
    } else {
        doing("no Alpaca keys saved: they go on HFT-C5G-SETUP's page");
    }
    wifi_keys_refused();
}
#endif

static void fetch_task(void *arg)
{
    (void)arg;
    static struct clock_rd clk;
    uint32_t next = ms_now();                   /* when to look at the clock again */
    uint32_t starts_seen = 0;
    int was_session = -1, clock_fails = 0;
    static const char *const SESSION[] = {"closed", "open", "open early", "open late"};
    link_set_reader(xTaskGetCurrentTaskHandle());
    for (;;) {
        /* the time to look again, Wi-Fi, or a cycle asked for; a restarted processor is given a cycle soon */
        while (g_wifi != WIFI_UP || (!force && (int32_t)(ms_now() - next) < 0)) {
            if (K.starts != starts_seen) {
                starts_seen = K.starts;
                if (g_fetch.is_open && (int32_t)(next - ms_now()) > 3000) {
                    next = ms_now() + 3000;
                }
            }
            if (g_wifi != WIFI_UP) {
                doing("waiting for Wi-Fi");
            }
            g_fetch.stack_free = uxTaskGetStackHighWaterMark(NULL);
            wait_counts(pdMS_TO_TICKS(1000));
        }
        /* the market's clock */
#ifdef HFT_BTC
        doing("reading Deribit's clock");
        if (btc_clock(&clk)) {
#else
        doing("reading the market's clock");
        clock_rd_init(&clk);
        if (get(TRADING "/v2/clock", 1, (feed_fn)clock_rd_feed, &clk) || !clk.now) {
#endif
            g_fetch.clock_ok = 0;
#ifndef HFT_BTC
            if (last_status == 401 || last_status == 403) {
                keys_refused(last_status);
                for (;;) {
                    wait_counts(pdMS_TO_TICKS(60000));              /* until new keys restart the module */
                }
            }
#endif
            next = ms_now() + 60000;
            doing("the clock could not be read: again in a minute");
            if (++clock_fails >= CLOCK_FAILS_MAX) {                 /* memory in pieces, sockets gone: start afresh */
                ESP_LOGE(TAG, "the clock could not be read %d times running: restarting", clock_fails);
                esp_restart();
            }
            continue;
        }
        clock_fails = 0;
        g_fetch.clock_ok = 1;
        g_fetch.clock_at = clk.now;
        g_fetch.next_open = clk.next_open;
        g_fetch.next_close = clk.next_close;
        int session = session_now(&clk);                            /* (once a day, it reads the names' hours) */
        g_fetch.session = session;
        g_fetch.is_open = session != REC_SESSION_CLOSED;
        if (session != was_session) {
            char t[32];
            fmt_utc(t, sizeof t, session ? g_fetch.session_end : clk.next_open);
            ESP_LOGI(TAG, "the market is %s (%s %s)", SESSION[session], session ? "until" : "opens", t);
            was_session = session;
        }
        if (session == REC_SESSION_CLOSED && !force) {
            int64_t at = clk.next_open;
#ifndef HFT_BTC
            if (at - EARLY_FROM_S > clk.now) {
                at -= EARLY_FROM_S;                                 /* the early session, of some names' options */
            }
#endif
            int64_t w = at > clk.now ? at - clk.now : 600;
            if (w > 1800) {
                w = 1800;                                           /* look at the clock again within 30 min */
            }
#ifndef HFT_BTC
            if (hours_unread && w > 60) {
                w = 60;                                             /* the names' hours again in a minute */
            }
#endif
            if (w < 30) {
                w = 30;
            }
            next = ms_now() + (uint32_t)w * 1000;
            char t[32];
            fmt_utc(t, sizeof t, at);
            if (at == clk.next_open) {
                doing("the market is closed: it opens %s", t);
            } else {
                doing("the market is closed: early options from %s", t);
            }
            continue;
        }
        /* the processor in step, and there now: waiting for a cycle it says so every second (working on the end of the
         * last one, nothing for a minute or two); without a word from it nothing is sent */
        uint32_t t0 = ms_now();
        bool there = false;
        while (!there && ms_now() - t0 < PROC_WAIT_MS) {
            doing("waiting for the processor (no counts from it yet)");
            wait_counts(pdMS_TO_TICKS(500));
            there = K.synced && (int32_t)(heard - t0) > 0;
        }
        if (!there) {
            force = false;                                          /* asked for: ask again once it is there */
            next = ms_now() + (uint32_t)NO_PROCESSOR_WAIT_S * 1000;
            doing("no processor in step: the market %s, again in %d min", session ? SESSION[session] : "closed (asked for)",
                  NO_PROCESSOR_WAIT_S / 60);
            continue;
        }
        /* the cycle */
        bool forced = force;
        force = false;
        uint32_t c0 = ms_now();
        g_fetch.last_start = clk.now;
        g_fetch.start_ms = c0;
        g_fetch.under_way = 1;
        starts_seen = K.starts;
        ESP_LOGI(TAG, "a cycle%s, the market %s", forced ? " (asked for)" : "", SESSION[session]);
        int r = run_cycle(&clk, session);
        uint32_t secs = (ms_now() - c0) / 1000;
        g_fetch.last_end = clk.now + secs;
        g_fetch.under_way = 0;
        if (r) {
            g_fetch.cut++;
            ESP_LOGW(TAG, "the cycle was cut off after %u s (%s)", (unsigned)secs,
                     K.starts != starts_seen ? "the processor restarted" : "another feeds the processor");
        } else {
            g_fetch.cycles++;
            ESP_LOGI(TAG, "the cycle sent in %u s", (unsigned)secs);
        }
#ifdef HFT_BTC
        next = ms_now() + 5000;                     /* around the clock: the next at once (its sync paces it) */
#else
        uint32_t every = (uint32_t)S.every * 60000;
        next = c0 + every;
        if ((int32_t)(next - ms_now()) < 5000) {
            next = ms_now() + 5000;
        }
#endif
        doing("waiting: the next cycle in %u s", (unsigned)((next - ms_now()) / 1000));
    }
}

void fetch_status(char *b, size_t cap, int *np)
{
    int n = *np;
#define OUT(...) do { if ((size_t)n < cap) n += snprintf(b + n, cap - (size_t)n, __VA_ARGS__); } while (0)
    char t0[32], t1[32];
    OUT("fetcher   %s\n", g_fetch.doing[0] ? g_fetch.doing : "starting");
#ifdef HFT_BTC
    OUT("          the bitcoin build: BTC options from Deribit, a cycle as soon as the last is sent\n");
#else
    OUT("          every %u min while the options trade; %d symbols:", S.every, S.nsym);
    for (int i = 0; i < S.nsym; i++) {
        OUT(" %s", S.sym[i]);
    }
    OUT("\n");
    if (g_fetch.ext_mask) {
        OUT("          also early (07:30-09:25 New York) and late (16:00-16:15):");
        for (int i = 0; i < S.nsym; i++) {
            if (g_fetch.ext_mask >> i & 1) {
                OUT(" %s", S.sym[i]);
            }
        }
        OUT("\n");
    }
#endif
    if (g_fetch.clock_ok) {
        static const char *const SESSION[] = {"closed", "open", "open early", "open late"};
        fmt_utc(t0, sizeof t0, g_fetch.session ? g_fetch.session_end : g_fetch.next_open);
        fmt_utc(t1, sizeof t1, g_fetch.clock_at);
        OUT("market    %s (%s %s; the clock read %s)\n", SESSION[g_fetch.session & 3],
            g_fetch.session ? "until" : "opens", t0, t1);
    } else {
        OUT("market    the clock not read yet\n");
    }
    OUT("cycles    %u sent, %u cut off", (unsigned)g_fetch.cycles, (unsigned)g_fetch.cut);
    if (g_fetch.under_way) {                                        /* (its end not known yet) */
        fmt_utc(t0, sizeof t0, g_fetch.last_start);
        OUT("; one under way since %s, %u s so far", t0, (unsigned)((ms_now() - g_fetch.start_ms) / 1000));
    } else if (g_fetch.last_start) {
        fmt_utc(t0, sizeof t0, g_fetch.last_start);
        OUT("; the last began %s and took %d s", t0, (int)(g_fetch.last_end - g_fetch.last_start));
    }
    OUT("\n");
    OUT("requests  %u, %u failed%s%s\n", (unsigned)g_fetch.requests, (unsigned)g_fetch.errors,
        g_fetch.last_error[0] ? "; the last: " : "", g_fetch.last_error);
    OUT("processor %s; %u bytes sent to it; %u syncs answered; %u starts seen, %u counts not ours\n",
        K.synced ? "in step" : "not in step (no counts, or not yet idle)", (unsigned)g_fetch.bytes,
        (unsigned)K.yes, (unsigned)K.starts, (unsigned)K.foreign);
    OUT("tls       %u allocations refused", (unsigned)g_tls.fails);
    if (g_tls.fails) {
        OUT(" (the last %u bytes)", (unsigned)g_tls.fail_len);
    }
    OUT("; the largest record buffer %u bytes; the heap at least %u bytes free after one of its allocations\n",
        (unsigned)g_tls.big_max, (unsigned)g_tls.free_min);
    OUT("          the fetch task's stack: at least %u of %u bytes free\n", (unsigned)g_fetch.stack_free, STACK);
#undef OUT
    *np = n;
}

void fetch_start(const struct hft_config *cfg)
{
    S = *cfg;
    credit_init(&K);
    if (!S.fetch) {
        return;
    }
#ifndef HFT_BTC
    if (!S.apca_key[0] || !S.apca_secret[0] || !S.nsym) {
        ESP_LOGW(TAG, "fetch=1 needs apca_key, apca_secret and symbols in the settings: not fetching");
        doing("not fetching: the settings lack the keys or the symbols");
        if (S.nsym && (!S.apca_key[0] || !S.apca_secret[0])) {
            keys_refused(-1);                                       /* the keys can be given on the setup page */
        }
        return;
    }
#endif
    tls_mem_init();
#ifdef HFT_BTC
    ESP_LOGI(TAG, "fetching BTC options from Deribit for the board's processor, a cycle as soon as the last is sent");
#else
    ESP_LOGI(TAG, "fetching %d symbols every %u min for the board's processor", S.nsym, S.every);
#endif
    xTaskCreate(fetch_task, "fetch", STACK, NULL, 5, NULL);
}
