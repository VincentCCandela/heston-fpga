/* Heston and Bates on the PDE engine for the strategy (sw/lib/model_pde.h). */
#include <string.h>
#include "market.h"
#include "model_pde.h"
#include "black.h"
#include "lm.h"
#include "strategy.h"
#include "mlib.h"
#include "tm.h"

static const double BOX_LO[8] = {0.05, 0.005, 0.05, -0.95, 0.01, 0.02, -0.4, 0.01};
static const double BOX_HI[8] = {30.0, 1.0, 5.5, 0.95, 3.0, 100.0, 0.4, 0.4};
static const double START[5] = {3.0, 0.25, 1.5, -0.1, 0.2};               /* calib.DEFAULT_START */
static const double SEEDS[3][3] = {{1.0, -0.08, 0.10}, {10.0, -0.02, 0.04}, {40.0, 0.0, 0.02}};   /* JUMP_SEEDS */
#define GREEK_H 0.1
#define PROB_H 0.01

/* ---- the calibration set (market.build_calib_set) ------------------------------------------------------------ */
typedef struct { int64_t e; double T, x; const row_t *r; } sel_t;

int pde_calib_set(const desk_t *d, double min_days, double max_days, double max_abs_x, calib_set_t *cs) {
    static sel_t sel[ROW_MAX];
    int ns = 0;
    for (int i = 0; i < d->nrows; i++) {
        const row_t *r = &d->rows[i];
        double tau = r->T;
        if (!(min_days / 365.0 <= tau && tau <= max_days / 365.0)) continue;
        double x = -m_log(r->k);
        if (m_fabs(x) > max_abs_x || r->mid < 3e-4 || !(r->iv > 0.0)) continue;
        double model = black(r->k, r->iv * r->iv * tau, r->q->call);
        if (m_fabs(model - r->mid) > (0.03 * r->mid > 2e-4 ? 0.03 * r->mid : 2e-4)) continue;
        sel[ns++] = (sel_t){r->expiry, tau, x, r};
    }
    /* the expiries, at most PDE_FIT_EXP of them evenly spread */
    int64_t ex[CHAIN_EXP_MAX];
    double exT[CHAIN_EXP_MAX];
    int ne = 0;
    for (int i = 0; i < ns; i++) {
        int j = 0;
        while (j < ne && ex[j] != sel[i].e) j++;
        if (j == ne) { ex[ne] = sel[i].e; exT[ne] = sel[i].T; ne++; }
    }
    for (int i = 1; i < ne; i++) {
        int64_t v = ex[i]; double vt = exT[i]; int j = i - 1;
        while (j >= 0 && ex[j] > v) { ex[j + 1] = ex[j]; exT[j + 1] = exT[j]; j--; }
        ex[j + 1] = v; exT[j + 1] = vt;
    }
    cs->nexp = 0;
    if (ne > PDE_FIT_EXP) {
        int last = -1;
        for (int w = 0; w < PDE_FIT_EXP; w++) {
            double v = (double)w * ((double)(ne - 1) / (double)(PDE_FIT_EXP - 1));
            if (w == PDE_FIT_EXP - 1) v = (double)(ne - 1);
            int idx = (int)m_rint(v);
            if (idx != last) { cs->exp[cs->nexp] = ex[idx]; cs->T[cs->nexp] = exT[idx]; cs->nexp++; last = idx; }
        }
    } else {
        for (int i = 0; i < ne; i++) { cs->exp[i] = ex[i]; cs->T[i] = exT[i]; }
        cs->nexp = ne;
    }
    /* per expiry, the quotes by x; thinned to the engine's table (market._thin) */
    static int idx[ROW_MAX];
    int cnt[PDE_FIT_EXP], nidx = 0;
    for (int k = 0; k < cs->nexp; k++) {
        int start = nidx;
        for (int i = 0; i < ns; i++) if (sel[i].e == cs->exp[k]) idx[nidx++] = i;
        for (int a = start + 1; a < nidx; a++) {        /* x ascending */
            int v = idx[a], b = a - 1;
            while (b >= start && sel[idx[b]].x > sel[v].x) { idx[b + 1] = idx[b]; b--; }
            idx[b + 1] = v;
        }
        cnt[k] = nidx - start;
    }
    int c = PDE_NQ_MAX, total = nidx;
    if (total > PDE_NQ_MAX) {
        for (;;) {
            int s = 0;
            for (int k = 0; k < cs->nexp; k++) s += cnt[k] < c ? cnt[k] : c;
            if (c <= 1 || s <= PDE_NQ_MAX) break;
            c--;
        }
    }
    cs->nq = 0;
    int base = 0;
    for (int k = 0; k < cs->nexp; k++) {
        int n = cnt[k];
        static int keep[ROW_MAX];                       /* static: the board's stack */
        int nk = 0;
        if (total <= PDE_NQ_MAX || n <= c) {
            for (int i = 0; i < n; i++) keep[nk++] = i;
        } else {
            /* the group in strikes ascending (x descending), np.unique(np.round(np.linspace(0, n - 1, c))), back */
            int last = -1;
            for (int w = 0; w < c; w++) {
                double v = c > 1 ? (double)w * ((double)(n - 1) / (double)(c - 1)) : 0.0;
                if (c > 1 && w == c - 1) v = (double)(n - 1);
                int j = (int)m_rint(v);
                if (j != last) { keep[nk++] = n - 1 - j; last = j; }
            }
            for (int a = 1; a < nk; a++) { int v = keep[a], b = a - 1; while (b >= 0 && keep[b] > v) { keep[b + 1] = keep[b]; b--; } keep[b + 1] = v; }
        }
        for (int i = 0; i < nk && cs->nq < PDE_NQ_MAX; i++) {
            const sel_t *s = &sel[idx[base + keep[i]]];
            const row_t *r = s->r;
            double scale = 1.0 / r->k, x = s->x, tau = s->T;
            double p = r->q->call ? r->mid * scale - m_exp(x) + 1.0 : r->mid * scale;
            double sd = r->iv * sqrt(tau), d1 = x / sd + 0.5 * sd;
            double vega = m_exp(x) * m_npdf(d1) * sqrt(tau);
            double bid = r->bid_e / r->unit, ask = r->ask_e / r->unit;
            double half = (r->bid_e > 0.0 && ask > bid && bid >= 0.0) ? 0.5 * (ask - bid) * scale / (vega > 1e-12 ? vega : 1e-12)
                                                                      : M_NAN;
            int q = cs->nq++;
            cs->x[q] = x; cs->p[q] = p; cs->vega[q] = vega; cs->iv[q] = r->iv; cs->spread_vol[q] = half; cs->ei[q] = k;
        }
        base += n;
    }
    return cs->nq;
}

