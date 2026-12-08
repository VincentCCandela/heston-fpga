/* The fetcher's cycle (esp01s/main/fetch.c, compiled here unchanged) on this computer, against the live sources: its
 * HTTPS requests made by esp01s/test/sim_http.py (the Alpaca keys as flash.py takes them, never printed), the board's
 * processor a stand-in that reads every byte at once and answers every sync.  The records the module would send go
 * to a file, for the board's processor (tools/run_cycle.py --records) or the host build.
 * What this cannot show: the module's memory, its C library (newlib nano: no floats in printf), its timing.
 * Built by sim_sdk.py (SIM_SDK) it makes its requests with main/https.c over the SDK's own TLS and mbedTLS instead, on
 * a counted heap (sim_heap.c).
 *
 *     gcc -O1 -g -Wall -Wno-unused-function -I esp01s/test/stub -o build/sim_fetch esp01s/test/sim_fetch.c \
 *         esp01s/main/feeds.c esp01s/main/jstream.c esp01s/main/recenc.c esp01s/main/credit.c
 *     build/sim_fetch build/sim_fetch.bin [SOFI,F,AMC,INTC,PFE,T]          (from the repository's root)
 * The bitcoin build's cycle (Deribit, no keys): the same with -DHFT_BTC and esp01s/main/feeds_btc.c added.
 */
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifdef SIM_SDK
#include "sim_heap.h"
#include "../main/https.h"
static int sim_https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms,
                         httpr_body_fn body, void *ctx, int *status, int *stopped);
#define ISRG_ROOTS_PEM ISRG_ROOTS_REAL                  /* SIM_ROOTS: another set of roots (test_net.py's server) */
#include "../main/isrg_roots.h"
#undef ISRG_ROOTS_PEM
#ifdef HFT_BTC
#define DERIBIT_ROOTS_PEM DERIBIT_ROOTS_REAL            /* SIM_ROOTS too: the wrong ones must fail the handshake */
#include "../main/deribit_roots.h"
#undef DERIBIT_ROOTS_PEM
#else
#define TREASURY_ROOTS_PEM TREASURY_ROOTS_REAL          /* SIM_ROOTS too: test_net.py's server is the Treasury */
#include "../main/treasury_roots.h"
#undef TREASURY_ROOTS_PEM
#endif
static const char *sim_roots(void)
{
    static char buf[16384];
    const char *path = getenv("SIM_ROOTS");
    if (!path) return ISRG_ROOTS_REAL;
    FILE *f = fopen(path, "r");
    size_t n = f ? fread(buf, 1, sizeof buf - 1, f) : 0;
    if (f) fclose(f);
    buf[n] = 0;
    return buf;
}
#define ISRG_ROOTS_PEM sim_roots()
#ifdef HFT_BTC
#define DERIBIT_ROOTS_PEM (getenv("SIM_ROOTS") ? sim_roots() : DERIBIT_ROOTS_REAL)
#else
#define TREASURY_ROOTS_PEM (getenv("SIM_ROOTS") ? sim_roots() : TREASURY_ROOTS_REAL)
#endif
#define https_get sim_https_get                         /* fetch.c's: each request's memory, reported at its end */
#endif
#include "../main/fetch.c"
#ifdef SIM_SDK
#undef https_get
#endif

/* ---- main.c's, tls_mem.c's and FreeRTOS's ---------------------------------------------------------------------- */
volatile enum wifi_state g_wifi = WIFI_UP;
volatile uint8_t g_wifi_reason;
char g_ssid[33], g_host[32];
uint16_t g_port;
void wifi_keys_refused(void) { fprintf(stderr, "sim_fetch: Alpaca refused the keys: the module would open its setup network\n"); exit(3); }
#ifndef SIM_SDK
struct tls_mem_stats g_tls;
void tls_mem_init(void) { }
void tls_mem_keep(void) { }
void tls_mem_release(void) { }
#endif

