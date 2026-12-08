/* The fetcher's task (esp01s/main/fetch.c fetch_task, compiled here unchanged) through simulated days, in virtual time:
 * Tuesday 24 November 2026 to Monday 30 (Thanksgiving closed, Friday closed at 13:00), the module booted at 08:00 on
 * Tuesday.  Alpaca, the Treasury, Wi-Fi and the board's processor are stand-ins here; the processor reads bytes as
 * the real one does (nothing while it computes a symbol, a count every second while idle, a 1024-byte buffer).
 * Checked: cycles only while the options trade, the first within a minute of the open, then every 15 minutes, none
 * after the close; in the early session (07:30-09:25) and the late one (15 minutes from the close) cycles of F, INTC
 * and PFE only (Alpaca's assets say their options trade then), every symbol's hours in its REC_HOURS; every cycle's
 * records whole and in order, with what the processor has room for and no more; and after each upset (the clock
 * unreadable, Wi-Fi gone, the processor restarted or absent, the computer feeding it, a chain cut off, a stock
 * unreadable, the assets unreadable, /fetch at night) the module back at work when it should be.
 *
 *     gcc -O2 -Wall -Wno-unused-function -I esp01s/test/stub -o /tmp/test_schedule esp01s/test/test_schedule.c \
 *         esp01s/main/{feeds,jstream,recenc,credit}.c && /tmp/test_schedule
 */
#include <setjmp.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/fetch.c"

/* ---- the world -------------------------------------------------------------------------------------------------- */
static uint64_t vt;                             /* virtual milliseconds since the boot */
static uint32_t MS0;                            /* ms_now() at the boot: 0, or (argument "wrap") so that it wraps at 13:00 */
static const int64_t BOOT = 1795525200;         /* Tuesday 24 November 2026, 08:00 New York (13:00 UTC) */
static uint64_t end_vt;
static jmp_buf done;

volatile enum wifi_state g_wifi = WIFI_UP;
volatile uint8_t g_wifi_reason;
char g_ssid[33], g_host[32];
uint16_t g_port;
struct tls_mem_stats g_tls;
void tls_mem_init(void) { }
void tls_mem_keep(void) { }
void tls_mem_release(void) { }
uint32_t ms_now(void) { return MS0 + (uint32_t)vt; }
TaskHandle_t xTaskGetCurrentTaskHandle(void) { return NULL; }
static unsigned restarts;
void esp_restart(void) { restarts++; }
static int keys_mode;                           /* "keys": Alpaca refuses the keys from 10:30 on the first day */
static unsigned keys_calls, requests_after_keys;
static uint64_t keys_call_vt;
void wifi_keys_refused(void) { if (!keys_calls++) keys_call_vt = vt; }
UBaseType_t uxTaskGetStackHighWaterMark(TaskHandle_t t) { (void)t; return 0; }
static void (*task)(void *);
BaseType_t xTaskCreate(void (*fn)(void *), const char *name, uint32_t stack, void *arg, UBaseType_t prio, TaskHandle_t *o)
{
    (void)name; (void)stack; (void)arg; (void)prio; (void)o;
    task = fn;
    return 1;
}

static void pass(uint64_t ms);
void vTaskDelay(TickType_t ticks) { pass(10 * ticks); }

static int64_t wall(void) { return BOOT + (int64_t)(vt / 1000); }          /* UTC seconds */
static int64_t ny(int64_t t) { return t - 5 * 3600; }                      /* EST all along */

/* the sessions: New York's day -> open and close, minutes; 0: closed */
static int session(int32_t day, int *o, int *c)
{
    int32_t d = day - 20781;                                               /* 0: Tuesday 24 November 2026 */
    int wd = (int)((d + 1) % 7 + 7) % 7;                                   /* Monday 0 */
    if (wd >= 5 || d == 2) return 0;                                       /* the weekend, Thanksgiving */
    *o = 9 * 60 + 30;
    *c = d == 3 ? 13 * 60 : 16 * 60;                                       /* the day after it closes at 13:00 */
    return 1;
}

static int is_open(int64_t t, int64_t *next_open, int64_t *next_close)
{
    int64_t n = ny(t);
    int32_t day = (int32_t)(n / 86400);
    int o, c, open = 0;
    if (session(day, &o, &c)) open = n % 86400 >= o * 60 && n % 86400 < c * 60;
    *next_open = *next_close = 0;
    for (int32_t d = day; d < day + 8 && (!*next_open || !*next_close); d++) {
        if (!session(d, &o, &c)) continue;
        int64_t to = (int64_t)d * 86400 + o * 60 + 5 * 3600, tc = (int64_t)d * 86400 + c * 60 + 5 * 3600;
        if (!*next_open && to > t) *next_open = to;
        if (!*next_close && tc > t) *next_close = tc;
    }
    return open;
}

static void iso(char *dst, int64_t utc, const char *frac)
{
    char d[16];
    int64_t n = ny(utc);
    date_text(d, (int32_t)(n / 86400));
    int s = (int)(n % 86400);
    sprintf(dst, "%sT%02d:%02d:%02d%s-05:00", d, s / 3600, s / 60 % 60, s % 60, frac);
}

/* ---- the upsets: from one moment to another ---------------------------------------------------------------------- */
enum { CLOCK_FAILS, WIFI_GONE, NO_PROC, FOREIGN, CHAIN_CUT, STOCK_FAILS, CONTRACTS_FAIL, CLOCK_SLOW, ASSETS_FAIL, NUPSET };
static struct { uint64_t from, to; } upset[NUPSET][4];
static int in_upset(int u)
{
    for (int i = 0; i < 4; i++) if (vt >= upset[u][i].from && vt < upset[u][i].to) return 1;
    return 0;
}

static uint64_t at(int day, int h, int m, int s)         /* New York, day 0 the boot's -> vt */
{
    return (uint64_t)((day * 86400 + (h - 8) * 3600 + m * 60 + s) * 1000ll);
}

