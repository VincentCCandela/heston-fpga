/* The response reader (esp01s/main/httpr.c) on its own: every framing, cut at every byte and at random; and damaged
 * responses (bytes changed, dropped, repeated, cut short), which it must refuse or read without a wrong access (built
 * with the address and undefined-behaviour sanitizers by run_tests.py).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "httpr.h"

static char got[70000];
static int ngot, stop_at = -1;
static int body(void *ctx, const char *p, int n)
{
    (void)ctx;
    if (n <= 0 || ngot + n > (int)sizeof got) abort();
    memcpy(got + ngot, p, (size_t)n);
    ngot += n;
    return stop_at >= 0 && ngot >= stop_at ? -7 : 0;
}

static unsigned long long x = 88172645463325252ull;
static unsigned rnd(unsigned n) { x ^= x << 13; x ^= x >> 7; x ^= x << 17; return (unsigned)(x % n); }

static int feed(struct httpr *h, const char *d, int n, int mode)
{
    httpr_init(h);
    ngot = 0;
    for (int i = 0; i < n && !h->done;) {
        int k = mode == 1 ? 1 : mode == 0 ? n : 1 + (int)rnd(mode == 2 ? 40 : 1500);
        if (k > n - i) k = n - i;
        char *copy = malloc((size_t)k);             /* its own block: a read past it shows */
        memcpy(copy, d + i, (size_t)k);
        int r = httpr_feed(h, copy, k, body, NULL);
        free(copy);
        if (r) return -1;
        i += k;
    }
    return h->done ? 0 : 1;
}

static int make(char *d, const char *b, int nb, int chunked)
{
    int n = sprintf(d, "HTTP/1.1 200 OK\r\nDate: x\r\ncOnTeNt-TyPe: application/json\r\nX-Long: %0300d\r\n", 7);
    if (!chunked) {
        n += sprintf(d + n, "Content-Length:  %d \r\n\r\n", nb);
        memcpy(d + n, b, (size_t)nb);
        return n + nb;
    }
    n += sprintf(d + n, "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n");
    for (int p = 0; p < nb;) {
        int k = 1 + (int)rnd(chunked == 1 ? 9 : 5000);
        if (k > nb - p) k = nb - p;
        n += sprintf(d + n, rnd(2) ? "%x\r\n" : "%X;ext=1\r\n", k);
        memcpy(d + n, b + p, (size_t)k);
        n += k;
        p += k;
        n += sprintf(d + n, "\r\n");
    }
    n += sprintf(d + n, rnd(2) ? "0\r\n\r\n" : "0\r\nX-Trailer: y\r\n\r\n");
    return n;
}

int main(void)
{
    static char b[60000], d[400000], e[400000];
    struct httpr h;
    int bad = 0, n, runs = 0;
    for (int i = 0; i < (int)sizeof b; i++) b[i] = (char)rnd(256);
    for (int it = 0; it < 3000; it++) {
        int nb = (int)rnd(it % 3 ? 3000 : 60000), c = (int)rnd(3);
        n = make(d, b, nb, c);
        for (int mode = 0; mode < 4; mode++) {
            if (mode == 1 && n > 30000) continue;
            runs++;
            bad += feed(&h, d, n, mode) != 0 || h.status != 200 || ngot != nb || memcmp(got, b, (size_t)nb);
            if (nb && n > 10) bad += feed(&h, d, n - 1 - (c ? 0 : 0), mode) == 0;      /* a byte short: not whole */
        }
    }
    printf("%d responses read whole, %d wrong\n", runs, bad);
    static const struct { const char *t; int want; } refused[] = {
        {"HTTP/1.1 200 OK\r\n\r\nbody", -1},                                          /* nothing tells its end */
        {"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 4\r\n\r\nbody", -1},
        {"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\nbody", -1}, {"HTTP/1.1 200 OK\r\nContent-Length: -4\r\n\r\nbody", -1},
        {"HTTP/1.1 200 OK\r\nContent-Length: 99999999999\r\n\r\nbody", -1}, {"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", -1},
        {"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabcd\r\n0\r\n\r\n", -1}, {"SSH-2.0-x\r\n", -1}, {"HTTP/1.1 20 OK\r\n", -1},
        {"HTTP/1.1 429 Too Many\r\nContent-Length: 4\r\n\r\nbody", 0}, {"HTTP/1.1 301 Moved\r\nLocation: https://x/\r\n\r\n", 0},
        {"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbody", 0}, {"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", 0},
    };
    for (unsigned i = 0; i < sizeof refused / sizeof *refused; i++)
        for (int mode = 0; mode < 2; mode++) {
            int r = feed(&h, refused[i].t, (int)strlen(refused[i].t), mode);
            if (r != refused[i].want || (h.status != 200 && ngot)) { bad++; printf("wrong on %.40s: %d\n", refused[i].t, r); }
        }
    stop_at = 100;
    n = make(d, b, 5000, 1);
    bad += feed(&h, d, n, 3) != -1 || h.stopped != -7;
    stop_at = -1;
    int whole = 0, refs = 0, part = 0;
    for (int it = 0; it < 120000; it++) {
        n = make(d, b, (int)rnd(400), (int)rnd(3));
        memcpy(e, d, (size_t)n);
        for (int k = 1 + (int)rnd(4); k > 0 && n > 4; k--) {
            int p = (int)rnd((unsigned)n);
            switch (rnd(4)) {
            case 0: e[p] = (char)rnd(256); break;
            case 1: memmove(e + p, e + p + 1, (size_t)(n - p - 1)); n--; break;
            case 2: memmove(e + p + 1, e + p, (size_t)(n - p)); n++; break;
            default: n = p + 1; break;
            }
        }
        int r = feed(&h, e, n, (int)rnd(4));
        whole += r == 0; refs += r < 0; part += r > 0;
        if (ngot > 400 + 60000) bad++;
    }
    printf("120000 damaged: %d refused, %d not whole, %d read (the damage in the text or a header); %d wrong in all\n", refs, part, whole, bad);
    return bad != 0;
}
