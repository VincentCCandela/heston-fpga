/* The module's heap and network under esp01s/test/sim_sdk.py: every allocation of the SDK's network code, mbedTLS and
 * the module's own is counted, and refused past HEAP_LIMIT (bytes; 0: none); the reads under TLS can be broken on
 * purpose:
 *
 *   HEAP_FAIL=n    the n-th allocation is refused
 *   NET_SEG=n      a read gives at most n bytes (a TCP segment at a time: 1460; 1 to 1460 at random: 0 < n < 0)
 *   NET_RANDOM=1   ... and a random number of them
 *   NET_STALL=n    after n bytes of a connection nothing more arrives (a select times out at once, as after its 30 s)
 *   NET_DROP=n     after n bytes the server has closed the connection
 *   NET_ONLY=text  only on connections whose request's URL contains text
 *   NET_PORT=n     every connection goes to this computer, port n (test_net.py's server)
 *   NET_RCVBUF=n   the connections' receive buffer (the module's window: 5840)
 *   NET_FAST=n     the waits under TLS n times shorter
 *
 * 64-bit pointers make the structures larger here than on the module; a block's header is counted as 12 bytes.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <netdb.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "sim_heap.h"

#define OVH 12
struct hdr { size_t len, acct; };
struct sim_heap sim_heap;

static size_t limit(void)
{
    static long l = -1;
    if (l < 0) {
        const char *e = getenv("HEAP_LIMIT");
        l = e ? atol(e) : 0;
    }
    return (size_t)l;
}

void *sh_malloc(size_t n)
{
    size_t acct = ((n + 3) & ~(size_t)3) + OVH;
    static long fail_at = -1, count;
    if (fail_at < 0) fail_at = getenv("HEAP_FAIL") ? atol(getenv("HEAP_FAIL")) : 0;
    sim_heap.allocs = (size_t)++count;
    if ((fail_at && count == fail_at) || (limit() && sim_heap.cur + acct > limit())) {
        sim_heap.refused++;
        sim_heap.refused_len = n;
        return NULL;
    }
    struct hdr *h = malloc(sizeof *h + n);
    if (!h) return NULL;
    h->len = n;
    h->acct = acct;
    sim_heap.cur += acct;
    sim_heap.blocks++;
    if (sim_heap.cur > sim_heap.peak) sim_heap.peak = sim_heap.cur;
    if (sim_heap.cur > sim_heap.req_peak) sim_heap.req_peak = sim_heap.cur;
    return h + 1;
}

void sh_free(void *p)
{
    if (!p) return;
    struct hdr *h = (struct hdr *)p - 1;
    sim_heap.cur -= h->acct;
    sim_heap.blocks--;
    free(h);
}

void *sh_calloc(size_t n, size_t s)
{
    void *p = sh_malloc(n * s);
    if (p) memset(p, 0, n * s);
    return p;
}

void *sh_realloc(void *p, size_t n)
{
    if (!p) return sh_malloc(n);
    size_t old = ((struct hdr *)p - 1)->len;
    void *q = sh_malloc(n);
    if (!q) return NULL;
    memcpy(q, p, old < n ? old : n);
    sh_free(p);
    return q;
}

char *sh_strdup(const char *s)
{
    size_t n = strlen(s) + 1;
    char *p = sh_malloc(n);
    if (p) memcpy(p, s, n);
    return p;
}

char *sh_strndup(const char *s, size_t n)
{
    size_t k = strnlen(s, n);
    char *p = sh_malloc(k + 1);
    if (p) {
        memcpy(p, s, k);
        p[k] = 0;
    }
    return p;
}

int sh_vasprintf(char **out, const char *fmt, va_list a)
{
    va_list b;
    va_copy(b, a);
    int n = vsnprintf(NULL, 0, fmt, b);
    va_end(b);
    *out = sh_malloc((size_t)n + 1);
    if (!*out) return -1;
    return vsnprintf(*out, (size_t)n + 1, fmt, a);
}

int sh_asprintf(char **out, const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    int n = sh_vasprintf(out, fmt, a);
    va_end(a);
    return n;
}

void *heap_caps_calloc(size_t n, size_t size, unsigned caps) { (void)caps; return sh_calloc(n, size); }
void heap_caps_free(void *p) { sh_free(p); }
void *esp_mbedtls_mem_calloc(size_t n, size_t size) { return sh_calloc(n, size); }
void esp_mbedtls_mem_free(void *p) { sh_free(p); }
uint32_t esp_get_free_heap_size(void) { return limit() ? (uint32_t)(limit() - sim_heap.cur) : 1u << 30; }

uint32_t esp_random(void) { return (uint32_t)rand(); }

uint32_t xTaskGetTickCount(void)                     /* a tick a millisecond (stub_sdk/freertos) */
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint32_t)(t.tv_sec * 1000 + t.tv_nsec / 1000000);
}

