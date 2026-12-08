/* A cycle of the strategy from its input records (sw/lib/cycle.h). */
#include <string.h>
#include "cycle.h"
#include "io.h"
#include "mlib.h"
#include "records.h"
#include "screen.h"
#include "tm.h"

static strategy_t *S;
static quote_t quotes[QUOTE_MAX];
static chain_t ch;
static rate_curve curve;
static row_t rows[ROW_MAX];
static desk_t desk;
static st_closes closes[ST_SYMBOLS];
static int ncloses;

/* ---- the output records: packed field by field ------------------------------------------------------------------ */
static union { uint32_t w[IO_HEAD + 60 + IO_TAIL]; uint8_t b[4 * (IO_HEAD + 60 + IO_TAIL)]; } ob;   /* the payload's room: 60 words */
static int on;
static void ob_bytes(const void *p, int n) { if (on + n <= 240) { memcpy(ob.b + 4 * IO_HEAD + on, p, n); on += n; } }
static void ob_i32(int32_t v) { ob_bytes(&v, 4); }
static void ob_i64(int64_t v) { ob_bytes(&v, 8); }
static void ob_f64(double v) { ob_bytes(&v, 8); }
static void ob_sym(const char *s) { char b[8] = {0}; memcpy(b, s, strnlen(s, 8)); ob_bytes(b, 8); }
static void ob_send(int type) {
    static const uint8_t zero[4];
    if (on % 4) ob_bytes(zero, 4 - on % 4);
    io_record(type, type == OUT_ORDER || type == OUT_CANCEL || type == OUT_OPENED || type == OUT_CLOSED, ob.w, on / 4);
    on = 0;
}

static void ob_pleg(const pleg_t *l) { ob_i32(l->side); ob_i32(l->id.day); ob_i32(l->id.strike_milli); ob_i32(l->id.call); }

void cycle_emit(int type, const void *data, int len) {
    (void)len;
    screen_record(type, data);               /* the status screen's pages (sw/lib/screen.c) */
    on = 0;
    switch (type) {
    case OUT_SAY: {
        const out_say *o = data;
        ob_i32(o->code); ob_sym(o->sym); ob_f64(o->a); ob_f64(o->b); ob_i64(o->now);
        break;
    }
    case OUT_ORDER: {
        const order_t *o = data;
        ob_i32(o->id); ob_i32(o->opening); ob_i32(o->position); ob_sym(o->sym); ob_i64(o->expiry); ob_i32(o->kind);
        ob_i32(o->nl);
        for (int i = 0; i < o->nl; i++) { ob_pleg(&o->legs[i]); ob_f64(o->legs[i].K); ob_f64(o->targets[i]); }
        ob_i32(o->qty); ob_f64(o->limit); ob_f64(o->width); ob_i64(o->placed); ob_i64(o->life); ob_i32(o->reason_code);
        ob_f64(o->reason_a);
        break;
    }
    case OUT_CANCEL: { const out_cancel *o = data; ob_i32(o->order); ob_i64(o->now); break; }
    case OUT_OPENED: {
        const out_opened *o = data;
        ob_i32(o->position); ob_i32(o->order); ob_i32(o->qty); ob_f64(o->credit); ob_f64(o->fees); ob_i32(o->how);
        ob_i64(o->now);
        break;
    }
    case OUT_CLOSED: {
        const out_closed *o = data;
        ob_i32(o->position); ob_i32(o->qty); ob_f64(o->debit); ob_f64(o->fees); ob_f64(o->pnl); ob_i32(o->reason);
        ob_f64(o->a); ob_i64(o->now);
        break;
    }
    case OUT_CANDIDATE: {
        const cand_t *c = data;
        io_lend(rows, sizeof rows);                     /* the prices are done with the surface's rows: the records may
                                                           wait there until the next surface's */
        const char *sym = c->kept ? S->books[c->book].sym : S->work.sym;
        int64_t cnow = c->kept ? S->books[c->book].chain_now : S->work.chain_now;
        const leg_t *legs = c->kept ? S->books[c->book].legs : S->work.legs;
        ob_sym(sym); ob_i64(cnow); ob_i64(c->expiry); ob_i32(c->kind); ob_i32(c->nl);
        for (int i = 0; i < c->nl; i++) {
            const leg_t *l = &legs[c->leg[i]];
            ob_i32(c->side[i]); ob_i32(l->id.call); ob_i32(l->id.strike_milli); ob_i32(l->source);
        }
        ob_f64(c->mid0); ob_f64(c->nat0); ob_f64(c->fair0); ob_f64(c->fair1); ob_f64(c->width); ob_f64(c->p_max);
        ob_f64(c->p_loss); ob_f64(c->p_full); ob_f64(c->vrp); ob_i32((int32_t)c->why); ob_i32(c->qty);
        ob_i32(c->decision); ob_f64(c->limit); ob_f64(c->room);
        break;
    }
    case OUT_EQUITY: {
        const out_equity *e = data;
        ob_i64(e->now); ob_f64(e->realized); ob_f64(e->fees); ob_f64(e->unrealized); ob_f64(e->open_risk);
        ob_i32(e->positions); ob_i32(e->orders); ob_i32(e->new_today); ob_f64(e->capital); ob_i32((int32_t)e->board_mask);
        break;
    }
    case OUT_BOOK: {
        const book_msg *m = data;                        /* the book and its stages' milliseconds */
        const book_t *b = m->b;
        const uint32_t *ms = m->ms;
        ob_sym(b->sym); ob_i64(b->chain_now); ob_f64(b->spot); ob_f64(b->S1); ob_i32(b->nlegs); ob_i32(b->nwin);
        ob_i32(b->board); ob_f64(b->fit_rms); ob_f64(b->fit_worst); ob_i32(b->fit_inside); ob_i32(b->fit_n);
        ob_i32(b->fit_solves); ob_f64(b->rv); ob_i32(b->nev);
        for (int i = 0; i < 8; i++) ob_i32((int32_t)ms[i]);
        break;
    }
    default: return;
    }
    ob_send(type);
}

