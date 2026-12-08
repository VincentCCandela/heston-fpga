/* The strategy on the board (sw/lib/strategy.h), lsv/host/lsvfpga/strategy.py's Strategy step for step: book,
   _narrow, _events, _price (the model's prices through st_price_fn, the desk's where they fail), candidates,
   _fill_in, size, and the cycle: _new_day, _poll (DryBroker), _settle, _manage, _enter, _order, _record. */
#include <string.h>
#include "strategy.h"
#include "market.h"
#include "black.h"
#include "mlib.h"
#include "tm.h"

#define PROB_H 0.01
#define LEG_LO 0.01
#define LEG_HI_PLUS 0.08
#define STOCK_JUMP 0.2
#define EVENT_DAYS 120.0
#define EVENT_FIRST_DAYS 3.0
#define RV_DAYS 20
#ifndef CONTRACT_UNITS
#define CONTRACT_UNITS 100.0          /* what a contract is on: a stock option's 100 shares (a bitcoin option's 1 BTC) */
#endif

/* ---- helpers ------------------------------------------------------------------------------------------------- */
static double cents_up(double x) { return m_ceil(x * 100.0 - 1e-6) / 100.0; }
static double round2(double x) { return m_rint(x * 100.0) / 100.0; }
static double fmax2(double a, double b) { return a > b ? a : b; }
static double fmin2(double a, double b) { return a < b ? a : b; }
static double leg_mid(const leg_t *l) { return (l->bid > 0.0 && l->ask > 0.0) ? 0.5 * (l->bid + l->ask) : M_NAN; }

static double interp(const double *X, const double *Y, int n, double x) {
    if (n <= 0) return M_NAN;
    if (!(x > X[0])) return Y[0];
    if (!(x < X[n - 1])) return Y[n - 1];
    int j = 0;
    while (j + 1 < n && X[j + 1] <= x) j++;
    return (Y[j + 1] - Y[j]) / (X[j + 1] - X[j]) * (x - X[j]) + Y[j];
}

static uint64_t fnv(uint64_t h, const void *p, int n) {
    const uint8_t *b = p;
    for (int i = 0; i < n; i++) { h ^= b[i]; h *= 1099511628211ull; }
    return h;
}

/* the structure's key (strategy.py Candidate.key: the symbol, the expiry's date, the legs) as a hash */
static uint64_t struct_key(const char *sym, int64_t expiry, int nl, const pleg_t *legs) {
    uint64_t h = fnv(1469598103934665603ull, sym, (int)strnlen(sym, 8));
    int64_t day = tm_ny_days(expiry);
    h = fnv(h, &day, 8);
    for (int i = 0; i < nl; i++) {
        h = fnv(h, &legs[i].side, sizeof legs[i].side);
        h = fnv(h, &legs[i].id, sizeof legs[i].id);
    }
    return h;
}

static uint64_t close_key(int position) {
    uint64_t h = fnv(1469598103934665603ull, "close", 5);
    return fnv(h, &position, sizeof position);
}

static int attempts(const st_state *st, uint64_t key) {
    for (int i = 0; i < st->natt; i++) if (st->att_key[i] == key) return st->att_n[i];
    return 0;
}

static void attempts_set(st_state *st, uint64_t key, int n) {
    for (int i = 0; i < st->natt; i++) if (st->att_key[i] == key) { st->att_n[i] = n; return; }
    if (st->natt < ATT_MAX) { st->att_key[st->natt] = key; st->att_n[st->natt] = n; st->natt++; }
}

static int64_t moment(const strategy_t *s);

static int same_id(const opt_id *a, const opt_id *b) {
    return a->day == b->day && a->strike_milli == b->strike_milli && a->call == b->call;
}

void st_default_config(st_config *c) {
    static const char *syms[6] = {"SOFI", "F", "MARA", "AMC", "NIO", "GRAB"};
    memset(c, 0, sizeof *c);
    c->nsym = 6;
    for (int i = 0; i < 6; i++) strncpy(c->sym[i], syms[i], 7);
    c->capital = 2000.0; c->risk_trade = 0.025; c->risk_name = 0.05; c->risk_total = 0.20;
    c->max_positions = 8; c->max_per_name = 1; c->max_new_per_day = 3; c->daily_loss = 0.05;
    c->min_days = 4.0; c->max_days = 21.0; c->short_lo = 0.15; c->short_hi = 0.30;
    c->width_steps = 1; c->kinds = 7; c->min_oi = 200.0; c->max_spread = 0.05; c->max_spread_rel = 0.25;
    c->min_credit = 0.05; c->min_credit_frac = 0.20; c->edge_min = 0.0; c->vrp_min = 1.0; c->max_p_max = 0.35;
    c->take_profit = 0.5; c->stop_mult = 0.0; c->near_pct = 0.03;
    c->expiry_close = 15 * 60 + 30; c->entry_start = 10 * 60; c->entry_end = 15 * 60;
    c->event_move = 0.03; c->event_ratio = 1.5; c->fee = 0.03;
    c->model = M_LSV; c->dry_fill_trades = 1;
    c->max_quote_age = 120;
#ifdef ACCOUNT_CAPITAL
    c->capital = ACCOUNT_CAPITAL;                 /* the bitcoin program's: a contract there is on 1 BTC */
#endif
#ifdef ALL_HOURS
    c->entry_start = 0; c->entry_end = 24 * 60;  /* a market that never closes: new trades at any hour */
#endif
}

/* ---- the state's views (strategy.py risk, open positions and orders) ------------------------------------------ */
double st_risk(const st_state *st, const char *sym) {
    double tot = 0.0;
    for (int i = 0; i < st->npos; i++) {
        const position_t *p = &st->pos[i];
        if (p->open && (!sym || !strncmp(p->sym, sym, 8)))
            tot += fmax2(p->width - p->credit, 0.0) * CONTRACT_UNITS * p->qty;
    }
    for (int i = 0; i < st->nord; i++) {
        const order_t *o = &st->ord[i];
        if (o->status == 0 && o->opening && (!sym || !strncmp(o->sym, sym, 8)))
            tot += fmax2(o->width - o->limit, 0.0) * CONTRACT_UNITS * o->qty;
    }
    return tot;
}

