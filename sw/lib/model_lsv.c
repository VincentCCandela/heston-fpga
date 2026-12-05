/* LSV on the board's engine for the strategy (sw/lib/model_lsv.h). */
#include <string.h>
#include "market.h"
#ifdef LSV_DEBUG
#include <stdio.h>
#endif
#include "model_lsv.h"
#include "black.h"
#include "lm.h"
#include "mlib.h"

/* lsv/host/lsvfpga/calib.py, equity_marks.py, strategy.py */
#define FIT_DAYS 30.0
#define FIT_STEPS 100
#define FINE_STEPS 300
#define MAX_FINE_STEPS 1200
#define COARSE_STEPS 200
#define CUT_DAYS 1000.0
#define DELTA_H 0.005
#define PROB_H 0.01
#define PROB_TOL 0.03
#define EVENT_FIRST_DAYS 3.0
#define LSV_CHECK_VOL 0.003
#define NO_MARK (LSV_ST_SAT | LSV_ST_BERR | LSV_ST_PSAT)     /* the engine's flags that make a price no mark */
#define FIT_Q 360                                            /* the fit's quotes at most (the LM's residuals) */
#define REQ_MAX (3 * LEG_MAX + LSV_SMILE_MAX)                /* the prices of one pricing (the stock now: 3 a leg) */

static const double BOX_LO[5] = {2.0, 0.01, 1.0, -0.3, 0.01}, BOX_HI[5] = {8.0, 1.5, 2.5, 0.3, 1.5};
static const double NARROW_LO[5] = {2.0, 0.01, 1.0, -0.2, 0.01}, NARROW_HI[5] = {8.0, 1.5, 2.0, 0.2, 1.5};
static const double START[5] = {3.0, 0.25, 1.5, -0.25, 0.2};

static void smiles_of(const desk_t *d, lsv_smiles *sm) {
    sm->n = d->sf.n < LSV_SMILE_MAX ? d->sf.n : LSV_SMILE_MAX;
    for (int i = 0; i < sm->n; i++) {
        const svi_t *s = &d->sf.s[i];
        sm->T[i] = s->T;
        sm->svi[i][0] = s->a; sm->svi[i][1] = s->b; sm->svi[i][2] = s->rho; sm->svi[i][3] = s->m;
        sm->svi[i][4] = s->sig;
    }
}

/* calib.variance_scale: the power of two that puts the ATM variance near 30 days at about 0.2 */
static double variance_scale(const desk_t *d) {
    const surface_t *sf = &d->sf;
    int n = 0;
    double best = M_INF;
    for (int i = 0; i < sf->n; i++) {
        double e = m_fabs(sf->s[i].T * 365.0 - 30.0);
        if (e < best) { best = e; n = i; }
    }
    double v = svi_w(&sf->s[n], 0.0) / sf->s[n].T;
    double r = m_rint(m_log(0.2 / (v > 1e-6 ? v : 1e-6)) / 0.69314718055994530942);
    return m_scalbn(1.0, (int)r);
}

static double iv_of(double p, double kr, double T, int call) {        /* forward units -> implied vol */
    double w = implied_w(p, kr, call);
    return (m_isfinite(w) && w > 0.0) ? sqrt(w / T) : M_NAN;
}

/* ---- prices of (expiry, k, call) on a surface's marches (chain.price_surface, AmericanPricer._forward) ---------- */
typedef struct { double k, v; int16_t n; uint8_t call, st; } req_t;   /* k = ln(K/F); v: forward units; st: flags */

static lsv_quote qbuf[LSV_QUOTE_MAX];                         /* one march's quotes, expiry after expiry */
static int16_t qidx[REQ_MAX];                                  /* the request each distinct quote prices */
static uint32_t pbuf[LSV_QUOTE_MAX];