/* ---- the fit -------------------------------------------------------------------------------------------------- */
typedef struct {
    pde_client *cl;
    const calib_set_t *cs;
    int npar;                    /* 5 Heston, 8 Bates */
    double w[PDE_NQ_MAX];
    double p[PDE_NQ_MAX], dp[PDE_NQ_MAX];
    double last_x[8]; int have_last;    /* the point the last good solve was at, its dp/dv0 in dp */
    int solves;
} fit_ctx;

static int solve_at(fit_ctx *c, const double *x) {
    pde_params q = {x[0], x[1], x[2], x[3], x[4], 0.0, 0.0, 0.1};
    if (c->npar == 8) { q.lam = x[5]; q.mu_j = x[6]; q.delta = x[7]; }
    c->solves++;
    if (pde_solve(c->cl, &q, c->p, c->dp)) return -1;
    for (int j = 0; j < c->npar; j++) c->last_x[j] = x[j];
    c->have_last = 1;
    return 0;
}

static int fit_resid(void *vc, const double *x, double *r) {
    fit_ctx *c = vc;
    if (solve_at(c, x)) return -1;
    for (int n = 0; n < c->cs->nq; n++) r[n] = (c->p[n] - c->cs->p[n]) * c->w[n];
    return 0;
}

/* the Jacobian: v0's column from the engine's second weight set, the others bumped (one solve each) */
static int fit_jac(void *vc, const double *x, const double *r, double *J) {
    fit_ctx *c = vc;
    int n = c->npar, m = c->cs->nq;
    int same = c->have_last;
    for (int j = 0; j < n && same; j++) same = c->last_x[j] == x[j];
    if (!same && solve_at(c, x)) return -1;
    static double dpv[PDE_NQ_MAX];
    for (int i = 0; i < m; i++) dpv[i] = c->dp[i];
    double xt[8];
    for (int j = 0; j < n; j++) xt[j] = x[j];
    for (int j = 0; j < n; j++) {
        if (j == 4) { for (int i = 0; i < m; i++) J[i * n + j] = dpv[i] * c->w[i]; continue; }
        double h = 1e-4 * (BOX_HI[j] - BOX_LO[j]);
        if (x[j] + h > BOX_HI[j]) h = -h;
        xt[j] = x[j] + h;
        if (solve_at(c, xt)) { xt[j] = x[j] - h; h = -h; if (solve_at(c, xt)) return -1; }
        for (int i = 0; i < m; i++) J[i * n + j] = ((c->p[i] - c->cs->p[i]) * c->w[i] - r[i]) / h;
        xt[j] = x[j];
    }
    return 0;
}

