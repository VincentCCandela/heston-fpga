/* The desk surface (sw/lib/surface.h). */
#include "surface.h"
#include "black.h"
#include "lm.h"
#include "mlib.h"

#define VOL_FLOOR 0.002           /* the smallest half-spread a quote is weighted by (vol) */
#define ASK_VOL 0.01              /* a smile over a quote with an ask alone: this much vol counts one */
#define FIT_MAX 96                /* an expiry's quotes at most: european_rows keeps 45 two-sided, 6 asks, the held */
#define NGRID 32                  /* points where the arbitrage conditions are checked, and the wings' targets */
#define NFAR 4                    /* ... of them on either side past the smile's own range, to K_FAR */
#define K_FAR 1.5
#define PENALTY 30.0
#define CAL_VOL 0.002             /* a smile across its neighbour: this much vol counts one */
#define WING_REL 0.3              /* the wings' weight (a fraction of the vol) */
#define WING_SPAN 0.5             /* ... the smile's distance from the backbone fades over this many standard deviations */
#define WING_OFF 0.5              /* ... and at most this much (ln of the total variance) */
#define BACK_VOL 0.02             /* the backbone's weight (vol) */
#define SIG_MIN 0.2               /* a smile's sig at least this many standard deviations: no kink */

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

/* the fit of one expiry, in x = (w0, ln c, rho, m, ln sig):  w(k) = w0 + c (rho y + sqrt(1 + y^2) - sqrt(1 - rho^2)),
   y = (k - m) / sig.  Raw SVI with b = c / sig and a = w0 - c sqrt(1 - rho^2): its own a and b sig cancel where a
   smile is wide, and the solver loses its way there; w0 >= 0 is its minimum.  A step takes at most two e-folds off c:
   at c = 0 nothing depends on rho, m and sig any more. */
typedef struct {
    int n;                         /* quotes */
    double k[FIT_MAX], iv[FIT_MAX], s[FIT_MAX];   /* iv: the mid's, or the ask's */
    int two[FIT_MAX];
    double T, sd, qmin, qmax;      /* the at-the-money standard deviation; the quotes' range */
    double grid[NGRID], wing[NGRID]; /* past the quotes, the vol the smile is to go by (0: none) */
    double wwing;                  /* ... its weight */
    const svi_t *prev, *next;      /* the expiry before and the one after that bind it (calendar), or none */
    double pen;                    /* ... how hard */
    double lo, hi;                 /* ... and the neighbours' quotes' range: inside its own quotes a smile gives way to
                                      a neighbour's guess only in the last passes */
    int hard;
    double lnc;                    /* the last accepted point's */
} fit_ctx;

static double vol_of(double w, double T) { return sqrt((w > 1e-12 ? w : 1e-12) / T); }

static void unpack(const double *x, svi_t *s) {
    double c = m_exp(x[1]);
    s->rho = x[2]; s->m = x[3]; s->sig = m_exp(x[4]);
    s->b = c / s->sig;
    s->a = x[0] - c * sqrt(1.0 - x[2] * x[2]);
}

static void pack(const svi_t *s, double *x) {
    double c = s->b * s->sig;
    x[1] = m_log(c); x[2] = s->rho; x[3] = s->m; x[4] = m_log(s->sig);
    x[0] = s->a + c * sqrt(1.0 - s->rho * s->rho);
}

/* a distance, in proportion only past one (soft l1): quotes that contradict one another do not bend the smile */
static double soft(double e, double *de) {
    double q = sqrt(1.0 + e * e), f = sqrt(2.0 / (1.0 + q));
    *de = 1.0 / (q * f);
    return e * f;
}

/* residual m: its value, or its row of the Jacobian, c times d */
static void put(double *r, double *J, int m, double v, double c, const double *d) {
    if (!J) r[m] = v;
    else for (int j = 0; j < 5; j++) J[5 * m + j] = c * d[j];
}

static int binds(const fit_ctx *c, double k) {
    return c->hard || k < c->qmin || k > c->qmax || (c->lo <= k && k <= c->hi);
}

