/* A rough Bergomi solve's words from sw/lib/rb.c for tools/check_rb_c.py: reads a case on stdin (the build, the
   expiries, the parameters, the quotes), prints the schedule, the histogram plan, the kernel's exponentials and
   every word written (a bus that records them; the engine answers with its ID and empty histograms). */
#include <stdio.h>
#include <string.h>
#include "lib/bus.h"
#include "lib/rb.h"

static uint32_t mem[65536];
static unsigned char set[65536];
void bus_write(uint16_t a, uint32_t v) { mem[a] = v; set[a] = 1; }
void bus_write_n(uint16_t a, const uint32_t *v, int n) { for (int i = 0; i < n; i++) bus_write((uint16_t)(a + i), v[i]); }
static uint32_t rd(uint16_t a) { return a == 0x0008 ? 0x52425247u : ((a >= 0x4000 && (a & 3) == 0) ? 1u : 0u); }
uint32_t bus_read(uint16_t a) { return rd(a); }
void bus_read_n(uint16_t a, uint32_t *v, int n) { for (int i = 0; i < n; i++) v[i] = rd((uint16_t)(a + i)); }
void bus_wait(uint32_t m) { (void)m; }
void bus_read_q(uint16_t a, uint32_t *d, int n) { for (int i = 0; i < n; i++) d[i] = rd((uint16_t)(a + i)); }
void bus_sync(void) {}

int main(void) {
    rb_cfg cfg = {6, 8, 5};
    rb_params p = {0};
    double T[RB_NSEG_MAX], k[RB_Q_MAX];
    int n = 0, nq = 0, seg[RB_Q_MAX], call[RB_Q_MAX], per = 32, npaths = 1 << 14;
    unsigned seed = 0x5EED1234u;
    char tag[16];
    while (scanf("%15s", tag) == 1) {
        if (!strcmp(tag, "CFG")) { if (scanf("%d %d %d", &cfg.P, &cfg.NF, &cfg.LNM) != 3) return 2; }
        else if (!strcmp(tag, "P")) { if (scanf("%la %la %la", &p.H, &p.eta, &p.rho) != 3) return 2; }
        else if (!strcmp(tag, "E")) { if (scanf("%la %la", &T[n], &p.xi0[n]) != 2) return 2; n++; }
        else if (!strcmp(tag, "Q")) { if (scanf("%d %la %d", &seg[nq], &k[nq], &call[nq]) != 3) return 2; nq++; }
        else if (!strcmp(tag, "RUN")) { if (scanf("%d %d %u", &per, &npaths, &seed) != 3) return 2; }
        else return 2;
    }
    rb_sched sch;
    if (rb_schedule(T, n, per, cfg.P > 4 ? cfg.P : 4, &sch)) { printf("SCHED -1\n"); return 0; }
    printf("SCHED");
    for (int s = 0; s < n; s++) printf(" %d", sch.nsteps[s]);
    printf("\n");
    rb_hist hist[RB_NSEG_MAX];
    rb_plan_hist(&sch, p.xi0, k, seg, nq, hist);
    for (int s = 0; s < n; s++) printf("HIST %d %a\n", hist[s].sh, hist[s].x0);
    static double price[RB_Q_MAX], iv[RB_Q_MAX];
    rb_result res;
    int rc = rb_solve(&cfg, &sch, &p, npaths, seed, 1, hist, k, seg, call, nq, price, iv, &res);
    printf("RC %d\n", rc);
    double lam[RB_NF_MAX], w[RB_NF_MAX], err;
    int nf;
    rb_last_soe(lam, w, &nf, &err);
    printf("SOE %d %a", nf, err);
    for (int l = 0; l < nf; l++) printf(" %a %a", lam[l], w[l]);
    printf("\n");
    for (int a = 1; a < 65536; a++) if (set[a]) printf("W %d %u\n", a, mem[a]);
    return 0;
}
