/* The desk surface's fit (sw/lib/surface.c) on this computer: its Jacobian against differences at random points; then
   smiles from random and degenerate quotes - few of them, one side only, noise, absurd vols and asks, expiries without
   any - finite, their minimum positive, nothing out of bounds (tools/check_sw_surface.py builds it with the
   sanitizers and runs it).
       test_surface [runs] */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "../lib/surface.c"

static double U(double a, double b) { return a + (b - a) * (rand() / (RAND_MAX + 1.0)); }

static int jacobian(void) {
    static fit_ctx c;
    double worst = 0.0;
    int bad = 0;
    srand(7);
    for (int t = 0; t < 4000; t++) {
        c.n = 10; c.T = U(0.01, 1.0); c.sd = 0.3 * sqrt(c.T); c.pen = U(0.3, 3.0); c.wwing = U(0.5, 5.0); c.hard = 1;
        svi_t p = {.a = U(0, .01), .b = U(.01, .2), .rho = U(-.9, .9), .m = U(-.2, .2), .sig = U(.02, .5)}, q = p;
        q.a += U(-.01, .02);
        c.prev = t % 3 == 1 ? &p : 0;
        c.next = t % 3 == 2 ? &q : 0;
        for (int i = 0; i < c.n; i++) {
            c.k[i] = U(-.5, .5); c.iv[i] = U(.2, .6); c.s[i] = U(.002, .05); c.two[i] = rand() % 4 != 0;
        }
        for (int j = 0; j < NGRID; j++) { c.grid[j] = U(-1.5, 1.5); c.wing[j] = rand() % 2 ? U(.2, .9) : 0.0; }
        double x[5] = {U(1e-6, .02), m_log(U(.001, .2)), U(-.95, .95), U(-.3, .3), m_log(U(.03, 1.0))};
        enum { M = FIT_MAX + 3 * NGRID + 1 };
        static double r[M], r1[M], r2[M], J[5 * M];
        eval(&c, x, r, 0);
        eval(&c, x, 0, J);
        for (int j = 0; j < 5; j++) {
            double h = 1e-6 * (j == 0 ? x[0] + .01 : 1.0), y[5];
            for (int l = 0; l < 5; l++) y[l] = x[l];
            y[j] = x[j] + h;
            eval(&c, y, r1, 0);
            y[j] = x[j] - h;
            eval(&c, y, r2, 0);
            for (int i = 0; i < c.n + 3 * NGRID + 1; i++) {
                double f1 = (r1[i] - r[i]) / h, f2 = (r[i] - r2[i]) / h, fd = 0.5 * (f1 + f2);
                if (m_fabs(f1 - f2) > 1e-3 * (1.0 + m_fabs(f1))) continue;       /* a kink between the points */
                double e = m_fabs(fd - J[5 * i + j]) / (1.0 + m_fabs(fd));
                if (e > worst) worst = e;
                bad += e > 1e-4;
            }
        }
    }
    printf("the Jacobian against differences: %.1e at worst, %d over 1e-4\n", worst, bad);
    return bad;
}

int main(int argc, char **argv) {
    int runs = argc > 1 ? atoi(argv[1]) : 2000, bad = jacobian(), smiles = 0;
    static row_t rows[ROW_MAX];
    static quote_t qs[ROW_MAX];
    for (int t = 0; t < runs; t++) {
        srand(1000 + (unsigned)t);
        int nexp = 1 + rand() % SEL_MAX, n = 0, kind = rand() % 8;
        int64_t exps[SEL_MAX];
        double T = U(0.002, 0.05), vol = m_exp(U(m_log(0.02), m_log(4.0)));
        for (int e = 0; e < nexp; e++) {
            exps[e] = 1000000 + e * 86400;
            double F = U(1, 500), sk = U(-1, 1) * vol, cv = U(0, 2) * vol;
            int m = kind == 0 ? rand() % 4 : kind == 1 ? 90 : rand() % 30;
            for (int i = 0; i < m && n < ROW_MAX; i++, n++) {
                row_t *r = &rows[n];
                quote_t *q = &qs[n];
                memset(r, 0, sizeof *r);
                memset(q, 0, sizeof *q);
                double k = U(-4, 4) * vol * sqrt(T);
                if (kind == 2) k = m_fabs(k) + 0.01;                              /* one side of the forward only */
                if (kind == 3) k = 0.0;                                           /* one strike */
                if (k > 2.5) k = 2.5;
                if (k < -2.5) k = -2.5;
                double iv = vol + sk * k + cv * k * k + U(-1, 1) * vol * (kind == 4 ? 0.9 : 0.03);
                if (kind == 5) iv = vol;
                if (kind == 6 && rand() % 3 == 0) iv = rand() % 2 ? 1e-6 : 8.0;
                iv = iv < 1e-5 ? 1e-5 : iv > 9.0 ? 9.0 : iv;
                q->call = k > 0.0;
                r->q = q; r->expiry = exps[e]; r->T = T; r->F = F; r->unit = 0.99 * F; r->k = m_exp(k);
                double pr = black(r->k, iv * iv * T, q->call), h = U(0, 0.3) * pr;
                r->bid_e = (pr - h) * r->unit; r->ask_e = (pr + h) * r->unit; r->iv = iv;
                if (rand() % 6 == 0) {                                            /* an ask alone */
                    r->iv = M_NAN; r->bid_e = 0.0;
                    if (rand() % 5 == 0) r->ask_e = U(0, 2) * r->unit;
                }
                if (rand() % 40 == 0) r->bid_e = 0.0;
                if (kind == 7 && rand() % 10 == 0) r->ask_e = r->bid_e;
            }
            T *= m_exp(U(0.0, 1.0));
            if (T > 3.0) T = 3.0;
        }
        if (rand() % 5 == 0) exps[rand() % nexp] = 5;                             /* an expiry without rows */
        static surface_t sf;
        int k = surface_fit(&sf, rows, n, exps, nexp), wrong = k != sf.n || k < 0 || k > SEL_MAX;
        for (int i = 0; i < sf.n && !wrong; i++, smiles++) {
            const svi_t *s = &sf.s[i];
            wrong = !(m_isfinite(s->a) && m_isfinite(s->b) && m_isfinite(s->rho) && m_isfinite(s->m) &&
                      m_isfinite(s->sig) && s->sig > 0.0 && s->b >= 0.0 && m_fabs(s->rho) < 1.0 &&
                      s->a + s->b * s->sig * sqrt(1.0 - s->rho * s->rho) > -1e-9 && m_isfinite(s->rms) &&
                      s->nq >= 3 && s->inside >= 0 && s->inside <= s->nq);
        }
        if (wrong && bad++ < 10) printf("run %d (kind %d): a smile out of order\n", t, kind);
    }
    printf("%d sets of random quotes, %d smiles: %d out of order\n", runs, smiles, bad);
    return bad != 0;
}