/* ---- the processor ----------------------------------------------------------------------------------------------- */
#define FIFO 1024
#define WINDOW 960
static uint8_t fifo[FIFO];
static uint32_t f_head, f_tail;
static int overflow, p_running = 1;
static uint32_t consumed, told;
static uint64_t told_at, busy_until;
static uint8_t to_m[512];
static size_t n_to_m;
static uint64_t restart_at[8];
static int n_restart;
static uint32_t resyncs;
static int again;                                         /* the processor asks for the next cycle at each one's end */

/* the records as the processor's program reads them (sw/lib/cycle.c): a cycle's log */
struct cyc { uint64_t begun, ended; int is_open, syms, chains, ends, zero_ends, syncs, whole, hours, hours_bad, names; };
static const char *const SYMS[6] = {"SOFI", "F", "AMC", "INTC", "PFE", "T"};
#define EXT_NAMES 0x1A                                   /* F, INTC, PFE: their options trade early and late */
static int sym_index(const uint8_t *b)
{
    for (int i = 0; i < 6; i++) if (!strncmp((const char *)b, SYMS[i], 8)) return i;
    return -1;
}
static uint64_t hours_bad_at;
static char hours_bad_what[160];
static struct cyc cycles[400];
static int ncyc, foreign_cycle = -1;
static int st_hdr, st_left, in_cycle, hunting;
static uint8_t hb[4], body[2048];
static int nb;
static char bad[160];

static void say_bad(const char *what) { if (!bad[0]) snprintf(bad, sizeof bad, "%s at %.1f s", what, vt / 1000.0); }

static void m_byte(uint8_t b) { if (n_to_m < sizeof to_m) to_m[n_to_m++] = b; }
static void tell(int what)
{
    m_byte((uint8_t)what); m_byte((uint8_t)consumed); m_byte((uint8_t)(consumed >> 8)); m_byte(WINDOW & 0xFF); m_byte(WINDOW >> 8);
    told = consumed;
    told_at = vt;
}

static void record(int type, int len)
{
    struct cyc *c = in_cycle ? &cycles[ncyc - 1] : NULL;
    if (type != REC_CYCLE && !c) { hunting = 1; resyncs++; return; }
    switch (type) {
    case REC_CYCLE:
        if (len != 8) say_bad("REC_CYCLE's length");
        if (ncyc < 400) ncyc++;
        memset(&cycles[ncyc - 1], 0, sizeof cycles[0]);
        cycles[ncyc - 1].begun = vt;
        in_cycle = 1;
        if (vt > at(1, 11, 40, 0) && !upset[FOREIGN][0].to) {     /* the computer feeds it, in a cycle */
            upset[FOREIGN][0].from = vt + 150000;
            upset[FOREIGN][0].to = vt + 330000;
            foreign_cycle = ncyc - 1;
        }
        break;
    case REC_CLOCK: if (len != 17) say_bad("REC_CLOCK's length"); c->is_open = body[0]; break;
    case REC_STOCK: {
        if (len != 24) say_bad("REC_STOCK's length");
        c->syms++;
        int i = sym_index(body);
        if (i >= 0) c->names |= 1 << i;
        break;
    }
    case REC_HOURS: {                                    /* the symbol's hours: as the sessions have them that day */
        if (len != 32) say_bad("REC_HOURS's length");
        c->hours++;
        int i = sym_index(body), ext = i >= 0 && (EXT_NAMES >> i & 1), o, cl;
        int64_t h[3], e[3];
        memcpy(h, body + 8, 24);
        int32_t day = (int32_t)(ny(wall()) / 86400);
        if (i < 0 || !session(day, &o, &cl)) { c->hours_bad++; break; }
        int64_t o0 = (int64_t)day * 86400 + o * 60 + 5 * 3600, c0 = (int64_t)day * 86400 + cl * 60 + 5 * 3600;
        e[0] = ext ? o0 - 7200 : o0;
        e[2] = ext ? c0 + 900 : c0;
        e[1] = c->is_open == REC_SESSION_EARLY ? o0 - 300 : e[2];
        if (memcmp(h, e, sizeof h)) {
            if (!c->hours_bad++ && !hours_bad_at) {
                hours_bad_at = vt;
                snprintf(hours_bad_what, sizeof hours_bad_what, "%s: %lld %lld %lld, not %lld %lld %lld", SYMS[i],
                         (long long)h[0], (long long)h[1], (long long)h[2], (long long)e[0], (long long)e[1], (long long)e[2]);
            }
        }
        break;
    }
    case REC_CHAIN: if (len != 44) say_bad("REC_CHAIN's length"); c->chains++; break;
    case REC_QUOTES: if (len % REC_QUOTE_SIZE) say_bad("REC_QUOTES's length"); break;
    case REC_OI: if (len % REC_OI_SIZE) say_bad("REC_OI's length"); break;
    case REC_CHAIN_END: {
        if (len != 40) say_bad("REC_CHAIN_END's length");
        int64_t spot;
        memcpy(&spot, body + 16, 8);
        c->ends++;
        if (spot) busy_until = vt + 60000;               /* the symbol's book: a minute, nothing read */
        else c->zero_ends++;
        break;
    }
    case REC_SYNC: if (len) say_bad("REC_SYNC's length"); c->syncs++; m_byte('Y'); break;
    case REC_CURVE: if ((len - 6) % 6) say_bad("REC_CURVE's length"); break;
    case REC_CLOSES: case REC_DIVS: if ((len - 10) % 12) say_bad("REC_CLOSES's or REC_DIVS's length"); break;
    case REC_END: c->whole = 1; c->ended = vt; in_cycle = 0; if (again && c->is_open) tell('S'); break;      /* sw/main.c */
    default: say_bad("a record of an unknown type");
    }
}

static void read_byte(uint8_t b)
{
    consumed++;
    if (hunting) {                                        /* cycle_resync */
        memmove(hb, hb + 1, 3);
        hb[3] = b;
        if (hb[0] == REC_CYCLE && hb[1] == 0 && hb[2] == 8 && hb[3] == 0) {
            hunting = 0; st_hdr = 0; st_left = 8; nb = 0; in_cycle = 0;
        }
        return;
    }
    if (!st_left) {
        hb[st_hdr++] = b;
        if (st_hdr < 4) return;
        st_hdr = 0;
        if (hb[1] || hb[0] > REC_END) { hunting = 1; resyncs++; return; }
        st_left = hb[2] | hb[3] << 8;
        nb = 0;
        if (!st_left) record(hb[0], 0);
        return;
    }
    if (nb < (int)sizeof body) body[nb++] = b;
    if (--st_left == 0) record(hb[0], nb);
}

