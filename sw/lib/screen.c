/* The board's status screen (rtl/top/hdmi_monitor.v): the strategy's pages.  The screen shows all eight pages of 8
   rows of 32 characters at once; the hardware draws pages 0..2 (the engines, their load, the
   processor and the links) and holds the labels of pages 3..7, whose values this file writes from what the cycle
   reads and the records it sends:

     3  STRATEGY NOW       the cycle, New York's time, the market, the stock and the step under way, books, orders
     4  LAST BOOK          the last book: spot, legs, fit, quotes inside the market, engine runs, its steps' times
     5  TRADES THIS CYCLE  candidates, passing, orders, fills, cancels, closes, the last three orders
     6  ACCOUNT            the equity record: capital, realized and unrealized P&L, fees, open risk, positions, orders
     7  BOOKS              a row a stock: spot, fit, legs, the book's seconds

   A value is written into its field whole, right-aligned (the field's columns are the ones its label leaves).  The
   market: OPEN, EARLY SESSION (07:30-09:25 New York), LATE SESSION (the 15 minutes from the close; the early and late
   sessions only some names' options trade in) or CLOSED.
   Nothing here changes what the strategy computes; on this computer the writes go nowhere (sw/host/io_host.c). */
#include <string.h>
#include "cycle.h"
#include "io.h"
#include "screen.h"
#include "market.h"
#include "strategy.h"
#include "tm.h"

enum { P_NOW = 3, P_BOOK = 4, P_TRADES = 5, P_ACCOUNT = 6, P_BOOKS = 7 };
#ifndef SCREEN_BOOKS
#define SCREEN_BOOKS ST_SYMBOLS                         /* the books a cycle has: the bitcoin program's 1 */
#endif

/* ---- a row in ln; a field of it, or all of it, to the screen ---- */
static char ln[32];
static void clear(void) { memset(ln, ' ', sizeof ln); }
static void put(int col, const char *s, int n) { for (int i = 0; i < n && s[i] && col + i < 32; i++) ln[col + i] = s[i]; }
static void rput(int end, const char *s) { int n = (int)strlen(s); put(end - n + 1, s, n); }
static void emit(int page, int row, int from, int to) { io_screen(page * 256 + row * 32 + from, ln + from, to - from + 1); }
static void fv(int page, int row, int end, int width, const char *s) { clear(); rput(end, s); emit(page, row, end - width + 1, end); }

/* v, scaled by 10^d, as text with d decimals (the next call overwrites it) */
static char nb[16];
static const char *fmt(long v, int d) {
    char *p = nb + sizeof nb - 1;
    *p = 0;
    unsigned long u = v < 0 ? 0ul - (unsigned long)v : (unsigned long)v;
    for (int i = 0; i < d; i++) { *--p = (char)('0' + (int)(u % 10u)); u /= 10u; }
    if (d) *--p = '.';
    do { *--p = (char)('0' + (int)(u % 10u)); u /= 10u; } while (u);
    if (v < 0) *--p = '-';
    return p;
}
/* x with d decimals; a dash for a number that is not one, or too large */
static const char *dfmt(double x, int d) {
    double s = d == 2 ? 100.0 : d == 1 ? 10.0 : 1.0, y = x * s;
    if (!(y > -2.0e9 && y < 2.0e9)) return "-";
    return fmt((long)(y >= 0.0 ? y + 0.5 : y - 0.5), d);
}
static const char *secs(uint32_t ms) { return fmt((long)((ms + 50u) / 100u), 1); }   /* seconds, one decimal */
static const char *sym8(const char *s) { static char b[9]; memcpy(b, s, 8); b[8] = 0; return b; }

/* ---- what the pages show ---- */
static int started, cycles_n, books_n, cands_n, pass_n, orders_n, fills_n, cancels_n, closes_n;
static struct { char sym[8]; int kind, qty; double limit; } last[3];
static int nlast;
static struct { char sym[8]; double spot, fit; int legs; uint32_t ms; } tab[ST_SYMBOLS];
static int ntab;
#ifdef EUROPEAN_EXERCISE                                /* the bitcoin program: European options, no dividends */
static const char *const STEPS[] = {"READING THE CHAIN", "FORWARD", "IMPLIED VOLATILITIES", "VOLATILITY SURFACE",
                                    "MODEL FIT", "TRADES"};
#else
static const char *const STEPS[] = {"READING THE CHAIN", "FORWARD AND DIVIDENDS", "AMERICAN TO EUROPEAN",
                                    "VOLATILITY SURFACE", "MODEL FIT", "TRADES"};
#endif
static const char *const KINDS[] = {"PUT SPREAD", "CALL SPREAD", "CONDOR"};

static void counts(void) {
    fv(P_TRADES, 1, 15, 5, fmt(cands_n, 0));   fv(P_TRADES, 1, 31, 7, fmt(pass_n, 0));
    fv(P_TRADES, 2, 15, 8, fmt(orders_n, 0));  fv(P_TRADES, 2, 31, 9, fmt(fills_n, 0));
    fv(P_TRADES, 3, 15, 7, fmt(cancels_n, 0)); fv(P_TRADES, 3, 31, 8, fmt(closes_n, 0));
    fv(P_NOW, 7, 31, 10, fmt(orders_n, 0));
}

static void books_done(void) {
    char t[16];
    strcpy(t, fmt(books_n, 0));
    strcat(t, " OF ");
    strcat(t, fmt(SCREEN_BOOKS, 0));
    fv(P_NOW, 6, 31, 10, t);
}

