/* esp01s/main/feeds.c, jstream.c and recenc.c on the PC, for test_feeds.py: reads a feed's response from a file
 * in chunks of a given size (every chunk boundary the stream can meet) and prints what the module makes of it.
 *
 *   test_feeds dec TEXT SCALE
 *   test_feeds chain FILE CHUNK ROOT MAX_DAY K_LO K_HI MIN_T T0  -> Q <42 bytes in hex> ..., then a summary
 *   test_feeds oi FILE CHUNK ROOT MAX_DAY K_LO K_HI               -> O <14 bytes in hex> ..., then a summary
 *   test_feeds stock|clock FILE CHUNK
 *   test_feeds bars FILE CHUNK BEFORE
 *   test_feeds divs FILE CHUNK
 *   test_feeds curve FILE CHUNK UNTIL
 */
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "feeds.h"

static char buf[1 << 22];
static long nbuf;

static void on_quote(void *ctx, const struct rec_quote_in *q)
{
    (void)ctx;
    uint8_t b[REC_QUOTE_SIZE];
    put_quote(b, q);
    printf("Q ");
    for (int i = 0; i < REC_QUOTE_SIZE; i++) printf("%02x", b[i]);
    printf("\n");
}

static void on_oi(void *ctx, int32_t day, int32_t strike_milli, int call, int root, uint32_t oi)
{
    (void)ctx;
    uint8_t b[REC_OI_SIZE];
    put_oi(b, day, strike_milli, call, root, oi);
    printf("O ");
    for (int i = 0; i < REC_OI_SIZE; i++) printf("%02x", b[i]);
    printf("\n");
}

int main(int argc, char **argv)
{
    if (argc >= 4 && !strcmp(argv[1], "dec")) {
        int64_t v;
        int r = dec_fixed(argv[2], (int)strlen(argv[2]), atoi(argv[3]), &v);
        if (r) printf("ERR\n"); else printf("%" PRId64 "\n", v);
        return 0;
    }
    if (argc < 4) return 2;
    FILE *f = fopen(argv[2], "rb");
    if (!f) return 2;
    nbuf = (long)fread(buf, 1, sizeof buf, f);
    fclose(f);
    int chunk = atoi(argv[3]);
    if (chunk < 1) chunk = 1;
    int r = 0;
    if (!strcmp(argv[1], "chain") && argc >= 10) {
        static struct chain_rd c;
        chain_rd_init(&c, argv[4], atoi(argv[5]), atoi(argv[6]), atoi(argv[7]), strtoll(argv[8], 0, 10),
                      strtoll(argv[9], 0, 10), on_quote, 0);
        for (long i = 0; i < nbuf && !r; i += chunk) r = chain_rd_feed(&c, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("CHAIN %d kept %d skipped %d bad %d newest %" PRId64 " token \"%s\"\n", r, c.kept, c.skipped, c.bad,
               c.newest, c.next_token);
    } else if (!strcmp(argv[1], "oi") && argc >= 8) {
        static struct oi_rd o;
        oi_rd_init(&o, argv[4], atoi(argv[5]), atoi(argv[6]), atoi(argv[7]), on_oi, 0);
        for (long i = 0; i < nbuf && !r; i += chunk) r = oi_rd_feed(&o, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("OI %d read %d with %d bad %d token \"%s\"\n", r, o.n, o.with_oi, o.bad, o.next_token);
    } else if (!strcmp(argv[1], "stock")) {
        static struct stock_rd s;
        stock_rd_init(&s);
        for (long i = 0; i < nbuf && !r; i += chunk) r = stock_rd_feed(&s, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("STOCK %d %" PRId64 " %" PRId64 " %" PRId64 " %" PRId64 " %" PRId64 "\n", r, s.price, s.bid, s.ask, s.t,
               s.close);
    } else if (!strcmp(argv[1], "clock")) {
        static struct clock_rd c;
        clock_rd_init(&c);
        for (long i = 0; i < nbuf && !r; i += chunk) r = clock_rd_feed(&c, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("CLOCK %d %d %" PRId64 " %" PRId64 " %" PRId64 "\n", r, c.is_open, c.now, c.next_open, c.next_close);
    } else if (!strcmp(argv[1], "asset")) {
        static struct asset_rd a;
        asset_rd_init(&a);
        for (long i = 0; i < nbuf && !r; i += chunk) r = asset_rd_feed(&a, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("ASSET %d %d\n", r, a.extended);
    } else if (!strcmp(argv[1], "bars") && argc >= 5) {
        static struct bars_rd b;
        bars_rd_init(&b, atoi(argv[4]));
        for (long i = 0; i < nbuf && !r; i += chunk) r = bars_rd_feed(&b, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("BARS %d %d token \"%s\"", r, b.n, b.next_token);
        for (int i = 0; i < b.n; i++) printf(" %d:%" PRId64, (int)b.day[i], b.close[i]);
        printf("\n");
    } else if (!strcmp(argv[1], "divs")) {
        static struct divs_rd d;
        divs_rd_init(&d);
        for (long i = 0; i < nbuf && !r; i += chunk) r = divs_rd_feed(&d, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        printf("DIVS %d %d", r, d.n);
        for (int i = 0; i < d.n; i++) printf(" %d:%" PRId64, (int)d.ex_day[i], d.amount[i]);
        printf("\n");
    } else if (!strcmp(argv[1], "curve") && argc >= 5) {
        static struct curve_rd c;
        curve_rd_init(&c, atoi(argv[4]));
        for (long i = 0; i < nbuf; i += chunk) curve_rd_feed(&c, buf + i, (int)(nbuf - i < chunk ? nbuf - i : chunk));
        curve_rd_feed(&c, "\n", 1);
        printf("CURVE %d %d", c.done, (int)c.day);
        for (int i = 0; i < c.n; i++) printf(" %u:%d", c.tenor[i], (int)c.yield[i]);
        printf("\n");
    } else {
        return 2;
    }
    return 0;
}
