/* Black's formula in the forward's units (host/hestonfpga/equity.py black, implied_w): k = K/F, w the total
   variance, prices undiscounted and per unit of forward. */
#ifndef SW_LIB_BLACK_H
#define SW_LIB_BLACK_H

double black(double k, double w, int call);
double black_vega_w(double k, double w);                /* d black / d w */
/* the total variance of a price, NaN outside the no-arbitrage range (as equity.implied_w); safeguarded Newton in
   the volatility, not bisection (the lighter board version) */
double implied_w(double p, double k, int call);
#endif
