/* Rough Bergomi for the strategy on the board (sw/lib/model_rb.h). */
#include <string.h>
#include "market.h"
#include "model_rb.h"
#include "black.h"
#include "lm.h"
#include "mlib.h"

/* rbergomi/host/rbfpga/calib.py */
#define NPATHS (1 << 14)
#define SEED 0x5EED1234u
#define PER_EXPIRY 32
#define NAN_RESIDUAL 1.0
#define XI_LO 0.002
#define XI_HI 4.0
#define FIT_Q 360                                   /* the fit's quotes at most (the LM's residuals) */
/* lsv/host/lsvfpga/strategy.py */
#define DELTA_H 0.005
#define PROB_H 0.01
#define PROB_TOL 0.03
#define EVENT_FIRST_DAYS 3.0

static const double BOX_LO[3] = {0.01, 0.1, -0.99}, BOX_HI[3] = {0.5, 4.0, 0.99};
static const double START[3] = {0.1, 1.5, -0.1};

static double kq[RB_Q_MAX], pq[RB_Q_MAX], ivq[RB_Q_MAX];
static int sq[RB_Q_MAX], cq[RB_Q_MAX];

typedef struct {
    rb_fit_t *fit;
    rb_hist hist[RB_NSEG_MAX];
    int nq;
    double mkt[FIT_Q];
    int16_t row[FIT_Q];          /* its row (the bid and ask for the statistics) */
} fit_ctx;

static fit_ctx fc;

static int fit_resid(void *vc, const double *x, double *r) {
    fit_ctx *c = vc;
    rb_fit_t *f = c->fit;
    rb_params p = f->p;
    p.H = x[0]; p.eta = x[1]; p.rho = x[2];
    rb_result res;
    if (rb_solve(&f->cfg, &f->sch, &p, NPATHS, SEED, 1, c->hist, kq, sq, cq, c->nq, pq, ivq, &res)) return 1;
    f->solves++;
    f->status |= res.status;
    for (int i = 0; i < c->nq; i++) {
        double e = ivq[i] - c->mkt[i];
        r[i] = m_isfinite(e) ? e : NAN_RESIDUAL;
    }
    return 0;
}