static void orders_list(void) {
    for (int i = 0; i < 3; i++) {
        clear();
        if (i < nlast) {
            put(0, last[i].sym, 8);
            if (last[i].kind >= 0 && last[i].kind <= 2) put(6, KINDS[last[i].kind], 11);
            put(18, "X", 1); rput(20, fmt(last[i].qty, 0));
            put(23, "AT", 2); rput(31, dfmt(last[i].limit, 2));
        }
        emit(P_TRADES, 5 + i, 0, 31);
    }
}

static void start(void) {
    if (started) return;
    started = 1;
    static const char W[] = {10, 8, 13, 8, 21};            /* the fields of rows 1..5 */
    for (int r = 1; r <= 5; r++) fv(P_NOW, r, 31, W[r - 1], "-");
    counts();
    books_done();
    orders_list();
}

void screen_cycle(int64_t now, int session) {
    static const char *const SESSION[] = {"CLOSED", "OPEN", "EARLY SESSION", "LATE SESSION"};
    start();
    cycles_n++;
    books_n = cands_n = pass_n = orders_n = fills_n = cancels_n = closes_n = nlast = 0;
    int64_t t = now + tm_ny_offset(now);
    int s = (int)(((t % 86400) + 86400) % 86400);
    char hms[9] = {(char)('0' + s / 36000), (char)('0' + s / 3600 % 10), ':', (char)('0' + s % 3600 / 600),
                   (char)('0' + s % 600 / 60), ':', (char)('0' + s % 60 / 10), (char)('0' + s % 10), 0};
    fv(P_NOW, 1, 31, 10, fmt(cycles_n, 0));
    fv(P_NOW, 2, 31, 8, hms);
    fv(P_NOW, 3, 31, 13, SESSION[session >= 0 && session <= 3 ? session : 1]);
    counts();
    books_done();
    orders_list();
}

void screen_step(const char *sym, int step) {
    start();
    fv(P_NOW, 4, 31, 8, sym8(sym));
    fv(P_NOW, 5, 31, 21, STEPS[step]);
}

static void book(const book_msg *m) {
    const book_t *b = m->b;
    const uint32_t *ms = m->ms;
    clear(); put(6, b->sym, 8); emit(P_BOOK, 1, 6, 13);
    fv(P_BOOK, 1, 31, 9, dfmt(b->spot, 2));
    fv(P_BOOK, 2, 13, 5, fmt(b->nlegs, 0));       fv(P_BOOK, 2, 31, 5, fmt(b->nwin, 0));
    fv(P_BOOK, 3, 31, 8, dfmt(b->fit_rms * 100.0, 2));
    fv(P_BOOK, 4, 13, 6, fmt(b->fit_inside, 0));  fv(P_BOOK, 4, 31, 8, fmt(b->fit_n, 0));
    fv(P_BOOK, 5, 15, 4, fmt(b->fit_solves, 0));  fv(P_BOOK, 5, 31, 8, secs(ms[4]));
    fv(P_BOOK, 6, 13, 6, secs(ms[0]));            fv(P_BOOK, 6, 31, 5, secs(ms[1]));
    fv(P_BOOK, 7, 13, 4, secs(ms[2]));            fv(P_BOOK, 7, 31, 7, secs(ms[3]));

    int i = 0;
    while (i < ntab && memcmp(tab[i].sym, b->sym, 8) != 0) i++;
    if (i == ntab && ntab < ST_SYMBOLS) ntab++;
    if (i < ntab) {
        memcpy(tab[i].sym, b->sym, 8);
        tab[i].spot = b->spot; tab[i].fit = b->fit_rms * 100.0; tab[i].legs = b->nlegs; tab[i].ms = ms[4];
        clear();
        put(0, tab[i].sym, 8); rput(14, dfmt(tab[i].spot, 2)); rput(20, dfmt(tab[i].fit, 2));
        rput(25, fmt(tab[i].legs, 0)); rput(31, secs(tab[i].ms));
        emit(P_BOOKS, 2 + i, 0, 31);
    }
    books_n++;
    books_done();
}

static void equity(const out_equity *e) {
    fv(P_ACCOUNT, 1, 31, 16, dfmt(e->capital, 2));
    fv(P_ACCOUNT, 2, 31, 16, dfmt(e->realized, 2));
    fv(P_ACCOUNT, 3, 31, 16, dfmt(e->unrealized, 2));
    fv(P_ACCOUNT, 4, 31, 16, dfmt(e->fees, 2));
    fv(P_ACCOUNT, 5, 31, 16, dfmt(e->open_risk, 2));
    fv(P_ACCOUNT, 6, 15, 5, fmt(e->positions, 0)); fv(P_ACCOUNT, 6, 31, 8, fmt(e->orders, 0));
    fv(P_ACCOUNT, 7, 15, 5, fmt(e->new_today, 0));
}

void screen_record(int type, const void *data) {
    start();
    switch (type) {
    case OUT_BOOK: book(data); break;
    case OUT_CANDIDATE: cands_n++; if (((const cand_t *)data)->why == 0) pass_n++; counts(); break;
    case OUT_ORDER: {
        const order_t *o = data;
        orders_n++;
        for (int i = 2; i > 0; i--) last[i] = last[i - 1];
        memcpy(last[0].sym, o->sym, 8);
        last[0].kind = o->kind; last[0].qty = o->qty; last[0].limit = o->limit;
        if (nlast < 3) nlast++;
        counts();
        orders_list();
        break;
    }
    case OUT_OPENED: fills_n++; counts(); break;
    case OUT_CANCEL: cancels_n++; counts(); break;
    case OUT_CLOSED: closes_n++; counts(); break;
    case OUT_EQUITY: equity(data); break;
    default: break;
    }
}