static void proc_step(void)
{
    for (int i = 0; i < n_restart; i++) if (restart_at[i] && vt >= restart_at[i]) {
        restart_at[i] = 0;                                /* its program starts again: its counts from 0 */
        consumed = told = 0;
        st_hdr = st_left = hunting = in_cycle = 0;
        busy_until = 0;
        f_tail = f_head;
        n_to_m = 0;
        tell('S');
    }
    p_running = !in_upset(NO_PROC);
    if (!p_running) { busy_until = 0; return; }
    if (vt < busy_until) return;
    while (f_tail != f_head && vt >= busy_until) {
        read_byte(fifo[f_tail++ % FIFO]);
        if (consumed - told >= WINDOW / 2) tell('K');
    }
    if (in_upset(FOREIGN)) { consumed += 4000; tell('K'); }   /* the computer feeds it: bytes not the module's */
    if (vt >= busy_until && vt - told_at >= 1000) tell('K');
}

static uint64_t fetch_at[4];                              /* /fetch asked for then */

static void pass(uint64_t ms)                             /* virtual time goes by */
{
    while (ms) {
        uint64_t k = ms < 10 ? ms : 10;
        vt += k;
        ms -= k;
        for (int i = 0; i < 4; i++) if (fetch_at[i] && vt >= fetch_at[i]) { fetch_at[i] = 0; fetch_now(); }
        g_wifi = in_upset(WIFI_GONE) ? WIFI_JOINING : WIFI_UP;
        proc_step();
        if (vt >= end_vt) longjmp(done, 1);
    }
}

size_t link_rx_peek(const uint8_t **p) { *p = to_m; return n_to_m; }
void link_rx_take(size_t n) { memmove(to_m, to_m + n, n_to_m - n); n_to_m -= n; }
void link_set_reader(TaskHandle_t t) { (void)t; }
bool link_rx_wait(TickType_t ticks)
{
    for (TickType_t t = 0; t < ticks && !n_to_m; t += 10) pass(10);
    return n_to_m > 0;
}
void link_write(const uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        if (f_head - f_tail >= FIFO) overflow++;
        else fifo[f_head++ % FIFO] = p[i];
    }
    pass(1 + n / 100);                                    /* 1 Mbaud */
}

/* ---- HTTP: the sources --------------------------------------------------------------------------------------------- */
struct sim_http { char url[600]; char *body; size_t len; int status, cut; };
static unsigned requests_while_down, open_handles, max_open, connections_during_compute, assets_asked;

static void add(struct sim_http *h, const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    char t[600];
    int n = vsnprintf(t, sizeof t, fmt, a);
    va_end(a);
    h->body = realloc(h->body, h->len + (size_t)n + 1);
    memcpy(h->body + h->len, t, (size_t)n + 1);
    h->len += (size_t)n;
}

static int respond(struct sim_http *h)
{
    if (g_wifi != WIFI_UP) { requests_while_down++; pass(5000); return HTTPS_CONNECT; }
    pass(2500);                                           /* the name, the connection, the handshake */
    if (g_wifi != WIFI_UP) return HTTPS_CONNECT;
    h->status = 200;
    char t[64], t2[64], t3[64];
    const char *sym = strstr(h->url, "/stocks/") ? strstr(h->url, "/stocks/") + 8 : "";
    if (strstr(h->url, "/v2/assets/")) {                 /* F, INTC and PFE: options early and late */
        if (in_upset(ASSETS_FAIL)) { h->status = 503; return HTTPS_OK; }
        const char *a = strstr(h->url, "/v2/assets/") + 11;
        int ext = !strcmp(a, "F") || !strcmp(a, "INTC") || !strcmp(a, "PFE");
        assets_asked++;
        add(h, "{\"id\":\"1e80b378\",\"class\":\"us_equity\",\"symbol\":\"%s\",\"tradable\":true,\"attributes\":"
            "[\"fractional_eh_enabled\",\"has_options\"%s,\"overnight_tradable\"]}", a, ext ? ",\"has_options_extended_hours\"" : "");
    } else if (strstr(h->url, "/v2/clock")) {
        if (in_upset(CLOCK_FAILS)) { h->status = 503; return HTTPS_OK; }
        if (keys_mode && vt >= at(0, 10, 30, 0)) { h->status = 403; add(h, "{\"message\":\"forbidden.\"}"); return HTTPS_OK; }
        int64_t no, nc;
        int open = is_open(wall(), &no, &nc);
        iso(t, wall(), ".264051913"); iso(t2, no, ""); iso(t3, nc, "");
        add(h, "{\"timestamp\":\"%s\",\"is_open\":%s,\"next_open\":\"%s\",\"next_close\":\"%s\"}", t, open ? "true" : "false", t2, t3);
        if (in_upset(CLOCK_SLOW)) pass(20000);
    } else if (strstr(h->url, "treasury.gov")) {
        add(h, "Date,\"1 Mo\",\"3 Mo\",\"1 Yr\",\"10 Yr\"\r\n11/23/2026,4.20,4.37,4.63,4.92\r\n11/20/2026,4.21,4.36,4.62,4.91\r\n");
    } else if (strstr(h->url, "/snapshot?")) {
        if (in_upset(STOCK_FAILS) && !strncmp(sym, "AMC", 3)) { h->status = 500; return HTTPS_OK; }
        iso(t, wall(), ".5");
        add(h, "{\"latestTrade\":{\"t\":\"%s\",\"p\":13.08},\"latestQuote\":{\"bp\":13.07,\"ap\":13.09},\"dailyBar\":{\"c\":13.0}}", t);
    } else if (strstr(h->url, "/bars?")) {
        add(h, "{\"bars\":[");
        for (int i = 0; i < 42; i++) add(h, "%s{\"c\":%.2f,\"t\":\"2026-10-%02dT04:00:00Z\"}", i ? "," : "", 12.0 + i * 0.03, i % 28 + 1);
        add(h, "],\"next_page_token\":null}");
    } else if (strstr(h->url, "corporate-actions")) {
        add(h, "{\"corporate_actions\":{\"cash_dividends\":[{\"ex_date\":\"2026-08-11\",\"rate\":0.15,\"special\":false,\"foreign\":false}]}}");
    } else if (strstr(h->url, "/options/snapshots/")) {
        int page2 = strstr(h->url, "page_token=") != NULL;
        char root[8];
        sscanf(strstr(h->url, "/snapshots/") + 11, "%7[A-Z]", root);
        add(h, "{\"next_page_token\":%s,\"snapshots\":{", page2 ? "null" : "\"U09GSTI2MTIxOFAwMDAxMA==\"");
        iso(t, wall(), ".123");
        for (int i = 0; i < 600; i++)
            add(h, "%s\"%s27%02d%02d%c%08d\":{\"latestQuote\":{\"ap\":1.05,\"as\":10,\"bp\":1.0,\"bs\":12,\"t\":\"%s\"}}", i ? "," : "", root, i % 12 + 1,
                page2 ? 15 : 8, i & 1 ? 'C' : 'P', 5000 + 250 * (i % 120), t);
        add(h, "}}");
        if (in_upset(CHAIN_CUT) && !strcmp(root, "INTC")) h->cut = (int)(h->len / 2);
    } else if (strstr(h->url, "/options/contracts?")) {
        if (in_upset(CONTRACTS_FAIL)) { h->status = 429; return HTTPS_OK; }
        add(h, "{\"option_contracts\":[");
        for (int i = 0; i < 300; i++)
            add(h, "%s{\"symbol\":\"SOFI27%02d08%c%08d\",\"open_interest\":\"%d\"}", i ? "," : "", i % 12 + 1, i & 1 ? 'C' : 'P', 5000 + 250 * (i % 120), i);
        add(h, "],\"next_page_token\":null}");
    } else {
        say_bad("a request for an unknown URL");
    }
    return HTTPS_OK;
}
/* The status page's cycles line (fetch_status), looked at whenever the module asks for a URL, in a cycle or between
 * two: never a negative time (before, a cycle under way showed its start against the last one's end). */
