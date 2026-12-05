/* The carry (sw/lib/carry.h): host/hestonfpga/equity.py's RateCurve, project_dividends and Carry, step for step. */
#include "carry.h"
#include "market.h"
#include "american.h"
#ifdef EUROPEAN_EXERCISE
#include "black.h"
#endif
#include "mlib.h"
#include "tm.h"

#define ATM_BAND 0.10
#define ATM_MIN 3
#define FORWARD_ROUNDS 3
#define IMPLIED_SPOT_DAYS 10.0
#ifndef PAIR_MAX
#define PAIR_MAX 128                 /* the large arrays are static: the board's stack is 8 KB (the checks: 512) */
#endif

/* np.interp: linear between the nodes (slope (y1 - y0) / (x1 - x0) times (x - x0) plus y0), flat beyond them */
static double interp(const double *X, const double *Y, int n, double x) {
    if (!(x > X[0])) return Y[0];
    if (!(x < X[n - 1])) return Y[n - 1];
    int j = 0;
    while (j + 1 < n && X[j + 1] <= x) j++;
    double slope = (Y[j + 1] - Y[j]) / (X[j + 1] - X[j]);
    return slope * (x - X[j]) + Y[j];
}

double curve_rate(const rate_curve *c, double t) { return interp(c->T, c->r, c->n, t); }
double curve_D(const rate_curve *c, double t) { return m_exp(-curve_rate(c, t) * t); }

void curve_flat(rate_curve *c, double r) { c->n = 2; c->T[0] = 0.0; c->T[1] = 100.0; c->r[0] = c->r[1] = r; }

int curve_from_treasury(rate_curve *c, const double *tenor, const double *yield_pct, int n) {
    double T[CURVE_MAX], r[CURVE_MAX];
    int m = 0;
    for (int i = 0; i < n && m < CURVE_MAX - 1; i++) {
        if (m_isnan(yield_pct[i])) continue;
        double y = yield_pct[i] / 100.0, tau = tenor[i];
        T[m] = tau;
        r[m] = tau <= 1.0 ? m_log1p(y * tau) / tau : 2.0 * m_log1p(y / 2.0);
        m++;
    }
    if (!m) return -1;
    c->n = m + 1;
    c->T[0] = 0.0; c->r[0] = r[0];
    for (int i = 0; i < m; i++) { c->T[i + 1] = T[i]; c->r[i + 1] = r[i]; }
    return 0;
}

/* ---- dividends ------------------------------------------------------------------------------------------------- */
static int cmp_i64(int64_t a, int64_t b) { return a < b ? -1 : a > b; }

int project_dividends(const int64_t *hist_day, const double *hist_amount, int n, int64_t now, double years_ahead,
                      dividend *out, int max_out) {
    /* the history sorted by (date, amount), positive amounts only */
    static int64_t d[64];
    static double a[64];
    int m = 0;
    for (int i = 0; i < n && m < 64; i++) if (hist_amount[i] > 0) { d[m] = hist_day[i]; a[m] = hist_amount[i]; m++; }
    for (int i = 1; i < m; i++) {                       /* insertion sort: stable, (d, a) ascending */
        int64_t kd = d[i]; double ka = a[i]; int j = i - 1;
        while (j >= 0 && (cmp_i64(d[j], kd) > 0 || (d[j] == kd && a[j] > ka))) { d[j + 1] = d[j]; a[j + 1] = a[j]; j--; }
        d[j + 1] = kd; a[j + 1] = ka;
    }
    int no = 0;
    for (int i = 0; i < m && no < max_out; i++)
        if (tm_ex_time(d[i]) > now) out[no++] = (dividend){tm_ex_time(d[i]), a[i], 0};
    if (m < 2) return no;
    /* the median gap between the last nine ex-dates (np.median: the mean of the two middle ones if even) */
    int first = m > 9 ? m - 9 : 0, ng = m - first - 1;
    int64_t gaps[8];
    for (int i = 0; i < ng; i++) gaps[i] = d[first + i + 1] - d[first + i];
    for (int i = 1; i < ng; i++) { int64_t g = gaps[i]; int j = i - 1; while (j >= 0 && gaps[j] > g) { gaps[j + 1] = gaps[j]; j--; } gaps[j + 1] = g; }
    double med = (ng % 2) ? (double)gaps[ng / 2] : 0.5 * ((double)gaps[ng / 2 - 1] + (double)gaps[ng / 2]);
    int gap = (int)med;                                  /* int(np.median(...)): toward zero */
    if (gap < 20) return no;
    double sum = 0.0;                                    /* np.mean of the last four amounts */
    int k0 = m > 4 ? m - 4 : 0;
    for (int i = k0; i < m; i++) sum += a[i];
    double amount = sum / (double)(m - k0);
    int64_t end = now + (int64_t)(365.0 * years_ahead * 86400.0);
    int64_t day = d[m - 1] + gap;
    while (tm_ex_time(day) <= end && no < max_out) {
        int64_t ex = tm_ex_time(day);
        int far = 1;
        for (int i = 0; i < no; i++) {
            int64_t days = (ex - out[i].ex) / 86400;     /* timedelta.days: toward minus infinity */
            if ((ex - out[i].ex) < 0 && (ex - out[i].ex) % 86400) days -= 1;
            if (days < 0) days = -days;
            if (!(days > gap / 2)) far = 0;
        }
        if (ex > now && far) {
            int64_t dd = day;
            while (tm_weekday(dd) >= 5) dd++;           /* an ex-date is a business day */
            out[no++] = (dividend){tm_ex_time(dd), amount, 1};
        }
        day += gap;
    }
    for (int i = 1; i < no; i++) {                      /* sorted by ex-date (stable) */
        dividend x = out[i]; int j = i - 1;
        while (j >= 0 && out[j].ex > x.ex) { out[j + 1] = out[j]; j--; }
        out[j + 1] = x;
    }
    return no;
}

