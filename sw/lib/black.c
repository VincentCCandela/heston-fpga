/* Black's formula and implied total variance (sw/lib/black.h). */
#include "black.h"
#include "mlib.h"

double black(double k, double w, int call) {
    double s = sqrt(w > 1e-300 ? w : 1e-300);
    double lk = m_log(k);
    double d1 = -lk / s + 0.5 * s;
    double c = m_ndtr(d1) - k * m_ndtr(d1 - s);
    return call ? c : c - 1.0 + k;
}

double black_vega_w(double k, double w) {
    double s = sqrt(w > 1e-300 ? w : 1e-300);
    double d1 = -m_log(k) / s + 0.5 * s;
    return m_npdf(d1) / (2.0 * s);
}

/* in the volatility s = sqrt(w) on [0, 3] (w up to 9, equity.implied_w's bracket): Newton's step where it stays
   inside the bracket and shrinks the error, a bisection where it would not */
double implied_w(double p, double k, int call) {
    double lo_p = call ? (1.0 - k > 0.0 ? 1.0 - k : 0.0) : (k - 1.0 > 0.0 ? k - 1.0 : 0.0);
    double hi_p = call ? 1.0 : k;
    if (!(p > lo_p + 1e-15 && p < hi_p)) return M_NAN;
    double lo = 0.0, hi = 3.0;
    /* a start near the root: the at-the-money approximation p ~ s / sqrt(2 pi) for the time value */
    double tv = p - lo_p;
    double s = tv * 2.5066282746310002;
    if (!(s > 0.0 && s < hi)) s = 0.5 * hi;
    for (int it = 0; it < 100; it++) {
        double w = s * s;
        double f = black(k, w, call) - p;
        if (f < 0.0) lo = s; else hi = s;
        double sd = s > 1e-300 ? s : 1e-300;
        double d1 = -m_log(k) / sd + 0.5 * sd;
        double vega = m_npdf(d1);                       /* d black / d s */
        double next = (vega > 0.0) ? s - f / vega : -1.0;
        if (!(next > lo && next < hi)) next = 0.5 * (lo + hi);
        if (m_fabs(next - s) <= 1e-15 * (s > 1e-3 ? s : 1e-3) || hi - lo <= 1e-16 * hi) { s = next; break; }
        s = next;
    }
    return s * s;
}
