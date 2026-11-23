/* The module as the board's fetcher (docs/all_on_board.md, phase 3).  With fetch=1 in its settings and no client on
 * the relay, it reads the strategy's inputs every `every` minutes while the market is open (Alpaca's clock) and
 * sends them to the board's processor as records (sw/lib/records.h; feeds.h has the sources and their parsers),
 * never more than the processor has asked for: it sends 'K' and a 16-bit count whenever its receive buffer has
 * room (sw/plat_board.c), since it may compute for a minute between reads.  A chain streams as it arrives, so
 * that no more of it is held here than a record's worth: the module has some 40 KB of RAM and a TLS connection
 * takes 25 of them.
 *
 * The Alpaca keys are the settings' (apca_key, apca_secret) and are never logged.  Every server's certificate is
 * checked against ISRG's roots (isrg_roots.h), which every source here chains to.  While fetching, RUN_n stays low:
 * the log never goes out on the processor's line.
 */
#include <stdio.h>
#include <string.h>

#include "esp_http_client.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "config.h"
#include "feeds.h"
#include "hft.h"
#include "isrg_roots.h"

static const char *TAG = "fetch";
#define TRADING "https://paper-api.alpaca.markets"
#define DATA "https://data.alpaca.markets"
#define TREASURY "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/" \
                 "%d/all?type=daily_treasury_yield_curve&field_tdr_date_value=%d&page&_format=csv"
#define CHAIN_DAYS 400           /* equity.ALPACA_DAYS */
#define STALE_S (12 * 3600)      /* equity.ALPACA_STALE */
#define QUOTES_PER_REC 24        /* 24 x 42 bytes a REC_QUOTES */

static struct hft_config S;
static uint32_t credit;          /* bytes the processor has asked for and not had */
static uint8_t cmd[3];
static int ncmd;
struct fetch_state g_fetch;

/* ---- the link: the processor's requests in, records out ---------------------------------------------------- */
static void take_commands(void)
{
    const uint8_t *p;
    size_t n;
    while ((n = link_rx_peek(&p)) > 0) {
        for (size_t i = 0; i < n; i++) {
            if (ncmd == 0 && p[i] != 'K') continue;                 /* in step again at the next 'K' */
            cmd[ncmd++] = p[i];
            if (ncmd == 3) {
                credit += (uint32_t)cmd[1] | ((uint32_t)cmd[2] << 8);
                ncmd = 0;
            }
        }
        link_rx_take(n);
    }
}

static int send_bytes(const uint8_t *p, size_t n)
{
    while (n) {
        if (relay_busy()) return -1;                                /* a client has the link now */
        take_commands();
        if (!credit) {
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }
        size_t m = n < credit ? n : credit;
        link_write(p, m);
        p += m;
        n -= m;
        credit -= (uint32_t)m;
        g_fetch.bytes += (uint32_t)m;
    }
    return 0;
}

static uint8_t rec[4 + QUOTES_PER_REC * REC_QUOTE_SIZE + 64];

static int send_rec(int type, size_t payload)            /* the payload is at rec + 4 */
{
    size_t n = rec_head(rec, sizeof rec, type, payload);
    return n ? send_bytes(rec, n) : -1;
}

/* ---- HTTPS GET, the body fed to a parser as it arrives ----------------------------------------------------------- */
typedef int (*feed_fn)(void *rd, const char *p, int n);
static int feed_curve(void *rd, const char *p, int n) { curve_rd_feed(rd, p, n); return 0; }