/* ---- the forward curve ----------------------------------------------------------------------------------------- */
void carry_drops(carry_t *cr) {
    double lnf = 0.0;
    cr->ndrop = 0;
    for (int i = 0; i < cr->ndiv; i++) {
        double t = tm_years(cr->now, cr->div[i].ex);
        if (t <= 0) continue;
        double F = cr->spot * m_exp(curve_rate(cr->curve, t) * t + lnf);
        double delta = cr->div[i].amount / F;
        if (delta > 0.5) delta = 0.5;
        cr->drop_t[cr->ndrop] = t;
        cr->drop_lj[cr->ndrop] = m_log1p(-delta);
        lnf += m_log1p(-delta);
        cr->ndrop++;
    }
}

void carry_init(carry_t *cr, int64_t now, double spot, const rate_curve *curve, const dividend *divs, int ndiv) {
    cr->now = now;
    cr->spot = cr->quoted_spot = spot;
    cr->curve = curve;
    cr->ndiv = ndiv < DIV_MAX ? ndiv : DIV_MAX;
    for (int i = 0; i < cr->ndiv; i++) cr->div[i] = divs[i];
    cr->nk = 0;
    cr->nimp = 0;
    carry_drops(cr);
}

double carry_lnF(const carry_t *cr, double t) {
    double out = m_log(cr->spot);
    int n = cr->nk ? cr->nk : 1;
    for (int i = 0; i < n; i++) {
        double c = cr->nk ? cr->c[i] : curve_rate(cr->curve, 1.0);
        double lo = i ? cr->knots[i - 1] : 0.0;
        double hi = (i + 1 < n) ? cr->knots[i] : M_INF;
        double span = (t < hi ? t : hi) - lo;
        out += c * (span > 0.0 ? span : 0.0);
    }
    for (int i = 0; i < cr->ndrop; i++) if (t >= cr->drop_t[i]) out += cr->drop_lj[i];
    return out;
}

double carry_F(const carry_t *cr, double t) { return m_exp(carry_lnF(cr, t)); }
double carry_D(const carry_t *cr, double t) { return curve_D(cr->curve, t); }

double carry_yield_to(const carry_t *cr, double T) {
    if (T <= 0) return 0.0;
    double drops = 0.0;
    for (int i = 0; i < cr->ndrop; i++) if (cr->drop_t[i] <= T) drops += cr->drop_lj[i];
    return (m_log(cr->spot / carry_F(cr, T)) - m_log(carry_D(cr, T)) + drops) / T;
}

void carry_factors(const carry_t *cr, double T, double t, double *a, double *b) {
    *a = carry_D(cr, t) / carry_D(cr, T);
    double lb = carry_yield_to(cr, T) * (T - t);
    for (int i = 0; i < cr->ndrop; i++)
        if (cr->drop_t[i] <= T) lb = lb - (t < cr->drop_t[i] ? cr->drop_lj[i] : 0.0);
    *b = m_exp(lb);
}