static fit_ctx fctx;

static double run_lm(fit_ctx *c, double *x, int iters, lm_info *info) {
    double scale[8];
    for (int j = 0; j < c->npar; j++) scale[j] = BOX_HI[j] - BOX_LO[j];
    lm_opts o = {iters, 1e-6, 1e-6, 1e-4};
    if (lm_solve(fit_resid, fit_jac, c, c->npar, c->cs->nq, x, BOX_LO, BOX_HI, scale, &o, info)) return M_INF;
    return info->cost;
}

int pde_model_fit(pde_client *cl, const desk_t *d, int model, const double *start, pde_fit_t *fit) {
    calib_set_t *cs = &fit->cs;
    double xlim = 0.74 * pde_x_limit(cl) / 0.75;
    if (pde_calib_set(d, PDE_DAYS_LO, PDE_DAYS_HI, xlim < 1.0 ? xlim : 1.0, cs) < 8) return -1;
    fit_ctx *c = &fctx;
    c->cl = cl; c->cs = cs; c->npar = model == MODEL_BATES ? 8 : 5; c->have_last = 0; c->solves = 0;
    for (int n = 0; n < cs->nq; n++) c->w[n] = 1.0 / (cs->vega[n] > 1e-6 ? cs->vega[n] : 1e-6);
    int r = pde_load_chain(cl, cs->T, cs->nexp, cs->x, cs->ei, cs->nq, model == MODEL_BATES ? BOX_HI[5] : 0.0);
    if (r) return r;
    double x[8];
    lm_info info;
    fit->model = model;
    fit->iters = 0;
    if (model == MODEL_HESTON) {
        for (int j = 0; j < 5; j++) x[j] = start ? start[j] : START[j];
        if (!m_isfinite(run_lm(c, x, 15, &info))) return -2;
        fit->iters += info.iters;
    } else {
        /* from Heston's optimum (start) with each jump seed a few steps, then the best on to the end */
        double best[8], bc = M_INF;
        for (int s = 0; s < 3; s++) {
            for (int j = 0; j < 5; j++) x[j] = start ? start[j] : START[j];
            x[5] = SEEDS[s][0]; x[6] = SEEDS[s][1]; x[7] = SEEDS[s][2];
            double cost = run_lm(c, x, 3, &info);
            fit->iters += info.iters;
            if (cost < bc) { bc = cost; for (int j = 0; j < 8; j++) best[j] = x[j]; }
        }
        if (!m_isfinite(bc)) return -2;
        for (int j = 0; j < 8; j++) x[j] = best[j];
        run_lm(c, x, 12, &info);
        fit->iters += info.iters;
    }
    for (int j = 0; j < 8; j++) fit->par[j] = j < c->npar ? x[j] : 0.0;
    if (model == MODEL_HESTON) { fit->par[5] = 0.0; fit->par[6] = 0.0; fit->par[7] = 0.1; }
    /* the residuals at the optimum */
    static double rr[PDE_NQ_MAX];
    fit_resid(c, x, rr);
    double ss = 0.0, mx = 0.0;
    int inside = 0;
    for (int n = 0; n < cs->nq; n++) {
        ss += rr[n] * rr[n];
        if (m_fabs(rr[n]) > mx) mx = m_fabs(rr[n]);
        if (m_isfinite(cs->spread_vol[n]) && m_fabs(rr[n]) <= cs->spread_vol[n]) inside++;
    }
    fit->rms_vol = sqrt(ss / cs->nq);
    fit->max_vol = mx;
    fit->inside = inside;
    fit->nq = cs->nq;
    fit->solves = c->solves;
    fit->at_bound = 0;
    for (int j = 0; j < c->npar; j++)
        if (x[j] <= BOX_LO[j] + 1e-9 * (BOX_HI[j] - BOX_LO[j]) || x[j] >= BOX_HI[j] - 1e-9 * (BOX_HI[j] - BOX_LO[j]))
            fit->at_bound |= 1 << j;
    return 0;
}