/* the options a symbol's positions and open orders hold (they stay in the book whatever its narrowing) */
int st_held(const st_state *st, const char *sym, opt_id *out, int max) {
    int n = 0;
    for (int i = 0; i < st->npos; i++) {
        const position_t *p = &st->pos[i];
        if (!p->open || strncmp(p->sym, sym, 8)) continue;
        for (int j = 0; j < p->nl; j++) {
            int dup = 0;
            for (int k = 0; k < n; k++) dup |= same_id(&out[k], &p->legs[j].id);
            if (!dup && n < max) out[n++] = p->legs[j].id;
        }
    }
    for (int i = 0; i < st->nord; i++) {
        const order_t *o = &st->ord[i];
        if (o->status != 0 || strncmp(o->sym, sym, 8)) continue;
        for (int j = 0; j < o->nl; j++) {
            int dup = 0;
            for (int k = 0; k < n; k++) dup |= same_id(&out[k], &o->legs[j].id);
            if (!dup && n < max) out[n++] = o->legs[j].id;
        }
    }
    return n;
}

/* ---- one underlying's book ----------------------------------------------------------------------------------- */
static int leg_of(const book_t *b, const opt_id *id) {
    for (int i = 0; i < b->nlegs; i++) if (same_id(&b->legs[i].id, id)) return i;
    return -1;
}

double book_p_above(const book_t *b, int64_t e, double x) {
    static double K[LEG_MAX], P[LEG_MAX];
    int n = 0;
    for (int i = 0; i < b->nab; i++) if (b->ab_e[i] == e) { K[n] = b->ab_K[i]; P[n] = b->ab_P[i]; n++; }
    return interp(K, P, n, x);
}

static double book_atm_vol(const book_t *b, const desk_t *d, int64_t e) {
    double T = desk_T(d, e);
    for (int i = 0; i < b->natm; i++) if (m_fabs(b->atm_T[i] - T) < 1e-9) return sqrt(b->atm_w[i] / T);
    return desk_iv(d, T, carry_F(&d->cr, T));
}

/* strategy._narrow: the held legs, and the others with |delta| from LEG_LO to the sold band's top plus LEG_HI_PLUS
   (the model's delta, else the desk's with the stock now) */
static void narrow(const st_config *cfg, book_t *b, const desk_t *d1) {
    double lo = LEG_LO, hi = cfg->short_hi + LEG_HI_PLUS;
    int m = 0;
    for (int i = 0; i < b->nlegs; i++) {
        leg_t *l = &b->legs[i];
        if (!l->held) {
            if (!m_isfinite(l->delta)) l->delta = desk_delta(d1, l->T, l->K, l->call);
            if (!(lo <= m_fabs(l->delta) && m_fabs(l->delta) <= hi)) continue;
        }
        b->legs[m++] = *l;
    }
    b->nlegs = m;
}

/* the chances of a window expiry from the desk (no model's) */
static void desk_chances(book_t *b, const desk_t *d1, int64_t e) {
    double Ks[LEG_MAX];
    int n = 0;
    for (int i = 0; i < b->nlegs; i++) {
        if (b->legs[i].expiry != e) continue;
        int dup = 0;
        for (int j = 0; j < n; j++) dup |= Ks[j] == b->legs[i].K;
        if (!dup) Ks[n++] = b->legs[i].K;
    }
    for (int i = 1; i < n; i++) { double v = Ks[i]; int j = i - 1; while (j >= 0 && Ks[j] > v) { Ks[j + 1] = Ks[j]; j--; } Ks[j + 1] = v; }
    double T = desk_T(d1, e);
    for (int i = 0; i < n && b->nab < LEG_MAX; i++) {
        b->ab_e[b->nab] = e; b->ab_K[b->nab] = Ks[i]; b->ab_P[b->nab] = desk_above(d1, T, Ks[i], PROB_H); b->nab++;
    }
}

static int has_chances(const book_t *b, int64_t e) {
    for (int i = 0; i < b->nab; i++) if (b->ab_e[i] == e) return 1;
    return 0;
}