static int price_reqs(const lsv_smiles *sm, const lsv_sv *sv, int fine_steps, req_t *rq, int nr, double lam,
                      int *marches) {
    static lsv_march ms[3];                                   /* short, fine, coarse */
    for (int i = 0; i < nr; i++) { rq[i].v = M_NAN; rq[i].st = 0; }
    int nm = lsv_plan(sm->T, sm->n, sv, sm, fine_steps, COARSE_STEPS, CUT_DAYS, ms);
    if (nm < 0) return nm;
    for (int mi = 0; mi < nm; mi++) {
        const lsv_march *m = &ms[mi];
        /* the distinct quotes of each of its expiries (a request the same as an earlier one shares its price), in
           the order of the march's expiries */
        static int16_t first_of[REQ_MAX];
        int nq_e[LSV_SMILE_MAX] = {0}, off[LSV_SMILE_MAX + 1], tot = 0;
        for (int i = 0; i < nr; i++) {
            first_of[i] = -1;
            int r = -1;
            for (int e = 0; e < m->nexp; e++) if (m->exps[e] == rq[i].n) r = e;
            if (r < 0) continue;
            for (int j = 0; j < i; j++)
                if (first_of[j] == j && rq[j].n == rq[i].n && rq[j].k == rq[i].k && rq[j].call == rq[i].call) {
                    first_of[i] = (int16_t)j;
                    break;
                }
            if (first_of[i] >= 0) continue;
            first_of[i] = (int16_t)i;
            nq_e[r]++;
            tot++;
        }
        if (!tot) continue;
        off[0] = 0;
        for (int r = 0; r < m->nexp; r++) { off[r + 1] = off[r] + nq_e[r]; nq_e[r] = 0; }
        for (int i = 0; i < nr; i++) {
            if (first_of[i] != i) continue;
            int r = 0;
            while (m->exps[r] != rq[i].n) r++;
            qidx[off[r] + nq_e[r]++] = (int16_t)i;
        }
        /* chain.quote_parts: each part across every expiry's strikes, within what a march holds */
        int parts = (tot + m->nexp + LSV_QUOTE_MAX - 1) / LSV_QUOTE_MAX;
        for (int p = 0; p < parts; p++) {
            const lsv_quote *qp[LSV_SMILE_MAX];
            int qn[LSV_SMILE_MAX];
            static int16_t back[LSV_QUOTE_MAX];
            int nb = 0;
            for (int r = 0; r < m->nexp; r++) {
                qp[r] = &qbuf[nb];
                qn[r] = 0;
                for (int j = p; j < nq_e[r]; j += parts) {
                    const req_t *q = &rq[qidx[off[r] + j]];
                    lsv_make_quote(m->profile, q->k, q->call, &qbuf[nb]);
                    back[nb++] = qidx[off[r] + j];
                    qn[r]++;
                }
            }
            lsv_result res;
            int rc = lsv_run(m, sv, sm->T, sm, qp, qn, lam, pbuf, &res);
            if (marches) (*marches)++;
            if (rc) return rc;
            for (int i = 0; i < nb; i++) {
                rq[back[i]].v = pbuf[i] / 4294967296.0;
                rq[back[i]].st = (uint8_t)res.status;
            }
        }
        for (int i = 0; i < nr; i++)
            if (first_of[i] >= 0 && first_of[i] != i) { rq[i].v = rq[first_of[i]].v; rq[i].st = rq[first_of[i]].st; }
    }
    return 0;
}

/* ---- the stochastic part (calib.fit_heston on calib.EQUITY_BOX) ----------------------------------------------- */
typedef struct {
    const desk_t *d;
    double T[LSV_SMILE_MAX];
    int nT;
    int idx[LSV_SMILE_MAX], nidx;
    int nq;
    uint8_t qe[FIT_Q];           /* its expiry (an index of idx) */
    double pd[FIT_Q], vg[FIT_Q]; /* the desk's price there (forward units) and its vega (per unit of vol) */
    lsv_quote q[FIT_Q];          /* on the coarse grid, made once */
    double scale;
    int marches;
} fit_ctx;

static fit_ctx fc;