/* the residuals at x, or (J not null) their Jacobian */
static void eval(const fit_ctx *c, const double *x, double *r, double *J) {
    double cc = m_exp(x[1]), rho = x[2], sig = m_exp(x[4]), sq = sqrt(1.0 - rho * rho);
    int m = 0;
    for (int i = 0; i < c->n + NGRID; i++) {
        double k = i < c->n ? c->k[i] : c->grid[i - c->n];
        double y = (k - x[3]) / sig, h = sqrt(1.0 + y * y), s = rho + y / h;
        double f = rho * y + h - sq, w = x[0] + cc * f;
        if (w < 1e-12) w = 1e-12;
        double v = sqrt(w / c->T), dv = 0.5 / (v * c->T), de;
        double d[5] = {1.0, cc * f, cc * (y + rho / sq), -cc * s / sig, -cc * s * y};
        if (i < c->n) {
            double e = (v - c->iv[i]) / c->s[i];
            if (!c->two[i] && e < 0.0) e = 0.0;
            double q = soft(e, &de);
            put(r, J, m++, q, e != 0.0 ? de * dv / c->s[i] : 0.0, d);
            continue;
        }
        /* on the grid: Durrleman's g >= 0, the calendar, the wings' targets */
        int j = i - c->n;
        double h3 = h * h * h, w1 = cc * s / sig, w2 = cc / (sig * sig * h3);
        double t = 1.0 - k * w1 / (2.0 * w), g = t * t - 0.25 * w1 * w1 * (1.0 / w + 0.25) + 0.5 * w2;
        if (J) {
            double gw = t * k * w1 / (w * w) + 0.25 * w1 * w1 / (w * w), g1 = -t * k / w - 0.5 * w1 * (1.0 / w + 0.25);
            double z = 3.0 * w2 * y / (h * h);
            double dg[5] = {gw, gw * d[1] + g1 * w1 + 0.5 * w2, gw * d[2] + g1 * cc / sig,
                            gw * d[3] - g1 * w2 + 0.5 * z / sig, gw * d[4] - g1 * (w2 * sig * y + w1) + 0.5 * (z * y - 2.0 * w2)};
            put(0, J, m, 0.0, g < 0.0 ? -PENALTY : 0.0, dg);
        } else r[m] = g < 0.0 ? -g * PENALTY : 0.0;
        m++;
        double e = 0.0, up = -1.0;
        if (binds(c, k)) {
            if (c->prev) e = vol_of(svi_w(c->prev, k), c->T) - v;
            if (c->next) { e = v - vol_of(svi_w(c->next, k), c->T); up = 1.0; }
        }
        double on = e > 0.0 ? c->pen / CAL_VOL : 0.0;
        put(r, J, m++, e * on, up * dv * on, d);
        double q = c->wing[j] > 0.0 ? c->wwing / c->wing[j] : 0.0;
        put(r, J, m++, (v - c->wing[j]) * q, dv * q, d);
    }
    /* Lee's bound */
    double lee = cc * (1.0 + m_fabs(rho)) / sig - 2.0, on = lee > 0.0 ? PENALTY : 0.0;
    double d[5] = {0.0, lee + 2.0, (rho < 0.0 ? -cc : cc) / sig, 0.0, -(lee + 2.0)};
    put(r, J, m, lee * on, on, d);
}

static int resid(void *vc, const double *x, double *r) {
    const fit_ctx *c = vc;
    if (x[1] < c->lnc - 2.0) return 1;
    eval(c, x, r, 0);
    return 0;
}

static int jacob(void *vc, const double *x, const double *r, double *J) {
    fit_ctx *c = vc;
    (void)r;
    c->lnc = x[1];
    eval(c, x, 0, J);
    return 0;
}

/* c, w0 by weighted linear least squares on the two-sided quotes' total variances, for given rho, m, sig; the fit's
   cost there */
static double quasi_explicit(const fit_ctx *c, const double *g, double *x) {
    double s11 = 0, s12 = 0, s22 = 0, t1 = 0, t2 = 0, sq = sqrt(1.0 - g[0] * g[0]), de;
    for (int i = 0; i < c->n; i++) {
        if (!c->two[i]) continue;
        double y = (c->k[i] - g[1]) / g[2], f = g[0] * y + sqrt(1.0 + y * y) - sq;
        double w = c->iv[i] * c->iv[i] * c->T, wt = 1.0 / (c->s[i] * c->s[i] * w);
        s11 += wt; s12 += wt * f; s22 += wt * f * f; t1 += wt * w; t2 += wt * w * f;
    }
    double det = s11 * s22 - s12 * s12, b, a;
    if (!(det > 0.0)) return M_INF;
    b = (s11 * t2 - s12 * t1) / det;
    if (b < 0.0) b = 0.0;
    a = (t1 - b * s12) / s11;
    if (a < 0.0) { a = 0.0; b = t2 / s22; }
    double cost = 0.0;
    for (int i = 0; i < c->n; i++) {
        double y = (c->k[i] - g[1]) / g[2], w = a + b * (g[0] * y + sqrt(1.0 + y * y) - sq);
        double e = (vol_of(w, c->T) - c->iv[i]) / c->s[i];
        if (!c->two[i] && e < 0.0) continue;
        e = soft(e, &de);
        cost += e * e;
    }
    x[0] = a; x[1] = m_log(b > 1e-6 ? b : 1e-6); x[2] = g[0]; x[3] = g[1]; x[4] = m_log(g[2]);
    return cost;
}

