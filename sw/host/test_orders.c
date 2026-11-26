/* How long an order stands, and how it is filled (sw/lib/strategy.c: place, dry_poll), as the board's cycles go: sent at
   a cycle's end, looked at once by the next prices of its underlying.  The times are those of two live cycles of 24
   November 2026 (698 s from the first one's start to its end, the next one's prices 963 s after that start).
       test_orders */
#include <stdio.h>
#include "lib/strategy.c"

static strategy_t S;
static uint64_t clk;                     /* the clock, milliseconds */
static uint64_t clock_ms(void) { return clk; }
static int n_open, n_cancel, n_order;
static order_t sent;
static void emit(int type, const void *d, int len) {
    (void)len;
    if (type == OUT_OPENED) n_open++;
    if (type == OUT_CANCEL) n_cancel++;
    if (type == OUT_ORDER) { n_order++; sent = *(const order_t *)d; }
}

#define T0 1795532400ll                  /* 24 November 2026, 10:00:00 in New York */
#define CLOSE (T0 + 6 * 3600)
static int bad;
static void check(int ok, const char *what) { printf("[%s] %s\n", ok ? "ok  " : "FAIL", what); bad += !ok; }

/* a cycle that sends one order: a put spread sold for 0.20 at least */
static order_t *cycle_one(void) {
    st_config cfg;
    st_default_config(&cfg);
    st_init(&S, &cfg, emit, clock_ms, 1);
    n_open = n_cancel = n_order = 0;
    clk = 5000;
    st_cycle_begin(&S, T0, 1, CLOSE);
    clk += 698000;
    order_t o;
    memset(&o, 0, sizeof o);
    o.opening = 1; memcpy(o.sym, "SOFI", 4); o.kind = KIND_PUT; o.nl = 2; o.qty = 1; o.limit = 0.20; o.width = 1.0;
    o.legs[0].side = -1; o.legs[1].side = 1;
    o.targets[0] = 0.50; o.targets[1] = 0.30;
    place(&S, &o);
    return &S.st.ord[0];
}

/* the prices of its underlying at that moment: the spread's natural credit, the legs' last trades' time (0: none) */
static void prices(order_t *o, int64_t at, double credit, int64_t traded) {
    o->cur_ok = 1; o->cur_now = at;
    for (int j = 0; j < 2; j++) o->cur_have[j] = 1;
    o->cur_bid[0] = 0.30 + credit; o->cur_ask[0] = 0.32 + credit;
    o->cur_bid[1] = 0.28; o->cur_ask[1] = 0.30;
    o->cur_last[0] = 0.60; o->cur_last[1] = 0.25;
    o->cur_last_t[0] = o->cur_last_t[1] = traded;
}

int main(void) {
    order_t *o = cycle_one();
    check(n_order == 1 && sent.placed == T0 + 698 && sent.life == CLOSE, "sent at 10:11:38, when the cycle ends; the latest, the close");
    poll_orders_of(&S, 0);
    check(!n_open && !n_cancel && o->status == 0, "stands while nothing new has been read of its underlying");
    prices(o, T0 + 600, 0.25, 0);
    poll_orders_of(&S, 0);
    check(!n_open && !n_cancel && o->status == 0, "prices from before it was sent (10:10:00): not a look at it");
    st_cycle_begin(&S, T0 + 712, 1, CLOSE);
    check(o->cur_ok == 0, "the next cycle begins at 10:11:52");
    prices(o, T0 + 963, 0.25, 0);
    poll_orders_of(&S, 0);
    check(n_open == 1 && !n_cancel && o->status == 1 && o->fill_price == 0.20, "10:16:03, the market pays 0.25: filled, at 0.20");
    check(S.st.npos == 1 && S.st.pos[0].open && S.st.pos[0].credit == 0.20, "and held");
    o = cycle_one();
    st_cycle_begin(&S, T0 + 712, 1, CLOSE);
    prices(o, T0 + 963, 0.15, 0);
    poll_orders_of(&S, 0);
    check(!n_open && n_cancel == 1 && o->status == 2, "10:16:03, the market pays 0.15: cancelled");
    o = cycle_one();
    st_cycle_begin(&S, T0 + 712, 1, CLOSE);
    prices(o, T0 + 2400, 0.25, 0);
    poll_orders_of(&S, 0);
    check(n_open == 1, "its prices first read again at 10:40 (a failed download in between): filled then");
    o = cycle_one();
    st_cycle_begin(&S, T0 + 712, 1, CLOSE);
    prices(o, T0 + 963, 0.15, T0 + 800);
    poll_orders_of(&S, 0);
    check(n_open == 1 && S.st.ord[0].fill_how == 2, "every leg traded since at its target (10:13:20): filled");
    o = cycle_one();
    st_cycle_begin(&S, T0 + 712, 1, CLOSE);
    prices(o, T0 + 963, 0.15, T0 + 300);
    poll_orders_of(&S, 0);
    check(!n_open && n_cancel == 1, "traded before it was sent (10:05): not filled, cancelled");
    o = cycle_one();
    st_cycle_begin(&S, T0 + 86400 - 1800, 1, CLOSE + 86400);
    prices(o, T0 + 86400 - 1770, 0.25, T0 + 86400 - 1780);
    poll_orders_of(&S, 0);
    check(!n_open && n_cancel == 1, "its prices next read the morning after: cancelled, whatever the market pays");
    cycle_one();
    st_cycle_begin(&S, T0 + 3600, 1, 0);
    check(S.close == T0 + 6 * 3600, "a cycle without the session's close (a recorded one): 16:00 in New York");
    printf("%s\n", bad ? "FAIL" : "PASS");
    return bad != 0;
}