static int fit_resid(void *vc, const double *x, double *r) {
    fit_ctx *c = vc;
    lsv_sv p = {x[0], x[1], x[2], x[3], x[4]};
    lsv_march mr;
    if (lsv_fit_march(c->T, c->nT, &p, c->idx, c->nidx, FIT_STEPS, &mr)) return 1;
    int parts = (c->nq + c->nidx + LSV_QUOTE_MAX - 1) / LSV_QUOTE_MAX;
    for (int pt = 0; pt < parts; pt++) {
        const lsv_quote *qp[LSV_SMILE_MAX];
        int qn[LSV_SMILE_MAX];
        static int16_t back[LSV_QUOTE_MAX];
        int nb = 0;
        for (int e = 0; e < c->nidx; e++) {
            qp[e] = &qbuf[nb];
            qn[e] = 0;
            int j = 0;
            for (int i = 0; i < c->nq; i++) {
                if (c->qe[i] != e) continue;
                if (j++ % parts != pt) continue;
                qbuf[nb] = c->q[i];
                back[nb++] = (int16_t)i;
                qn[e]++;
            }
        }
        lsv_result res;
        int rc = lsv_run(&mr, &p, c->T, 0, qp, qn, 1.0 / c->scale, pbuf, &res);
        c->marches++;
        if (rc) return 1;
        for (int i = 0; i < nb; i++) {                        /* the vol difference to first order */
            int q = back[i];
            r[q] = (pbuf[i] / 4294967296.0 - c->pd[q]) / c->vg[q];
        }
    }
    return 0;
}

static int fit_in(const desk_t *d, const lsv_sv *start, const double *lo, const double *hi, lsv_fit_t *fit) {
    fit_ctx *c = &fc;
    memset(c, 0, sizeof *c);
    c->d = d;
    const surface_t *sf = &d->sf;
    c->nT = sf->n < LSV_SMILE_MAX ? sf->n : LSV_SMILE_MAX;
    for (int i = 0; i < c->nT; i++) c->T[i] = sf->s[i].T;
    for (int i = 0; i < c->nT; i++) if (c->T[i] * 365.0 >= FIT_DAYS) c->idx[c->nidx++] = i;
    if (!c->nidx) return -10;
    /* the surface's quotes of those expiries (chain.quotes_of: every row of the fit), the desk's vol at each */
    int total = 0;
    for (int i = 0; i < d->nrows; i++)
        for (int e = 0; e < c->nidx; e++) if (d->rows[i].expiry == sf->s[c->idx[e]].expiry) total++;
    int step = (total + FIT_Q - 1) / FIT_Q, seen = 0;
    if (step < 1) step = 1;
    for (int i = 0; i < d->nrows; i++) {
        const row_t *rw = &d->rows[i];
        for (int e = 0; e < c->nidx; e++) {
            const svi_t *s = &sf->s[c->idx[e]];
            if (rw->expiry != s->expiry) continue;
            if (seen++ % step) continue;
            if (c->nq >= FIT_Q) continue;
            double w = svi_w(s, m_log(rw->k));
            if (!(w > 0.0)) continue;
            double vg = black_vega_w(rw->k, w) * 2.0 * sqrt(w * s->T);
            if (!(vg > 1e-9)) continue;                                   /* no information there */
            int q = c->nq;
            c->qe[q] = (uint8_t)e;
            c->pd[q] = black(rw->k, w, rw->q->call);
            c->vg[q] = vg;
            lsv_make_quote(LSV_COARSE, m_log(rw->k), rw->q->call, &c->q[q]);
            c->nq++;
        }
    }
    c->scale = variance_scale(d);
    double x[5], scale[5];
    const double *st = start ? (const double[5]){start->kappa, start->theta, start->xi, start->rho, start->v0} : START;
    for (int j = 0; j < 5; j++) {
        double v = st[j];
        if (v < lo[j] + 1e-9) v = lo[j] + 1e-9;
        if (v > hi[j] - 1e-9) v = hi[j] - 1e-9;
        x[j] = v;
        scale[j] = hi[j] - lo[j];
    }
    lm_opts o = {8, 1e-4, 1e-4, 1e-3};
    lm_info info;
    if (lm_solve(fit_resid, 0, c, 5, c->nq, x, lo, hi, scale, &o, &info)) return -11;
    fit->sv = (lsv_sv){x[0], x[1], x[2], x[3], x[4]};
    fit->scale = c->scale;
    fit->rms = sqrt(2.0 * info.cost / c->nq);
    fit->nq = c->nq;
    fit->marches = c->marches;
    fit->iters = info.iters;
    static double r[FIT_Q];                                       /* the worst residual at the optimum */
    fit->worst = 0.0;
    if (!fit_resid(c, x, r))
        for (int i = 0; i < c->nq; i++) if (m_fabs(r[i]) > fit->worst) fit->worst = m_fabs(r[i]);
    return 0;
}

