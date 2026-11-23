/* The desk surface (sw/lib/surface.h). */
#include "surface.h"
#include "black.h"
#include "lm.h"
#include "mlib.h"

#define VOL_FLOOR 0.002           /* the smallest half-spread a quote is weighted by (vol) */
#define NGRID 24                  /* points where the arbitrage conditions are checked */
#define PENALTY 30.0

void svi_eval(const svi_t *s, double k, double *w, double *w1, double *w2) {
    double y = k - s->m;
    double d = sqrt(y * y + s->sig * s->sig);
    *w = s->a + s->b * (s->rho * y + d);
    *w1 = s->b * (s->rho + y / d);
    *w2 = s->b * s->sig * s->sig / (d * d * d);
}

double svi_w(const svi_t *s, double k) {
    double y = k - s->m;
    return s->a + s->b * (s->rho * y + sqrt(y * y + s->sig * s->sig));
}

/* the fit of one expiry */
typedef struct {
    int n;                         /* quotes */
    double k[128], iv[128], s[128], ask_iv[128];
    int two[128];
    double T;
    double grid[NGRID];
    const svi_t *prev;             /* the expiry before (calendar), or none */
} fit_ctx;

static void unpack(const double *x, svi_t *s) { s->a = x[0]; s->b = x[1]; s->rho = x[2]; s->m = x[3]; s->sig = x[4]; }

static int resid(void *vc, const double *x, double *r) {
    fit_ctx *c = vc;
    svi_t s;
    unpack(x, &s);
    int m = 0;
    for (int i = 0; i < c->n; i++) {
        double w = svi_w(&s, c->k[i]);
        double iv = sqrt((w > 1e-12 ? w : 1e-12) / c->T);
        if (c->two[i]) r[m++] = (iv - c->iv[i]) / c->s[i];
        else r[m++] = iv > c->ask_iv[i] ? (iv - c->ask_iv[i]) / VOL_FLOOR : 0.0;
    }
    /* the arbitrage conditions on the grid: Durrleman's g >= 0, the calendar, a non-negative minimum, Lee's bound */
    for (int j = 0; j < NGRID; j++) {
        double w, w1, w2, k = c->grid[j];
        svi_eval(&s, k, &w, &w1, &w2);
        double g = 1.0;
        if (w > 1e-12) {
            double t = 1.0 - k * w1 / (2.0 * w);
            g = t * t - 0.25 * w1 * w1 * (1.0 / w + 0.25) + 0.5 * w2;
        }
        r[m++] = g < 0.0 ? -g * PENALTY : 0.0;
        double wp = c->prev ? svi_w(c->prev, k) : 0.0;
        r[m++] = (c->prev && w < wp) ? (wp - w) / (wp + 1e-6) * PENALTY : 0.0;
    }
    double wmin = s.a + s.b * s.sig * sqrt(1.0 - s.rho * s.rho);
    r[m++] = wmin < 0.0 ? -wmin / (c->T * 0.01) * PENALTY : 0.0;
    double lee = s.b * (1.0 + m_fabs(s.rho)) - 2.0;
    r[m++] = lee > 0.0 ? lee * PENALTY : 0.0;
    return 0;
}

static int nres(const fit_ctx *c) { return c->n + 2 * NGRID + 2; }

/* a, b by weighted linear least squares on the two-sided quotes' total variances, for given rho, m, sig */
static double quasi_explicit(const fit_ctx *c, double rho, double m, double sig, double *a, double *b) {
    double s11 = 0, s12 = 0, s22 = 0, t1 = 0, t2 = 0;
    for (int i = 0; i < c->n; i++) {
        if (!c->two[i]) continue;
        double y = c->k[i] - m, f = rho * y + sqrt(y * y + sig * sig);
        double w = c->iv[i] * c->iv[i] * c->T;
        double wt = 1.0 / (c->s[i] * c->s[i]);
        s11 += wt; s12 += wt * f; s22 += wt * f * f; t1 += wt * w; t2 += wt * w * f;
    }
    double det = s11 * s22 - s12 * s12;
    if (!(det > 0.0)) return M_INF;
    *b = (s11 * t2 - s12 * t1) / det;
    *a = (t1 - *b * s12) / s11;
    if (*b < 0.0) { *b = 0.0; *a = t1 / s11; }
    double cost = 0.0;
    svi_t s = {0};
    s.a = *a; s.b = *b; s.rho = rho; s.m = m; s.sig = sig;
    for (int i = 0; i < c->n; i++) {
        if (!c->two[i]) continue;
        double w = svi_w(&s, c->k[i]);
        double iv = sqrt((w > 1e-12 ? w : 1e-12) / c->T);
        double e = (iv - c->iv[i]) / c->s[i];
        cost += e * e;
    }
    return cost;
}

static fit_ctx ctx;