/* ---- the input records ------------------------------------------------------------------------------------------ */
static int rd(void *p, int n) {
    uint8_t *b = p;
    for (int i = 0; i < n; i++) {
        int c = io_getc();
        if (c < 0) return -1;
        b[i] = (uint8_t)c;
    }
    return 0;
}

static int skip(int n) { uint8_t x; for (int i = 0; i < n; i++) if (rd(&x, 1)) return -1; return 0; }

/* After a malformed record - the module restarted in the middle of one, or a byte was lost - the input up to the next
   REC_CYCLE's head is dropped, and the next cycle_run begins with that cycle (the board's main.c; on this computer
   a malformed input is an error).  The bytes dropped, or -1 at the end of the input. */
static int resynced;
long cycle_resync(void) {
    uint8_t w[4] = {0, 0, 0, 0};
    long n = 0;
    for (;;) {
        int c = io_getc();
        if (c < 0) return -1;
        n++;
        w[0] = w[1]; w[1] = w[2]; w[2] = w[3]; w[3] = (uint8_t)c;
        if (w[0] == REC_CYCLE && w[1] == 0 && w[2] == 8 && w[3] == 0) { resynced = 1; return n - 4; }
    }
}

typedef struct {
    char sym[8];
    double stock;
    int64_t h_open, h_until, h_close;                   /* its options' hours (REC_HOURS; 0: none sent) */
    int nclose; int64_t cday[CLOSE_MAX]; double close[CLOSE_MAX];
    int ndiv; int64_t dday[32]; double damt[32];
    int nev; int64_t eday[EVENT_MAX];
} sym_in;

static sym_in cur;

static void sym_reset(const char *sym) {
    memset(&cur, 0, sizeof cur);
    memcpy(cur.sym, sym, 8);
}

static uint32_t ms_since(uint64_t t0) { return (uint32_t)((io_clock() - t0) / io_clock_per_ms()); }

/* A chain of more quotes than the board holds (QUOTE_MAX): Alpaca's within e^-1.2 .. e^1.2 of the stock out to 400
   days run past it (INTC's 1546 on 24 November 2026), in no order.  Once the chain is full a quote takes the place
   of the one the book has least use for: the surface's rows are out of the money (marks.c european_rows) and so are
   the candidates' legs, and the held legs are kept whatever they are; so first an adjusted option's, then one in the
   money whatever the forward, then the farthest from the stock in its expiry's terms: (r - 1/r)^2 / T, r = K/S, is
   sinh^2 |ln K/S| / T, an order like |ln K/S| / sqrt T's (a long expiry's smile is wider) with no log to take: the
   chain's expiries each keep the strikes around the money, as many as there is room for. */
static opt_id held[64];                                 /* the symbol's held legs (st_held) */
static int nheld, worst = -1, dropped;
static double worst_rank, rank_S;                       /* rank_S: the chain's spot, or the stock's (streamed) */