static int get(const char *url, int alpaca, feed_fn feed, void *rd)
{
    esp_http_client_config_t cfg = {
        .url = url, .cert_pem = ISRG_ROOTS_PEM, .timeout_ms = 30000, .buffer_size = 1536, .buffer_size_tx = 1024,
    };
    esp_http_client_handle_t h = esp_http_client_init(&cfg);
    if (!h) return -1;
    esp_http_client_set_header(h, "User-Agent", "Mozilla/5.0 (heston-fpga)");
    esp_http_client_set_header(h, "Accept", "application/json");
    if (alpaca) {
        esp_http_client_set_header(h, "APCA-API-KEY-ID", S.apca_key);
        esp_http_client_set_header(h, "APCA-API-SECRET-KEY", S.apca_secret);
    }
    int r = -1, status = 0;
    if (esp_http_client_open(h, 0) == ESP_OK && esp_http_client_fetch_headers(h) >= 0) {
        status = esp_http_client_get_status_code(h);
        if (status == 200) {
            static char buf[1024];
            int n;
            r = 0;
            while ((n = esp_http_client_read(h, buf, sizeof buf)) > 0) {
                if (feed(rd, buf, n)) { r = -2; break; }
                if (relay_busy()) { r = -3; break; }
            }
            if (n < 0) r = -1;
        }
    }
    esp_http_client_close(h);
    esp_http_client_cleanup(h);
    if (r) {
        const char *q = strchr(url, '?');                           /* the path only: no query, no keys */
        ESP_LOGW(TAG, "GET %.*s: HTTP %d, %d", q ? (int)(q - url) : (int)strlen(url), url, status, r);
        g_fetch.errors++;
    }
    return r;
}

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

static void date_text(char *dst, int32_t day)                  /* days since 1970 -> YYYY-MM-DD */
{
    int64_t z = (int64_t)day + 719468, era = (z >= 0 ? z : z - 146096) / 146097;
    int64_t doe = z - era * 146097, yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = yoe + era * 400, doy = doe - (365 * yoe + yoe / 4 - yoe / 100), mp = (5 * doy + 2) / 153;
    int64_t d = doy - (153 * mp + 2) / 5 + 1, m = mp + (mp < 10 ? 3 : -9);
    sprintf(dst, "%04d-%02d-%02d", (int)(y + (m <= 2)), (int)m, (int)d);
}

/* ---- one symbol's records ------------------------------------------------------------------------------------- */
static int nq_batch;
static int64_t ch_newest;

static void on_quote(void *ctx, const struct rec_quote_in *q)
{
    (void)ctx;
    put_quote(rec + 4 + nq_batch * REC_QUOTE_SIZE, q);
    if (++nq_batch == QUOTES_PER_REC) {
        if (send_rec(REC_QUOTES, (size_t)nq_batch * REC_QUOTE_SIZE)) g_fetch.errors++;
        nq_batch = 0;
    }
}