static fit_ctx ctx;

/* one expiry's quotes, and its grid: past its quotes to 6 standard deviations, and thinly on to K_FAR, where a later
   expiry's smile meets it; its two-sided quotes */
static int gather(fit_ctx *c, const row_t *rows, int nrows, int64_t e, double *F) {
    c->n = 0;
    double kmin = 1e9, kmax = -1e9, k0 = 1e9, atm = 0.0;
    int ntwo = 0;
    for (int i = 0; i < nrows && c->n < FIT_MAX; i++) {
        const row_t *r = &rows[i];
        if (r->expiry != e) continue;
        c->T = r->T;
        *F = r->F;
        double k = m_log(r->k), ask = r->ask_e / r->unit;
        if (m_isfinite(r->iv) && r->iv > 1e-4) {
            /* half the spread, in vol by the vega at the mid */
            double w = r->iv * r->iv * r->T, vg = black_vega_w(r->k, w) * 2.0 * sqrt(w * r->T);
            double half = (r->bid_e > 0.0 ? 0.5 : 1.0) * (ask - r->bid_e / r->unit) / (vg > 1e-9 ? vg : 1e-9);
            if (half > 1.0) half = 1.0;
            c->k[c->n] = k; c->iv[c->n] = r->iv; c->s[c->n] = half > VOL_FLOOR ? half : VOL_FLOOR;
            c->two[c->n++] = 1;
            ntwo++;
            if (m_fabs(k) < k0) { k0 = m_fabs(k); atm = r->iv; }
            if (k < kmin) kmin = k;
            if (k > kmax) kmax = k;
        } else {
            double ask_w = implied_w(ask, r->k, r->q->call);
            if (!m_isfinite(ask_w)) continue;
            c->k[c->n] = k; c->iv[c->n] = sqrt(ask_w / r->T); c->s[c->n] = ASK_VOL;
            c->two[c->n++] = 0;
        }
    }
    c->qmin = kmin; c->qmax = kmax;
    c->sd = atm * sqrt(c->T);
    if (!(c->sd > 1e-4)) c->sd = 1e-4;
    double R = 6.0 * c->sd;
    if (R > K_FAR) R = K_FAR;
    if (kmin > -R) kmin = -R;
    if (kmax < R) kmax = R;
    int far = R < 0.9 * K_FAR ? NFAR : 0, in = NGRID - 2 * far;
    for (int j = 0; j < NGRID; j++) {
        c->wing[j] = 0.0;
        if (j < in) {                                   /* closer together in the middle */
            double u = 2.0 * j / (in - 1) - 1.0;
            u = 0.5 * u * (1.0 + u * u);
            c->grid[j] = u < 0.0 ? -u * kmin : u * kmax;
            continue;
        }
        int q = j - in, up = q >= far;                  /* 1 .. far: from the range's end to K_FAR, in ratio */
        if (up) q -= far;
        double e = up ? kmax : -kmin, t = e < K_FAR ? e * m_exp(m_log(K_FAR / e) * (q + 1) / far) : e;
        c->grid[j] = up ? t : -t;
    }
    return ntwo;
}