int st_book(strategy_t *s, const chain_t *ch, desk_t *d, double S1, int session_open, const opt_id *keep, int nkeep,
            const double *closes, int nclose, const int64_t *listed_day, int nlisted, st_price_fn price, void *pctx) {
    const st_config *cfg = &s->cfg;
    if (s->nbooks >= ST_SYMBOLS) return -1;
    book_t *b = &s->work;
    memset(b, 0, sizeof *b);
    memcpy(b->sym, ch->sym, 8);
    b->chain_now = ch->now;
    b->spot = ch->spot;
    b->age = (int32_t)(moment(s) - ch->now);
#ifndef ALL_HOURS                                     /* a market that never closes has no open */
    if (session_open && ch->now < s->sym_open) {      /* a chain from before its options' first session today: the
                                                         last day's */
        st_say(s, SAY_STALE, b->sym, (double)ch->now, 0.0);
        return -2;
    }
#endif
    if (!(S1 > 0.0) || !session_open || m_fabs(S1 / ch->spot - 1.0) > STOCK_JUMP) S1 = ch->spot;
    b->S1 = S1;
    /* the window: the expiries traded, those on the surface */
    for (int i = 0; i < ch->nexp && b->nwin < WIN_MAX; i++) {
        double days = tm_years(ch->now, ch->exp[i]) * 365.0;
        if (cfg->min_days <= days && days <= cfg->max_days && surf_index(&d->sf, ch->exp[i]) >= 0)
            b->win[b->nwin++] = ch->exp[i];
    }
    /* every two-sided option out of the money in the window, then the legs held; beyond LEG_MAX (less the room for
       the held) the most out of the money by the desk's delta with the stock now are left out (they are far below
       the band the legs are narrowed to) */
    static desk_t d1;
    desk_moved(&d1, d, b->S1);
    static const quote_t *cand[512];
    static double cdl[512];
    static int ckeep[512];
    int nc = 0;
    for (int w = 0; w < b->nwin; w++) {
        int64_t e = b->win[w];
        double T = desk_T(d, e), F = carry_F(&d->cr, T);
        for (int i = 0; i < ch->nq && nc < 512; i++) {
            const quote_t *q = &ch->q[i];
            if (q->expiry != e || q->root || !(q->bid > 0.0 && q->ask > 0.0)) continue;
            if (q->call ? !(q->strike >= F) : !(q->strike <= F)) continue;
            cand[nc++] = q;
        }
    }
    int room = LEG_MAX - (nkeep < LEG_MAX / 2 ? nkeep : LEG_MAX / 2);
    for (int i = 0; i < nc; i++) ckeep[i] = 1;
    if (nc > room) {
        for (int i = 0; i < nc; i++) {
            const quote_t *q = cand[i];
            cdl[i] = m_fabs(desk_delta(&d1, desk_T(d, q->expiry), q->strike, q->call));
        }
        for (int drop = nc - room; drop > 0; drop--) {          /* the smallest |delta| out, one at a time */
            int k = -1;
            for (int i = 0; i < nc; i++) if (ckeep[i] && (k < 0 || cdl[i] < cdl[k])) k = i;
            ckeep[k] = 0;
        }
    }
    for (int c = 0; c < nc; c++) {
        if (!ckeep[c]) continue;
        {
            const quote_t *q = cand[c];
            int64_t e = q->expiry;
            double T = desk_T(d, e);
            leg_t *l = &b->legs[b->nlegs++];
            memset(l, 0, sizeof *l);
            l->id = (opt_id){(int32_t)q->day, q->strike_milli, (uint8_t)q->call};
            l->expiry = e; l->T = T; l->K = q->strike; l->call = q->call;
            l->bid = q->bid; l->ask = q->ask; l->oi = q->oi; l->vol = q->volume;
            l->fair0 = l->fair1 = l->delta = M_NAN;
        }
    }
    for (int k = 0; k < nkeep; k++) {
        int i = leg_of(b, &keep[k]);
        if (i >= 0) { b->legs[i].held = 1; continue; }
        int64_t e = tm_expiry(keep[k].day);
        if (e <= ch->now || surf_index(&d->sf, e) < 0 || b->nlegs >= LEG_MAX) continue;
        const quote_t *q = 0;
        for (int j = 0; j < ch->nq; j++)
            if (!ch->q[j].root && ch->q[j].day == keep[k].day && ch->q[j].strike_milli == keep[k].strike_milli &&
                ch->q[j].call == keep[k].call) q = &ch->q[j];
        leg_t *l = &b->legs[b->nlegs++];
        memset(l, 0, sizeof *l);
        l->id = keep[k]; l->expiry = e; l->T = desk_T(d, e); l->K = keep[k].strike_milli / 1000.0;
        l->call = keep[k].call; l->held = 1;
        if (q) { l->bid = q->bid; l->ask = q->ask; l->oi = q->oi; l->vol = q->volume; }
        l->fair0 = l->fair1 = l->delta = M_NAN;
    }
    b->rv = realized_vol(closes, nclose, RV_DAYS);
    for (int i = 0; i < d->cr.ndiv && b->nex < DIV_MAX; i++)
        if (d->cr.div[i].ex > ch->now) b->exdates[b->nex++] = d->cr.div[i].ex;
    /* the model's prices; the desk's where it has none */
    b->board = 0;
    if (cfg->model != M_DESK && price && b->nlegs) {
        uint64_t t0 = s->clock ? s->clock() : 0;
        int r = price(pctx, s, b, d, &d1);
        b->seconds_ms = s->clock ? (uint32_t)((s->clock() - t0) / s->clock_per_ms) : 0;
        if (r == 0) b->board = 1;
        else {
            st_say(s, SAY_DESK_PRICES, b->sym, (double)r, 0.0);
            for (int i = 0; i < b->nlegs; i++) { b->legs[i].fair0 = b->legs[i].fair1 = b->legs[i].delta = M_NAN; b->legs[i].source = 0; }
            b->nab = 0;
            b->natm = 0;
        }
    }
    narrow(cfg, b, &d1);
    for (int i = 0; i < b->nlegs; i++) {
        leg_t *l = &b->legs[i];
        if (!m_isfinite(l->fair1)) {
            l->fair0 = desk_price(d, l->T, l->K, l->call);
            l->fair1 = desk_price(&d1, l->T, l->K, l->call);
            l->delta = desk_delta(&d1, l->T, l->K, l->call);
            l->source = 0;
        }
    }
    for (int w = 0; w < b->nwin; w++) if (!has_chances(b, b->win[w])) desk_chances(b, &d1, b->win[w]);
    /* the events: from the at-the-money variances (the engine's, else the desk's), and those listed */
    static double aT[64], aw[64];
    int na;
    if (b->natm) { na = b->natm; for (int i = 0; i < na; i++) { aT[i] = b->atm_T[i]; aw[i] = b->atm_w[i]; } }
    else na = desk_atm(d, aT, aw);
    event_t ev[EVENT_MAX];
    int ne = implied_events(aT, aw, na, cfg->event_move, cfg->event_ratio, EVENT_DAYS, EVENT_FIRST_DAYS, ev, EVENT_MAX);
    for (int i = 0; i < ne && b->nev < EVENT_MAX; i++) {
        for (int j = 0; j < ch->nexp; j++) {
            if (desk_T(d, ch->exp[j]) >= ev[i].before - 1e-9) {
                b->ev[b->nev++] = (st_event){ch->exp[j], ev[i].move, 0};
                break;
            }
        }
    }
    for (int i = 0; i < nlisted && b->nev < EVENT_MAX; i++) {
        for (int j = 0; j < ch->nexp; j++) {
            if (tm_ny_days(ch->exp[j]) >= listed_day[i]) { b->ev[b->nev++] = (st_event){ch->exp[j], M_NAN, 1}; break; }
        }
    }
    /* the open orders of this underlying: their legs in this chain (DryBroker.poll, later in the cycle) */
    for (int i = 0; i < s->st.nord; i++) {
        order_t *o = &s->st.ord[i];
        if (o->status != 0 || strncmp(o->sym, b->sym, 8)) continue;
        o->cur_ok = 1;
        o->cur_now = ch->now;
        for (int j = 0; j < o->nl; j++) {
            o->cur_have[j] = 0;
            for (int k = 0; k < ch->nq; k++) {
                const quote_t *q = &ch->q[k];
                if (q->root || q->day != o->legs[j].id.day || q->strike_milli != o->legs[j].id.strike_milli ||
                    q->call != o->legs[j].id.call) continue;
                o->cur_have[j] = 1;
                o->cur_bid[j] = q->bid; o->cur_ask[j] = q->ask;
                o->cur_last[j] = m_isfinite(q->last) ? q->last : 0.0;
                o->cur_last_t[j] = q->last_time;
            }
        }
    }
    b->ok = 1;
    st_candidates(s, d);
    st_keep_book(s);
    return 0;
}

static int leg_in(const leg_t *legs, int n, const opt_id *id) {
    for (int i = 0; i < n; i++) if (same_id(&legs[i].id, id)) return i;
    return -1;
}