int lsv_model_fit(const desk_t *d, const lsv_sv *start, lsv_fit_t *fit) {
    memset(fit, 0, sizeof *fit);
    fit->fine_steps = FINE_STEPS;
    return fit_in(d, start, BOX_LO, BOX_HI, fit);
}

/* ---- the surface's quotes priced (EquityMarks.european) ------------------------------------------------------- */
static req_t rq[REQ_MAX];

int lsv_model_european(const desk_t *d, lsv_fit_t *fit) {
    static lsv_smiles sm;
    smiles_of(d, &sm);
    static int rows_of[REQ_MAX];
    for (;;) {
        int nr = 0;
        for (int i = 0; i < d->nrows && nr < REQ_MAX; i++) {
            const row_t *rw = &d->rows[i];
            if (!m_isfinite(rw->iv)) continue;                             /* the two-sided quotes */
            int n = surf_index(&d->sf, rw->expiry);
            if (n < 0 || n >= sm.n) continue;
            rq[nr] = (req_t){.k = m_log(rw->k), .v = 0.0, .n = (int16_t)n, .call = rw->q->call != 0};
            rows_of[nr++] = i;
        }
        int marches = 0;
        int r = price_reqs(&sm, &fit->sv, fit->fine_steps, rq, nr, 1.0, &marches);
        fit->marches += marches;
        if (r) return r;
        uint32_t st = 0;
        for (int i = 0; i < nr; i++) st |= rq[i].st;
        if (st & LSV_ST_SAT) {                                            /* unstable at these steps */
            if (2 * fit->fine_steps <= MAX_FINE_STEPS) { fit->fine_steps *= 2; continue; }
            if (!fit->narrowed) {
                fit->narrowed = 1;
                int steps = FINE_STEPS, mar = fit->marches;
                lsv_sv start = fit->sv;
                if (fit_in(d, &start, NARROW_LO, NARROW_HI, fit)) return -12;
                fit->narrowed = 1;
                fit->fine_steps = steps;
                fit->marches += mar;
                continue;
            }
        }
        fit->status = st;
        if (st & NO_MARK) return -13;           /* unstable at every step count, narrowed too: none of it is a price */
        double ss = 0.0;
        fit->eu_worst = 0.0; fit->eu_inside = 0; fit->eu_n = 0;
        for (int i = 0; i < nr; i++) {
            const row_t *rw = &d->rows[rows_of[i]];
            const svi_t *s = &d->sf.s[rq[i].n];
            double iv = iv_of(rq[i].v, rw->k, rw->T, rw->q->call);
            if (!m_isfinite(iv)) continue;
            double w = svi_w(s, rq[i].k), dv = sqrt((w > 0.0 ? w : 0.0) / rw->T);
            ss += (iv - dv) * (iv - dv);
            if (m_fabs(iv - dv) > fit->eu_worst) fit->eu_worst = m_fabs(iv - dv);
            double lo = rw->bid_e > 0.0 ? iv_of(rw->bid_e / rw->unit, rw->k, rw->T, rw->q->call) : 0.0;
            double hi = iv_of(rw->ask_e / rw->unit, rw->k, rw->T, rw->q->call);
            if (!m_isfinite(lo)) lo = 0.0;
            if (!m_isfinite(hi)) hi = 9.0;
            fit->eu_inside += lo - 1e-9 <= iv && iv <= hi + 1e-9;
            fit->eu_n++;
        }
        fit->eu_rms = fit->eu_n ? sqrt(ss / fit->eu_n) : M_NAN;
#ifdef LSV_DEBUG
        fprintf(stderr, "sv kappa %.4f theta %.4f xi %.4f rho %.4f v0 %.4f scale %g; fit rms %.4f; fine steps %d, "
                "status %#x, narrowed %d\n", fit->sv.kappa, fit->sv.theta, fit->sv.xi, fit->sv.rho, fit->sv.v0,
                fit->scale, fit->rms * 100, fit->fine_steps, st, fit->narrowed);
        for (int n = 0; n < d->sf.n; n++) {
            double s2 = 0.0, wv = 0.0, wk = 0.0; int c = 0;
            for (int i = 0; i < nr; i++) {
                if (rq[i].n != n) continue;
                const row_t *rw = &d->rows[rows_of[i]];
                double iv = iv_of(rq[i].v, rw->k, rw->T, rw->q->call);
                double w = svi_w(&d->sf.s[n], rq[i].k), dv = sqrt((w > 0.0 ? w : 0.0) / rw->T);
                if (!m_isfinite(iv)) { fprintf(stderr, "   T %.1f d k %+.3f: no implied vol (v %.3g)\n", rw->T * 365, rq[i].k, rq[i].v); continue; }
                s2 += (iv - dv) * (iv - dv); c++;
                if (m_fabs(iv - dv) > wv) { wv = m_fabs(iv - dv); wk = rq[i].k; }
            }
            if (c) fprintf(stderr, "  expiry %.1f d: %d quotes, rms %.3f, worst %.3f at k %+.3f (vol points)\n",
                           d->sf.s[n].T * 365, c, sqrt(s2 / c) * 100, wv * 100, wk);
        }
#endif
        return 0;
    }
}