static double solve(fit_ctx *c, svi_t *s, double *x0, int iters) {
    double lo[5] = {1e-9, -16.0, -0.995, -1.0, m_log(SIG_MIN * c->sd)}, hi[5] = {8.0, 2.0, 0.995, 1.0, 1.0986};
    double scale[5] = {c->sd * c->sd, 0.3, 0.1, c->sd, 0.3};
    lm_opts o = {iters, 1e-6, 1e-6, 1e-6};
    lm_info info;
    info.cost = M_INF;
    c->lnc = x0[1] < hi[1] ? x0[1] : hi[1];
    lm_solve(resid, jacob, c, 5, c->n + 3 * NGRID + 1, x0, lo, hi, scale, &o, &info);
    unpack(x0, s);
    double ss = 0.0;
    int inside = 0, ntwo = 0;
    for (int i = 0; i < c->n; i++) {
        if (!c->two[i]) continue;
        double iv = vol_of(svi_w(s, c->k[i]), c->T);
        ss += (iv - c->iv[i]) * (iv - c->iv[i]);
        if (m_fabs(iv - c->iv[i]) <= c->s[i]) inside++;
        ntwo++;
    }
    s->rms = sqrt(ss / ntwo);
    s->nq = ntwo;
    s->inside = inside;
    return info.cost;
}

/* ---- the backbone: one SSVI surface (Gatheral-Jacquier: no arbitrage by construction) through all the expiries --- */
typedef struct {
    const row_t *rows;
    int nrows, step;               /* one quote in step */
    const surface_t *sf;
    double th[SEL_MAX], ph[SEL_MAX];
} back_ctx;
static back_ctx back;

static void back_phi(back_ctx *b, const double *p) {
    for (int i = 0; i < b->sf->n; i++)
        b->ph[i] = p[1] / (m_exp(p[2] * m_log(b->th[i])) * m_exp((1.0 - p[2]) * m_log(1.0 + b->th[i])));
}

static double back_w(const back_ctx *b, int i, const double *p, double k) {
    double z = b->ph[i] * k;
    return 0.5 * b->th[i] * (1.0 + p[0] * z + sqrt((z + p[0]) * (z + p[0]) + 1.0 - p[0] * p[0]));
}

static int back_resid(void *vc, const double *p, double *r) {
    back_ctx *b = vc;
    back_phi(b, p);
    int m = 0, n = 0, seen = 0;
    double de;
    for (int i = 0; i < b->nrows; i++) {
        const row_t *q = &b->rows[i];
        if (!m_isfinite(q->iv)) continue;
        while (n < b->sf->n && b->sf->s[n].expiry != q->expiry) n++;          /* the rows go by expiry */
        if (n == b->sf->n) { n = surf_index(b->sf, q->expiry); if (n < 0) { n = 0; continue; } }
        if (seen++ % b->step) continue;
        r[m++] = soft((vol_of(back_w(b, n, p, m_log(q->k)), q->T) - q->iv) / BACK_VOL, &de);
    }
    return 0;
}

/* how far a smile lies outside its neighbours (a fraction of w) on its grid */
static int crosses(const fit_ctx *c, const svi_t *s) {
    for (int j = 0; j < NGRID; j++) {
        double k = c->grid[j], w = svi_w(s, k);
        if (!binds(c, k)) continue;
        if (c->prev && w < 0.9995 * svi_w(c->prev, k)) return 1;
        if (c->next && w > 1.0005 * svi_w(c->next, k)) return 1;
    }
    return 0;
}