static long env(const char *name)
{
    const char *e = getenv(name);
    return e ? atol(e) : 0;
}

/* ---- the network --------------------------------------------------------------------------------------------- */
static int broken_here(void)
{
    const char *only = getenv("NET_ONLY");
    return !only || strstr(sim_heap.url, only) != NULL;
}

int sh_getaddrinfo(const char *host, const char *port, const struct addrinfo *hints, struct addrinfo **out)
{
    struct addrinfo h = *hints;
    h.ai_family = AF_INET;                           /* the module has no IPv6 */
    return getaddrinfo(env("NET_PORT") ? "127.0.0.1" : host, port, &h, out);
}

int sh_connect(int fd, const struct sockaddr *a, socklen_t n)
{
    struct sockaddr_in in = *(const struct sockaddr_in *)a;
    if (env("NET_PORT")) {
        in.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        in.sin_port = htons((uint16_t)env("NET_PORT"));
    }
    if (env("NET_RCVBUF")) {
        int b = (int)env("NET_RCVBUF");
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &b, sizeof b);
    }
    if (env("NET_FAST")) {
        struct timeval t = {0, 30000000 / env("NET_FAST")};
        t.tv_sec = t.tv_usec / 1000000;
        t.tv_usec %= 1000000;
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t);
    }
    (void)n;
    return connect(fd, (struct sockaddr *)&in, sizeof in);
}

int sh_select(int n, fd_set *r, fd_set *w, fd_set *e, struct timeval *t)
{
    if (r && broken_here() && env("NET_STALL") && sim_heap.received >= (size_t)env("NET_STALL")) {
        FD_ZERO(r);
        if (e) FD_ZERO(e);
        sim_heap.stalls++;
        return 0;                                    /* the 30 s run out */
    }
    struct timeval fast;
    if (t && env("NET_FAST")) {
        uint64_t us = ((uint64_t)t->tv_sec * 1000000 + (uint64_t)t->tv_usec) / (uint64_t)env("NET_FAST");
        fast.tv_sec = (time_t)(us / 1000000);
        fast.tv_usec = (suseconds_t)(us % 1000000);
        t = &fast;
    }
    return select(n, r, w, e, t);
}

ssize_t sh_read(int fd, void *b, size_t n)
{
    if (broken_here()) {
        if (env("NET_DROP") && sim_heap.received >= (size_t)env("NET_DROP")) {
            sim_heap.drops++;
            return 0;
        }
        if (env("NET_STALL") && sim_heap.received >= (size_t)env("NET_STALL")) {
            sim_heap.stalls++;
            errno = EAGAIN;                          /* SO_RCVTIMEO run out */
            return -1;
        }
    }
    size_t seg = (size_t)env("NET_SEG");
    if (seg) {
        if (env("NET_RANDOM")) seg = 1 + (size_t)rand() % seg;
        if (n > seg) n = seg;
    }
    ssize_t k = read(fd, b, n);
    if (k > 0) sim_heap.received += (size_t)k;
    return k;
}
