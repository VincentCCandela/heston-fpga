/* A cycle of the strategy from its input records (sw/lib/cycle.h). */
#include <string.h>
#include "cycle.h"
#include "io.h"
#include "mlib.h"
#include "records.h"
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
static uint8_t ob[1536];
static int on;
static void ob_bytes(const void *p, int n) { if (on + n <= (int)sizeof ob) { memcpy(ob + on, p, n); on += n; } }
static void ob_i32(int32_t v) { ob_bytes(&v, 4); }
static void ob_i64(int64_t v) { ob_bytes(&v, 8); }
static void ob_f64(double v) { ob_bytes(&v, 8); }
static void ob_sym(const char *s) { char b[8] = {0}; memcpy(b, s, strnlen(s, 8)); ob_bytes(b, 8); }
static void ob_send(int type) {
    while (on % 4) ob[on++] = 0;
    io_put_word((uint32_t)type | (uint32_t)(on / 4) << 16);
    for (int i = 0; i < on; i += 4) io_put_word(ob[i] | ob[i + 1] << 8 | ob[i + 2] << 16 | (uint32_t)ob[i + 3] << 24);
    on = 0;
}

static void ob_pleg(const pleg_t *l) { ob_i32(l->side); ob_i32(l->id.day); ob_i32(l->id.strike_milli); ob_i32(l->id.call); }