/* the book into s->books: its held legs and its passing candidates' (which then index the kept legs) */
void st_keep_book(strategy_t *s) {
    const book_t *b = &s->work;
    kbook_t *k = &s->books[s->nbooks];
    memset(k, 0, sizeof *k);
    memcpy(k->sym, b->sym, 8);
    k->ok = b->ok; k->chain_now = b->chain_now; k->spot = b->spot; k->S1 = b->S1; k->rv = b->rv;
    k->nev = b->nev; memcpy(k->ev, b->ev, sizeof k->ev);
    k->nex = b->nex; memcpy(k->exdates, b->exdates, sizeof k->exdates);
    k->board = b->board; k->age = b->age;
    static int map[LEG_MAX];
    for (int i = 0; i < b->nlegs; i++) map[i] = -1;
    for (int i = 0; i < b->nlegs && k->nlegs < LEG_KEEP; i++)
        if (b->legs[i].held) { map[i] = k->nlegs; k->legs[k->nlegs++] = b->legs[i]; }
    for (int c = 0; c < s->nkeep; c++) {
        cand_t *cd = &s->keep[c];
        if (cd->kept || cd->book != s->nbooks) continue;
        for (int j = 0; j < cd->nl; j++) {
            int i = cd->leg[j];
            if (map[i] < 0 && k->nlegs < LEG_KEEP) { map[i] = k->nlegs; k->legs[k->nlegs++] = b->legs[i]; }
            cd->leg[j] = map[i];
        }
        cd->kept = 1;
    }
    s->nbooks++;
}

/* ---- the candidates ------------------------------------------------------------------------------------------ */
static void fill_in(strategy_t *s, cand_t *c, const book_t *b, const desk_t *d) {
    const st_config *cfg = &s->cfg;
    for (int i = 0; i < c->nl; i++) {
        const leg_t *l = &b->legs[c->leg[i]];
        double sgn = -c->side[i];
        c->mid0 += sgn * leg_mid(l);
        double nat = c->side[i] < 0 ? l->bid : l->ask;
        c->nat0 += sgn * (nat > 0.0 ? nat : M_NAN);
        c->fair0 += sgn * l->fair0;
        c->fair1 += sgn * l->fair1;
    }
    /* sides(): (sold, bought) of the puts and of the calls */
    int ps = -1, pb = -1, cs = -1, cb = -1;
    for (int i = 0; i < c->nl; i++) {
        const leg_t *l = &b->legs[c->leg[i]];
        if (l->call) { if (c->side[i] < 0) cs = c->leg[i]; else cb = c->leg[i]; }
        else { if (c->side[i] < 0) ps = c->leg[i]; else pb = c->leg[i]; }
    }
    int put = ps >= 0 && pb >= 0, call = cs >= 0 && cb >= 0;
    c->width = 0.0;
    if (put) c->width = fmax2(c->width, m_fabs(b->legs[ps].K - b->legs[pb].K));
    if (call) c->width = fmax2(c->width, m_fabs(b->legs[cs].K - b->legs[cb].K));
    double edge = c->mid0 - c->fair0, credit = c->fair1 + edge, max_loss = c->width - credit;
    c->p_max = (put ? 1.0 - book_p_above(b, c->expiry, b->legs[pb].K) : 0.0) +
               (call ? book_p_above(b, c->expiry, b->legs[cb].K) : 0.0);
    c->p_loss = (put ? 1.0 - book_p_above(b, c->expiry, b->legs[ps].K - credit) : 0.0) +
                (call ? book_p_above(b, c->expiry, b->legs[cs].K + credit) : 0.0);
    c->p_full = (put ? book_p_above(b, c->expiry, b->legs[ps].K) : 1.0) -
                (call ? book_p_above(b, c->expiry, b->legs[cs].K) : 0.0);
    c->vrp = (b->rv > 0.0 && m_isfinite(b->rv)) ? book_atm_vol(b, d, c->expiry) / b->rv : M_NAN;
    uint32_t why = 0;
    for (int i = 0; i < c->nl; i++) {
        const leg_t *l = &b->legs[c->leg[i]];
        double spread = (l->ask > 0.0 ? l->ask : M_INF) - (l->bid > 0.0 ? l->bid : 0.0);
        if (l->oi < cfg->min_oi) why |= W_OI;
        if (!(l->bid > 0.0) || spread > fmax2(cfg->max_spread, cfg->max_spread_rel * leg_mid(l)) + 1e-9) why |= W_SPREAD;
    }
    if (!m_isfinite(credit) || max_loss <= 0.0) why |= W_NORISK;
    else {
        if (credit < cfg->min_credit - 1e-9) why |= W_CREDIT;
        if (credit < cfg->min_credit_frac * c->width - 1e-9) why |= W_CREDIT_FRAC;
        if (edge < cfg->edge_min - 1e-9) why |= W_EDGE;
        if (c->p_max > cfg->max_p_max + 1e-9) why |= W_PMAX;
    }
    if (!m_isfinite(c->vrp)) why |= W_NO_RV;
    else if (c->vrp < cfg->vrp_min - 1e-9) why |= W_VRP;
    for (int i = 0; i < b->nev; i++) if (b->ev[i].expiry <= c->expiry) { why |= W_EVENT; break; }
    if (call) for (int i = 0; i < b->nex; i++) if (b->exdates[i] <= c->expiry) { why |= W_EXDIV; break; }
    c->why = why;
}

double cand_credit(const cand_t *c) { return c->fair1 + (c->mid0 - c->fair0); }
double cand_natural(const cand_t *c) { return c->nat0 + c->fair1 - c->fair0; }
double cand_max_loss(const cand_t *c) { return c->width - cand_credit(c); }
double cand_score(const cand_t *c) { double ml = cand_max_loss(c); return ml > 0.0 ? (c->mid0 - c->fair0) / ml : -M_INF; }

static void cand_emit(strategy_t *s, const cand_t *c) { s->emit(OUT_CANDIDATE, c, sizeof *c); }

static void keep_or_emit(strategy_t *s, cand_t *c) {
    if (c->why || s->nkeep >= KEEP_MAX) { cand_emit(s, c); return; }
    s->keep[s->nkeep++] = *c;
}