static int symbol_records(const char *sym, int64_t now, int32_t today)
{
    static char url[512], tok[200], d0[16], d1[16];
    static struct stock_rd st;
    static struct bars_rd bars;
    static struct divs_rd divs;
    static struct chain_rd ch;
    /* the stock: its last trade (the S of the strike filter and the chain's end), its quote */
    stock_rd_init(&st);
    snprintf(url, sizeof url, DATA "/v2/stocks/%s/snapshot?feed=iex", sym);
    if (get(url, 1, (feed_fn)stock_rd_feed, &st)) return -1;
    int64_t S0 = st.price ? st.price : st.close;
    if (!S0) return -1;
    size_t n = 0;
    uint8_t *p = rec + 4;
    n += put_sym8(p + n, sym);
    n += put_i64(p + n, st.price);
    n += put_i64(p + n, st.t ? st.t : now);
    if (send_rec(REC_STOCK, n)) return -2;
    /* its closes before today (Market.closes: 60 days of daily bars) */
    bars_rd_init(&bars, today);
    date_text(d0, today - 60);
    tok[0] = 0;
    for (int page = 0; page < 4; page++) {
        snprintf(url, sizeof url, DATA "/v2/stocks/%s/bars?timeframe=1Day&start=%s&feed=iex&adjustment=all&limit=1000%s%s",
                 sym, d0, tok[0] ? "&page_token=" : "", tok);
        bars.next_token[0] = 0;
        js_init(&bars.js, &bars, bars.js.on_scalar, bars.js.on_close);
        if (get(url, 1, (feed_fn)bars_rd_feed, &bars)) break;
        if (!bars.next_token[0]) break;
        url_token(tok, sizeof tok, bars.next_token);
    }
    n = put_sym8(p, sym);
    n += put_u16(p + n, (uint16_t)bars.n);
    for (int i = 0; i < bars.n; i++) { n += put_i32(p + n, bars.day[i]); n += put_i64(p + n, bars.close[i]); }
    if (send_rec(REC_CLOSES, n)) return -2;
    /* its cash dividends (equity.alpaca_dividend_history: 800 days back, 200 ahead) */
    divs_rd_init(&divs);
    date_text(d0, today - 800);
    date_text(d1, today + 200);
    snprintf(url, sizeof url, DATA "/v1/corporate-actions?symbols=%s&types=cash_dividend&start=%s&end=%s&limit=1000",
             sym, d0, d1);
    get(url, 1, (feed_fn)divs_rd_feed, &divs);                      /* none on a failure, as the Python's */
    n = put_sym8(p, sym);
    n += put_u16(p + n, (uint16_t)divs.n);
    for (int i = 0; i < divs.n; i++) { n += put_i32(p + n, divs.ex_day[i]); n += put_i64(p + n, divs.amount[i]); }
    if (send_rec(REC_DIVS, n)) return -2;
    /* the chain, streamed: expiries to CHAIN_DAYS, strikes within e^-1.2 .. e^1.2 of the stock (chain_from_alpaca) */
    double s = (double)S0 / 10000.0;
    double lo = s * 0.30119421191220214, hi = s * 3.3201169227365472;          /* e^-1.2, e^1.2 */
    char los[24], his[24];
    snprintf(los, sizeof los, "%.2f", lo);
    snprintf(his, sizeof his, "%.2f", hi);
    int32_t klo = (int32_t)(lo * 1000.0 + 0.5), khi = (int32_t)(hi * 1000.0 + 0.5);
    n = put_sym8(p, sym);
    n += put_i64(p + n, now);
    n += put_i64(p + n, 0); n += put_i64(p + n, 0); n += put_i64(p + n, 0);
    n += put_u32(p + n, REC_STREAMED);
    if (send_rec(REC_CHAIN, n)) return -2;
    chain_rd_init(&ch, sym, today + CHAIN_DAYS, klo, khi, now - STALE_S, on_quote, NULL);
    date_text(d0, today + CHAIN_DAYS);
    nq_batch = 0;
    tok[0] = 0;
    int ok = 1;
    for (int page = 0; page < 20; page++) {
        snprintf(url, sizeof url, DATA "/v1beta1/options/snapshots/%s?expiration_date_lte=%s&strike_price_gte=%s"
                 "&strike_price_lte=%s&limit=1000%s%s", sym, d0, los, his, tok[0] ? "&page_token=" : "", tok);
        chain_rd_page(&ch);
        if (get(url, 1, (feed_fn)chain_rd_feed, &ch)) { ok = 0; break; }
        if (!ch.next_token[0]) break;
        url_token(tok, sizeof tok, ch.next_token);
    }
    if (nq_batch && send_rec(REC_QUOTES, (size_t)nq_batch * REC_QUOTE_SIZE)) return -2;
    nq_batch = 0;
    ch_newest = ch.newest;
    n = put_sym8(p, sym);
    n += put_i64(p + n, ch.newest ? ch.newest : now);
    n += put_i64(p + n, ok ? S0 : 0);                               /* 0: the chain is not whole, no book */
    n += put_i64(p + n, st.bid);
    n += put_i64(p + n, st.ask);
    if (send_rec(REC_CHAIN_END, n)) return -2;
    ESP_LOGI(TAG, "%s: %d quotes (%d left out, %d unreadable)%s", sym, ch.kept, ch.skipped, ch.bad,
             ok ? "" : "; the chain was cut off: no book this cycle");
    return 0;
}