void cycle_emit(int type, const void *data, int len) {
    (void)len;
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

typedef struct {
    char sym[8];
    double stock;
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

/* one underlying: its desk (the carry, the European equivalents with its held options kept, the SVI surface), then
   its book and candidates */
static void process_symbol(strategy_t *s, st_price_fn price, void *pctx) {
    uint32_t ms[8] = {0};
    uint64_t t0 = io_clock();
    chain_index(&ch);
    static dividend dv[DIV_MAX];
    int nd = project_dividends(cur.dday, cur.damt, cur.ndiv, ch.now, 3.0, dv, DIV_MAX);
    desk.ch = &ch;
    carry_fit(&desk.cr, &ch, &curve, dv, nd, 0, 0, 50);
    ms[0] = ms_since(t0);
    static opt_id held[64];                             /* static: the board's stack is 8 KB */
    int nh = st_held(&s->st, ch.sym, held, 64);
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
    uint64_t t1 = io_clock();
    desk.nexp = select_expiries(&ch, 16, 15.0 / 1440.0, 400.0, 5, 6, want, nw, desk.exps);
    desk.rows = rows;
    desk.nrows = european_rows(&ch, &desk.cr, desk.exps, desk.nexp, 1.0, 45, 3, keep, nk, 50, rows, ROW_MAX);
    ms[1] = ms_since(t1);
    uint64_t t2 = io_clock();
    surface_fit(&desk.sf, rows, desk.nrows, desk.exps, desk.nexp);
    ms[2] = ms_since(t2);
    uint64_t t3 = io_clock();
    int r = st_book(s, &ch, &desk, cur.stock, s->trading, held, nh, cur.close, cur.nclose, cur.eday, cur.nev, price,
                    pctx);
    ms[3] = ms_since(t3);
    ms[4] = ms_since(t0);
    if (r == 0) {
        book_t *b = &s->work;
        ms[5] = b->seconds_ms;
        book_msg m = {b, ms};
        cycle_emit(OUT_BOOK, &m, sizeof m);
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
    int started = 0, have_chain = 0, need = 0;
    double tenor[16], yld[16];
    int is_open = 0;
    int64_t now = 0;
    for (;;) {
        if (rd(&h, sizeof h)) return started ? -1 : 0;
        switch (h.type) {
        case REC_CYCLE:
            if (h.len != 8 || rd(&now, 8)) return -1;
            started = 1;
            curve_flat(&curve, 0.04);
            break;
        case REC_CLOCK: {
            uint8_t b[17];
            if (h.len != 17 || rd(b, 17)) return -1;
            is_open = b[0];
            st_cycle_begin(s, now, is_open);
            break;
        }
        case REC_CURVE: {
            int32_t day;
            uint16_t n;
            if (rd(&day, 4) || rd(&n, 2)) return -1;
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
        case REC_CLOSES: {
            char sym[8];
            uint16_t n;
            if (rd(sym, 8) || rd(&n, 2)) return -1;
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
            if (rd(sym, 8) || rd(&n, 2)) return -1;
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
            ch.stock_bid = sb ? sb / 10000.0 : M_NAN;
            ch.stock_ask = sa ? sa / 10000.0 : M_NAN;
            ch.q = quotes; ch.nq = 0;
            need = (int)nq;
            have_chain = 1;
            if (!need) { process_symbol(s, price, pctx); have_chain = 0; }
            break;
        }
        case REC_QUOTES: {
            int n = h.len / (int)sizeof(rec_quote);
            for (int i = 0; i < n; i++) {
                rec_quote r;
                if (rd(&r, sizeof r)) return -1;
                if (!have_chain || ch.nq >= QUOTE_MAX) { need--; continue; }
                quote_t *q = &quotes[ch.nq++];
                q->day = r.day; q->expiry = tm_expiry(r.day); q->strike_milli = r.strike_milli;
                q->strike = r.strike_milli / 1000.0; q->call = r.call; q->root = r.root;
                q->bid = r.bid > 0 ? r.bid / 10000.0 : 0.0; q->ask = r.ask > 0 ? r.ask / 10000.0 : 0.0;
                q->oi = r.oi; q->volume = r.volume;
                q->last = r.last == REC_NONE ? M_NAN : r.last / 10000.0;
                q->last_time = r.last_dt == REC_NONE ? 0 : ch.now + r.last_dt;
                need--;
            }
            if (skip(h.len - n * (int)sizeof(rec_quote))) return -1;
            if (have_chain && need <= 0) { process_symbol(s, price, pctx); have_chain = 0; }
            break;
        }
        case REC_END:
            if (skip(h.len)) return -1;
            st_cycle_end(s, closes, ncloses);
            return 1;
        default:
            if (skip(h.len)) return -1;
        }
    }
}

/* ---- Heston and Bates on the PDE engine (strategy._price_pde) ---------------------------------------------------- */
int st_price_pde(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1) {
    (void)d1;
    pde_pricer *p = ctx;
    int w = 0;
    while (w < p->nwarm && strncmp(p->warm_sym[w], b->sym, 8)) w++;
    if (w == p->nwarm && p->nwarm < ST_SYMBOLS) { memcpy(p->warm_sym[w], b->sym, 8); p->warm_n[w] = 0; p->nwarm++; }
    const double *start = (w < p->nwarm && p->warm_n[w]) ? p->warm[w] : 0;
    int r;
    if (p->model == MODEL_BATES) {
        r = pde_model_fit(&p->cl, d, MODEL_HESTON, start, &p->fit);
        if (r) return r;
        double h[5];
        for (int j = 0; j < 5; j++) h[j] = p->fit.par[j];
        int solves = p->fit.solves;
        r = pde_model_fit(&p->cl, d, MODEL_BATES, h, &p->fit);
        p->fit.solves += solves;
    } else {
        r = pde_model_fit(&p->cl, d, MODEL_HESTON, start, &p->fit);
    }
    if (r) return r;
    if (w < p->nwarm) { for (int j = 0; j < 5; j++) p->warm[w][j] = p->fit.par[j]; p->warm_n[w] = 5; }
    static pde_leg_t legs[LEG_MAX];
    for (int i = 0; i < b->nlegs; i++) {
        const leg_t *l = &b->legs[i];
        int win = 0;
        for (int k = 0; k < b->nwin; k++) win |= b->win[k] == l->expiry;
        legs[i] = (pde_leg_t){l->T, l->K, l->call, win, l->expiry, 0, 0, 0, 0};
    }
    double aT[16], aw[16];
    int na = pde_model_price(&p->cl, d, &p->fit, b->S1 / b->spot, legs, b->nlegs, aT, aw);
    if (na < 0) return na;
    b->nab = 0;
    for (int i = 0; i < b->nlegs; i++) {
        leg_t *l = &b->legs[i];
        if (!m_isfinite(legs[i].fair0) || !m_isfinite(legs[i].fair1)) continue;
        l->fair0 = legs[i].fair0; l->fair1 = legs[i].fair1; l->delta = legs[i].delta; l->source = 1;
        if (legs[i].window && m_isfinite(legs[i].above)) {
            int dup = -1;
            for (int k = 0; k < b->nab; k++) if (b->ab_e[k] == l->expiry && b->ab_K[k] == l->K) dup = k;
            if (dup < 0 && b->nab < LEG_MAX) { dup = b->nab++; b->ab_e[dup] = l->expiry; b->ab_K[dup] = l->K; }
            if (dup >= 0) b->ab_P[dup] = legs[i].above;
        }
    }
    for (int i = 1; i < b->nab; i++) {                  /* by expiry, then strike */
        int64_t e = b->ab_e[i]; double K = b->ab_K[i], P = b->ab_P[i]; int j = i - 1;
        while (j >= 0 && (b->ab_e[j] > e || (b->ab_e[j] == e && b->ab_K[j] > K))) {
            b->ab_e[j + 1] = b->ab_e[j]; b->ab_K[j + 1] = b->ab_K[j]; b->ab_P[j + 1] = b->ab_P[j]; j--;
        }
        b->ab_e[j + 1] = e; b->ab_K[j + 1] = K; b->ab_P[j + 1] = P;
    }
    b->natm = 0;
    if (na >= 3) { for (int i = 0; i < na && i < 16; i++) { b->atm_T[i] = aT[i]; b->atm_w[i] = aw[i]; } b->natm = na < 16 ? na : 16; }
    b->fit_rms = p->fit.rms_vol; b->fit_worst = p->fit.max_vol; b->fit_inside = p->fit.inside; b->fit_n = p->fit.nq;
    b->fit_solves = p->fit.solves;
    (void)s;
    return 0;
}
