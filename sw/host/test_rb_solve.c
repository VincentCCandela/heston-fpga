/* A rough Bergomi solve from sw/lib/rb.c on a device (the board, or the bit-accurate simulator: sim:rb), for
   tools/check_rb_c.py: reads a case on stdin as sw/host/test_rb.c does, prints the kernel's exponentials, the
   engine's status and every quote's price (units of the forward) and implied vol. */
#include <stdio.h>
#include <string.h>
#include "lib/rb.h"
#include "host/bus_host.h"

int main(int argc, char **argv) {
    bus_open(argc > 1 ? argv[1] : "sim:rb");
    rb_cfg cfg;
    if (rb_init(&cfg)) { printf("INIT -1\n"); return 1; }
    rb_params p = {0};
    double T[RB_NSEG_MAX], k[RB_Q_MAX];
    int n = 0, nq = 0, seg[RB_Q_MAX], call[RB_Q_MAX], per = 32, npaths = 1 << 14;
    unsigned seed = 0x5EED1234u;
    char tag[16];
    while (scanf("%15s", tag) == 1) {
        if (!strcmp(tag, "CFG")) { int a, b, c; if (scanf("%d %d %d", &a, &b, &c) != 3) return 2; }
        else if (!strcmp(tag, "P")) { if (scanf("%la %la %la", &p.H, &p.eta, &p.rho) != 3) return 2; }
        else if (!strcmp(tag, "E")) { if (scanf("%la %la", &T[n], &p.xi0[n]) != 2) return 2; n++; }
        else if (!strcmp(tag, "Q")) { if (scanf("%d %la %d", &seg[nq], &k[nq], &call[nq]) != 3) return 2; nq++; }
        else if (!strcmp(tag, "RUN")) { if (scanf("%d %d %u", &per, &npaths, &seed) != 3) return 2; }
        else return 2;
    }
    rb_sched sch;
    if (rb_schedule(T, n, per, cfg.P > 4 ? cfg.P : 4, &sch)) { printf("SCHED -1\n"); return 0; }
    rb_hist hist[RB_NSEG_MAX];
    rb_plan_hist(&sch, p.xi0, k, seg, nq, hist);
    static double price[RB_Q_MAX], iv[RB_Q_MAX];
    rb_result res;
    int rc = rb_solve(&cfg, &sch, &p, npaths, seed, 1, hist, k, seg, call, nq, price, iv, &res);
    double lam[RB_NF_MAX], w[RB_NF_MAX], err;
    int nf;
    rb_last_soe(lam, w, &nf, &err);
    printf("RC %d %u %u %d\n", rc, res.status, res.cycles, res.npaths);
    printf("SOE %d %a", nf, err);
    for (int l = 0; l < nf; l++) printf(" %a %a", lam[l], w[l]);
    printf("\n");
    for (int q = 0; q < nq; q++) printf("PX %a %a\n", price[q], iv[q]);
    return 0;
}