void st_candidates(strategy_t *s, const desk_t *d) {
    const st_config *cfg = &s->cfg;
    book_t *b = &s->work;
    int bi = s->nbooks;                                   /* the slot it will be kept in */
    static cand_t verts[2][VERT_MAX];
    int nv[2];
    for (int w = 0; w < b->nwin; w++) {
        int64_t e = b->win[w];
        for (int kind = 0; kind < 2; kind++) {
            int call = kind == KIND_CALL;
            int lst[LEG_MAX], n = 0;
            for (int i = 0; i < b->nlegs; i++) if (b->legs[i].expiry == e && b->legs[i].call == call) lst[n++] = i;
            /* from the money outwards: calls by strike up, puts by strike down (stable) */
            for (int i = 1; i < n; i++) {
                int v = lst[i], j = i - 1;
                while (j >= 0 && (call ? b->legs[lst[j]].K > b->legs[v].K : b->legs[lst[j]].K < b->legs[v].K)) {
                    lst[j + 1] = lst[j]; j--;
                }
                lst[j + 1] = v;
            }
            nv[kind] = 0;
            for (int i = 0; i < n; i++) {
                int j = i + cfg->width_steps;
                const leg_t *sl = &b->legs[lst[i]];
                if (!(cfg->short_lo <= m_fabs(sl->delta) && m_fabs(sl->delta) <= cfg->short_hi) || j >= n) continue;
                if (nv[kind] >= VERT_MAX) continue;
                cand_t *c = &verts[kind][nv[kind]++];
                memset(c, 0, sizeof *c);
                c->book = bi; c->expiry = e; c->kind = kind; c->nl = 2;
                c->side[0] = -1; c->leg[0] = lst[i]; c->side[1] = 1; c->leg[1] = lst[j];
                fill_in(s, c, b, d);
            }
        }
        for (int kind = 0; kind < 2; kind++)
            if (cfg->kinds & (1 << kind)) for (int i = 0; i < nv[kind]; i++) keep_or_emit(s, &verts[kind][i]);
        if (cfg->kinds & (1 << KIND_CONDOR)) {
            for (int i = 0; i < nv[0]; i++)
                for (int j = 0; j < nv[1]; j++) {
                    cand_t c;
                    memset(&c, 0, sizeof c);
                    c.book = bi; c.expiry = e; c.kind = KIND_CONDOR; c.nl = 4;
                    for (int k = 0; k < 2; k++) {
                        c.side[k] = verts[0][i].side[k]; c.leg[k] = verts[0][i].leg[k];
                        c.side[2 + k] = verts[1][j].side[k]; c.leg[2 + k] = verts[1][j].leg[k];
                    }
                    fill_in(s, &c, b, d);
                    keep_or_emit(s, &c);
                }
        }
    }
}

/* ---- the cycle ----------------------------------------------------------------------------------------------- */
void st_init(strategy_t *s, const st_config *cfg, st_emit_fn emit, uint64_t (*clock)(void), uint64_t per_ms) {
    memset(s, 0, sizeof *s);
    s->cfg = *cfg;
    s->emit = emit;
    s->clock = clock;
    s->clock_per_ms = per_ms ? per_ms : 1;
    s->st.next_id = 1;
}

void st_say(strategy_t *s, int code, const char *sym, double a, double b) {
    out_say o;
    memset(&o, 0, sizeof o);
    o.code = code;
    if (sym) memcpy(o.sym, sym, 8);
    o.a = a; o.b = b; o.now = moment(s);
    s->emit(OUT_SAY, &o, sizeof o);
}

void st_cycle_begin(strategy_t *s, int64_t now, int trading, int64_t close) {
    s->now = now;
    s->trading = trading;
    s->t0 = s->clock ? s->clock() : 0;
    s->close = close ? close : tm_expiry(tm_ny_days(now));
    st_hours(s, 0, 0, 0);
    s->nbooks = 0;
    s->nkeep = 0;
    s->said = 0;
    int64_t day = tm_ny_days(now);
    st_state *st = &s->st;
    if (st->day != day) {
        st->day = day; st->new_today = 0; st->natt = 0;
        st->day_start = st->realized - st->fees;
        st->has_dsu = 0;
    }
    for (int i = 0; i < st->nord; i++) st->ord[i].cur_ok = 0;
}

/* Since 19 October 2026 (Alpaca's since 7 December) the options of some names trade also early, 07:30-09:25 New York,
   and late, from the close for 15 minutes (esp01s/main/fetch.c): such a name's hours, from its REC_HOURS. */
void st_hours(strategy_t *s, int64_t open, int64_t until, int64_t close) {
    int y, mo, dd;
    tm_civil(tm_ny_days(s->now), &y, &mo, &dd);
    int64_t open0 = tm_ny(y, mo, dd, 9, 30, 0);
    s->sym_open = open ? open : open0;
    s->sym_close = close ? close : s->close;
    s->sym_until = until ? until : s->sym_close;
    s->sym_early = (int)(open0 - s->sym_open) / 60;
    s->sym_late = (int)(s->sym_close - s->close) / 60;
}

static const kbook_t *book_of(const strategy_t *s, const char *sym) {
    for (int i = 0; i < s->nbooks; i++) if (!strncmp(s->books[i].sym, sym, 8) && s->books[i].ok) return &s->books[i];
    return 0;
}

/* natural_price: opening, the credit at the worse sides; closing, the debit (a missing bid as nothing) */
static double natural_price(const order_t *o) {
    double tot = 0.0;
    for (int j = 0; j < o->nl; j++) {
        int side = o->legs[j].side;
        if (o->opening) {
            if (!o->cur_have[j]) return M_NAN;
            double p = side < 0 ? o->cur_bid[j] : o->cur_ask[j];
            if (!(p > 0.0)) return M_NAN;
            tot += side < 0 ? p : -p;
        } else if (side < 0) {
            if (!o->cur_have[j] || !(o->cur_ask[j] > 0.0)) return M_NAN;
            tot += o->cur_ask[j];
        } else {
            tot -= o->cur_have[j] ? o->cur_bid[j] : 0.0;
        }
    }
    return tot;
}

/* The moment: the cycle's, and what has gone by since (a cycle takes minutes). */
static int64_t moment(const strategy_t *s) {
    return s->now + (s->clock ? (int64_t)((s->clock() - s->t0) / s->clock_per_ms / 1000) : 0);
}

/* An order stands until the board next sees its underlying's prices, at most until the session's close: then it is
   filled at its limit - its natural price there reaching the limit; or, "trades", every leg traded since at its target
   or quoted at it - or cancelled.  (The Python's DryBroker looks at quotes 15 minutes old and gives an order 15 minutes
   from its cycle's start; here the quotes are live and a cycle takes most of that.) */