int surface_fit(surface_t *sf, const row_t *rows, int nrows, const int64_t *exps, int nexp) {
    sf->n = 0;
    for (int x = 0; x < nexp && sf->n < SEL_MAX; x++) {
        fit_ctx *c = &ctx;
        c->n = 0;
        double kmin = 1e9, kmax = -1e9, F = 0.0;
        int ntwo = 0;
        for (int i = 0; i < nrows && c->n < 128; i++) {
            const row_t *r = &rows[i];
            if (r->expiry != exps[x]) continue;
            c->T = r->T;
            F = r->F;
            double k = m_log(r->k);
            double ask_w = implied_w(r->ask_e / r->unit, r->k, r->q->call);
            double ask_iv = m_isfinite(ask_w) ? sqrt(ask_w / r->T) : M_NAN;
            if (m_isfinite(r->iv)) {
                double bid_w = r->bid_e > 0.0 ? implied_w(r->bid_e / r->unit, r->k, r->q->call) : M_NAN;
                double half = (m_isfinite(bid_w) && m_isfinite(ask_iv)) ? 0.5 * (ask_iv - sqrt(bid_w / r->T))
                                                                         : (m_isfinite(ask_iv) ? ask_iv - r->iv : 0.0);
                c->k[c->n] = k; c->iv[c->n] = r->iv; c->s[c->n] = half > VOL_FLOOR ? half : VOL_FLOOR;
                c->two[c->n] = 1; c->ask_iv[c->n] = ask_iv;
                c->n++; ntwo++;
            } else if (m_isfinite(ask_iv)) {
                c->k[c->n] = k; c->iv[c->n] = M_NAN; c->s[c->n] = VOL_FLOOR; c->two[c->n] = 0; c->ask_iv[c->n] = ask_iv;
                c->n++;
            } else {
                continue;
            }
            if (k < kmin) kmin = k;
            if (k > kmax) kmax = k;
        }
        if (ntwo < 3) continue;
        for (int j = 0; j < NGRID; j++) c->grid[j] = (kmin - 0.25) + (kmax - kmin + 0.5) * j / (NGRID - 1);
        c->prev = sf->n ? &sf->s[sf->n - 1] : 0;
        /* the start: the best of a small grid in (rho, m, sig), a and b by linear least squares */
        static const double rhos[] = {-0.7, -0.4, -0.1, 0.2, 0.5}, ms[] = {-0.3, -0.15, -0.05, 0.0, 0.05, 0.15, 0.3},
                            sigs[] = {0.03, 0.08, 0.2, 0.5, 1.0, 1.6};
        double best = M_INF, x0[5] = {0, 0, 0, 0, 0.1};
        for (unsigned i = 0; i < sizeof rhos / sizeof *rhos; i++)
            for (unsigned j = 0; j < sizeof ms / sizeof *ms; j++)
                for (unsigned l = 0; l < sizeof sigs / sizeof *sigs; l++) {
                    double a, b, cst = quasi_explicit(c, rhos[i], ms[j], sigs[l], &a, &b);
                    if (cst < best) { best = cst; x0[0] = a; x0[1] = b; x0[2] = rhos[i]; x0[3] = ms[j]; x0[4] = sigs[l]; }
                }
        double wscale = x0[0] + x0[1] * x0[4] > 1e-6 ? x0[0] + x0[1] * x0[4] : 1e-6;
        /* a: only the smile's minimum a + b sig sqrt(1 - rho^2) must be >= 0 (a penalty); a wide, flat-bottomed smile
           (sig near 1, nearly a parabola over the quotes) has a well below zero */
        double lo[5] = {-8.0, 0.0, -0.999, -1.0, 1e-3}, hi[5] = {4.0 * wscale + 1.0, 4.0, 0.999, 1.0, 2.0};
        double scale[5] = {wscale, wscale > 1e-3 ? wscale : 1e-3, 0.1, 0.05, 0.05};
        lm_opts o = {60, 1e-10, 1e-8, 1e-6};
        lm_info info;
        lm_solve(resid, 0, c, 5, nres(c), x0, lo, hi, scale, &o, &info);
        svi_t *s = &sf->s[sf->n];
        s->expiry = exps[x]; s->T = c->T; s->F = F;
        unpack(x0, s);
        double ss = 0.0;
        int inside = 0;
        for (int i = 0; i < c->n; i++) {
            if (!c->two[i]) continue;
            double w = svi_w(s, c->k[i]);
            double iv = sqrt((w > 1e-12 ? w : 1e-12) / c->T);
            ss += (iv - c->iv[i]) * (iv - c->iv[i]);
            if (m_fabs(iv - c->iv[i]) <= c->s[i]) inside++;
        }
        s->rms = sqrt(ss / ntwo);
        s->nq = ntwo;
        s->inside = inside;
        sf->n++;
    }
    return sf->n;
}

double surf_w(const surface_t *sf, int n, double k) { return svi_w(&sf->s[n], k); }

double surf_iv(const surface_t *sf, const carry_t *cr, double T, double K) {
    if (!sf->n) return M_NAN;
    double k = m_log(K / carry_F(cr, T)), w;
    const svi_t *s = sf->s;
    int n = sf->n;
    if (T <= s[0].T) w = svi_w(&s[0], k) * T / s[0].T;
    else if (T >= s[n - 1].T) w = svi_w(&s[n - 1], k) * T / s[n - 1].T;
    else {
        int i = 0;
        while (i + 1 < n && s[i + 1].T < T) i++;           /* np.searchsorted(Ts, T) - 1 */
        double a = (T - s[i].T) / (s[i + 1].T - s[i].T);
        w = (1 - a) * svi_w(&s[i], k) + a * svi_w(&s[i + 1], k);
    }
    return sqrt((w > 0.0 ? w : 0.0) / T);
}

void surf_shifted(surface_t *dst, const surface_t *src, double delta) {
    *dst = *src;
    for (int i = 0; i < dst->n; i++) { dst->s[i].m -= delta; dst->s[i].F *= m_exp(delta); }
}

int surf_index(const surface_t *sf, int64_t expiry) {
    for (int i = 0; i < sf->n; i++) if (sf->s[i].expiry == expiry) return i;
    return -1;
}
