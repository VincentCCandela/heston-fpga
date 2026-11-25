/* The binomial tree and the early-exercise premiums (sw/lib/american.h). */
#include "american.h"
#include "black.h"
#include "io.h"
#include "mlib.h"

void tree_factors(const carry_t *cr, double T, int N, double *fa, double *fb) {
    double dt = T / N;
    for (int n = 0; n <= N; n++) carry_factors(cr, T, (double)n * dt, &fa[n], &fb[n]);
}

/* equity.tree in x = ln(S/F(t)): up and down by h = sig sqrt(dt), E[e^x] kept; exercise at every node at
   (k a - b e^x)^+ for a put, (b e^x - k a)^+ for a call.  The nodes' e^x by multiplication, level by level. */
void tree1(double k, double sig, int call, double T, int N, const double *fa, const double *fb, double *A, double *E) {
    static double V[TREE_MAX + 1], U[TREE_MAX + 1];
    IO_IDLE();
    if (sig < 1e-4) sig = 1e-4;
    double dt = T / N;
    double h = sig * sqrt(dt);
    double eh = m_exp(h), emh = m_exp(-h);
    double pu = (1.0 - emh) / (eh - emh), pd = 1.0 - pu;
    double e2h = eh * eh;
    double ex0 = m_exp(-(double)N * h);                 /* e^x of node 0 at the last level */
    double ex = ex0;
    for (int j = 0; j <= N; j++) {
        V[j] = call ? (ex - k > 0.0 ? ex - k : 0.0) : (k - ex > 0.0 ? k - ex : 0.0);
        U[j] = V[j];
        ex *= e2h;
    }
    for (int n = N - 1; n >= 0; n--) {
        ex0 *= eh;                                     /* node 0 of level n: e^(-n h) */
        ex = ex0;
        double a = fa[n], b = fb[n];
        for (int j = 0; j <= n; j++) {
            double v = pu * V[j + 1] + pd * V[j];
            U[j] = pu * U[j + 1] + pd * U[j];
            double exv = call ? b * ex - a * k : a * k - b * ex;
            V[j] = v > exv ? v : exv;
            ex *= e2h;
        }
    }
    *A = V[0];
    *E = U[0];
}

void premium(const double *k, const int *call, const double *am, int n, double T, const carry_t *cr, int rounds,
             int N, double *eep, int *ok) {
    static double fa[TREE_MAX + 1], fb[TREE_MAX + 1];
    if (N > TREE_MAX) N = TREE_MAX;
    tree_factors(cr, T, N, fa, fb);
    for (int i = 0; i < n; i++) { eep[i] = 0.0; ok[i] = 1; }
    static double w[512];                               /* static: the board's stack is 8 KB */
    if (n > 512) n = 512;
    for (int r = 0; r < rounds; r++) {
        int any = 0;
        for (int i = 0; i < n; i++) {
            w[i] = implied_w(am[i] - eep[i], k[i], call[i]);
            ok[i] = m_isfinite(w[i]);
            any |= ok[i];
        }
        if (!any) break;
        for (int i = 0; i < n; i++) {
            double sig = sqrt((ok[i] ? w[i] : 0.04 * T) / T);
            double A, E;
            tree1(k[i], sig, call[i], T, N, fa, fb, &A, &E);
            eep[i] = ok[i] ? (A - E > 0.0 ? A - E : 0.0) : 0.0;
        }
    }
}