/* ---- the legs (strategy._price_lsv, the board's way) ----------------------------------------------------------- */
static double premium_of(const desk_t *d, double T, double K, int call) {     /* the desk's early exercise */
#ifdef EUROPEAN_EXERCISE                             /* European options (bitcoin): none */
    (void)d; (void)T; (void)K; (void)call;
    return 0.0;
#else
    double F = carry_F(&d->cr, T), D = carry_D(&d->cr, T), sig = desk_iv(d, T, K);
    double p = desk_price(d, T, K, call) - D * F * black(K / F, sig * sig * T, call);
    return p > 0.0 ? p : 0.0;
#endif
}

/* a leg's request on a desk: the put above the forward priced as the call (P = C + K/F - 1, forward units) */
static req_t leg_req(const desk_t *d, int n, double T, double K, int call) {
    double k = m_log(K / carry_F(&d->cr, T));
    return (req_t){.k = k, .v = 0.0, .n = (int16_t)n, .call = call || k > 0.0};
}

static double usd_of(const desk_t *d, const req_t *q, double T, double K, int call) {
    if (!m_isfinite(q->v)) return M_NAN;
    double F = carry_F(&d->cr, T), v = q->v;
    if (!call && q->call) v += K / F - 1.0;
    return v * carry_D(&d->cr, T) * F;
}

/* EquityMarks.check: is the LSV's price a mark? */
static int is_mark(const desk_t *d, const req_t *q, double usd, double T, double K, int call) {
    if (!m_isfinite(usd) || (q->st & NO_MARK)) return 0;
    double S = d->cr.spot;
    double intrinsic = call ? (S - K > 0.0 ? S - K : 0.0) : (K - S > 0.0 ? K - S : 0.0);
    double hi = call ? S : K;
    if (!(intrinsic - 1e-6 * S <= usd && usd <= hi + 1e-6 * S)) return 0;
    double F = carry_F(&d->cr, T), D = carry_D(&d->cr, T);
    double iv = iv_of(usd / (D * F), K / F, T, call);
    return m_isfinite(iv) && m_fabs(iv - desk_iv(d, T, K)) <= LSV_CHECK_VOL;
}