uint32_t ms_now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint32_t)(t.tv_sec * 1000 + t.tv_nsec / 1000000);
}

TaskHandle_t xTaskGetCurrentTaskHandle(void) { return NULL; }
void vTaskDelay(TickType_t ticks) { (void)ticks; }
void esp_restart(void) { fprintf(stderr, "sim_fetch: a restart\n"); exit(9); }
UBaseType_t uxTaskGetStackHighWaterMark(TaskHandle_t t) { (void)t; return 0; }
BaseType_t xTaskCreate(void (*fn)(void *), const char *name, uint32_t stack, void *arg, UBaseType_t prio,
                       TaskHandle_t *out)
{
    (void)fn; (void)name; (void)stack; (void)arg; (void)prio; (void)out;
    return 1;                                       /* no task: main runs the cycle */
}

/* ---- the link: the processor's stand-in ------------------------------------------------------------------------ */
#define WINDOW 960                                  /* sw/plat_board.c's */
static FILE *rec_out;
static uint8_t from_p[4096];
static size_t np;
static uint32_t consumed;
static uint8_t hdr[4];
static int nh;
static uint32_t body_left;
static unsigned nrec[16], syncs;

static void p_say(const uint8_t *b, size_t n)
{
    if (np + n > sizeof from_p) {
        fprintf(stderr, "sim_fetch: the processor's answers pile up unread\n");
        exit(1);
    }
    memcpy(from_p + np, b, n);
    np += n;
}

static void p_count(int what)                       /* sw/plat_board.c's tell() */
{
    uint8_t b[5] = {(uint8_t)what, (uint8_t)consumed, (uint8_t)(consumed >> 8), WINDOW & 0xFF, WINDOW >> 8};
    p_say(b, 5);
}

size_t link_rx_peek(const uint8_t **p) { *p = from_p; return np; }
void link_rx_take(size_t n) { memmove(from_p, from_p + n, np - n); np -= n; }
void link_set_reader(TaskHandle_t t) { (void)t; }

bool link_rx_wait(TickType_t ticks)
{
    if (!np) usleep((useconds_t)ticks * 1000);
    return np > 0;
}

void link_write(const uint8_t *p, size_t n)
{
    if (n > WINDOW) {
        fprintf(stderr, "sim_fetch: %zu bytes at once, more than the processor's window\n", n);
        exit(1);
    }
    fwrite(p, 1, n, rec_out);
    for (size_t i = 0; i < n; i++) {                /* each record's header, as cycle.c reads it */
        if (body_left) {
            body_left--;
            continue;
        }
        hdr[nh++] = p[i];
        if (nh == 4) {
            nh = 0;
            body_left = (uint32_t)(hdr[2] | hdr[3] << 8);
            if (hdr[1] != 0 || hdr[0] >= 16) {
                fprintf(stderr, "sim_fetch: a malformed record header %02x %02x\n", hdr[0], hdr[1]);
                exit(1);
            }
            nrec[hdr[0]]++;
            if (hdr[0] == REC_SYNC) {
                syncs++;
                p_say((const uint8_t *)"Y", 1);
            }
        }
    }
    consumed += (uint32_t)n;
    p_count('K');
}

static unsigned long longest_url;

#ifdef SIM_SDK
/* ---- the network: main/https.c over the SDK's own ----------------------------------------------------------------- */
static size_t sim_first_allocs;
static int sim_https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms,
                         httpr_body_fn body, void *ctx, int *status, int *stopped)
{
    snprintf(sim_heap.url, sizeof sim_heap.url, "%s%s", host, path);
    if (strlen(path) + 8 + strlen(host) > longest_url) longest_url = strlen(path) + 8 + strlen(host);
    sim_heap.req_peak = sim_heap.cur;
    sim_heap.received = 0;
    int r = https_get(host, path, extra, pem, timeout_ms, body, ctx, status, stopped);
    tls_mem_release();                              /* as fetch.c does next: what is left then is left for good */
    if (!sim_first_allocs) sim_first_allocs = sim_heap.allocs;
    const char *q = strchr(sim_heap.url, '?');
    printf("  %-72.*s %8zu bytes received, heap peak %6zu, %zu bytes (%zu blocks) left%s\n",
           q ? (int)(q - sim_heap.url) : (int)strlen(sim_heap.url), sim_heap.url, sim_heap.received, sim_heap.req_peak,
           sim_heap.cur, sim_heap.blocks, r ? " (failed)" : "");
    return r;
}

