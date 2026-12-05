/* The desk's marks (sw/lib/desk.h). */
#include "desk.h"
#include "market.h"
#include "american.h"
#include "black.h"
#include "mlib.h"
#include "tm.h"

void desk_moved(desk_t *dst, const desk_t *src, double S1) {
    double x = S1 / src->ch->spot;
    *dst = *src;
    dst->cr.spot = src->cr.spot * x;
    dst->cr.quoted_spot = src->cr.quoted_spot * x;
    for (int i = 0; i < dst->cr.nimp; i++) dst->cr.imp_F[i] = src->cr.imp_F[i] * x;
    carry_drops(&dst->cr);                              /* the dividends' share of the forward moves with the spot */
    surf_shifted(&dst->sf, &src->sf, m_log(x));
}

double desk_T(const desk_t *d, int64_t expiry) { return tm_years(d->ch->now, expiry); }

double desk_iv(const desk_t *d, double T, double K) { return surf_iv(&d->sf, &d->cr, T, K); }

double desk_price(const desk_t *d, double T, double K, int call) {
#ifdef EUROPEAN_EXERCISE                             /* European options (bitcoin): Black's price, no tree */
    double sig = desk_iv(d, T, K), F = carry_F(&d->cr, T);
    return carry_D(&d->cr, T) * F * black(K / F, sig * sig * T, call);
#else
    static double fa[DESK_TREE + 1], fb[DESK_TREE + 1];
    double sig = desk_iv(d, T, K);
    double F = carry_F(&d->cr, T), unit = carry_D(&d->cr, T) * F;
    tree_factors(&d->cr, T, DESK_TREE, fa, fb);
    double A, E;
    tree1(K / F, sig, call, T, DESK_TREE, fa, fb, &A, &E);
    return A * unit;
#endif
}

double desk_delta(const desk_t *d, double T, double K, int call) {
    double sig = desk_iv(d, T, K);
    if (sig < 1e-4) sig = 1e-4;
    double F = carry_F(&d->cr, T), D = carry_D(&d->cr, T), S = d->cr.spot;
    double s = sig * sqrt(T);
    double d1 = (m_log(F / K) + 0.5 * s * s) / s;
    return D * F / S * (m_ndtr(d1) - (call ? 0.0 : 1.0));
}

double desk_above(const desk_t *d, double T, double K, double h) {
    double F = carry_F(&d->cr, T);
    double c[2];
    for (int i = 0; i < 2; i++) {
        double x = K * (i ? 1.0 + h : 1.0 - h);
        double s = desk_iv(d, T, x);
        c[i] = F * black(x / F, s * s * T, 1);
    }
    return -(c[1] - c[0]) / (2.0 * h * K);
}

int desk_atm(const desk_t *d, double *T, double *w) {
    for (int n = 0; n < d->sf.n; n++) { T[n] = d->sf.s[n].T; w[n] = surf_w(&d->sf, n, 0.0); }
    return d->sf.n;
}

/* the inverse normal distribution: Acklam's rational approximation, then a Newton step on erfc (full precision) */
double m_ndtri(double p) {
    static const double a[6] = {-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
                                1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00};
    static const double b[5] = {-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
                                6.680131188771972e+01, -1.328068155288572e+01};
    static const double c[6] = {-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
                                -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00};
    static const double e[4] = {7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
                                3.754408661907416e+00};
    if (!(p > 0.0)) return -M_INF;
    if (!(p < 1.0)) return M_INF;
    double x;
    if (p < 0.02425) {
        double q = sqrt(-2.0 * m_log(p));
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) /
            ((((e[0] * q + e[1]) * q + e[2]) * q + e[3]) * q + 1.0);
    } else if (p <= 1.0 - 0.02425) {
        double q = p - 0.5, r = q * q;
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q /
            (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0);
    } else {
        double q = sqrt(-2.0 * m_log1p(-p));
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) /
             ((((e[0] * q + e[1]) * q + e[2]) * q + e[3]) * q + 1.0);
    }
    for (int i = 0; i < 2; i++) {                       /* Halley's refinement */
        double err = m_ndtr(x) - p;
        double u = err * 2.5066282746310002 * m_exp(0.5 * x * x);
        x = x - u / (1.0 + 0.5 * x * u);
    }
    return x;
}