int rb_model_fit(const desk_t *d, const rb_params *start, rb_fit_t *fit) {
    fit_ctx *c = &fc;
    rb_cfg cfg = fit->cfg;
    memset(fit, 0, sizeof *fit);
    memset(c, 0, sizeof *c);
    fit->cfg = cfg;
    c->fit = fit;
    const surface_t *sf = &d->sf;
    int ns = sf->n < RB_NSEG_MAX ? sf->n : RB_NSEG_MAX;
    if (ns < 1) return -20;
    double T[RB_NSEG_MAX];
    for (int s = 0; s < ns; s++) T[s] = sf->s[s].T;
    int minst = cfg.P > 4 ? cfg.P : 4;
    if (rb_schedule(T, ns, PER_EXPIRY, minst, &fit->sch)) return -21;
    /* the market's two-sided quotes of the surface's expiries (calib's Quotes), thinned evenly to FIT_Q */
    int total = 0;
    for (int i = 0; i < d->nrows; i++)
        if (m_isfinite(d->rows[i].iv) && surf_index(sf, d->rows[i].expiry) >= 0) total++;
    int step = (total + FIT_Q - 1) / FIT_Q, seen = 0;
    if (step < 1) step = 1;
    double atm_k[RB_NSEG_MAX], atm_iv[RB_NSEG_MAX];
    for (int s = 0; s < ns; s++) { atm_k[s] = M_INF; atm_iv[s] = M_NAN; }
    for (int i = 0; i < d->nrows; i++) {
        const row_t *rw = &d->rows[i];
        int s = surf_index(sf, rw->expiry);
        if (!m_isfinite(rw->iv) || s < 0 || s >= ns) continue;
        double k = m_log(rw->k);
        if (m_fabs(k) < atm_k[s]) { atm_k[s] = m_fabs(k); atm_iv[s] = rw->iv; }   /* Quotes.atm_vols */
        if (seen++ % step || c->nq >= FIT_Q) continue;
        int q = c->nq++;
        kq[q] = k; sq[q] = s; cq[q] = rw->q->call; c->mkt[q] = rw->iv; c->row[q] = (int16_t)i;
    }
    if (c->nq < 3) return -22;
    /* calib.bootstrap_xi0: forward variance per interval from the ATM total variances */
    double wprev = 0.0, tprev = 0.0;
    for (int s = 0; s < ns; s++) {
        double v = m_isfinite(atm_iv[s]) ? atm_iv[s] : (s ? sqrt(fit->p.xi0[s - 1]) : 0.5);
        double w = v * v * T[s];
        double xi = (w - wprev) / (T[s] - tprev);
        if (!(xi > XI_LO)) xi = w / T[s];
        if (xi < 2.0 * XI_LO) xi = 2.0 * XI_LO;
        if (xi > XI_HI / 2.0) xi = XI_HI / 2.0;
        fit->p.xi0[s] = xi;
        wprev = w; tprev = T[s];
    }
    rb_plan_hist(&fit->sch, fit->p.xi0, kq, sq, c->nq, c->hist);          /* one set of edges for the fit */
    double x[3], scale[3];
    const double *st = start ? (const double[3]){start->H, start->eta, start->rho} : START;
    for (int j = 0; j < 3; j++) {
        double w = BOX_HI[j] - BOX_LO[j], v = st[j];
        if (v < BOX_LO[j] + 1e-6 * w) v = BOX_LO[j] + 1e-6 * w;
        if (v > BOX_HI[j] - 1e-6 * w) v = BOX_HI[j] - 1e-6 * w;
        x[j] = v;
        scale[j] = w;
    }
    lm_opts o = {10, 1e-4, 1e-4, 0.01};
    lm_info info;
    if (lm_solve(fit_resid, 0, c, 3, c->nq, x, BOX_LO, BOX_HI, scale, &o, &info)) return -23;
    fit->p.H = x[0]; fit->p.eta = x[1]; fit->p.rho = x[2];
    fit->iters = info.iters;
    fit->nq = c->nq;
    /* the statistics at the optimum: rms, worst, inside the market's bid-ask */
    static double r[FIT_Q];
    if (fit_resid(c, x, r)) return -24;
    double ss = 0.0;
    fit->worst = 0.0;
    fit->inside = 0;
    for (int q = 0; q < c->nq; q++) {
        ss += r[q] * r[q];
        if (m_fabs(r[q]) > fit->worst) fit->worst = m_fabs(r[q]);
        const row_t *rw = &d->rows[c->row[q]];
        double wb = rw->bid_e > 0.0 ? implied_w(rw->bid_e / rw->unit, rw->k, rw->q->call) : M_NAN;
        double wa = implied_w(rw->ask_e / rw->unit, rw->k, rw->q->call);
        double lo = m_isfinite(wb) && wb > 0.0 ? sqrt(wb / rw->T) : 0.0;
        double hi = m_isfinite(wa) && wa > 0.0 ? sqrt(wa / rw->T) : 9.0;
        double v = c->mkt[q] + r[q];
        fit->inside += lo - 1e-9 <= v && v <= hi + 1e-9;
    }
    fit->rms = sqrt(ss / c->nq);
    return 0;
}

/* ---- the legs ------------------------------------------------------------------------------------------------- */
static double premium_of(const desk_t *d, double T, double K, int call) {
#ifdef EUROPEAN_EXERCISE                             /* European options (bitcoin): none */
    (void)d; (void)T; (void)K; (void)call;
    return 0.0;
#else
    double F = carry_F(&d->cr, T), D = carry_D(&d->cr, T), sig = desk_iv(d, T, K);
    double p = desk_price(d, T, K, call) - D * F * black(K / F, sig * sig * T, call);
    return p > 0.0 ? p : 0.0;
#endif
}