static int dry_poll(const strategy_t *s, order_t *o, double *price) {
    if (!o->cur_ok || o->cur_now <= o->placed) return 0;
    if (o->cur_now > o->seen) o->seen = o->cur_now;
    int live = o->cur_now <= o->life;
    double nat = live ? natural_price(o) : M_NAN;
    if (m_isfinite(nat) && (o->opening ? nat >= o->limit - 1e-9 : nat <= o->limit + 1e-9)) {
        o->fill_how = 1; *price = o->limit; return 1;
    }
    if (!s->cfg.dry_fill_trades) return 0;
    for (int j = 0; j < o->nl; j++) {
        int buy = o->opening ? o->legs[j].side > 0 : o->legs[j].side < 0;
        double tgt = o->targets[j];
        if (!o->cur_have[j] || !m_isfinite(tgt)) return 0;
        int64_t t = o->cur_last_t[j];
        if (o->cur_last[j] > 0.0 && t && o->placed < t && t <= o->life &&
            (buy ? o->cur_last[j] <= tgt + 1e-9 : o->cur_last[j] >= tgt - 1e-9))
            continue;
        if (live && (buy ? (o->cur_ask[j] > 0.0 && o->cur_ask[j] <= tgt + 1e-9)
                         : (o->cur_bid[j] > 0.0 && o->cur_bid[j] >= tgt - 1e-9)))
            continue;
        return 0;
    }
    o->fill_how = 2;
    *price = o->limit;
    return 1;
}

static int dry_done(const order_t *o) { return o->seen != 0; }

static position_t *position_by_id(st_state *st, int id) {
    for (int i = 0; i < st->npos; i++) if (st->pos[i].id == id) return &st->pos[i];
    return 0;
}

static void close_position(strategy_t *s, position_t *p, double debit, double fees, int qty, int reason, double why_a) {
    st_state *st = &s->st;
    double pnl = (p->credit - debit) * CONTRACT_UNITS * qty - fees;
    st->realized += (p->credit - debit) * CONTRACT_UNITS * qty;
    p->fees += fees;
    if (qty < p->qty) p->qty -= qty;
    else { p->open = 0; p->closed = moment(s); p->debit = debit; }
    out_closed oc = {p->id, qty, debit, fees, pnl, reason, why_a, moment(s)};
    s->emit(OUT_CLOSED, &oc, sizeof oc);
}

static void filled(strategy_t *s, order_t *o, double price, int qty) {
    st_state *st = &s->st;
    o->status = 1;
    o->filled = moment(s);
    o->fill_price = price;
    double fees = s->cfg.fee * o->nl * qty;
    st->fees += fees;
    if (o->opening) {
        if (st->npos >= POS_MAX) return;
        position_t *p = &st->pos[st->npos++];
        memset(p, 0, sizeof *p);
        p->id = st->next_id++;
        memcpy(p->sym, o->sym, 8);
        p->expiry = o->expiry; p->kind = o->kind; p->nl = o->nl;
        for (int j = 0; j < o->nl; j++) p->legs[j] = o->legs[j];
        p->qty = qty; p->credit = price; p->width = o->width; p->fees = fees; p->opened = moment(s); p->open = 1;
        p->mark = price;                                  /* until its first mark */
        out_opened oo = {p->id, o->id, qty, price, fees, o->fill_how, p->opened};
        s->emit(OUT_OPENED, &oo, sizeof oo);
    } else {
        position_t *p = position_by_id(st, o->position);
        if (p) close_position(s, p, price, fees, qty, CLOSE_ORDER, (double)o->fill_how);
    }
}

static void poll_orders_of(strategy_t *s, const char *sym) {         /* sym 0: every underlying's */
    st_state *st = &s->st;
    for (int i = 0; i < st->nord; i++) {
        order_t *o = &st->ord[i];
        if (o->status != 0 || (sym && strncmp(o->sym, sym, 8))) continue;
        double price;
        if (dry_poll(s, o, &price)) { filled(s, o, price, o->qty); continue; }
        if (dry_done(o)) {
            o->status = 2;
            out_cancel oc = {o->id, moment(s)};
            s->emit(OUT_CANCEL, &oc, sizeof oc);
        }
    }
}

/* the open positions' unrealized, each at its latest mark */
static double unrealized_now(const st_state *st) {
    double u = 0.0;
    for (int i = 0; i < st->npos; i++)
        if (st->pos[i].open) u += (st->pos[i].credit - st->pos[i].mark) * CONTRACT_UNITS * st->pos[i].qty;
    return u;
}

/* _settle: positions past their expiry settled at the stock's close that day (each leg's value then) */
static void settle(strategy_t *s, const st_closes *cl, int ncl) {
    st_state *st = &s->st;
    for (int i = 0; i < st->npos; i++) {
        position_t *p = &st->pos[i];
        if (!p->open || s->now < p->expiry + 16 * 60) continue;
        int64_t day = tm_ny_days(p->expiry);
        double S = M_NAN;
        for (int c = 0; c < ncl; c++) if (!strncmp(cl[c].sym, p->sym, 8))
            for (int k = 0; k < cl[c].n; k++) if (cl[c].day[k] == day) S = cl[c].close[k];
        const kbook_t *b = book_of(s, p->sym);
        if (!m_isfinite(S) && b && b->chain_now >= p->expiry && tm_ny_days(b->chain_now) == day) S = b->spot;
        if (!m_isfinite(S)) { st_say(s, SAY_WAIT_CLOSE, p->sym, (double)p->id, (double)day); continue; }
        double debit = 0.0;
        for (int j = 0; j < p->nl; j++) {
            double K = p->legs[j].K, v = p->legs[j].call ? fmax2(S - K, 0.0) : fmax2(K - S, 0.0);
            debit += (-p->legs[j].side) * v;
        }
        close_position(s, p, debit, 0.0, p->qty, CLOSE_EXPIRED, S);
    }
}

static void place(strategy_t *s, order_t *o) {
    st_state *st = &s->st;
    o->id = st->next_id++;
    o->placed = moment(s);
    o->life = s->sym_close;                               /* its options' last session's end */
    o->status = 0;
    o->seen = 0;
    if (st->nord >= ORD_MAX) {                            /* the oldest done order makes room */
        int k = -1;
        for (int i = 0; i < st->nord; i++) if (st->ord[i].status != 0) { k = i; break; }
        if (k < 0) return;
        for (int i = k; i + 1 < st->nord; i++) st->ord[i] = st->ord[i + 1];
        st->nord--;
    }
    st->ord[st->nord++] = *o;
    s->emit(OUT_ORDER, o, sizeof *o);
}