static unsigned st_looks, st_under_way, st_took, st_negative;
static char st_bad[200];
static void look_at_status(void)
{
    static char b[4096];
    int n = 0;
    fetch_status(b, sizeof b, &n);
    const char *l = strstr(b, "cycles    ");
    if (l == NULL) return;
    int len = (int)strcspn(l, "\n");
    st_looks++;
    char line[200];
    snprintf(line, sizeof line, "%.*s", len, l);
    if (strstr(line, "under way")) st_under_way++;
    if (strstr(line, " took ")) st_took++;
    if (strstr(line, " -") && !st_negative++) snprintf(st_bad, sizeof st_bad, "%s", line);
}

int https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms, httpr_body_fn bodyf,
              void *ctx, int *status, int *stopped)
{
    (void)pem;
    struct sim_http h = {0};
    look_at_status();
    if (keys_calls) requests_after_keys++;
    *status = *stopped = 0;
    if (strstr(host, "alpaca") ? strcmp(extra, "APCA-API-KEY-ID: k\r\nAPCA-API-SECRET-KEY: s\r\n") != 0 : extra[0] != 0) say_bad("the keys");
    snprintf(h.url, sizeof h.url, "https://%s%s", host, path);
    if (++open_handles > max_open) max_open = open_handles;
    int r = respond(&h);
    if (r == HTTPS_OK) {
        pass(60);
        *status = h.status;
        for (size_t pos = 0; h.status == 200 && pos < h.len && !*stopped;) {
            if (h.cut && pos >= (size_t)h.cut) { pass((uint64_t)timeout_ms); r = HTTPS_CUT; break; }      /* nothing more */
            int n = h.len - pos < 1024 ? (int)(h.len - pos) : 1024;
            pass((uint64_t)n / 100);                      /* 100 KB/s */
            if (vt < busy_until && strstr(h.url, "/options/snapshots/")) connections_during_compute++;
            if ((*stopped = bodyf(ctx, h.body + pos, n)) != 0) r = HTTPS_STOPPED;
            pos += (size_t)n;
        }
    }
    open_handles--;
    free(h.body);
    return r;
}

/* ---- the checks -------------------------------------------------------------------------------------------------- */
static int fails, nchecks;
static void check(int ok, const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    printf("[%s] ", ok ? "ok  " : "FAIL");
    vprintf(fmt, a);
    printf("\n");
    va_end(a);
    nchecks++;
    if (!ok) fails++;
}

static void check_status_line(void)
{
    check(st_negative == 0 && st_under_way > 0 && st_took > 0, "the status page's cycles line, looked at %u times: %u in a "
          "cycle (\"under way\"), %u after one (\"took\"), %u with a negative time%s%s", st_looks, st_under_way, st_took,
          st_negative, st_negative ? ": " : "", st_bad);
}

static const char *clk(uint64_t v)
{
    static char b[8][40];
    static int k;
    static const char *dn[] = {"Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Mon", "Tue"};
    int64_t s = (int64_t)(v / 1000) + 8 * 3600;
    char *t = b[k++ & 7];
    sprintf(t, "%s %02d:%02d:%02d", dn[s / 86400], (int)(s % 86400 / 3600), (int)(s / 60 % 60), (int)(s % 60));
    return t;
}

/* the cycles that began in [a, b): how many, the first, the largest gap between beginnings */
static int count(uint64_t a, uint64_t b, uint64_t *first, uint64_t *gap, int *whole)
{
    int n = 0, w = 0;
    uint64_t prev = 0;
    *first = *gap = 0;
    for (int i = 0; i < ncyc; i++) {
        if (cycles[i].begun < a || cycles[i].begun >= b) continue;
        if (!n) *first = cycles[i].begun;
        else if (cycles[i].begun - prev > *gap) *gap = cycles[i].begun - prev;
        prev = cycles[i].begun;
        n++;
        w += cycles[i].whole;
    }
    if (whole) *whole = w;
    return n;
}

