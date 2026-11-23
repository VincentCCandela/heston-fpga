/* Least squares in a box for the pipeline's fits (the desk surface, the models' calibrations): Levenberg-Marquardt
   with Marquardt's diagonal scaling, the step clipped to the box (the lighter board version of scipy's
   trust-region-reflective solver the computer uses).  A point the residual function refuses (an engine's range)
   counts as a failed step: the next is shorter. */
#ifndef SW_LIB_LM_H
#define SW_LIB_LM_H

#define LM_NMAX 12                /* the work arrays are static, sized for the board's 512 KB */
#ifndef LM_MMAX
#define LM_MMAX 640
#endif

typedef int (*lm_fn)(void *ctx, const double *x, double *r);                   /* r[m]; non-zero: refused */
typedef int (*lm_jac_fn)(void *ctx, const double *x, const double *r, double *J); /* J[m][n]; non-zero: refused */

typedef struct {
    int max_iter;               /* Jacobians at most */
    double ftol;                /* stop when an accepted step lowers the cost by less than this fraction */
    double xtol;                /* ... or moves every variable by less than this fraction of its scale */
    double fd_rel;              /* forward differences: the step, a fraction of the variable's scale */
} lm_opts;

typedef struct { int iters, evals, refused; double cost0, cost; int stop; } lm_info;   /* stop: 1 ftol, 2 xtol,
                                                                                           3 max_iter, 4 no step */

/* minimise 0.5 |r(x)|^2 over lo <= x <= hi from x (in place); scale: each variable's typical size (the finite
   differences' and xtol's unit); jac NULL: forward differences.  Returns 0, or -1 if the start is refused. */
int lm_solve(lm_fn f, lm_jac_fn jac, void *ctx, int n, int m, double *x, const double *lo, const double *hi,
             const double *scale, const lm_opts *o, lm_info *info);
#endif