/* ---- a cycle --------------------------------------------------------------------------------------------------- */
static int run_cycle(const struct clock_rd *clk)
{
    int64_t now = clk->now;
    int32_t today = (int32_t)((now + clk->utc_offset) / 86400);      /* New York's date */
    uint8_t *p = rec + 4;
    if (send_rec(REC_CYCLE, put_i64(p, now))) return -1;
    size_t n = 0;
    p[n++] = (uint8_t)clk->is_open;
    n += put_i64(p + n, clk->next_open);
    n += put_i64(p + n, clk->next_close);
    if (send_rec(REC_CLOCK, n)) return -1;
    /* the Treasury's curve: the newest row up to today, this year's file or last year's */
    static struct curve_rd cv;
    static char url[320];
    char d[16];
    date_text(d, today);
    int year = (d[0] - '0') * 1000 + (d[1] - '0') * 100 + (d[2] - '0') * 10 + (d[3] - '0');
    curve_rd_init(&cv, today);
    for (int y = year; y >= year - 1 && !cv.done; y--) {
        snprintf(url, sizeof url, TREASURY, y, y);
        get(url, 0, feed_curve, &cv);
        curve_rd_feed(&cv, "\n", 1);
    }
    n = put_i32(p, cv.done ? cv.day : today);
    n += put_u16(p + n, (uint16_t)cv.n);
    for (int i = 0; i < cv.n; i++) { n += put_u16(p + n, cv.tenor[i]); n += put_i32(p + n, cv.yield[i]); }
    if (send_rec(REC_CURVE, n)) return -1;
    for (int i = 0; i < S.nsym; i++) {
        int r = symbol_records(S.sym[i], now, today);
        if (r == -2) return -1;                                     /* the link: the processor or a client */
    }
    if (send_rec(REC_END, 0)) return -1;
    g_fetch.cycles++;
    return 0;
}

static void fetch_task(void *arg)
{
    (void)arg;
    static struct clock_rd clk;
    for (;;) {
        if (g_wifi != WIFI_UP || relay_busy()) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        link_run(true);                                             /* the console off the processor's line */
        clock_rd_init(&clk);
        if (get(TRADING "/v2/clock", 1, (feed_fn)clock_rd_feed, &clk) || !clk.now) {
            vTaskDelay(pdMS_TO_TICKS(60000));
            continue;
        }
        uint32_t t0 = ms_now();
        int64_t wait_s;
        if (clk.is_open) {
            g_fetch.last_start = (uint32_t)clk.now;
            if (run_cycle(&clk)) {
                ESP_LOGW(TAG, "the cycle was cut off (the link)");
            }
            wait_s = (int64_t)S.every * 60 - (int64_t)(ms_now() - t0) / 1000;
        } else {
            wait_s = clk.next_open > clk.now ? clk.next_open - clk.now : 600;
            if (wait_s > 1800) wait_s = 1800;                       /* look at the clock again within 30 min */
        }
        if (wait_s < 5) wait_s = 5;
        for (int64_t s = 0; s < wait_s && !relay_busy(); s++) {
            take_commands();                                        /* the processor's requests, kept */
            vTaskDelay(pdMS_TO_TICKS(1000));
        }
    }
}

void fetch_start(const struct hft_config *cfg)
{
    S = *cfg;
    if (!S.fetch) return;
    if (!S.apca_key[0] || !S.apca_secret[0] || !S.nsym) {
        ESP_LOGW(TAG, "fetch=1 needs apca_key, apca_secret and symbols in the settings: not fetching");
        return;
    }
    ESP_LOGI(TAG, "fetching %d symbols every %u min for the board's processor", S.nsym, S.every);
    xTaskCreate(fetch_task, "fetch", 6144, NULL, 5, NULL);
}