/* the cycles of a session that began in [a, b): how many, the first, how many with F, INTC and PFE only and all three
 * hours records */
static int count_session(uint64_t a, uint64_t b, int session, uint64_t *first, int *ext_only)
{
    int n = 0, e = 0;
    *first = 0;
    for (int i = 0; i < ncyc; i++) {
        if (cycles[i].begun < a || cycles[i].begun >= b || cycles[i].is_open != session) continue;
        if (!n) *first = cycles[i].begun;
        n++;
        e += cycles[i].names == EXT_NAMES && cycles[i].hours == 3 && cycles[i].whole;
    }
    *ext_only = e;
    return n;
}

/* every cycle's hours records: one a symbol in a session, as the session has them; none in a cycle asked for at night;
 * in the early and late sessions no symbol but F, INTC and PFE (fewer when Wi-Fi goes in the cycle: those not read
 * are left out) */
static void check_hours(void)
{
    int bad = 0, k = 0;
    for (int i = 0; i < ncyc; i++) {
        const struct cyc *c = &cycles[i];
        if (!c->whole) continue;
        k++;
        bad += c->hours_bad || (c->is_open ? c->hours != c->syms : c->hours != 0) ||
               ((c->is_open == REC_SESSION_EARLY || c->is_open == REC_SESSION_LATE) && (c->names & ~EXT_NAMES));
    }
    check(bad == 0 && !hours_bad_at, "every whole cycle's symbols and hours as its session has them (%d cycles, %d not%s%s)",
          k, bad, hours_bad_at ? "; " : "", hours_bad_what);
}

/* the processor asking for the next cycle at each one's end: three days, Wi-Fi gone in the first one's middle, the
 * processor restarted in the second's, the second from 09:00 to 09:33 without Wi-Fi; in the early and late sessions
 * cycles of F, INTC and PFE only */
static int again_checks(void)
{
    uint64_t f, g, most = 0, least = ~0ull;
    int e, w, n = count(at(0, 8, 0, 0), at(0, 9, 25, 0), &f, &g, &w);
    int ne = count_session(at(0, 8, 0, 0), at(0, 9, 25, 0), REC_SESSION_EARLY, &f, &e);
    check(n >= 10 && ne == n && e == n && f < at(0, 8, 1, 0), "booted at 08:00 in the early session: the first at %s, %d cycles "
          "by 09:25, %d of F, INTC and PFE only", clk(f), n, e);
    n = count(at(0, 9, 25, 0), at(0, 9, 30, 0), &f, &g, &w);
    check(n == 0, "09:25 to the open: no cycle (%d)", n);
    n = count(at(0, 9, 30, 0), at(0, 12, 0, 0), &f, &g, &w);
    for (int i = 1; i < ncyc; i++) {
        if (cycles[i].begun < at(0, 9, 40, 0) || cycles[i].begun >= at(0, 12, 0, 0)) continue;
        uint64_t d = cycles[i].begun - cycles[i - 1].ended;
        if (d > most) most = d;
        if (d < least) least = d;
    }
    check(f < at(0, 9, 31, 0) && w == n && n >= 14 && most < 15000, "the first at %s, %d cycles by 12:00, %d whole, each %.0f to %.0f s "
          "after the end of the one before", clk(f), n, w, (double)least / 1000.0, (double)most / 1000.0);
    n = count(at(0, 12, 0, 0), at(0, 13, 0, 0), &f, &g, &w);
    check(n >= 4 && g < 900000, "Wi-Fi gone from 12:03 to 12:08, in a cycle: %d cycles in the hour, %d whole", n, w);
    n = count(at(0, 13, 0, 0), at(0, 16, 0, 0), &f, &g, &w);
    int last = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun < at(0, 16, 0, 5)) last = i;
    check(w >= n - 1 && n >= 17, "the afternoon: %d cycles, %d whole; the last begins at %s and ends at %s", n, w, clk(cycles[last].begun),
          clk(cycles[last].ended));
    n = count(at(0, 16, 0, 5), at(0, 16, 15, 0), &f, &g, &w);
    ne = count_session(at(0, 16, 0, 5), at(0, 16, 15, 0), REC_SESSION_LATE, &f, &e);
    check(n >= 2 && ne == n && e == n, "the late session, 16:00 to 16:15: %d cycles, %d of F, INTC and PFE only, the first at %s",
          n, e, clk(f));
    n = count(at(0, 16, 15, 0), at(1, 7, 30, 0), &f, &g, &w);
    check(n == 0, "after 16:15, the night: no cycle (%d)", n);
    n = count(at(1, 7, 30, 0), at(1, 9, 0, 0), &f, &g, &w);
    ne = count_session(at(1, 7, 30, 0), at(1, 9, 0, 0), REC_SESSION_EARLY, &f, &e);
    check(n >= 8 && ne == n && e >= n - 1 && f < at(1, 7, 31, 0), "the second day's early session: the first at %s, %d cycles "
          "by 09:00, %d of F, INTC and PFE only (Wi-Fi gone at 09:00, in the last)", clk(f), n, e);
    n = count(at(1, 9, 30, 0), at(1, 16, 0, 5), &f, &g, &w);
    check(f < at(1, 9, 37, 0) && n >= 30 && w >= n - 1, "Wi-Fi gone over the second day's open, until 09:33, and the processor restarted at "
          "13:47: the first at %s, %d cycles, %d whole", clk(f), n, w);
    n = count(at(1, 16, 0, 5), at(1, 16, 15, 0), &f, &g, &w);
    ne = count_session(at(1, 16, 0, 5), at(1, 16, 15, 0), REC_SESSION_LATE, &f, &e);
    check(n >= 2 && ne == n && e == n, "the second day's late session: %d cycles, %d of F, INTC and PFE only", n, e);
    n = count(at(1, 16, 15, 0), at(3, 7, 30, 0), &f, &g, &w);
    check(n == 0, "the night, Thanksgiving, its night: no cycle (%d)", n);
    n = count(at(3, 7, 30, 0), at(3, 9, 30, 0), &f, &g, &w);
    ne = count_session(at(3, 7, 30, 0), at(3, 9, 25, 0), REC_SESSION_EARLY, &f, &e);
    check(n >= 10 && ne == n && e == n, "the Friday's early session: %d cycles, %d of F, INTC and PFE only, none from 09:25", n, e);
    n = count(at(3, 9, 30, 0), at(3, 13, 0, 5), &f, &g, &w);
    int late = count_session(at(3, 13, 0, 5), at(3, 13, 15, 0), REC_SESSION_LATE, &f, &e);
    int after = count(at(3, 13, 0, 5), at(3, 20, 0, 0), &f, &g, NULL);
    check(n >= 20 && late >= 2 && e == late && after == late, "the Friday that closes at 13:00: %d cycles, %d whole; 13:00 to 13:15 "
          "%d of F, INTC and PFE only, none after", n, w, late);
    check_hours();
    check(!overflow && !bad[0] && !hunting && resyncs <= 2, "every record whole and in order, the processor's buffer never over (%d lost%s%s); "
          "%u times it had to look for the next cycle", overflow, bad[0] ? "; " : "", bad, resyncs);
    check(!connections_during_compute && open_handles <= 1 && max_open == 1, "one connection at a time, none while the processor computes");
    check_status_line();
    printf("%d cycles; %d of %d checks passed\n%s\n", ncyc, nchecks - fails, nchecks, fails ? "FAIL" : "PASS");
    return fails != 0;
}