/* a quote at log-strike k (out of the money), and the value of the leg's own kind from it (forward units) */
static int add_q(int *n, int s, double k) {
    if (*n >= RB_Q_MAX) return -1;
    kq[*n] = k; sq[*n] = s; cq[*n] = k > 0.0;
    return (*n)++;
}
static double leg_value(int q, int call) {        /* parity in forward units: c - p = 1 - e^k */
    if (q < 0 || !m_isfinite(pq[q])) return M_NAN;
    double v = pq[q];
    if (call && !cq[q]) v += 1.0 - m_exp(kq[q]);
    if (!call && cq[q]) v -= 1.0 - m_exp(kq[q]);
    return v;
}

int rb_model_price(const desk_t *d, const desk_t *d1, rb_fit_t *fit, rb_leg_t *legs, int nlegs, double *atm_T,
                   double *atm_w) {
    static int i0[LEG_MAX], i1[LEG_MAX], iu[LEG_MAX], idn[LEG_MAX], ilo[LEG_MAX], ihi[LEG_MAX], iatm[RB_NSEG_MAX];
    double x = d1->cr.spot / d->cr.spot, S1 = d1->cr.spot;
    int n = 0;
    if (nlegs > LEG_MAX) nlegs = LEG_MAX;
    for (int i = 0; i < nlegs; i++) {
        rb_leg_t *l = &legs[i];
        l->fair0 = l->fair1 = l->delta = l->above = M_NAN;
        i0[i] = i1[i] = iu[i] = idn[i] = ilo[i] = ihi[i] = -1;
        int s = surf_index(&d->sf, l->expiry);
        if (s < 0 || s >= fit->sch.nseg) continue;
        double lnKF = m_log(l->K / carry_F(&d->cr, l->T));
        i0[i] = add_q(&n, s, lnKF);
        i1[i] = add_q(&n, s, lnKF - m_log(x));
        iu[i] = add_q(&n, s, lnKF - m_log(x * (1.0 + DELTA_H)));
        idn[i] = add_q(&n, s, lnKF - m_log(x * (1.0 - DELTA_H)));
        if (l->window) {
            ilo[i] = add_q(&n, s, lnKF + m_log((1.0 - PROB_H) / x));
            ihi[i] = add_q(&n, s, lnKF + m_log((1.0 + PROB_H) / x));
            if (ilo[i] >= 0) cq[ilo[i]] = 1;                  /* calls either side of the strike */
            if (ihi[i] >= 0) cq[ihi[i]] = 1;
        }
    }
    int natm = 0;
    for (int s = 0; s < fit->sch.nseg; s++) {
        iatm[s] = -1;
        if (fit->sch.T[s] * 365.0 >= EVENT_FIRST_DAYS) { iatm[s] = add_q(&n, s, 0.0); if (iatm[s] >= 0) cq[iatm[s]] = 1; natm++; }
    }
    if (!n) return 0;
    static rb_hist hist[RB_NSEG_MAX];
    rb_plan_hist(&fit->sch, fit->p.xi0, kq, sq, n, hist);
    rb_result res;
    int r = rb_solve(&fit->cfg, &fit->sch, &fit->p, NPATHS, SEED, 1, hist, kq, sq, cq, n, pq, ivq, &res);
    fit->solves++;
    fit->status |= res.status;
    if (r) return r;
    for (int i = 0; i < nlegs; i++) {
        rb_leg_t *l = &legs[i];
        if (i0[i] < 0) continue;
        double F0 = carry_F(&d->cr, l->T), D = carry_D(&d->cr, l->T);
        double v0 = leg_value(i0[i], l->call), v1 = leg_value(i1[i], l->call);
        double vu = leg_value(iu[i], l->call), vd = leg_value(idn[i], l->call);
        double prem = premium_of(d, l->T, l->K, l->call);
        if (m_isfinite(v0) && m_isfinite(v1)) {
            double u0 = v0 * D * F0, u1 = v1 * D * F0 * x;
            double S = d->cr.spot, hi0 = l->call ? S : l->K, hi1 = l->call ? S1 : l->K;
            if (u0 >= -1e-6 * S && u0 <= hi0 + 1e-6 * S && u1 >= -1e-6 * S1 && u1 <= hi1 + 1e-6 * S1) {
                l->fair0 = u0 + prem;
                l->fair1 = u1 + prem;
            }
        }
        if (m_isfinite(vu) && m_isfinite(vd))
            l->delta = (vu * D * F0 * x * (1.0 + DELTA_H) - vd * D * F0 * x * (1.0 - DELTA_H)) / (2.0 * DELTA_H * S1);
        if (l->window) {
            double pd = desk_above(d1, l->T, l->K, PROB_H), p = pd;
            double clo = leg_value(ilo[i], 1), chi = leg_value(ihi[i], 1);
            if (m_isfinite(clo) && m_isfinite(chi)) {
                double F1 = F0 * x;
                double pr = -(chi - clo) * F1 / (2.0 * PROB_H * l->K);
                if (m_fabs(pr - pd) <= PROB_TOL) p = pr;
            }
            l->above = p;
        }
    }
    int na = 0;
    for (int s = 0; s < fit->sch.nseg; s++) {
        if (iatm[s] < 0 || !m_isfinite(pq[iatm[s]])) continue;
        atm_T[na] = fit->sch.T[s];
        atm_w[na] = atm_variance(pq[iatm[s]]);
        na++;
    }
    (void)natm;
    return na;
}

