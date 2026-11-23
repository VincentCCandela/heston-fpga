/* Heston (and Bates) fitted on the PDE engine to a recorded chain (build/soc/test_chain.h), on this computer:
       test_pde_fit DEVICE [bates]          (DEVICE: /dev/ttyUSB0 or sim:heston)
   The carry, European equivalents and SVI surface as sw/test_marks.c, then the fit: its parameters, rms in vol,
   quotes inside their bid-ask, solves; then a few legs priced. */
#include <stdio.h>
#include <string.h>
#include <time.h>
#include "lib/bus.h"
#include "lib/desk.h"
#include "lib/model_pde.h"
#include "lib/tm.h"
#include "host/bus_host.h"
#include "test_chain.h"

static quote_t quotes[TEST_NQ];
static chain_t ch;
static rate_curve curve;
static row_t rows[ROW_MAX];
static desk_t desk;
static pde_client cl;
static pde_fit_t fit;

static double now_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + 1e-9 * t.tv_nsec; }

int main(int argc, char **argv) {
    bus_open(argc > 1 ? argv[1] : "/dev/ttyUSB0");
    int model = argc > 2 && !strcmp(argv[2], "bates") ? MODEL_BATES : MODEL_HESTON;
    for (int i = 0; i < TEST_NQ; i++) {
        const rec_quote *r = &TEST_Q[i];
        quote_t *q = &quotes[i];
        q->day = r->day; q->expiry = tm_expiry(r->day); q->strike_milli = r->strike_milli;
        q->strike = r->strike_milli / 1000.0; q->call = r->call; q->root = r->root;
        q->bid = r->bid ? r->bid / 10000.0 : 0.0; q->ask = r->ask ? r->ask / 10000.0 : 0.0;
        q->oi = r->oi;
    }
    memcpy(ch.sym, TEST_SYM, 8);
    ch.q = quotes; ch.nq = TEST_NQ; ch.now = TEST_NOW; ch.spot = TEST_SPOT / 10000.0;
    chain_index(&ch);
    double y[TEST_NCURVE];
    for (int i = 0; i < TEST_NCURVE; i++) y[i] = TEST_YIELD[i] / 10000.0;
    curve_from_treasury(&curve, TEST_TENOR, y, TEST_NCURVE);
    desk.ch = &ch;
    carry_fit(&desk.cr, &ch, &curve, 0, 0, 0, 0, 50);
    desk.nexp = select_expiries(&ch, 16, 15.0 / 1440.0, 400.0, 5, 6, 0, 0, desk.exps);
    desk.rows = rows;
    desk.nrows = european_rows(&ch, &desk.cr, desk.exps, desk.nexp, 1.0, 45, 3, 0, 0, 50, rows, ROW_MAX);
    surface_fit(&desk.sf, rows, desk.nrows, desk.exps, desk.nexp);
    printf("desk: %d rows, %d smiles\n", desk.nrows, desk.sf.n);
    printf("init %d\n", pde_init(&cl, PDE_GRID_AUTO, 50, 1));
    double t0 = now_s();
    double hst[5];
    int r = pde_model_fit(&cl, &desk, MODEL_HESTON, NULL, &fit);
    printf("heston fit %d: kappa %.4f theta %.4f sigma %.4f rho %.4f v0 %.4f | rms %.2f vol points, worst %.2f, %d of %d "
           "inside, %d solves, %d Jacobians, at bounds %x, %.1f s\n", r, fit.par[0], fit.par[1], fit.par[2], fit.par[3],
           fit.par[4], fit.rms_vol * 100, fit.max_vol * 100, fit.inside, fit.nq, fit.solves, fit.iters, fit.at_bound,
           now_s() - t0);
    for (int j = 0; j < 5; j++) hst[j] = fit.par[j];
    if (model == MODEL_BATES) {
        t0 = now_s();
        r = pde_model_fit(&cl, &desk, MODEL_BATES, hst, &fit);
        printf("bates fit %d: kappa %.4f theta %.4f sigma %.4f rho %.4f v0 %.4f lam %.3f mu %.4f delta %.4f | rms %.2f, "
               "worst %.2f, %d of %d inside, %d solves, %d Jacobians, %.1f s\n", r, fit.par[0], fit.par[1], fit.par[2],
               fit.par[3], fit.par[4], fit.par[5], fit.par[6], fit.par[7], fit.rms_vol * 100, fit.max_vol * 100,
               fit.inside, fit.nq, fit.solves, fit.iters, now_s() - t0);
    }
    /* the out-of-the-money puts of the first expiry 4 to 21 days out, priced */
    pde_leg_t legs[64];
    int nl = 0;
    for (int e = 0; e < ch.nexp && !nl; e++) {
        double days = tm_years(ch.now, ch.exp[e]) * 365.0;
        if (days < 4 || days > 21) continue;
        for (int i = 0; i < ch.nq && nl < 64; i++) {
            const quote_t *q = &ch.q[i];
            if (q->expiry != ch.exp[e] || q->call || !(q->bid > 0) || q->strike > ch.spot) continue;
            legs[nl++] = (pde_leg_t){tm_years(ch.now, q->expiry), q->strike, 0, 1, q->expiry, 0, 0, 0, 0};
        }
    }
    double aT[16], aw[16];
    t0 = now_s();
    int na = pde_model_price(&cl, &desk, &fit, 1.0, legs, nl, aT, aw);
    printf("priced %d legs (%d ATM variances) in %.2f s:\n", nl, na, now_s() - t0);
    for (int i = 0; i < nl; i++)
        printf("  put %6.2f  fair %.4f  delta %+.3f  above %.3f\n", legs[i].K, legs[i].fair0, legs[i].delta, legs[i].above);
    printf("%llu transfers\n", (unsigned long long)bus_stats.transfers);
    bus_close();
    return 0;
}