int main(int argc, char **argv)
{
    again = argc > 1 && !strcmp(argv[1], "again");
    MS0 = argc > 1 && !strcmp(argv[1], "wrap") ? 0xFFFFFFFFu - 5u * 3600 * 1000 : 0;
    upset[CLOCK_FAILS][0].from = at(0, 11, 0, 0); upset[CLOCK_FAILS][0].to = at(0, 11, 10, 0);
    upset[CLOCK_FAILS][1].from = at(1, 20, 0, 0); upset[CLOCK_FAILS][1].to = at(1, 21, 10, 0);   /* long enough for a restart */
    upset[WIFI_GONE][0].from = at(0, 12, 3, 0); upset[WIFI_GONE][0].to = at(0, 12, 8, 0);      /* in a cycle */
    upset[WIFI_GONE][1].from = at(1, 9, 0, 0); upset[WIFI_GONE][1].to = at(1, 9, 33, 0);       /* over an open */
    restart_at[0] = at(0, 13, 47, 0);                                                          /* in a cycle */
    n_restart = 2;
    restart_at[1] = at(0, 14, 25, 0);                                                          /* between two */
    upset[NO_PROC][0].from = at(1, 10, 40, 0); upset[NO_PROC][0].to = at(1, 11, 2, 0);
    upset[CHAIN_CUT][0].from = at(1, 13, 0, 0); upset[CHAIN_CUT][0].to = at(1, 13, 15, 0);
    upset[STOCK_FAILS][0].from = at(1, 13, 30, 0); upset[STOCK_FAILS][0].to = at(1, 13, 45, 0);
    upset[CONTRACTS_FAIL][0].from = at(1, 14, 0, 0); upset[CONTRACTS_FAIL][0].to = at(1, 14, 15, 0);
    upset[CLOCK_SLOW][0].from = at(6, 9, 25, 0); upset[CLOCK_SLOW][0].to = at(6, 9, 40, 0);
    upset[ASSETS_FAIL][0].from = at(6, 7, 25, 0); upset[ASSETS_FAIL][0].to = at(6, 7, 41, 0);
    end_vt = at(7, 8, 0, 0);
    keys_mode = argc > 1 && !strcmp(argv[1], "keys");
    if (keys_mode) {                                      /* a morning, Alpaca refusing the keys from 10:30 */
        memset(upset, 0, sizeof upset);
        upset[FOREIGN][0].to = 1;
        restart_at[0] = restart_at[1] = 0;
        end_vt = at(0, 16, 0, 0);
    }
    if (again) {                                          /* its own days: no other upsets */
        memset(upset, 0, sizeof upset);
        upset[WIFI_GONE][0].from = at(0, 12, 3, 0); upset[WIFI_GONE][0].to = at(0, 12, 8, 0);
        upset[WIFI_GONE][1].from = at(1, 9, 0, 0); upset[WIFI_GONE][1].to = at(1, 9, 33, 0);
        upset[FOREIGN][0].to = 1;                          /* (the computer never feeds it) */
        restart_at[0] = 0;
        restart_at[1] = at(1, 13, 47, 0);
        end_vt = at(3, 20, 0, 0);
    }

    static struct hft_config cfg = {.fetch = 1, .every = 15, .nsym = 6, .apca_key = "k", .apca_secret = "s",
                                    .sym = {"SOFI", "F", "AMC", "INTC", "PFE", "T"}};
    fetch_start(&cfg);
    tell('S');
    if (!again && !keys_mode) {
    fetch_at[0] = at(0, 20, 0, 0);                         /* /fetch at night */
    fetch_at[1] = at(1, 10, 45, 0);                        /* ... with no processor there */
    fetch_at[2] = at(2, 12, 0, 0);                         /* ... on Thanksgiving */
    }
    if (!setjmp(done)) task(NULL);
    if (getenv("LIST"))                                   /* every cycle: its beginning, session, names, hours */
        for (int i = 0; i < ncyc; i++)
            printf("cycle %3d %s session %d names %02x syms %d hours %d bad %d whole %d\n", i, clk(cycles[i].begun),
                   cycles[i].is_open, cycles[i].names, cycles[i].syms, cycles[i].hours, cycles[i].hours_bad, cycles[i].whole);

    if (keys_mode) {
        int before = 0, whole = 0;
        for (int i = 0; i < ncyc; i++) if (cycles[i].begun < at(0, 10, 30, 0)) { before++; whole += cycles[i].whole; }
        check(before >= 4 && whole == before, "before 10:30: %d cycles, %d whole", before, whole);
        check(keys_calls == 1 && keys_call_vt >= at(0, 10, 30, 0) && keys_call_vt < at(0, 10, 46, 0),
              "the keys refused (the clock: HTTP 403) from 10:30: the Wi-Fi side told once (%u), at %s",
              keys_calls, keys_calls ? clk(keys_call_vt) : "-");
        check(requests_after_keys == 0 && restarts == 0 && !in_cycle,
              "then nothing asked of Alpaca until 16:00 (%u requests), no restart (%u), no cycle left half sent",
              requests_after_keys, restarts);
        check(!strcmp(g_fetch.doing, "Alpaca refused the keys (HTTP 403): new ones on HFT-C5G-SETUP's page") &&
              g_fetch.keys_refused == 403,
              "the status page says so: \"%s\"", g_fetch.doing);
        printf("%d cycles; %d of %d checks passed\n%s\n", ncyc, nchecks - fails, nchecks, fails ? "FAIL" : "PASS");
        return fails != 0;
    }

    uint64_t f, g;
    int w, n, e;
    if (again) return again_checks();
    n = count(at(0, 8, 0, 0), at(0, 9, 25, 0), &f, &g, &w);
    int ne = count_session(at(0, 8, 0, 0), at(0, 9, 25, 0), REC_SESSION_EARLY, &f, &e);
    check(n == 6 && ne == 6 && e == 6 && f < at(0, 8, 1, 0) && g <= 905000, "Tuesday, booted at 08:00 in the early session: "
          "the first cycle at %s, then every %.0f s, %d by 09:25, %d of them of F, INTC and PFE only", clk(f), g / 1000.0, n, e);
    n = count(at(0, 9, 25, 0), at(0, 9, 30, 0), &f, &g, &w);
    check(n == 0, "09:25 to the open at 09:30: no cycle (%d)", n);
    n = count(at(0, 9, 30, 0), at(0, 11, 0, 0), &f, &g, &w);
    check(n == 6 && w == n && f < at(0, 9, 31, 0) && g <= 905000, "Tuesday: the first cycle at %s, then every %.0f s "
          "(%d by 11:00, %d whole)", clk(f), g / 1000.0, n, w);
    n = count(at(0, 11, 0, 0), at(0, 12, 0, 0), &f, &g, &w);
    check(n >= 3 && f >= at(0, 11, 10, 0) && f < at(0, 11, 11, 30) && w == n, "the clock unreadable from 11:00 to 11:10: "
          "the next cycle at %s, %d in the hour, %d whole", clk(f), n, w);
    n = count(at(0, 12, 0, 0), at(0, 13, 0, 0), &f, &g, &w);
    check(n == 4 && w >= 3, "Wi-Fi gone from 12:03 to 12:08, in a cycle: %d cycles in the hour, %d whole", n, w);
    n = count(at(0, 13, 45, 0), at(0, 14, 0, 0), &f, &g, &w);
    int k = 0;
    uint64_t after = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(0, 13, 47, 0) && !after) after = cycles[i].begun;
    for (int i = 0; i < ncyc; i++) k += cycles[i].begun < at(0, 13, 47, 0) && cycles[i].begun >= at(0, 13, 40, 0) && !cycles[i].whole;
    check(k == 1 && after && after < at(0, 13, 48, 0), "the processor restarted at 13:47 in a cycle: that one dropped (%d), "
          "a new one at %s", k, clk(after));
    after = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(0, 14, 25, 0) && !after) after = cycles[i].begun;
    check(after && after < at(0, 14, 26, 0), "... restarted at 14:25 between cycles: a cycle at %s", clk(after));
    n = count(at(0, 15, 0, 0), at(0, 16, 0, 0), &f, &g, &w);
    check(n == 4 && w == n, "Tuesday's last hour: %d cycles, %d whole", n, w);
    n = count(at(0, 16, 0, 5), at(0, 16, 15, 0), &f, &g, &w);
    ne = count_session(at(0, 16, 0, 5), at(0, 16, 15, 0), REC_SESSION_LATE, &f, &e);
    check(n == 1 && ne == 1 && e == 1, "Tuesday's late session, 16:00 to 16:15: %d cycle of F, INTC and PFE only, at %s",
          e, clk(f));
    n = count(at(0, 16, 15, 0), at(1, 7, 30, 0), &f, &g, &w);
    check(n == 1 && w == 1 && f >= at(0, 20, 0, 0) && f < at(0, 20, 0, 10), "Tuesday after 16:15, the night: no cycle but "
          "/fetch's at 20:00 (%d, at %s)", n, clk(f));
    n = count(at(1, 7, 30, 0), at(1, 9, 0, 0), &f, &g, &w);
    ne = count_session(at(1, 7, 30, 0), at(1, 9, 0, 0), REC_SESSION_EARLY, &f, &e);
    check(n == 6 && ne == 6 && e == 6 && f < at(1, 7, 31, 0), "Wednesday's early session: the first at %s, %d cycles by 09:00, "
          "%d of F, INTC and PFE only", clk(f), n, e);
    n = count(at(1, 9, 30, 0), at(1, 10, 30, 0), &f, &g, &w);
    check(n >= 4 && f < at(1, 9, 34, 0), "Wi-Fi gone over Wednesday's open (until 09:33): the first cycle at %s", clk(f));
    n = count(at(1, 10, 40, 0), at(1, 11, 2, 0), &f, &g, &w);
    after = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(1, 11, 2, 0) && !after) after = cycles[i].begun;
    k = 0;
    for (int i = 0; i < ncyc; i++) k += cycles[i].begun >= at(1, 10, 41, 0) && cycles[i].begun < at(1, 11, 2, 0);
    check(after && after < at(1, 11, 10, 0) && k == 0, "no processor from 10:40 to 11:02, /fetch at 10:45: nothing sent to it "
          "(%d cycles), a cycle at %s", k, clk(after));
    after = 0;
    k = foreign_cycle >= 0 && !cycles[foreign_cycle].whole;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= upset[FOREIGN][0].to && !after) after = cycles[i].begun;
    check(k && after && after < upset[FOREIGN][0].to + 16 * 60000, "the computer feeding from %s to %s, in a cycle: that one "
          "dropped (%s), the module's next at %s", clk(upset[FOREIGN][0].from), clk(upset[FOREIGN][0].to), k ? "yes" : "no", clk(after));
    k = 0;
    int z = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(1, 12, 59, 0) && cycles[i].begun < at(1, 13, 14, 0)) { k = cycles[i].whole; z = cycles[i].zero_ends; }
    check(k && z == 1, "INTC's chain stops half way (30 s of nothing): the cycle whole, %d chain marked as cut (no book)", z);
    k = z = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(1, 13, 29, 0) && cycles[i].begun < at(1, 13, 44, 0)) { k = cycles[i].whole; z = cycles[i].syms; }
    check(k && z == 5, "AMC's stock unreadable: the cycle whole, %d of 6 symbols", z);
    k = z = 0;
    for (int i = 0; i < ncyc; i++) if (cycles[i].begun >= at(1, 13, 59, 0) && cycles[i].begun < at(1, 14, 14, 0)) { k = cycles[i].whole; z = cycles[i].ends - cycles[i].zero_ends; }
    check(k && z == 6, "the contracts refused (429): the cycle whole, its %d chains without open interest", z);
    n = count(at(1, 15, 0, 0), at(1, 16, 0, 0), &f, &g, &w);
    check(n == 4 && w == n, "Wednesday's last hour: %d cycles, %d whole", n, w);
    ne = count_session(at(1, 16, 0, 5), at(1, 16, 15, 0), REC_SESSION_LATE, &f, &e);
    check(ne == 1 && e == 1, "Wednesday's late session: %d cycle of F, INTC and PFE only, at %s", e, clk(f));
    n = count(at(1, 16, 15, 0), at(3, 7, 30, 0), &f, &g, &w);
    check(n == 1 && w == 1 && f >= at(2, 12, 0, 0) && f < at(2, 12, 0, 10), "Wednesday night, Thanksgiving (no early or late "
          "session), its night: no cycle but /fetch's on Thanksgiving at 12:00 (%d, at %s)", n, clk(f));
    n = count(at(3, 7, 30, 0), at(3, 9, 30, 0), &f, &g, &w);
    ne = count_session(at(3, 7, 30, 0), at(3, 9, 25, 0), REC_SESSION_EARLY, &f, &e);
    check(n == 8 && ne == 8 && e == 8 && f < at(3, 7, 31, 0), "Friday's early session: the first at %s, %d cycles, %d of F, "
          "INTC and PFE only, none from 09:25", clk(f), n, e);
    n = count(at(3, 9, 30, 0), at(3, 13, 0, 5), &f, &g, &w);
    check(n == 14 && f < at(3, 9, 31, 0) && g <= 905000 && w == n, "Friday (closes at 13:00): the first at %s, %d cycles, "
          "%d whole", clk(f), n, w);
    n = count(at(3, 13, 0, 5), at(3, 13, 15, 0), &f, &g, &w);
    ne = count_session(at(3, 13, 0, 5), at(3, 13, 15, 0), REC_SESSION_LATE, &f, &e);
    check(n == 1 && ne == 1 && e == 1, "Friday's late session, 13:00 to 13:15: %d cycle of F, INTC and PFE only, at %s", e, clk(f));
    n = count(at(3, 13, 15, 0), at(6, 7, 30, 0), &f, &g, &w);
    check(n == 0, "Friday's afternoon, the weekend, Monday before 07:30: no cycle (%d)", n);
    n = count(at(6, 7, 30, 0), at(6, 9, 30, 0), &f, &g, &w);
    ne = count_session(at(6, 7, 30, 0), at(6, 9, 25, 0), REC_SESSION_EARLY, &f, &e);
    check(n == 7 && ne == 7 && e == 7 && f >= at(6, 7, 41, 0) && f < at(6, 7, 43, 0), "Monday, Alpaca's assets unreadable from "
          "07:25 to 07:41: read again every minute, the first early cycle at %s, %d cycles, %d of F, INTC and PFE only", clk(f), n, e);
    n = count(at(6, 9, 30, 0), at(6, 16, 0, 5), &f, &g, &w);
    check(n == 26 && f < at(6, 9, 31, 30) && g <= 905000 && w == n, "Monday, the clock slow to answer at the open: the first at "
          "%s, %d cycles, %d whole", clk(f), n, w);
    ne = count_session(at(6, 16, 0, 5), at(6, 16, 15, 0), REC_SESSION_LATE, &f, &e);
    n = count(at(6, 16, 15, 0), at(7, 7, 30, 0), &f, &g, &w);
    check(ne == 1 && e == 1 && n == 0, "Monday's late session: %d cycle of F, INTC and PFE only; the night: %d", e, n);
    check_hours();
    check(assets_asked == 30, "Alpaca's assets read once a trading day, Thanksgiving none: %u reads (6 symbols, 5 mornings)",
          assets_asked);
    k = 0;
    for (int i = 0; i < ncyc; i++) k += cycles[i].whole && !cycles[i].is_open;
    check(k == 2, "every cycle sent as the market is: %d cycles marked closed (/fetch's two)", k);
    k = 0;
    for (int i = 0; i < ncyc; i++) k += cycles[i].is_open > REC_SESSION_LATE;
    check(k == 0, "no session but closed, open, early and late (%d)", k);
    check(!overflow && !bad[0] && !hunting, "every record whole and in order, the processor's buffer never over (%d lost%s%s); "
          "%u times it had to look for the next cycle (after the upsets)", overflow, bad[0] ? "; " : "", bad, resyncs);
    check(!connections_during_compute, "no chain's download open while the processor computes (%u reads were)",
          connections_during_compute);
    check(restarts >= 1 && restarts <= 80, "the clock unreadable for over an hour at night: it restarts itself (%u times asked)", restarts);
    check(open_handles <= 1 && max_open == 1, "one connection at a time, all closed (%u open at the end, %u at once)",
          open_handles, max_open);
    check_status_line();
    printf("%d cycles in six days; %d of %d checks passed\n%s\n", ncyc, nchecks - fails, nchecks, fails ? "FAIL" : "PASS");
    return fails != 0;
}