int lsv_model_price(const desk_t *d, const desk_t *d1, lsv_fit_t *fit, lsv_leg_t *legs, int nlegs, double *atm_T,
                    double *atm_w) {
    static desk_t du, dd;
    static lsv_smiles sm0, sm1, smu, smd;
    static req_t r0[LEG_MAX + LSV_SMILE_MAX], r1[3 * LEG_MAX], ru[LEG_MAX], rd[LEG_MAX];
    static int ln[LEG_MAX];
    double S1 = d1->cr.spot;
    desk_moved(&du, d, S1 * (1.0 + DELTA_H));
    desk_moved(&dd, d, S1 * (1.0 - DELTA_H));
    smiles_of(d, &sm0); smiles_of(d1, &sm1); smiles_of(&du, &smu); smiles_of(&dd, &smd);
    int n0 = 0, n1 = 0, nu = 0, nd = 0;
    if (nlegs > LEG_MAX) nlegs = LEG_MAX;
    for (int i = 0; i < nlegs; i++) {
        lsv_leg_t *l = &legs[i];
        l->fair0 = l->fair1 = l->delta = l->above = M_NAN;
        int n = surf_index(&d->sf, l->expiry);
        ln[i] = n;
        if (n < 0 || n >= sm0.n) { r0[n0++] = (req_t){.k = 0.0, .v = 0.0, .n = -1}; r1[n1++] = r0[n0 - 1]; ru[nu++] = r0[n0 - 1];
                                   rd[nd++] = r0[n0 - 1]; if (l->window) { r1[n1++] = r0[n0 - 1]; r1[n1++] = r0[n0 - 1]; }
                                   continue; }
        r0[n0++] = leg_req(d, n, l->T, l->K, l->call);
        r1[n1++] = leg_req(d1, n, l->T, l->K, l->call);
        if (l->window) {
            r1[n1++] = leg_req(d1, n, l->T, l->K * (1.0 - PROB_H), 1);
            r1[n1++] = leg_req(d1, n, l->T, l->K * (1.0 + PROB_H), 1);
        }
        ru[nu++] = leg_req(&du, n, l->T, l->K, l->call);
        rd[nd++] = leg_req(&dd, n, l->T, l->K, l->call);
    }
    int atm0 = n0, natm = 0;
    for (int n = 0; n < sm0.n; n++)
        if (sm0.T[n] * 365.0 >= EVENT_FIRST_DAYS) { r0[n0++] = (req_t){.k = 0.0, .v = 0.0, .n = (int16_t)n, .call = 1}; natm++; }
    int marches = 0, r;
    if ((r = price_reqs(&sm0, &fit->sv, fit->fine_steps, r0, n0, 1.0, &marches))) return r;
    if ((r = price_reqs(&sm1, &fit->sv, fit->fine_steps, r1, n1, 1.0, &marches))) return r;
    if ((r = price_reqs(&smu, &fit->sv, fit->fine_steps, ru, nu, 1.0, &marches))) return r;
    if ((r = price_reqs(&smd, &fit->sv, fit->fine_steps, rd, nd, 1.0, &marches))) return r;
    fit->marches += marches;
    int j1 = 0;
    for (int i = 0; i < nlegs; i++) {
        lsv_leg_t *l = &legs[i];
        const req_t *a0 = &r0[i], *a1 = &r1[j1], *au = &ru[i], *ad = &rd[i];
        const req_t *lo = l->window ? &r1[j1 + 1] : 0, *hi = l->window ? &r1[j1 + 2] : 0;
        j1 += l->window ? 3 : 1;
        if (ln[i] < 0 || ln[i] >= sm0.n) continue;
        double u0 = usd_of(d, a0, l->T, l->K, l->call), u1 = usd_of(d1, a1, l->T, l->K, l->call);
        double uu = usd_of(&du, au, l->T, l->K, l->call), ud = usd_of(&dd, ad, l->T, l->K, l->call);
        if (m_isfinite(uu) && m_isfinite(ud) && !((au->st | ad->st) & NO_MARK)) l->delta = (uu - ud) / (2.0 * DELTA_H * S1);
        if (is_mark(d, a0, u0, l->T, l->K, l->call) && is_mark(d1, a1, u1, l->T, l->K, l->call)) {
            double prem = premium_of(d, l->T, l->K, l->call);              /* one premium for both (the PDE path's) */
            l->fair0 = u0 + prem;
            l->fair1 = u1 + prem;
        }
        if (l->window) {
            double pd = desk_above(d1, l->T, l->K, PROB_H), p = pd;
            if (m_isfinite(lo->v) && m_isfinite(hi->v)) {
                double F = carry_F(&d1->cr, l->T);
                double pl = -(hi->v - lo->v) * F / (2.0 * PROB_H * l->K);
                if (m_fabs(pl - pd) <= PROB_TOL) p = pl;
            }
            l->above = p;
        }
    }
    int na = 0;
    for (int k = 0; k < natm; k++) {
        const req_t *q = &r0[atm0 + k];
        if (!m_isfinite(q->v) || (q->st & NO_MARK)) continue;
        atm_T[na] = sm0.T[q->n];
        atm_w[na] = atm_variance(q->v);
        na++;
    }
    return na;
}