/* ---- pricing (pricing.price_rows: a point per (expiry, x) and one either side for the delta) -------------------- */
#define CHUNK 32                  /* legs priced together (the tables below are for one chunk) */
#define PT_MAX (CHUNK * 4 * 3 + PDE_FIT_EXP * 3)
typedef struct { int k; double x; } pt_t;
static pt_t pts[PT_MAX];
static double ptp[PT_MAX];
static int npts;

static int point(int k, double x) {
    for (int i = 0; i < npts; i++) if (pts[i].k == k && pts[i].x == x) return i;
    if (npts == PT_MAX) return -1;
    pts[npts] = (pt_t){k, x};
    return npts++;
}

typedef struct {
    int k; double x, h, F, K; int call;
    int n, nm, np;                /* its points */
} req_t;

static int add_req(req_t *rq, int k, double F, double K, int call, double iv, double tau) {
    rq->k = k; rq->F = F; rq->K = K; rq->call = call;
    rq->x = m_log(F / K);
    double h = GREEK_H * (iv > 0.05 ? iv : 0.05) * sqrt(tau);
    rq->h = h < 1e-3 ? 1e-3 : h > 0.05 ? 0.05 : h;
    rq->n = point(k, rq->x);
    rq->nm = point(k, rq->x - rq->h);
    rq->np = point(k, rq->x + rq->h);
    return rq->n >= 0 && rq->nm >= 0 && rq->np >= 0;
}

/* the model's price (USD, undiscounted: model * F) and forward delta of a request */
static void req_value(const req_t *rq, double *usd, double *delta) {
    double unit = rq->K / rq->F, parity = rq->call ? m_exp(rq->x) - 1.0 : 0.0;
    *usd = (ptp[rq->n] + parity) * unit * rq->F;
    double d1 = (ptp[rq->np] - ptp[rq->nm]) / (2.0 * rq->h);
    *delta = unit * d1 + (rq->call ? 1.0 : 0.0);
}

static req_t reqs[4 * CHUNK + PDE_FIT_EXP];
static int fit_exp_of(const pde_fit_t *fit, int64_t e) {
    for (int k = 0; k < fit->cs.nexp; k++) if (fit->cs.exp[k] == e) return k;
    return -1;
}

static int price_chunk(pde_client *cl, const desk_t *d, const pde_fit_t *fit, double x, pde_leg_t *legs, int nlegs,
                       int with_atm, double *atm_T, double *atm_w);

/* the legs in chunks of CHUNK (the at-the-money calls with the first) */
int pde_model_price(pde_client *cl, const desk_t *d, const pde_fit_t *fit, double x, pde_leg_t *legs, int nlegs,
                    double *atm_T, double *atm_w) {
    int natm = 0;
    for (int s = 0; s < nlegs || s == 0; s += CHUNK) {
        int n = nlegs - s < CHUNK ? nlegs - s : CHUNK;
        int r = price_chunk(cl, d, fit, x, legs + s, n > 0 ? n : 0, s == 0, atm_T, atm_w);
        if (r < 0) return r;
        if (s == 0) natm = r;
        if (nlegs <= 0) break;
    }
    return natm;
}