int surface_fit(surface_t *sf, const row_t *rows, int nrows, const int64_t *exps, int nexp) {
    fit_ctx *c = &ctx;
    sf->n = 0;
    c->prev = c->next = 0;
    c->pen = c->wwing = 0.0;
    /* 1. each expiry on its own quotes */
    for (int x = 0; x < nexp && sf->n < SEL_MAX; x++) {
        double F = 0.0;
        if (gather(c, rows, nrows, exps[x], &F) < 3) continue;
        /* the start: the best of a small grid in (rho, m, sig), c and w0 by linear least squares */
        static const double rhos[] = {-0.7, -0.4, -0.1, 0.2, 0.5}, ms[] = {-3.0, -1.2, -0.4, 0.0, 0.4, 1.2, 3.0},
                            sigs[] = {0.3, 0.8, 2.0, 5.0, 12.0};
        double best = M_INF, x0[5] = {1e-3, 1e-3, 0, 0, 0}, xt[5];
        for (unsigned i = 0; i < sizeof rhos / sizeof *rhos; i++)
            for (unsigned j = 0; j < sizeof ms / sizeof *ms; j++)
                for (unsigned l = 0; l < sizeof sigs / sizeof *sigs; l++) {
                    double g[3] = {rhos[i], ms[j] * c->sd, sigs[l] * c->sd}, cst = quasi_explicit(c, g, xt);
                    if (cst < best) { best = cst; for (int q = 0; q < 5; q++) x0[q] = xt[q]; }
                }
        svi_t *s = &sf->s[sf->n];
        s->expiry = exps[x]; s->T = c->T; s->F = F;
        solve(c, s, x0, 60);
        sf->n++;
    }
    if (sf->n < 2) return sf->n;
    /* 2. the backbone: its at-the-money variances the smiles', its shape the quotes' */
    double p[3] = {-0.2, 1.0, 0.4}, lo[3] = {-0.95, 0.05, 0.0}, hi[3] = {0.95, 4.0, 0.5}, scale[3] = {0.1, 0.1, 0.1};
    static double off[SEL_MAX][2], rng[SEL_MAX][2];
    int nr = 0;
    back.rows = rows; back.nrows = nrows; back.sf = sf;
    for (int i = 0; i < sf->n; i++) {
        double w = svi_w(&sf->s[i], 0.0);
        back.th[i] = w > 1e-6 ? w : 1e-6;
        if (i && back.th[i] < 1.0001 * back.th[i - 1]) back.th[i] = 1.0001 * back.th[i - 1];
    }
    for (int i = 0; i < nrows; i++) nr += m_isfinite(rows[i].iv) && surf_index(sf, rows[i].expiry) >= 0;
    back.step = (nr + LM_MMAX - 1) / LM_MMAX;
    if (back.step > 1) nr = (nr + back.step - 1) / back.step;
    lm_opts o = {40, 1e-7, 1e-6, 1e-5};
    lm_info info;
    lm_solve(back_resid, 0, &back, 3, nr, p, lo, hi, scale, &o, &info);
    back_phi(&back, p);
    /* 3. each again, past its own quotes by the backbone's shape (on its own it is a guess there, and the guesses
       cross); then under the next one and over the one before where the quotes themselves conflict, ever harder */
    static const double pens[] = {0.0, 0.3, 0.3, 1.0, 1.0, 3.0, 3.0};
    for (unsigned pass = 0; pass < sizeof pens / sizeof *pens; pass++)
        for (int q = 0; q < sf->n; q++) {
            int i = pass & 1 ? sf->n - 1 - q : q;                               /* back, then forward */
            svi_t *s = &sf->s[i];
            double F, x0[5];
            pack(s, x0);
            gather(c, rows, nrows, s->expiry, &F);
            c->pen = pens[pass];
            c->hard = pass > 2;
            rng[i][0] = c->qmin; rng[i][1] = c->qmax;
            c->next = pass && (pass & 1) && i + 1 < sf->n ? s + 1 : 0;
            c->prev = pass && !(pass & 1) && i ? s - 1 : 0;
            int nb = c->next ? i + 1 : i - 1;
            if (nb >= 0 && nb < sf->n) { c->lo = rng[nb][0]; c->hi = rng[nb][1]; }
            if (pass && !((c->next || c->prev) && crosses(c, s))) continue;
            if (!pass)
                for (int e = 0; e < 2; e++) {
                    double k = e ? c->qmax : c->qmin, v = svi_w(s, k), t = m_log((v > 1e-9 ? v : 1e-9) / back_w(&back, i, p, k));
                    off[i][e] = t > WING_OFF ? WING_OFF : t < -WING_OFF ? -WING_OFF : t;
                }
            int ng = 0;
            double sd = WING_SPAN * sqrt(back.th[i]);
            for (int j = 0; j < NGRID; j++) {
                double k = c->grid[j], d = k < c->qmin ? c->qmin - k : k > c->qmax ? k - c->qmax : 0.0;
                if (!(d > 0.0)) continue;
                c->wing[j] = vol_of(back_w(&back, i, p, k) * m_exp(off[i][k > c->qmax] * m_exp(-d / sd)), c->T);
                ng++;
            }
            c->wwing = ng ? 3.0 / (WING_REL * sqrt((double)ng)) : 0.0;
            double cost = solve(c, s, x0, 30);
            if (!pass) {                                                        /* and from the backbone itself */
                double q = 1.0 - p[0] * p[0], th = back.th[i], ph = back.ph[i];
                double xb[5] = {th * q, m_log(0.5 * th * sqrt(q)), p[0], -p[0] / ph, m_log(sqrt(q) / ph)};
                svi_t sb = *s;
                if (solve(c, &sb, xb, 30) < cost) *s = sb;
            }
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
