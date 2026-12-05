/* The bitcoin build's parsers (esp01s/main/feeds_btc.c) on this computer: a reply's text fed in pieces of random
 * sizes, as it arrives over TLS, and what the parser makes of it printed one value a line, for test_btc.py to set
 * against its own reading of the same text.
 *
 *     test_btc time|index|closes UNTIL|book MAX_DAY K_LO K_HI  FILE  SEED
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "feeds_btc.h"

static unsigned long rng = 1;
static int piece(void)
{
    rng = rng * 6364136223846793005ul + 1442695040888963407ul;
    int r = (int)((rng >> 33) % 1000);
    return r < 500 ? 1 + r % 7 : 1 + r;            /* half of them tiny, the rest up to 1000 bytes */
}

typedef int (*feed_t)(void *rd, const char *p, int n);
static int feed_all(feed_t feed, void *rd, const char *text, long len)
{
    for (long i = 0; i < len;) {
        int n = piece();
        if (n > len - i) n = (int)(len - i);
        if (feed(rd, text + i, n)) return -1;
        i += n;
    }
    return 0;
}

static void on_quote(void *ctx, const struct rec_quote_in *q)
{
    (void)ctx;
    printf("q %d %d %d %d %d %u %u %d %d\n", q->day, q->strike_milli, q->call, q->bid, q->ask, q->oi, q->volume, q->last,
           q->last_dt);
}

int main(int argc, char **argv)
{
    if (argc < 4) return 2;
    const char *what = argv[1], *path = argv[argc - 2];
    rng = strtoul(argv[argc - 1], NULL, 10) | 1;
    FILE *f = fopen(path, "rb");
    if (!f) return 2;
    fseek(f, 0, SEEK_END);
    long len = ftell(f);
    fseek(f, 0, SEEK_SET);
    char *text = malloc((size_t)len + 1);
    if (!text || fread(text, 1, (size_t)len, f) != (size_t)len) return 2;
    fclose(f);
    if (!strcmp(what, "time")) {
        static struct dtime_rd r;
        dtime_rd_init(&r);
        int e = feed_all((feed_t)dtime_rd_feed, &r, text, len);
        printf("error %d\nnow %lld\n", e, (long long)r.now);
    } else if (!strcmp(what, "index")) {
        static struct dindex_rd r;
        dindex_rd_init(&r);
        int e = feed_all((feed_t)dindex_rd_feed, &r, text, len);
        printf("error %d\nprice %lld\n", e, (long long)r.price);
    } else if (!strcmp(what, "closes")) {
        static struct dcloses_rd r;
        dcloses_rd_init(&r, strtoll(argv[2], NULL, 10));
        int e = feed_all((feed_t)dcloses_rd_feed, &r, text, len);
        dcloses_rd_finish(&r);
        printf("error %d\nbad %d\nn %d\n", e, r.bad, r.n);
        for (int i = 0; i < r.n; i++) printf("c %d %lld\n", r.day[i], (long long)r.close[i]);
    } else if (!strcmp(what, "book")) {
        static struct dbook_rd b;
        dbook_rd_init(&b, (int32_t)atol(argv[2]), (int32_t)atol(argv[3]), (int32_t)atol(argv[4]), on_quote, NULL);
        int e = feed_all((feed_t)dbook_rd_feed, &b, text, len);
        printf("error %d\nkept %d\nskipped %d\nbad %d\nnewest %lld\n", e, b.kept, b.skipped, b.bad, (long long)b.newest);
    } else {
        return 2;
    }
    free(text);
    return 0;
}