static void sim_keys(struct hft_config *cfg)        /* the Alpaca keys, as flash.py takes them; never printed */
{
    if (getenv("SIM_ROOTS")) {                      /* not to another server */
        snprintf(cfg->apca_key, sizeof cfg->apca_key, "key");
        snprintf(cfg->apca_secret, sizeof cfg->apca_secret, "secret");
        return;
    }
    char path[256], line[256];
    snprintf(path, sizeof path, "%s/.config/lsv/alpaca.env", getenv("HOME") ? getenv("HOME") : "");
    FILE *f = fopen(path, "r");
    while (f && fgets(line, sizeof line, f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (!strncmp(line, "ALPACA_KEY_ID=", 14)) snprintf(cfg->apca_key, sizeof cfg->apca_key, "%s", line + 14);
        if (!strncmp(line, "ALPACA_SECRET_KEY=", 18)) snprintf(cfg->apca_secret, sizeof cfg->apca_secret, "%s", line + 18);
    }
    if (f) fclose(f);
}
#else
/* ---- the network: one sim_http.py a request ----------------------------------------------------------------- */
static const char *helper = "esp01s/test/sim_http.py";

int https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms, httpr_body_fn body,
              void *ctx, int *status, int *stopped)
{
    (void)pem; (void)timeout_ms;
    char full[1024];
    int fd[2];
    *status = *stopped = 0;
    snprintf(full, sizeof full, "https://%s%s", host, path);
    if (strlen(full) >= sizeof url) {               /* fetch.c's buffer: snprintf would have cut it */
        fprintf(stderr, "sim_fetch: a URL of %zu bytes, fetch.c's buffer is %zu\n", strlen(full), sizeof url);
        exit(1);
    }
    if (strlen(full) > longest_url) longest_url = strlen(full);
    if (pipe(fd)) return HTTPS_CONNECT;
    pid_t pid = fork();
    if (pid == 0) {
        dup2(fd[1], 1);
        close(fd[0]);
        close(fd[1]);
        execlp("python3", "python3", "-I", helper, extra[0] ? "--alpaca" : "--plain", full, (char *)NULL);
        _exit(127);
    }
    close(fd[1]);
    char line[64], c, buf[1024];
    int n = 0, length, r = HTTPS_OK;
    while (n < 63 && read(fd[0], &c, 1) == 1 && c != '\n') line[n++] = c;
    line[n] = 0;
    if (sscanf(line, "%d %d", status, &length) != 2 || *status == 0) r = HTTPS_CONNECT;
    while (r == HTTPS_OK && *status == 200 && (n = (int)read(fd[0], buf, sizeof buf)) > 0)
        if ((*stopped = body(ctx, buf, n)) != 0) r = HTTPS_STOPPED;
    close(fd[0]);
    waitpid(pid, NULL, 0);
    return r;
}

static void sim_keys(struct hft_config *cfg)
{
    snprintf(cfg->apca_key, sizeof cfg->apca_key, "sim_http.py's");
    snprintf(cfg->apca_secret, sizeof cfg->apca_secret, "sim_http.py's");
}
#endif