/* leg_targets: each leg's share of the limit, its mid now less (sold) or plus (bought) the same concession */
static void targets(order_t *o, const double *mids, double net_mid) {
    double give = o->opening ? (net_mid - o->limit) / o->nl : (o->limit - net_mid) / o->nl;
    for (int j = 0; j < o->nl; j++) {
        int buys = o->opening ? o->legs[j].side > 0 : o->legs[j].side < 0;
        o->targets[j] = buys ? mids[j] + give : mids[j] - give;
    }
}

/* _manage, one underlying's (the book just kept): its positions marked; closed where a rule says so (orders only when
   may_order: the market open, the session not over, the quotes not old) */
static void manage_book(strategy_t *s, const kbook_t *b, int may_order) {
    const st_config *cfg = &s->cfg;
    st_state *st = &s->st;
    int64_t t = moment(s);
    for (int i = 0; i < st->npos; i++) {
        position_t *p = &st->pos[i];
        if (!p->open || strncmp(p->sym, b->sym, 8) || !b->ok) continue;
        int li[4], all = 1;
        for (int j = 0; j < p->nl; j++) { li[j] = leg_in(b->legs, b->nlegs, &p->legs[j].id); all &= li[j] >= 0; }
        if (!all) continue;
        double close0 = 0, close1 = 0, mid0 = 0, nat0 = 0;
        for (int j = 0; j < p->nl; j++) {
            const leg_t *l = &b->legs[li[j]];
            int sd = p->legs[j].side;
            close0 += -sd * l->fair0; close1 += -sd * l->fair1; mid0 += -sd * leg_mid(l);
            if (sd < 0) nat0 = l->ask > 0.0 ? nat0 + l->ask : M_NAN;
            else nat0 = nat0 - (l->bid > 0.0 ? l->bid : 0.0);
        }
        double cmid = close1 + (m_isfinite(mid0) ? mid0 - close0 : 0.0);
        double cnat = m_isfinite(nat0) ? nat0 + close1 - close0 : cmid + 0.05;
        p->mark = cmid;
        int closing = 0;
        for (int k = 0; k < st->nord; k++)
            if (st->ord[k].status == 0 && !st->ord[k].opening && st->ord[k].position == p->id) closing = 1;
        if (closing || !may_order) continue;
        int reason = 0, urgent = 0;
        double why_a = 0.0;
        int ps = -1, cs = -1;
        for (int j = 0; j < p->nl; j++) if (p->legs[j].side < 0) { if (p->legs[j].call) cs = li[j]; else ps = li[j]; }
        int has_call = 0;
        for (int j = 0; j < p->nl; j++) if (p->legs[j].call) has_call = 1;
        if (tm_ny_days(t) == tm_ny_days(p->expiry) && tm_ny_minute(t) >= cfg->expiry_close) {
            for (int q = 0; q < 2 && !reason; q++) {
                int k = q ? cs : ps;
                if (k < 0) continue;
                const leg_t *l = &b->legs[k];
                if (l->call ? b->S1 >= l->K * (1 - cfg->near_pct) : b->S1 <= l->K * (1 + cfg->near_pct)) {
                    reason = CLOSE_EXPIRY_NEAR; urgent = 1; why_a = l->K;
                }
            }
        }
        if (!reason) for (int k = 0; k < b->nev; k++) if (b->ev[k].expiry <= p->expiry) { reason = CLOSE_EVENT; break; }
        if (!reason && has_call && cs >= 0) {
            for (int k = 0; k < b->nex; k++)
                if (b->exdates[k] <= p->expiry && (b->exdates[k] - t) < (int64_t)(1.5 * 86400) &&
                    b->S1 >= b->legs[cs].K * (1 - cfg->near_pct)) { reason = CLOSE_EXDIV; urgent = 1; break; }
        }
        if (!reason && cmid <= (1.0 - cfg->take_profit) * p->credit + 1e-9) { reason = CLOSE_PROFIT; why_a = 1 - cmid / p->credit; }
        if (!reason && cfg->stop_mult > 0.0 && cmid - p->credit >= cfg->stop_mult * p->credit) reason = CLOSE_STOP;
        if (!reason) continue;
        uint64_t key = close_key(p->id);
        int k = attempts(st, key);
        double cap = fmax2(cents_up(cnat) + 0.01, cents_up(cmid));
        double limit = fmax2(urgent ? cap : fmin2(cap, cents_up(cmid) + 0.01 * k), 0.0);
        attempts_set(st, key, k + 1);
        order_t o;
        memset(&o, 0, sizeof o);
        o.opening = 0; o.position = p->id; memcpy(o.sym, p->sym, 8); o.expiry = p->expiry; o.kind = p->kind;
        o.nl = p->nl;
        double mids[4];
        for (int j = 0; j < p->nl; j++) {
            o.legs[j] = p->legs[j];
            const leg_t *l = &b->legs[li[j]];
            double m = leg_mid(l);
            mids[j] = m_isfinite(m) ? m + (l->fair1 - l->fair0) : l->fair1;
        }
        o.qty = p->qty; o.limit = limit; o.width = p->width; o.reason_code = reason; o.reason_a = why_a;
        targets(&o, mids, cmid);
        place(s, &o);
    }
}

static int cmp_cand(const cand_t *a, const cand_t *b) {           /* (score, credit / max loss), descending */
    double sa = cand_score(a), sb = cand_score(b);
    if (sa != sb) return sa > sb ? -1 : 1;
    double ra = cand_credit(a) / cand_max_loss(a), rb = cand_credit(b) / cand_max_loss(b);
    if (ra != rb) return ra > rb ? -1 : 1;
    return 0;
}

static int size(const strategy_t *s, const cand_t *c, double limit, double *room) {
    const st_config *cfg = &s->cfg;
    double per = (c->width - limit) * CONTRACT_UNITS;
    const char *sym = s->books[c->book].sym;
    double t = cfg->risk_trade * cfg->capital, n = cfg->risk_name * cfg->capital - st_risk(&s->st, sym),
           a = cfg->risk_total * cfg->capital - st_risk(&s->st, 0);
    *room = fmin2(t, fmin2(n, a));
    return per > 0 ? (int)m_floor(*room / per + 1e-9) : 0;
}

/* _enter, the book just kept: its best candidates within the counts and the caps, a limit order each.  The day's
   unrealized is the positions' at their latest marks less theirs at the day's first cycle's end (none before that). */
