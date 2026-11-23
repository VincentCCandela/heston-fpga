/* The LSV marches' words from sw/lib/lsv.c for tools/check_lsv_c.py: reads a case on stdin, prints each march of
   its plan (and the fit's march) with its segments and every word it would write to the engine, on a bus that
   records them (the engine reports each march done), to set against lsv/host/lsvfpga/program.py's words. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "lib/bus.h"
#include "lib/lsv.h"

static uint32_t mem[65536];
static unsigned char set[65536];
void bus_write(uint16_t a, uint32_t v) { mem[a] = v; set[a] = 1; }
void bus_write_n(uint16_t a, const uint32_t *v, int n) {
    for (int i = 0; i < n; i++) bus_write((uint16_t)(a + i), v[i]);
}
uint32_t bus_read(uint16_t a) { return a == 0x12 ? 0x4C535646u : 0u; }
void bus_read_n(uint16_t a, uint32_t *v, int n) { for (int i = 0; i < n; i++) v[i] = bus_read((uint16_t)(a + i)); }
void bus_wait(uint32_t m) { (void)m; }
void bus_read_q(uint16_t a, uint32_t *d, int n) { for (int i = 0; i < n; i++) d[i] = (a + i == 0) ? 2u : 0u; }
void bus_sync(void) {}

#define QPE 64                                     /* quotes per expiry in a case */
static double qk[LSV_SMILE_MAX][QPE];
static int qc[LSV_SMILE_MAX][QPE], nq[LSV_SMILE_MAX];
static lsv_quote qs[LSV_SMILE_MAX][QPE];
static uint32_t prices[LSV_QUOTE_MAX];

static int run(const char *what, const lsv_march *m, const lsv_sv *p, const lsv_smiles *sm, double lam) {
    const lsv_quote *qp[LSV_SMILE_MAX];
    int qn[LSV_SMILE_MAX];
    for (int r = 0; r < m->nexp; r++) {
        int e = m->exps[r];
        for (int j = 0; j < nq[e]; j++) lsv_make_quote(m->profile, qk[e][j], qc[e][j], &qs[r][j]);
        qp[r] = qs[r];
        qn[r] = nq[e];
    }
    memset(set, 0, sizeof set);
    lsv_result res;
    int rc = lsv_run(m, p, sm->T, sm, qp, qn, lam, prices, &res);
    printf("MARCH %s %d %d %d %d %d", what, rc, m->profile, m->first, m->nseg, m->nexp);
    for (int k = 0; k < m->nexp; k++) printf(" %d", m->exps[k]);
    printf("\n");
    for (int s = 0; s < m->nseg; s++)
        printf("SEG %a %d %d %a\n", m->seg[s].dt, m->seg[s].nsteps, m->seg[s].hv, m->seg[s].theta);
    for (int a = 0; a < 65536; a++) if (set[a]) printf("W %d %u\n", a, mem[a]);
    printf("END\n");
    return rc;
}

int main(void) {
    lsv_sv p = {0};
    static lsv_smiles sm;
    double lam = 1.0, cut = 1000.0;
    int fine = 300, coarse = 200, fit_steps = 100, nfit = 0, fit_idx[LSV_SMILE_MAX];
    char tag[16];
    while (scanf("%15s", tag) == 1) {
        if (!strcmp(tag, "SV")) {
            if (scanf("%la %la %la %la %la", &p.kappa, &p.theta, &p.xi, &p.rho, &p.v0) != 5) return 2;
        } else if (!strcmp(tag, "LAM")) {
            if (scanf("%la", &lam) != 1) return 2;
        } else if (!strcmp(tag, "STEPS")) {
            if (scanf("%d %d %la %d", &fine, &coarse, &cut, &fit_steps) != 4) return 2;
        } else if (!strcmp(tag, "E")) {
            int e = sm.n++;
            if (scanf("%la %la %la %la %la %la", &sm.T[e], &sm.svi[e][0], &sm.svi[e][1], &sm.svi[e][2],
                      &sm.svi[e][3], &sm.svi[e][4]) != 6) return 2;
        } else if (!strcmp(tag, "Q")) {
            int e, call;
            double k;
            if (scanf("%d %la %d", &e, &k, &call) != 3 || e < 0 || e >= LSV_SMILE_MAX || nq[e] >= QPE) return 2;
            qk[e][nq[e]] = k;
            qc[e][nq[e]] = call;
            nq[e]++;
        } else if (!strcmp(tag, "FIT")) {
            if (scanf("%d", &nfit) != 1) return 2;
            for (int k = 0; k < nfit; k++) if (scanf("%d", &fit_idx[k]) != 1) return 2;
        } else {
            return 2;
        }
    }
    static lsv_march ms[4];
    int nm = lsv_plan(sm.T, sm.n, &p, &sm, fine, coarse, cut, ms);
    printf("PLAN %d\n", nm);
    for (int i = 0; i < nm; i++) run(ms[i].name == 0 ? "short" : ms[i].name == 1 ? "fine" : "coarse", &ms[i], &p,
                                     &sm, 1.0);
    if (nfit) {
        static lsv_march fm;
        int r = lsv_fit_march(sm.T, sm.n, &p, fit_idx, nfit, fit_steps, &fm);
        if (r) { printf("FITPLAN %d\n", r); return 0; }
        const lsv_quote *qp[LSV_SMILE_MAX];
        int qn[LSV_SMILE_MAX];
        for (int r2 = 0; r2 < fm.nexp; r2++) {
            int e = fm.exps[r2];
            for (int j = 0; j < nq[e]; j++) lsv_make_quote(fm.profile, qk[e][j], qc[e][j], &qs[r2][j]);
            qp[r2] = qs[r2];
            qn[r2] = nq[e];
        }
        memset(set, 0, sizeof set);
        lsv_result res;
        int rc = lsv_run(&fm, &p, sm.T, 0, qp, qn, lam, prices, &res);
        printf("MARCH fit %d %d %d %d %d", rc, fm.profile, fm.first, fm.nseg, fm.nexp);
        for (int k = 0; k < fm.nexp; k++) printf(" %d", fm.exps[k]);
        printf("\n");
        for (int s = 0; s < fm.nseg; s++)
            printf("SEG %a %d %d %a\n", fm.seg[s].dt, fm.seg[s].nsteps, fm.seg[s].hv, fm.seg[s].theta);
        for (int a = 0; a < 65536; a++) if (set[a]) printf("W %d %u\n", a, mem[a]);
        printf("END\n");
    }
    return 0;
}
