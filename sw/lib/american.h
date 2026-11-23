/* American and European prices on a binomial tree with the carry's discrete dividends, and the early-exercise
   premium of American quotes (host/hestonfpga/equity.py tree, premium), in units of D(T) F(T) with k = K/F(T). */
#ifndef SW_LIB_AMERICAN_H
#define SW_LIB_AMERICAN_H
#include "carry.h"

#ifndef TREE_MAX
#define TREE_MAX 100            /* the board's trees: 50 steps; the checks on this computer build 400 */
#endif

/* the carry's factors a(t), b(t) at the tree's times t = n T / N, n = 0..N */
void tree_factors(const carry_t *cr, double T, int N, double *fa, double *fb);
/* one option: its American price A and European price E at volatility sig */
void tree1(double k, double sig, int call, double T, int N, const double *fa, const double *fb, double *A, double *E);
/* premium of n American prices am of one expiry: rounds of (the European equivalent's vol, the tree's A - E);
   ok[i] = 0 below the European range (no premium) */
void premium(const double *k, const int *call, const double *am, int n, double T, const carry_t *cr, int rounds,
             int N, double *eep, int *ok);
#endif