/* ---- the forwards the options imply ---------------------------------------------------------------------------- */
typedef struct { double K; const quote_t *c, *p; } pair_t;

/* _atm_pairs: call and put with two-sided quotes at one strike, within ATM_BAND of F (twice, three times that while
   fewer than ATM_MIN); a later quote of a strike in the chain's order takes an earlier one's place, as in a dict */
static int atm_pairs(const chain_t *ch, int64_t e, double F, pair_t *out, int max_out) {
    static const quote_t *calls[PAIR_MAX], *puts[PAIR_MAX];
    static double ks[PAIR_MAX];
    int nk = 0;
    for (int i = 0; i < ch->nq; i++) {
        const quote_t *q = &ch->q[i];
        if (q->expiry != e || !(q->bid > 0.0) || !(q->ask > 0.0)) continue;
        int j = 0;
        while (j < nk && ks[j] != q->strike) j++;
        if (j == nk) { if (nk == PAIR_MAX) continue; ks[nk] = q->strike; calls[nk] = puts[nk] = 0; nk++; }
        if (q->call) calls[j] = q; else puts[j] = q;
    }
    /* sorted strikes with both */
    static double both[PAIR_MAX];
    int nb = 0;
    for (int j = 0; j < nk; j++) if (calls[j] && puts[j]) both[nb++] = ks[j];
    for (int i = 1; i < nb; i++) { double v = both[i]; int j = i - 1; while (j >= 0 && both[j] > v) { both[j + 1] = both[j]; j--; } both[j + 1] = v; }
    int n = 0;
    for (int b = 1; b <= 3; b++) {
        double band = b * ATM_BAND;
        n = 0;
        for (int i = 0; i < nb && n < max_out; i++) {
            if (m_fabs(m_log(both[i] / F)) <= band) {
                int j = 0;
                while (ks[j] != both[i]) j++;
                out[n++] = (pair_t){both[i], calls[j], puts[j]};
            }
        }
        if (n >= ATM_MIN) break;
    }
    return n;
}

/* _weighted_median: the value where the cumulative weight, in the values' order, first reaches half */
static double weighted_median(const double *x, const double *w, int n) {
    static int o[PAIR_MAX];
    static double c[PAIR_MAX];
    for (int i = 0; i < n; i++) o[i] = i;
    for (int i = 1; i < n; i++) { int v = o[i], j = i - 1; while (j >= 0 && x[o[j]] > x[v]) { o[j + 1] = o[j]; j--; } o[j + 1] = v; }
    double s = 0.0;
    for (int i = 0; i < n; i++) { s += w[o[i]]; c[i] = s; }
    double half = 0.5 * c[n - 1];
    int i = 0;
    while (i < n && c[i] < half) i++;
    return x[o[i < n ? i : n - 1]];
}

/* _parity_forwards: per pair the forward of put-call parity on the European equivalents and its uncertainty */
static int parity_forwards(const pair_t *pr, int n, const carry_t *cr, double T, double F, int steps, double *fk,
                           double *sk) {
    static double k2[2 * PAIR_MAX], am[2 * PAIR_MAX], eep[2 * PAIR_MAX];      /* a call and a put per pair */
    static int call[2 * PAIR_MAX], ok[2 * PAIR_MAX];
    double DT = carry_D(cr, T), unit = DT * F;
    for (int i = 0; i < n; i++) {
        double mc = 0.5 * (pr[i].c->bid + pr[i].c->ask), mp = 0.5 * (pr[i].p->bid + pr[i].p->ask);
        k2[i] = k2[n + i] = pr[i].K / F;
        call[i] = 1; call[n + i] = 0;
        am[i] = mc / unit; am[n + i] = mp / unit;
    }
#ifdef EUROPEAN_EXERCISE                     /* European options (bitcoin): their prices as they are, no premium */
    for (int i = 0; i < 2 * n; i++) { eep[i] = 0.0; ok[i] = m_isfinite(implied_w(am[i], k2[i], call[i])); }
    (void)steps;
#else
    premium(k2, call, am, 2 * n, T, cr, 1, steps, eep, ok);
#endif
    int good = 0;
    for (int i = 0; i < n; i++) good += ok[i] && ok[n + i];
    int all = good < ATM_MIN, m = 0;
    for (int i = 0; i < n; i++) {
        if (!all && !(ok[i] && ok[n + i])) continue;
        double mc = 0.5 * (pr[i].c->bid + pr[i].c->ask), mp = 0.5 * (pr[i].p->bid + pr[i].p->ask);
        double sp = 0.5 * (pr[i].c->ask - pr[i].c->bid + pr[i].p->ask - pr[i].p->bid);
        double ce = mc - eep[i] * unit, pe = mp - eep[n + i] * unit;
        fk[m] = pr[i].K + (ce - pe) / DT;
        sk[m] = sp / DT;
        m++;
    }
    return m;
}