static double quote_rank(const quote_t *q) {            /* lower: kept sooner */
    for (int i = 0; i < nheld; i++)
        if (!q->root && q->day == held[i].day && q->strike_milli == held[i].strike_milli && q->call == held[i].call)
            return -1.0;
    double r = q->strike / rank_S, d = r - 1.0 / r;
    double T = (double)(q->expiry - ch.now) / (365.0 * 86400.0);
    if (T < 1.0 / 365.0) T = 1.0 / 365.0;
    double f = 1.03 + 0.06 * T;                         /* how far from the stock the forward may be */
    int itm = q->call ? r * f < 1.0 : r > f;
    return (q->root ? 2e9 : itm ? 1e9 : 0.0) + d * d / T;
}

static void find_worst(void) {
    worst = 0;
    worst_rank = -2.0;
    for (int i = 0; i < ch.nq; i++) {
        double k = quote_rank(&quotes[i]);
        if (k > worst_rank) { worst_rank = k; worst = i; }
    }
}

/* one underlying: its desk (the carry, the European equivalents with its held options kept, the SVI surface), then
   its book and candidates */
static void process_symbol(strategy_t *s, st_price_fn price, void *pctx) {
    uint32_t ms[8] = {0};
    screen_step(ch.sym, SCREEN_CARRY);
    uint64_t t0 = io_clock();
    chain_index(&ch);
    static dividend dv[DIV_MAX];
    int nd = project_dividends(cur.dday, cur.damt, cur.ndiv, ch.now, 3.0, dv, DIV_MAX);
    desk.ch = &ch;
    carry_fit(&desk.cr, &ch, &curve, dv, nd, 0, 0, 50);
    ms[0] = ms_since(t0);
    if (dropped) {
        out_say o = {SAY_CHAIN_FULL, "", (double)dropped, (double)QUOTE_MAX, ch.now};
        memcpy(o.sym, ch.sym, 8);
        cycle_emit(OUT_SAY, &o, sizeof o);
    }
    int nh = nheld = st_held(&s->st, ch.sym, held, 64);
    static int64_t inc[64];
    static const quote_t *keep[64];
    int nk = 0;
    for (int i = 0; i < nh; i++) {
        inc[i] = tm_expiry(held[i].day);
        for (int j = 0; j < ch.nq; j++) {
            const quote_t *q = &ch.q[j];
            if (!q->root && q->day == held[i].day && q->strike_milli == held[i].strike_milli && q->call == held[i].call)
                keep[nk++] = q;
        }
    }
    /* the expiries traded and held must be on the surface (strategy.book's include) */
    static int64_t want[CHAIN_EXP_MAX + 64];
    int nw = 0;
    for (int i = 0; i < ch.nexp; i++) {
        double days = tm_years(ch.now, ch.exp[i]) * 365.0;
        if (s->cfg.min_days <= days && days <= s->cfg.max_days) want[nw++] = ch.exp[i];
    }
    for (int i = 0; i < nh; i++) for (int j = 0; j < ch.nexp; j++) if (ch.exp[j] == inc[i]) want[nw++] = inc[i];
    screen_step(ch.sym, SCREEN_EUROPEAN);
    uint64_t t1 = io_clock();
    io_return();
    desk.nexp = select_expiries(&ch, 16, 15.0 / 1440.0, 400.0, 5, 6, want, nw, desk.exps);
    desk.rows = rows;
    desk.nrows = european_rows(&ch, &desk.cr, desk.exps, desk.nexp, 1.0, 45, 3, keep, nk, 50, rows, ROW_MAX);
    ms[1] = ms_since(t1);
    screen_step(ch.sym, SCREEN_SURFACE);
    uint64_t t2 = io_clock();
    surface_fit(&desk.sf, rows, desk.nrows, desk.exps, desk.nexp);
    ms[2] = ms_since(t2);
    screen_step(ch.sym, SCREEN_MODEL);
    uint64_t t3 = io_clock();
    st_hours(s, cur.h_open, cur.h_until, cur.h_close);
    int r = st_book(s, &ch, &desk, cur.stock, s->trading, held, nh, cur.close, cur.nclose, cur.eday, cur.nev, price,
                    pctx);
    ms[3] = ms_since(t3);
    ms[4] = ms_since(t0);
    if (r == 0) {
        book_t *b = &s->work;
        ms[5] = b->seconds_ms;
        book_msg m = {b, ms};
        cycle_emit(OUT_BOOK, &m, sizeof m);
        screen_step(ch.sym, SCREEN_TRADES);
        st_book_done(s);                                /* its orders, positions and entries now, on this chain */
    }
    if (ncloses < ST_SYMBOLS) {
        st_closes *c = &closes[ncloses++];
        memcpy(c->sym, cur.sym, 8);
        c->n = cur.nclose;
        for (int i = 0; i < cur.nclose; i++) { c->day[i] = cur.cday[i]; c->close[i] = cur.close[i]; }
    }
}