/* ---- the strategy's pricer ------------------------------------------------------------------------------------- */
int st_price_rb(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1) {
    (void)s;
    rb_pricer *p = ctx;
    if (!p->ok) { if (rb_init(&p->cfg)) return -30; p->ok = 1; }
    int w = 0;
    while (w < p->nwarm && strncmp(p->warm_sym[w], b->sym, 8)) w++;
    if (w == p->nwarm && p->nwarm < ST_SYMBOLS) { memcpy(p->warm_sym[w], b->sym, 8); p->warm_ok[w] = 0; p->nwarm++; }
    rb_params start = {0};
    int warm = w < p->nwarm && p->warm_ok[w];
    if (warm) { start.H = p->warm[w][0]; start.eta = p->warm[w][1]; start.rho = p->warm[w][2]; }
    p->fit.cfg = p->cfg;
    int r = rb_model_fit(d, warm ? &start : 0, &p->fit);
    if (r) return r;
    if (w < p->nwarm) { p->warm[w][0] = p->fit.p.H; p->warm[w][1] = p->fit.p.eta; p->warm[w][2] = p->fit.p.rho; p->warm_ok[w] = 1; }
    static rb_leg_t legs[LEG_MAX];
    for (int i = 0; i < b->nlegs; i++) {
        const leg_t *l = &b->legs[i];
        int win = 0;
        for (int k = 0; k < b->nwin; k++) win |= b->win[k] == l->expiry;
        legs[i] = (rb_leg_t){l->T, l->K, l->call, win, l->expiry, 0, 0, 0, 0};
    }
    double aT[RB_NSEG_MAX], aw[RB_NSEG_MAX];
    int na = rb_model_price(d, d1, &p->fit, legs, b->nlegs, aT, aw);
    if (na < 0) return na;
    b->nab = 0;
    for (int i = 0; i < b->nlegs; i++) {
        leg_t *l = &b->legs[i];
        if (!m_isfinite(legs[i].fair0) || !m_isfinite(legs[i].fair1)) continue;
        l->fair0 = legs[i].fair0; l->fair1 = legs[i].fair1; l->source = 1;
        if (m_isfinite(legs[i].delta)) l->delta = legs[i].delta;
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
    b->fit_rms = p->fit.rms; b->fit_worst = p->fit.worst; b->fit_inside = p->fit.inside;
    b->fit_n = p->fit.nq; b->fit_solves = p->fit.solves;
    return 0;
}
