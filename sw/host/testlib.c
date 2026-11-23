/* The pipeline's C functions for Python's ctypes (tools/check_sw_numerics.py): flat arguments, a static chain. */
#include <stdlib.h>
#include <string.h>
#include "lib/american.h"
#include "lib/black.h"
#include "lib/carry.h"
#include "lib/chain.h"
#include "lib/mlib.h"
#include "lib/tm.h"

double t_black(double k, double w, int call) { return black(k, w, call); }
double t_implied_w(double p, double k, int call) { return implied_w(p, k, call); }
int64_t t_tm_ny(int y, int m, int d, int hh, int mm, int ss) { return tm_ny(y, m, d, hh, mm, ss); }
int64_t t_tm_days(int y, int m, int d) { return tm_days(y, m, d); }
int t_tm_ny_minute(int64_t utc) { return tm_ny_minute(utc); }
int64_t t_tm_ny_days(int64_t utc) { return tm_ny_days(utc); }

static rate_curve curve;
static dividend divs[DIV_MAX];
static int ndiv;
static quote_t quotes[16384];
static chain_t ch;
static carry_t cr;

int t_curve(const double *tenor, const double *yld, int n, double *T, double *r) {
    if (curve_from_treasury(&curve, tenor, yld, n)) return -1;
    for (int i = 0; i < curve.n; i++) { T[i] = curve.T[i]; r[i] = curve.r[i]; }
    return curve.n;
}
double t_curve_D(double t) { return curve_D(&curve, t); }

int t_divs(const int64_t *day, const double *amount, int n, int64_t now, int64_t *ex, double *amt, int *proj) {
    ndiv = project_dividends(day, amount, n, now, 3.0, divs, DIV_MAX);
    for (int i = 0; i < ndiv; i++) { ex[i] = divs[i].ex; amt[i] = divs[i].amount; proj[i] = divs[i].projected; }
    return ndiv;
}

int t_chain(const int64_t *expiry, const int64_t *day, const int32_t *strike_milli, const int32_t *call,
            const double *bid, const double *ask, const double *oi, int n, double spot, int64_t now) {
    if (n > 16384) return -1;
    for (int i = 0; i < n; i++) {
        quote_t *q = &quotes[i];
        memset(q, 0, sizeof *q);
        q->expiry = expiry[i]; q->day = day[i]; q->strike_milli = strike_milli[i];
        q->strike = strike_milli[i] / 1000.0; q->call = call[i];
        q->bid = bid[i]; q->ask = ask[i]; q->oi = oi[i]; q->last = M_NAN;
    }
    ch.q = quotes; ch.nq = n; ch.spot = spot; ch.now = now;
    chain_index(&ch);
    return ch.nexp;
}

/* Carry.fit on the chain, the curve and the dividends set above: the spot it implies, and per expiry its forward */
int t_carry_fit(int steps, double *spot, int64_t *imp_e, double *imp_F) {
    carry_fit(&cr, &ch, &curve, divs, ndiv, NULL, 0, steps);
    *spot = cr.spot;
    for (int i = 0; i < cr.nimp; i++) { imp_e[i] = cr.imp_e[i]; imp_F[i] = cr.imp_F[i]; }
    return cr.nimp;
}
double t_carry_F(double t) { return carry_F(&cr, t); }

void t_premium(const double *k, const int *call, const double *am, int n, double T, int rounds, int N, double *eep,
               int *ok) {
    premium(k, call, am, n, T, &cr, rounds, N, eep, ok);
}

#include "lib/marks.h"
static row_t rows[ROW_MAX];

int t_select(int max_n, double min_days, double max_days, int first, int min_quotes, int64_t *out) {
    return select_expiries(&ch, max_n, min_days, max_days, first, min_quotes, NULL, 0, out);
}

/* european_rows on the chain and the carry fitted above: per row its strike (thousandths), call, expiry, bid_e,
   ask_e (USD), mid (forward units) and iv */
int t_rows(const int64_t *exps, int nexp, int steps, int32_t *sm, int32_t *call, int64_t *expiry, double *bid_e,
           double *ask_e, double *mid, double *iv) {
    int n = european_rows(&ch, &cr, exps, nexp, 1.0, 45, 3, NULL, 0, steps, rows, ROW_MAX);
    for (int i = 0; i < n; i++) {
        sm[i] = rows[i].q->strike_milli; call[i] = rows[i].q->call; expiry[i] = rows[i].expiry;
        bid_e[i] = rows[i].bid_e; ask_e[i] = rows[i].ask_e; mid[i] = rows[i].mid; iv[i] = rows[i].iv;
    }
    return n;
}

#include "lib/surface.h"
static surface_t surf;

/* rows at `steps` on the selected expiries, then the SVI surface: per expiry T, a, b, rho, m, sig, rms, nq, inside */
int t_surface(int steps, double *out) {
    int64_t sel[SEL_MAX];
    int ns = select_expiries(&ch, 16, 15.0 / 1440.0, 400.0, 5, 6, NULL, 0, sel);
    int n = european_rows(&ch, &cr, sel, ns, 1.0, 45, 3, NULL, 0, steps, rows, ROW_MAX);
    int m = surface_fit(&surf, rows, n, sel, ns);
    for (int i = 0; i < m; i++) {
        svi_t *s = &surf.s[i];
        double *o = out + 9 * i;
        o[0] = s->T; o[1] = s->a; o[2] = s->b; o[3] = s->rho; o[4] = s->m; o[5] = s->sig; o[6] = s->rms;
        o[7] = s->nq; o[8] = s->inside;
    }
    return m;
}