double atm_variance(double c) {
    double q = (c + 1.0) / 2.0;
    if (q < 0.5 + 1e-12) q = 0.5 + 1e-12;
    if (q > 1.0 - 1e-12) q = 1.0 - 1e-12;
    double z = 2.0 * m_ndtri(q);
    return z * z;
}

#ifdef ALL_HOURS
#define YEAR_DAYS 365.0                 /* the days a year a market open every day trades */
#else
#define YEAR_DAYS 252.0                 /* the days a year a stock market trades */
#endif
double realized_vol(const double *closes, int n, int days) {
    static double c[512];
    int m = 0;
    for (int i = 0; i < n && m < 512; i++) if (closes[i] > 0) c[m++] = closes[i];
    if (m < days + 1) return M_NAN;
    double s = 0.0;                                      /* np.mean(r * r): numpy's pairwise sum below 8, else 8 */
    static double r2[512];
    for (int i = 0; i < days; i++) {
        double r = m_log(c[m - days + i]) - m_log(c[m - days + i - 1]);
        r2[i] = r * r;
    }
    if (days < 8) {
        for (int i = 0; i < days; i++) s += r2[i];
    } else {
        double acc[8];
        int i;
        for (int j = 0; j < 8; j++) acc[j] = r2[j];
        for (i = 8; i < days - (days % 8); i += 8) for (int j = 0; j < 8; j++) acc[j] += r2[i + j];
        s = ((acc[0] + acc[1]) + (acc[2] + acc[3])) + ((acc[4] + acc[5]) + (acc[6] + acc[7]));
        for (; i < days; i++) s += r2[i];
    }
    return sqrt(YEAR_DAYS * (s / days));
}

/* np.median of n values (the mean of the two middle ones when even) */
static double median(const double *v, int n) {
    double s[64];
    for (int i = 0; i < n; i++) s[i] = v[i];
    for (int i = 1; i < n; i++) { double x = s[i]; int j = i - 1; while (j >= 0 && s[j] > x) { s[j + 1] = s[j]; j--; } s[j + 1] = x; }
    return (n % 2) ? s[n / 2] : 0.5 * (s[n / 2 - 1] + s[n / 2]);
}

int implied_events(const double *T0, const double *w0, int n0, double move, double ratio, double days,
                   double first_days, event_t *out, int max_out) {
    static double t[65], ww[65], dt[64], dw[64], fv[64], pos[64];      /* static: the board's stack */
    int n = 0;
    t[0] = 0.0; ww[0] = 0.0;
    for (int i = 0; i < n0 && n < 64; i++)
        if (T0[i] * 365.0 >= first_days) { t[n + 1] = T0[i]; ww[n + 1] = w0[i]; n++; }
    int npos = 0;
    for (int i = 0; i < n; i++) {
        dt[i] = t[i + 1] - t[i];
        dw[i] = ww[i + 1] - ww[i];
        fv[i] = dw[i] / (dt[i] > 1e-12 ? dt[i] : 1e-12);
        if (fv[i] > 0.0 && t[i + 1] * 365.0 <= days) pos[npos++] = fv[i];
    }
    double typical = npos ? median(pos, npos) : M_NAN;
    int no = 0;
    for (int i = 0; i < n; i++) {
        if (t[i + 1] * 365.0 > days) break;
        double nb[3];
        int nn = 0;
        int js[3] = {i - 1, i + 1, i + 2};
        for (int q = 0; q < 3; q++) if (js[q] >= 0 && js[q] < n) nb[nn++] = fv[js[q]];
        if (nn < 2) continue;
        double nbp[3];
        int np = 0;
        for (int q = 0; q < nn; q++) if (nb[q] > 0.0) nbp[np++] = nb[q];
        double base = np >= 2 ? median(nbp, np) : typical;
        if (!(base > 0.0)) continue;
        double jump = dw[i] - base * dt[i];
        if (jump >= move * move && fv[i] >= ratio * base && no < max_out)
            out[no++] = (event_t){t[i], t[i + 1], sqrt(jump), fv[i] / base};
    }
    return no;
}