int cycle_run(strategy_t *s, st_price_fn price, void *pctx) {
    S = s;
    ncloses = 0;
    rec_head h;
    int started = 0, have_chain = 0, need = 0, streamed = 0;
    double tenor[16], yld[16];
    int is_open = 0;
    int64_t now = 0;
    for (;;) {
        if (resynced) { h.type = REC_CYCLE; h.zero = 0; h.len = 8; resynced = 0; }
        else if (rd(&h, sizeof h)) return started ? -1 : 0;
        if (h.zero) return -1;
        switch (h.type) {
        case REC_CYCLE:
            if (h.len != 8 || rd(&now, 8)) return -1;
            if (started) { have_chain = 0; need = 0; streamed = 0; ncloses = 0; }   /* begun again: the module restarted */
            started = 1;
            curve_flat(&curve, 0.04);
            break;
        case REC_SYNC:
            if (skip(h.len)) return -1;
            io_sync();
            break;
        case REC_CLOCK: {
            uint8_t b[17];
            if (h.len != 17 || rd(b, 17)) return -1;
            int64_t close;
            memcpy(&close, b + 9, 8);
            is_open = b[0];
            st_cycle_begin(s, now, is_open, close);
            screen_cycle(now, is_open);
            break;
        }
        case REC_CURVE: {
            int32_t day;
            uint16_t n;
            if (rd(&day, 4) || rd(&n, 2) || h.len != 6 + 6 * n) return -1;
            int m = 0;
            static const double years[REC_NTENOR] = REC_TENORS;
            for (int i = 0; i < n; i++) {
                uint16_t tn;
                int32_t y;
                if (rd(&tn, 2) || rd(&y, 4)) return -1;
                if (m < 16 && tn < REC_NTENOR) { tenor[m] = years[tn]; yld[m] = y == REC_NONE ? M_NAN : y / 10000.0; m++; }
            }
            curve_from_treasury(&curve, tenor, yld, m);
            break;
        }
        case REC_STOCK: {
            char sym[8];
            int64_t p, t;
            if (h.len != 24 || rd(sym, 8) || rd(&p, 8) || rd(&t, 8)) return -1;
            sym_reset(sym);
            cur.stock = p ? p / 10000.0 : 0.0;
            break;
        }
        case REC_HOURS:                                 /* its options' hours, after its REC_STOCK */
            if (h.len != 32 || skip(8) || rd(&cur.h_open, 24)) return -1;
            break;
        case REC_CLOSES: {
            char sym[8];
            uint16_t n;
            if (rd(sym, 8) || rd(&n, 2) || h.len != 10 + 12 * n) return -1;
            for (int i = 0; i < n; i++) {
                int32_t d;
                int64_t c;
                if (rd(&d, 4) || rd(&c, 8)) return -1;
                if (cur.nclose < CLOSE_MAX) { cur.cday[cur.nclose] = d; cur.close[cur.nclose] = c / 10000.0; cur.nclose++; }
            }
            break;
        }
        case REC_DIVS: {
            char sym[8];
            uint16_t n;
            if (rd(sym, 8) || rd(&n, 2) || h.len != 10 + 12 * n) return -1;
            for (int i = 0; i < n; i++) {
                int32_t d;
                int64_t a;
                if (rd(&d, 4) || rd(&a, 8)) return -1;
                if (cur.ndiv < 32) { cur.dday[cur.ndiv] = d; cur.damt[cur.ndiv] = a / 1000000.0; cur.ndiv++; }
            }
            break;
        }
        case REC_EVENT: {
            char sym[8], note[24];
            int32_t d;
            if (h.len != 36 || rd(sym, 8) || rd(&d, 4) || rd(note, 24)) return -1;
            if (cur.nev < EVENT_MAX) cur.eday[cur.nev++] = d;
            break;
        }
        case REC_CHAIN: {
            int64_t cnow, spot, sb, sa;
            uint32_t nq;
            if (h.len != 44 || rd(ch.sym, 8) || rd(&cnow, 8) || rd(&spot, 8) || rd(&sb, 8) || rd(&sa, 8) || rd(&nq, 4))
                return -1;
            ch.now = cnow; ch.spot = spot / 10000.0;
            screen_step(ch.sym, SCREEN_READING);
            ch.stock_bid = sb ? sb / 10000.0 : M_NAN;
            ch.stock_ask = sa ? sa / 10000.0 : M_NAN;
            ch.q = quotes; ch.nq = 0;
            worst = -1; dropped = 0;
            rank_S = ch.spot > 0.0 ? ch.spot : cur.stock;
            nheld = st_held(&s->st, ch.sym, held, 64);
            streamed = nq == REC_STREAMED;
            need = streamed ? 0 : (int)nq;
            have_chain = 1;
            if (!need && !streamed) { process_symbol(s, price, pctx); have_chain = 0; }
            break;
        }
        case REC_CHAIN_END: {
            char sym[8];
            int64_t cnow, spot, sb, sa;
            if (h.len != 40 || rd(sym, 8) || rd(&cnow, 8) || rd(&spot, 8) || rd(&sb, 8) || rd(&sa, 8)) return -1;
            if (!have_chain || !streamed) break;
            if (!spot) { have_chain = 0; streamed = 0; break; }     /* the module could not finish it: no book */
            if (cnow) ch.now = cnow;
            if (spot) ch.spot = spot / 10000.0;
            ch.stock_bid = sb ? sb / 10000.0 : M_NAN;
            ch.stock_ask = sa ? sa / 10000.0 : M_NAN;
            if (cur.stock > 0.0)                        /* the stock now, read after the chain (Market.stock_now): a tight
                                                           quote's middle, else the last trade */
                cur.stock = (sb > 0 && sa >= sb && (sa - sb) * 50 <= sa) ? (sa + sb) / 20000.0 : ch.spot;
            process_symbol(s, price, pctx);
            have_chain = 0;
            streamed = 0;
            break;
        }
        case REC_QUOTES: {
            int n = h.len / (int)sizeof(rec_quote);
            for (int i = 0; i < n; i++) {
                rec_quote r;
                if (rd(&r, sizeof r)) return -1;
                need--;
                if (!have_chain) continue;
                quote_t t, *q = ch.nq < QUOTE_MAX ? &quotes[ch.nq++] : &t;
                q->day = r.day; q->expiry = tm_expiry(r.day); q->strike_milli = r.strike_milli;
                q->strike = r.strike_milli / 1000.0; q->call = r.call; q->root = r.root;
                q->bid = r.bid > 0 ? r.bid / 10000.0 : 0.0; q->ask = r.ask > 0 ? r.ask / 10000.0 : 0.0;
                q->oi = r.oi; q->volume = r.volume;
                q->last = r.last == REC_NONE ? M_NAN : r.last / 10000.0;
                q->last_time = r.last_dt == REC_NONE ? 0 : ch.now + r.last_dt;
                if (q != &t) continue;
                dropped++;                                  /* full: this one or the one it replaces */
                if (!(rank_S > 0.0)) continue;             /* no price to rank by: the first QUOTE_MAX kept */
                if (worst < 0) find_worst();
                if (quote_rank(&t) < worst_rank) { quotes[worst] = t; find_worst(); }
            }
            if (skip(h.len - n * (int)sizeof(rec_quote))) return -1;
            if (have_chain && !streamed && need <= 0) { process_symbol(s, price, pctx); have_chain = 0; }
            break;
        }
        case REC_OI: {                                  /* the chain's open interest, after its quotes */
            if (h.len % REC_OI_SIZE) return -1;
            for (int i = 0; i < h.len / REC_OI_SIZE; i++) {
                int32_t d, k;
                uint8_t cr[2];
                uint32_t oi;
                if (rd(&d, 4) || rd(&k, 4) || rd(cr, 2) || rd(&oi, 4)) return -1;
                if (!have_chain) continue;
                for (int j = 0; j < ch.nq; j++) {
                    quote_t *q = &quotes[j];
                    if (q->day == d && q->strike_milli == k && q->call == cr[0] && q->root == cr[1]) { q->oi = oi; break; }
                }
            }
            break;
        }
        case REC_END:
            if (skip(h.len)) return -1;
            io_lend(rows, sizeof rows);
            st_cycle_end(s, closes, ncloses);
            return 1;
        default:
            if (skip(h.len)) return -1;
        }
    }
}
