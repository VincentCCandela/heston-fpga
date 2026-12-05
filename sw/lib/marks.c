/* The European equivalents (sw/lib/marks.h). */
#include "marks.h"
#include "market.h"
#include "american.h"
#include "black.h"
#include "mlib.h"
#include "tm.h"

int select_expiries(const chain_t *ch, int max_n, double min_days, double max_days, int first, int min_quotes,
                    const int64_t *include, int ninc, int64_t *out) {
    int64_t good[CHAIN_EXP_MAX];
    int ng = 0;
    for (int i = 0; i < ch->nexp; i++) {
        int64_t e = ch->exp[i];
        double d = tm_years(ch->now, e) * 365.0;
        if (!(min_days <= d && d <= max_days)) continue;
        int n = 0;
        for (int j = 0; j < ch->nq; j++) if (ch->q[j].expiry == e && ch->q[j].bid > 0.0 && ch->q[j].ask > 0.0) n++;
        if (n >= min_quotes) good[ng++] = e;
    }
    int ns = 0;
    if (ng <= max_n) {
        for (int i = 0; i < ng; i++) out[ns++] = good[i];
    } else {
        int nh = first < ng ? first : ng;
        for (int i = 0; i < nh; i++) out[ns++] = good[i];
        int nt = ng - nh, m = max_n - nh;
        double lt[CHAIN_EXP_MAX];
        for (int i = 0; i < nt; i++) lt[i] = m_log(tm_years(ch->now, good[nh + i]));
        int pick[CHAIN_EXP_MAX], np = 0;
        for (int w = 0; w < m; w++) {                  /* np.linspace(lt[0], lt[-1], m), the nearest of each */
            /* numpy's linspace: i * (delta / (n - 1)) + start, the last one the end itself */
            double want = m > 1 ? (double)w * ((lt[nt - 1] - lt[0]) / (double)(m - 1)) + lt[0] : lt[0];
            if (m > 1 && w == m - 1) want = lt[nt - 1];
            int best = 0;
            for (int i = 1; i < nt; i++) if (m_fabs(lt[i] - want) < m_fabs(lt[best] - want)) best = i;
            int dup = 0;
            for (int i = 0; i < np; i++) if (pick[i] == best) dup = 1;
            if (!dup) pick[np++] = best;
        }
        for (int i = 1; i < np; i++) { int v = pick[i], j = i - 1; while (j >= 0 && pick[j] > v) { pick[j + 1] = pick[j]; j--; } pick[j + 1] = v; }
        while (np < m) {                               /* duplicates: the middle one of the unused */
            int rest[CHAIN_EXP_MAX], nr = 0;
            for (int i = 0; i < nt; i++) { int used = 0; for (int j = 0; j < np; j++) if (pick[j] == i) used = 1; if (!used) rest[nr++] = i; }
            pick[np++] = rest[nr / 2];
            for (int i = 1; i < np; i++) { int v = pick[i], j = i - 1; while (j >= 0 && pick[j] > v) { pick[j + 1] = pick[j]; j--; } pick[j + 1] = v; }
        }
        for (int i = 0; i < np; i++) out[ns++] = good[nh + pick[i]];
    }
    /* the expiries that must be there, each in place of the nearest other in log time */
    int64_t must[CHAIN_EXP_MAX];
    int nm = 0;
    for (int i = 0; i < ninc; i++) {
        int in_good = 0, dup = 0;
        for (int j = 0; j < ng; j++) if (good[j] == include[i]) in_good = 1;
        for (int j = 0; j < nm; j++) if (must[j] == include[i]) dup = 1;
        if (in_good && !dup) must[nm++] = include[i];
    }
    for (int i = 1; i < nm; i++) { int64_t v = must[i]; int j = i - 1; while (j >= 0 && must[j] > v) { must[j + 1] = must[j]; j--; } must[j + 1] = v; }
    for (int i = 0; i < nm; i++) {
        int in = 0;
        for (int j = 0; j < ns; j++) if (out[j] == must[i]) in = 1;
        if (in) continue;
        if (ns >= max_n) {
            int best = -1;
            double le = m_log(tm_years(ch->now, must[i])), bd = 0.0;
            for (int j = 0; j < ns; j++) {
                int is_must = 0;
                for (int t = 0; t < nm; t++) if (must[t] == out[j]) is_must = 1;
                if (is_must) continue;
                double d = m_fabs(m_log(tm_years(ch->now, out[j])) - le);
                if (best < 0 || d < bd) { best = j; bd = d; }
            }
            if (best < 0) break;
            for (int j = best; j + 1 < ns; j++) out[j] = out[j + 1];
            ns--;
        }
        out[ns++] = must[i];
    }
    for (int i = 1; i < ns; i++) { int64_t v = out[i]; int j = i - 1; while (j >= 0 && out[j] > v) { out[j + 1] = out[j]; j--; } out[j + 1] = v; }
    return ns;
}

/* thin(): at most max_two two-sided quotes evenly over the strikes, and on each side the wing_asks quotes with an
   ask alone nearest the money; marks kept[i] for the quotes kept (qs: the expiry's candidates, any order) */
