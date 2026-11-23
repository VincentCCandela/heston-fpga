/* Least squares in a box (sw/lib/lm.h).  The work arrays are static: the board's stack is 8 KB. */
#include "lm.h"
#include "mlib.h"

#ifndef J_MAX
#define J_MAX 2048                /* m n at most: the SVI fits (178 x 5), the PDE fits (256 x 8) */
#endif
static double J[J_MAX], r0[LM_MMAX], r1[LM_MMAX], rt[LM_MMAX];

static double half_sq(const double *r, int m) {
    double s = 0.0;
    for (int i = 0; i < m; i++) s += r[i] * r[i];
    return 0.5 * s;
}

/* (A + lambda diag) d = -g by Cholesky; A n x n symmetric positive semi-definite.  0, or -1 if not positive */
static int damped_solve(const double *A, const double *g, int n, double lambda, double *d) {
    static double L[LM_NMAX * LM_NMAX];
    for (int i = 0; i < n; i++)
        for (int j = 0; j <= i; j++) {
            double s = A[i * n + j];
            if (i == j) s += lambda * (A[i * n + i] > 1e-12 ? A[i * n + i] : 1e-12);
            for (int k = 0; k < j; k++) s -= L[i * n + k] * L[j * n + k];
            if (i == j) {
                if (!(s > 0.0)) return -1;
                L[i * n + i] = sqrt(s);
            } else {
                L[i * n + j] = s / L[j * n + j];
            }
        }
    double y[LM_NMAX];
    for (int i = 0; i < n; i++) {
        double s = -g[i];
        for (int k = 0; k < i; k++) s -= L[i * n + k] * y[k];
        y[i] = s / L[i * n + i];
    }
    for (int i = n - 1; i >= 0; i--) {
        double s = y[i];
        for (int k = i + 1; k < n; k++) s -= L[k * n + i] * d[k];
        d[i] = s / L[i * n + i];
    }
    return 0;
}

static int fd_jacobian(lm_fn f, void *ctx, int n, int m, const double *x, const double *r, const double *lo,
                       const double *hi, const double *scale, double rel, lm_info *info) {
    double xt[LM_NMAX];
    for (int j = 0; j < n; j++) xt[j] = x[j];
    for (int j = 0; j < n; j++) {
        double h = rel * scale[j];
        if (x[j] + h > hi[j]) h = -h;                   /* step inward at the upper bound */
        xt[j] = x[j] + h;
        info->evals++;
        if (f(ctx, xt, rt)) {
            xt[j] = x[j] - h;                           /* the other side */
            h = -h;
            info->evals++;
            if (f(ctx, xt, rt)) { info->refused++; return -1; }
        }
        for (int i = 0; i < m; i++) J[i * n + j] = (rt[i] - r[i]) / h;
        xt[j] = x[j];
    }
    return 0;
}

int lm_solve(lm_fn f, lm_jac_fn jac, void *ctx, int n, int m, double *x, const double *lo, const double *hi,
             const double *scale, const lm_opts *o, lm_info *info) {
    info->iters = info->evals = info->refused = 0;
    info->stop = 0;
    if (n > LM_NMAX || m > LM_MMAX || m * n > J_MAX) return -1;
    for (int j = 0; j < n; j++) x[j] = x[j] < lo[j] ? lo[j] : x[j] > hi[j] ? hi[j] : x[j];
    info->evals++;
    if (f(ctx, x, r0)) { info->refused++; return -1; }
    double cost = half_sq(r0, m);
    info->cost0 = info->cost = cost;
    double lambda = 1e-3;
    static double A[LM_NMAX * LM_NMAX];
    double g[LM_NMAX], d[LM_NMAX], xn[LM_NMAX];
    for (int it = 0; it < o->max_iter; it++) {
        info->iters++;
        int bad = jac ? jac(ctx, x, r0, J) : fd_jacobian(f, ctx, n, m, x, r0, lo, hi, scale, o->fd_rel, info);
        if (bad) { info->stop = 4; break; }
        for (int a = 0; a < n; a++) {
            double s = 0.0;
            for (int i = 0; i < m; i++) s += J[i * n + a] * r0[i];
            g[a] = s;
            for (int b = 0; b <= a; b++) {
                double t = 0.0;
                for (int i = 0; i < m; i++) t += J[i * n + a] * J[i * n + b];
                A[a * n + b] = A[b * n + a] = t;
            }
        }
        int accepted = 0;
        double moved = 0.0, cost_new = cost;
        for (int tries = 0; tries < 12 && !accepted; tries++) {
            if (damped_solve(A, g, n, lambda, d)) { lambda *= 10.0; continue; }
            moved = 0.0;
            for (int j = 0; j < n; j++) {
                double v = x[j] + d[j];
                xn[j] = v < lo[j] ? lo[j] : v > hi[j] ? hi[j] : v;
                double s = m_fabs(xn[j] - x[j]) / scale[j];
                if (s > moved) moved = s;
            }
            info->evals++;
            if (f(ctx, xn, r1)) { info->refused++; lambda *= 10.0; continue; }
            cost_new = half_sq(r1, m);
            if (cost_new < cost) {
                accepted = 1;
                for (int j = 0; j < n; j++) x[j] = xn[j];
                for (int i = 0; i < m; i++) r0[i] = r1[i];
                lambda = lambda / 3.0 > 1e-9 ? lambda / 3.0 : 1e-9;
            } else {
                lambda *= 4.0;
            }
        }
        if (!accepted) { info->stop = 4; break; }
        double drop = cost - cost_new;
        cost = cost_new;
        if (drop <= o->ftol * (cost + drop)) { info->stop = 1; break; }
        if (moved <= o->xtol) { info->stop = 2; break; }
        if (it == o->max_iter - 1) info->stop = 3;
    }
    info->cost = cost;
    return 0;
}
