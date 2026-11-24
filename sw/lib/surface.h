/* The desk surface on the board (the lighter version of host/hestonfpga/surface.py's SSVI, eSSVI and spline fit):
   one raw SVI smile per expiry, fitted in implied vol to the European equivalents, weighted by their half-spreads;
   a quote with an ask alone bounds the smile from above.  No butterfly arbitrage (Durrleman's g >= 0) and no
   calendar arbitrage (total variance above the expiry before) as penalties: the LSV engine's leverage needs both, and
   where smiles cross it goes unstable.  Past its own quotes a smile goes by one SSVI surface through all of them.  The
   engine takes it as smiles with no correction (lsv/model/smiles.py: SVI and cubic pieces). */
#ifndef SW_LIB_SURFACE_H
#define SW_LIB_SURFACE_H
#include <stdint.h>
#include "carry.h"
#include "marks.h"

typedef struct {
    int64_t expiry;
    double T, F;
    double a, b, rho, m, sig;    /* raw SVI: w(k) = a + b (rho (k - m) + sqrt((k - m)^2 + sig^2)), k = ln(K/F) */
    double rms;                  /* the fit's rms in vol, two-sided quotes */
    int nq, inside;              /* two-sided quotes, and those whose bid-ask the smile goes through */
} svi_t;

typedef struct { int n; svi_t s[SEL_MAX]; } surface_t;

void   svi_eval(const svi_t *s, double k, double *w, double *w1, double *w2);
double svi_w(const svi_t *s, double k);
/* one smile per expiry with at least 3 two-sided quotes (exps: the rows' expiries, ascending) */
int    surface_fit(surface_t *sf, const row_t *rows, int nrows, const int64_t *exps, int nexp);
double surf_w(const surface_t *sf, int n, double k);
/* EquityMarks.iv: the vol at T and K, total variance linear in T between the smiles at a fixed ln(K / F_T) */
double surf_iv(const surface_t *sf, const carry_t *cr, double T, double K);
void   surf_shifted(surface_t *dst, const surface_t *src, double delta);    /* sticky strike: w'(k) = w(k + delta) */
int    surf_index(const surface_t *sf, int64_t expiry);                    /* -1 if not on the surface */
#endif