/* ---- one cycle -------------------------------------------------------------------------------------------------- */
int main(int argc, char **argv)
{
    signal(SIGPIPE, SIG_IGN);                       /* lwIP has none */
    const char *out = argc > 1 ? argv[1] : "build/sim_fetch.bin";
    const char *syms = argc > 2 ? argv[2] : "SOFI,F,AMC,INTC,PFE,T";
    static struct hft_config cfg;
    cfg.fetch = 1;
    cfg.every = 15;
    for (const char *s = syms; *s && cfg.nsym < HFT_SYMBOLS;) {
        size_t k = strcspn(s, ",");
        snprintf(cfg.sym[cfg.nsym++], sizeof cfg.sym[0], "%.*s", (int)k, s);
        s += k + (s[k] == ',');
    }
    sim_keys(&cfg);
    fetch_start(&cfg);
    rec_out = fopen(out, "wb");
    if (!rec_out) {
        perror(out);
        return 2;
    }
    p_count('S');                                   /* the processor's program starts, then idles a second */
    p_count('K');
    take_commands();
    if (!K.synced) {
        fprintf(stderr, "sim_fetch: not in step with the stand-in\n");
        return 1;
    }
    static struct clock_rd clk;
#ifdef HFT_BTC
    if (btc_clock(&clk)) {
#else
    clock_rd_init(&clk);
    if (get(TRADING "/v2/clock", 1, (feed_fn)clock_rd_feed, &clk) || !clk.now) {
#endif
        fprintf(stderr, "sim_fetch: the clock could not be read\n");
#ifdef SIM_SDK
        int fds = 0;
        for (int i = 3; i < 256; i++) fds += fcntl(i, F_GETFD) != -1;
        printf("no clock; sockets left open: %d\nheap: peak %zu bytes, %zu left\n", fds - 1, sim_heap.peak, sim_heap.cur);
#endif
        return 1;
    }
    char t[32];
    fmt_utc(t, sizeof t, clk.now);
    static const char *const SESSION[] = {"closed", "open", "open early", "open late"};
    int session = session_now(&clk);                /* (it reads the names' hours: Alpaca's assets) */
    fprintf(stderr, "the clock: %s, the market %s, New York %+d h; options early and late: %#x (bit i: symbol i)\n", t,
            SESSION[session], (int)clk.utc_offset / 3600, (unsigned)g_fetch.ext_mask);
    uint32_t t0 = ms_now();
    int r = run_cycle(&clk, session);
    fclose(rec_out);
    printf("the cycle: %s in %.1f s; %u requests, %u failed; %u bytes of records to %s; %u syncs answered\n",
           r ? "CUT OFF" : "sent", (ms_now() - t0) / 1000.0, (unsigned)g_fetch.requests, (unsigned)g_fetch.errors,
           (unsigned)g_fetch.bytes, out, syncs);
    printf("records: cycle %u, clock %u, curve %u, stock %u, hours %u, closes %u, divs %u, chain %u, quotes %u, open "
           "interest %u, chain end %u, sync %u, end %u\n", nrec[REC_CYCLE], nrec[REC_CLOCK], nrec[REC_CURVE],
           nrec[REC_STOCK], nrec[REC_HOURS], nrec[REC_CLOSES], nrec[REC_DIVS], nrec[REC_CHAIN], nrec[REC_QUOTES],
           nrec[REC_OI], nrec[REC_CHAIN_END], nrec[REC_SYNC], nrec[REC_END]);
    printf("the longest URL %lu bytes (fetch.c's buffer %zu)\n", longest_url, sizeof url);
#ifdef SIM_SDK
    int fds = 0;
    for (int i = 3; i < 256; i++) fds += fcntl(i, F_GETFD) != -1;
    printf("sockets left open: %d\n%zu allocations, first request: %zu\n", fds, sim_heap.allocs, sim_first_allocs);
    printf("heap: peak %zu bytes, %zu left; %zu allocations refused (the last %zu bytes); the TLS memory: %u refused, the "
           "largest record buffer %u\n", sim_heap.peak, sim_heap.cur, sim_heap.refused, sim_heap.refused_len,
           (unsigned)g_tls.fails, (unsigned)g_tls.big_max);
#endif
    return r || g_fetch.errors ? 1 : 0;
}