static double forward_of(const double *fk, const double *sk, int n) {
    static double w[PAIR_MAX];
    for (int i = 0; i < n; i++) { double s = sk[i] > 1e-6 ? sk[i] : 1e-6; w[i] = 1.0 / (s * s); }
    return weighted_median(fk, w, n);
}

int carry_fit(carry_t *cr, const chain_t *ch, const rate_curve *curve, const dividend *divs, int ndiv,
              const int64_t *expiries, int nexp, int steps) {
    int64_t exps[KNOT_MAX];
    int ne = 0;
    const int64_t *src = expiries ? expiries : ch->exp;
    int nsrc = expiries ? nexp : ch->nexp;
    for (int i = 0; i < nsrc && ne < KNOT_MAX; i++)
        if (tm_years(ch->now, src[i]) > 1.0 / 365.0 / 24.0) exps[ne++] = src[i];
    for (int i = 1; i < ne; i++) { int64_t v = exps[i]; int j = i - 1; while (j >= 0 && exps[j] > v) { exps[j + 1] = exps[j]; j--; } exps[j + 1] = v; }
    carry_init(cr, ch->now, ch->spot, curve, divs, ndiv);
    cr->nk = ne;
    for (int i = 0; i < ne; i++) { cr->knots[i] = tm_years(ch->now, exps[i]); cr->c[i] = curve_rate(curve, 1.0); }
    if (ne) cr->c[0] = curve_rate(curve, cr->knots[0]);
    int start = 0;
    static pair_t pr[PAIR_MAX];
    static double fk[PAIR_MAX], sk[PAIR_MAX];
    for (int j = 0; j < ne; j++) {                      /* the spot the first well-quoted expiry implies */
        double T = cr->knots[j];
        if (T * 365.0 > IMPLIED_SPOT_DAYS) break;
        carry_t trial;
        carry_init(&trial, ch->now, cr->spot, curve, divs, ndiv);
        trial.nk = 1; trial.knots[0] = T; trial.c[0] = curve_rate(curve, T);
        int done = 1;
        for (int r = 0; r < FORWARD_ROUNDS; r++) {
            double F = carry_F(&trial, T);
            int np = atm_pairs(ch, exps[j], F, pr, PAIR_MAX);
            if (np < ATM_MIN) { done = 0; break; }
            int nf = parity_forwards(pr, np, &trial, T, F, steps, fk, sk);
            if (nf < ATM_MIN) { done = 0; break; }
            trial.spot *= forward_of(fk, sk, nf) / F;
            carry_drops(&trial);
        }
        if (done) {
            cr->spot = trial.spot;
            carry_drops(cr);
            if (j == 0) { cr->imp_e[cr->nimp] = exps[0]; cr->imp_F[cr->nimp] = carry_F(cr, T); cr->nimp++; start = 1; }
            break;
        }
    }
    for (int i = start; i < ne; i++) {
        double T = cr->knots[i];
        if (i > 0) cr->c[i] = cr->c[i - 1];
        int np = atm_pairs(ch, exps[i], m_exp(carry_lnF(cr, T)), pr, PAIR_MAX);
        if (np < ATM_MIN) continue;
        for (int r = 0; r < FORWARD_ROUNDS; r++) {
            double F = carry_F(cr, T);
            int nf = parity_forwards(pr, np, cr, T, F, steps, fk, sk);
            if (nf < ATM_MIN) break;
            double Fnew = forward_of(fk, sk, nf);
            double lo = i > 0 ? cr->knots[i - 1] : 0.0;
            double span = T - lo > 1e-9 ? T - lo : 1e-9;
            cr->c[i] += (m_log(Fnew) - m_log(F)) / span;
            if (m_fabs(Fnew / F - 1.0) < 1e-7) break;
        }
        cr->imp_e[cr->nimp] = exps[i];
        cr->imp_F[cr->nimp] = carry_F(cr, T);
        cr->nimp++;
    }
    return 0;
}