static void thin(const quote_t *const *qs, int n, double F, int max_two, int wing_asks, int *kept) {
    static int two[256], lo[256], hi[256];
    int nt = 0, nl = 0, nh = 0;
    for (int i = 0; i < n; i++) {
        kept[i] = 0;
        if (qs[i]->bid > 0.0) two[nt++] = i;
        else if (qs[i]->strike < F) lo[nl++] = i;
        else hi[nh++] = i;
    }
    /* sorted by strike (stable: Python's sorted) */
    #define SORT_BY(arr, cnt, less) for (int a_ = 1; a_ < cnt; a_++) { int v_ = arr[a_], b_ = a_ - 1; \
        while (b_ >= 0 && less(arr[b_], v_)) { arr[b_ + 1] = arr[b_]; b_--; } arr[b_ + 1] = v_; }
    #define UP(x, y) (qs[x]->strike > qs[y]->strike)
    #define DOWN(x, y) (qs[x]->strike < qs[y]->strike)
    SORT_BY(two, nt, UP)
    SORT_BY(lo, nl, DOWN)
    SORT_BY(hi, nh, UP)
    if (nt > max_two) {                                /* np.unique(np.round(np.linspace(0, nt - 1, max_two))) */
        for (int w = 0; w < max_two; w++) {
            double v = max_two > 1 ? (double)w * ((double)(nt - 1) / (double)(max_two - 1)) : 0.0;
            if (max_two > 1 && w == max_two - 1) v = (double)(nt - 1);
            kept[two[(int)m_rint(v)]] = 1;
        }
    } else {
        for (int i = 0; i < nt; i++) kept[two[i]] = 1;
    }
    for (int i = 0; i < nl && i < wing_asks; i++) kept[lo[i]] = 1;
    for (int i = 0; i < nh && i < wing_asks; i++) kept[hi[i]] = 1;
}

int european_rows(const chain_t *ch, const carry_t *cr, const int64_t *exps, int nexp, double max_abs_k,
                  int max_two, int wing_asks, const quote_t *const *keep, int nkeep, int steps, row_t *rows,
                  int max_rows) {
    static const quote_t *qs[256];                      /* one expiry's quotes */
    static int kept[256], call[256], ok[256];
    static double k[256], mid[256], eep[256];
    int nr = 0;
    for (int x = 0; x < nexp; x++) {
        int64_t e = exps[x];
        double T = tm_years(ch->now, e);
        if (T <= 0) continue;
        double F = carry_F(cr, T), unit = carry_D(cr, T) * F;
        int n = 0;
        for (int i = 0; i < ch->nq && n < 256; i++) {
            const quote_t *q = &ch->q[i];
            if (q->expiry != e || !(q->ask > 0.0) || m_fabs(m_log(q->strike / F)) > max_abs_k) continue;
            if ((q->strike >= F) != (q->call != 0)) continue;           /* out of the money */
            qs[n++] = q;
        }
        if (max_two) {
            thin(qs, n, F, max_two, wing_asks, kept);
            for (int i = 0; i < n; i++) for (int j = 0; j < nkeep; j++) if (keep[j] == qs[i]) kept[i] = 1;
            int m = 0;
            for (int i = 0; i < n; i++) if (kept[i]) qs[m++] = qs[i];
            n = m;
        }
        if (!n) continue;
        for (int i = 0; i < n; i++) {
            k[i] = qs[i]->strike / F;
            call[i] = qs[i]->call;
#ifndef EUROPEAN_EXERCISE                       /* the premium's input (American options) */
            mid[i] = (qs[i]->bid > 0.0 ? 0.5 * (qs[i]->bid + qs[i]->ask) : qs[i]->ask) / unit;
#endif
        }
#ifdef EUROPEAN_EXERCISE                         /* European options (bitcoin): no early exercise to take off */
        for (int i = 0; i < n; i++) eep[i] = 0.0;
        (void)ok; (void)mid; (void)steps;
#else
        premium(k, call, mid, n, T, cr, 2, steps, eep, ok);
#endif
        for (int i = 0; i < n && nr < max_rows; i++) {
            const quote_t *q = qs[i];
            double pe = eep[i] * unit;
            double bid_e = q->bid > 0.0 ? (q->bid - pe > 0.0 ? q->bid - pe : 0.0) : 0.0;
            double ask_e = q->ask - pe > 1e-12 ? q->ask - pe : 1e-12;
            double mid_e = (bid_e > 0.0 ? 0.5 * (bid_e + ask_e) : ask_e) / unit;
            double w = implied_w(mid_e, k[i], call[i]);
            row_t *r = &rows[nr++];
            r->q = q; r->expiry = e; r->T = T; r->F = F; r->unit = unit; r->k = k[i]; r->eep = pe;
            r->bid_e = bid_e; r->ask_e = ask_e; r->mid = mid_e;
            r->iv = (m_isfinite(w) && q->bid > 0.0) ? sqrt(w / T) : M_NAN;
        }
    }
    return nr;
}
