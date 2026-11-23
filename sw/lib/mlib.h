/* The pipeline's math functions (sw/lib/m: FreeBSD's msun), the same on both targets, and a few exact helpers. */
#ifndef SW_LIB_MLIB_H
#define SW_LIB_MLIB_H
#include <stdint.h>
double m_exp(double), m_log(double), m_expm1(double), m_log1p(double), m_erf(double), m_erfc(double),
       m_pow(double, double), m_scalbn(double, int), m_floor(double), m_ceil(double);
double sqrt(double);                    /* correctly rounded on both targets */

/* round to the nearest integer, ties to even (numpy's rint and round) */
static inline double m_rint(double x) {
    const double big = 4503599627370496.0;          /* 2^52 */
    double a = __builtin_fabs(x);
    if (!(a < big)) return x;                       /* already an integer (or not a number) */
    double r = (a + big) - big;
    return x < 0 ? -r : r;
}
static inline double m_fabs(double x) { return __builtin_fabs(x); }
static inline double m_sq(double x) { return x * x; }
/* the standard normal distribution function (scipy's ndtr), and its density */
static inline double m_ndtr(double x) { return 0.5 * m_erfc(-x * 0.70710678118654752440); }
static inline double m_npdf(double x) { return 0.39894228040143267794 * m_exp(-0.5 * x * x); }
#define M_NAN (__builtin_nan(""))
#define M_INF (__builtin_inf())
static inline int m_isfinite(double x) { return __builtin_isfinite(x); }
static inline int m_isnan(double x) { return __builtin_isnan(x); }
#endif