/* ---- the strategy's pricer (strategy._price_lsv) --------------------------------------------------------------- */
int st_price_lsv(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1) {
    (void)s;
    lsv_pricer *p = ctx;
    int w = 0;
    while (w < p->nwarm && strncmp(p->warm_sym[w], b->sym, 8)) w++;
    if (w == p->nwarm && p->nwarm < ST_SYMBOLS) { memcpy(p->warm_sym[w], b->sym, 8); p->warm_ok[w] = 0; p->nwarm++; }
    const lsv_sv *start = (w < p->nwarm && p->warm_ok[w]) ? &p->warm[w] : 0;
    int r = lsv_model_fit(d, start, &p->fit);
    if (!r) r = lsv_model_european(d, &p->fit);
    if (r) {
        if (w < p->nwarm) p->warm_ok[w] = 0;              /* the next cycle's fit from the start, not from this one */
        return r;
    }
    if (w < p->nwarm) { p->warm[w] = p->fit.sv; p->warm_ok[w] = 1; }
    static lsv_leg_t legs[LEG_MAX];
    for (int i = 0; i < b->nlegs; i++) {
        const leg_t *l = &b->legs[i];
        int win = 0;
        for (int k = 0; k < b->nwin; k++) win |= b->win[k] == l->expiry;
        legs[i] = (lsv_leg_t){l->T, l->K, l->call, win, l->expiry, 0, 0, 0, 0};
    }
    double aT[LSV_SMILE_MAX], aw[LSV_SMILE_MAX];
    int na = lsv_model_price(d, d1, &p->fit, legs, b->nlegs, aT, aw);
    if (na < 0) return na;
    b->nab = 0;
    for (int i = 0; i < b->nlegs; i++) {
        leg_t *l = &b->legs[i];
        if (m_isfinite(legs[i].delta)) l->delta = legs[i].delta;          /* the narrowing's, as the Python's */
        if (!m_isfinite(legs[i].fair0) || !m_isfinite(legs[i].fair1)) continue;
        l->fair0 = legs[i].fair0; l->fair1 = legs[i].fair1; l->source = 1;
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
    b->fit_rms = p->fit.eu_rms; b->fit_worst = p->fit.eu_worst; b->fit_inside = p->fit.eu_inside;
    b->fit_n = p->fit.eu_n; b->fit_solves = p->fit.marches;
    return 0;
}