static int price_chunk(pde_client *cl, const desk_t *d, const pde_fit_t *fit, double x, pde_leg_t *legs, int nlegs,
                       int with_atm, double *atm_T, double *atm_w) {
    npts = 0;
    double lim = 0.74 * pde_x_limit(cl) / 0.75;
    double max_abs_x = lim < 1.0 ? lim : 1.0;
    int nr = 0;
    static int base[CHUNK];
    for (int i = 0; i < nlegs && i < CHUNK; i++) {
        pde_leg_t *l = &legs[i];
        l->fair0 = l->fair1 = l->delta = l->above = M_NAN;
        base[i] = -1;
        int k = fit_exp_of(fit, l->expiry);
        if (k < 0) continue;
        double F = carry_F(&d->cr, l->T);
        double Ks[4] = {l->K, l->K / x, l->K * (1.0 - PROB_H) / x, l->K * (1.0 + PROB_H) / x};
        int calls[4] = {l->call, l->call, 1, 1};
        int nk = l->window ? 4 : 2, ok = 1;
        for (int j = 0; j < nk; j++) if (m_fabs(m_log(F / Ks[j])) > max_abs_x) ok = 0;
        if (!ok) continue;
        base[i] = nr;
        for (int j = 0; j < nk; j++) {
            double iv = desk_iv(d, l->T, Ks[j]);
            if (!add_req(&reqs[nr++], k, F, Ks[j], calls[j], iv > 0.05 ? iv : 0.05, l->T)) return -3;
        }
    }
    int atm0 = nr, natm = 0;
    for (int k = 0; k < fit->cs.nexp && with_atm; k++) {
        double T = fit->cs.T[k], F = carry_F(&d->cr, T);
        double iv = desk_iv(d, T, F);
        if (!add_req(&reqs[nr++], k, F, F, 1, iv > 0.05 ? iv : 0.05, T)) return -3;
        natm++;
    }
    /* the points, sorted by (expiry, x), in batches of the engine's table */
    for (int i = 1; i < npts; i++) {
        pt_t v = pts[i]; int j = i - 1;
        while (j >= 0 && (pts[j].k > v.k || (pts[j].k == v.k && pts[j].x > v.x))) { pts[j + 1] = pts[j]; j--; }
        pts[j + 1] = v;
    }
    for (int i = 0; i < nr; i++) {                      /* the requests' points again, after the sort */
        reqs[i].n = point(reqs[i].k, reqs[i].x);
        reqs[i].nm = point(reqs[i].k, reqs[i].x - reqs[i].h);
        reqs[i].np = point(reqs[i].k, reqs[i].x + reqs[i].h);
    }
    pde_params q = {fit->par[0], fit->par[1], fit->par[2], fit->par[3], fit->par[4], fit->par[5], fit->par[6],
                    fit->par[7]};
    double lam_max = fit->model == MODEL_BATES ? BOX_HI[5] : 0.0;
    static double xs[PDE_NQ_MAX], pp[PDE_NQ_MAX], dd[PDE_NQ_MAX];
    static int ks[PDE_NQ_MAX];
    for (int s = 0; s < npts; s += PDE_NQ_MAX) {
        int n = npts - s < PDE_NQ_MAX ? npts - s : PDE_NQ_MAX;
        for (int i = 0; i < n; i++) { xs[i] = pts[s + i].x; ks[i] = pts[s + i].k; }
        int r = pde_load_chain(cl, fit->cs.T, fit->cs.nexp, xs, ks, n, lam_max);
        if (!r) r = pde_solve(cl, &q, pp, dd);
        if (r) return r;
        for (int i = 0; i < n; i++) ptp[s + i] = pp[i];
    }
    /* the legs: the engine's European price, plus the desk's early-exercise premium */
    for (int i = 0; i < nlegs && i < CHUNK; i++) {
        pde_leg_t *l = &legs[i];
        if (base[i] < 0) continue;
        double F = carry_F(&d->cr, l->T), D = carry_D(&d->cr, l->T);
#ifdef EUROPEAN_EXERCISE
        double prem = 0.0;                          /* European options (bitcoin): no early exercise to add */
#else
        double sig = desk_iv(d, l->T, l->K);
        double prem = desk_price(d, l->T, l->K, l->call) - D * F * black(l->K / F, sig * sig * l->T, l->call);
        if (prem < 0.0) prem = 0.0;
#endif
        double u0, d0, u1, d1;
        req_value(&reqs[base[i]], &u0, &d0);
        req_value(&reqs[base[i] + 1], &u1, &d1);
        l->fair0 = D * u0 + prem;
        l->fair1 = x * D * u1 + prem;
        l->delta = D * F / d->cr.spot * d1;
        if (l->window) {
            double udn, ddn, uup, dup;
            req_value(&reqs[base[i] + 2], &udn, &ddn);
            req_value(&reqs[base[i] + 3], &uup, &dup);
            l->above = -(uup - udn) / (2.0 * PROB_H * l->K / x);
        }
    }
    for (int k = 0; k < natm; k++) {
        double usd, dl;
        req_value(&reqs[atm0 + k], &usd, &dl);
        atm_T[k] = fit->cs.T[k];
        atm_w[k] = atm_variance(usd / reqs[atm0 + k].F);
    }
    return natm;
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