static void enter(strategy_t *s) {
    const st_config *cfg = &s->cfg;
    st_state *st = &s->st;
    int minute = tm_ny_minute(moment(s));
    if (st->stopped) {
        if (!(s->said & 1u << SAY_STOP)) st_say(s, SAY_STOP, 0, 0, 0);
        s->said |= 1u << SAY_STOP;
        return;
    }
    /* a name whose options trade early and late: new trades as much earlier and later */
    if (!(cfg->entry_start - s->sym_early <= minute && minute <= cfg->entry_end + s->sym_late)) return;
    double day_pnl = st->realized - st->fees - st->day_start +
                     (st->has_dsu ? unrealized_now(st) - st->day_start_unrealized : 0.0);
    if (day_pnl <= -cfg->daily_loss * cfg->capital) {
        if (!(s->said & 1u << SAY_DAY_LOSS)) st_say(s, SAY_DAY_LOSS, 0, day_pnl, 0);
        s->said |= 1u << SAY_DAY_LOSS;
        return;
    }
    for (int i = 1; i < s->nkeep; i++) {                  /* sorted, stable */
        cand_t v = s->keep[i]; int j = i - 1;
        while (j >= 0 && cmp_cand(&s->keep[j], &v) > 0) { s->keep[j + 1] = s->keep[j]; j--; }
        s->keep[j + 1] = v;
    }
    for (int i = 0; i < s->nkeep; i++) {
        cand_t *c = &s->keep[i];
        const kbook_t *b = &s->books[c->book];
        int per_name = 0, count = 0, taken = 0;
        for (int k = 0; k < st->npos; k++) if (st->pos[k].open) {
            count++;
            if (!strncmp(st->pos[k].sym, b->sym, 8)) per_name++;
            if (!strncmp(st->pos[k].sym, b->sym, 8) && tm_ny_days(st->pos[k].expiry) == tm_ny_days(c->expiry) &&
                st->pos[k].kind == c->kind) taken = 1;
        }
        for (int k = 0; k < st->nord; k++) if (st->ord[k].status == 0) {
            if (st->ord[k].opening) count++;
            if (!strncmp(st->ord[k].sym, b->sym, 8)) per_name++;
            if (!strncmp(st->ord[k].sym, b->sym, 8) && tm_ny_days(st->ord[k].expiry) == tm_ny_days(c->expiry) &&
                st->ord[k].kind == c->kind) taken = 1;
        }
        if (st->new_today >= cfg->max_new_per_day) { c->decision = D_DAY_DONE; continue; }
        if (count >= cfg->max_positions) { c->decision = D_POS_MAX; continue; }
        if (per_name >= cfg->max_per_name) { c->decision = D_NAME_MAX; continue; }
        if (taken) { c->decision = D_HELD; continue; }
        pleg_t legs[4];
        for (int j = 0; j < c->nl; j++) {
            const leg_t *l = &b->legs[c->leg[j]];
            legs[j] = (pleg_t){c->side[j], l->id, l->K, l->call};
        }
        uint64_t key = struct_key(b->sym, c->expiry, c->nl, legs);
        int k = attempts(st, key);
        double credit = cand_credit(c);
        double bound = cents_up(fmax2(c->fair1 + cfg->edge_min, cand_natural(c)));
        double limit = fmax2(round2(credit) - 0.01 * k, bound);
        c->limit = limit;
        if (limit > round2(credit) + 1e-9) { c->decision = D_BOUND; continue; }
        int qty = size(s, c, limit, &c->room);
        if (qty < 1) { c->decision = D_ROOM; continue; }
        attempts_set(st, key, k + 1);
        st->new_today++;
        c->qty = qty;
        c->decision = D_ORDER;
        order_t o;
        memset(&o, 0, sizeof o);
        o.opening = 1; o.position = 0; memcpy(o.sym, b->sym, 8); o.expiry = c->expiry; o.kind = c->kind; o.nl = c->nl;
        double mids[4];
        for (int j = 0; j < c->nl; j++) {
            o.legs[j] = legs[j];
            const leg_t *l = &b->legs[c->leg[j]];
            double m = leg_mid(l);
            mids[j] = m_isfinite(m) ? m + (l->fair1 - l->fair0) : l->fair1;
        }
        o.qty = qty; o.limit = limit; o.width = c->width;
        o.reason_code = 0; o.reason_a = c->mid0 - c->fair0;
        targets(&o, mids, credit);
        place(s, &o);
    }
}

/* the underlying just kept (st_keep_book): its orders, positions and entries at once, on its chain.  An order needs the
   chain's newest quote at most max_quote_age old when the chain had been read (Alpaca's option quotes stopped coming
   twice on 25 November 2026, for about 10 minutes): else the say record, and no order on it this cycle. */
void st_book_done(strategy_t *s) {
    if (!s->nbooks) return;
    const kbook_t *b = &s->books[s->nbooks - 1];
    int open = s->trading && moment(s) < s->sym_until;  /* a cycle begun before the close can run past it */
    int old = s->cfg.max_quote_age > 0 && b->age > s->cfg.max_quote_age;
    if (old && open) st_say(s, SAY_OLD_QUOTES, b->sym, (double)b->age, 0.0);
    poll_orders_of(s, b->sym);
    manage_book(s, b, open && !old);
    if (open && !old) enter(s);
    for (int i = 0; i < s->nkeep; i++) cand_emit(s, &s->keep[i]);        /* the passing ones, with their decisions */
    s->nkeep = 0;
}

void st_cycle_end(strategy_t *s, const st_closes *closes, int ncl) {
    settle(s, closes, ncl);
    st_state *st = &s->st;
    st->unrealized = unrealized_now(st);
    if (!st->has_dsu) { st->day_start_unrealized = st->unrealized; st->has_dsu = 1; }
    for (int i = 0; i < s->nkeep; i++) cand_emit(s, &s->keep[i]);        /* a book not done (none on the board) */
    s->nkeep = 0;
    out_equity e;
    memset(&e, 0, sizeof e);
    e.now = s->now; e.realized = s->st.realized; e.fees = s->st.fees; e.unrealized = s->st.unrealized;
    e.open_risk = st_risk(&s->st, 0);
    for (int i = 0; i < s->st.npos; i++) e.positions += s->st.pos[i].open;
    for (int i = 0; i < s->st.nord; i++) e.orders += s->st.ord[i].status == 0;
    e.new_today = s->st.new_today; e.capital = s->cfg.capital;
    for (int i = 0; i < s->nbooks; i++) e.board_mask |= (uint32_t)s->books[i].board << i;
    s->emit(OUT_EQUITY, &e, sizeof e);
}
