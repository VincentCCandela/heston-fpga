/* The C PDE client (sw/lib/pde.c) on a chain and solves from a file, for tools/check_pde_c.py:
       pde_test DEVICE SPEC        (DEVICE: sim:heston, /dev/ttyUSB0, ...)
   SPEC: "grid G steps N otm O", "chain nT T... nq x_0 idx_0 ... lam_max L", then "solve kappa theta sigma rho v0
   lam mu delta" lines.  Prints per solve its return code, status and cycles, then the prices and v0-derivatives. */
#include <stdio.h>
#include <stdlib.h>
#include "lib/pde.h"
#include "lib/bus.h"
#include "host/bus_host.h"

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: pde_test DEVICE SPEC\n"); return 2; }
    FILE *f = fopen(argv[2], "r");
    if (!f) { perror(argv[2]); return 2; }
    bus_open(argv[1]);
    int grid, steps, otm, nT, nq;
    static double T[16], x[256], p[256], dp[256], lam_max;
    static int idx[256];
    if (fscanf(f, " grid %d steps %d otm %d", &grid, &steps, &otm) != 3) return 3;
    pde_client c;
    printf("init %d\n", pde_init(&c, grid, steps, otm));
    if (fscanf(f, " chain %d", &nT) != 1) return 3;
    for (int k = 0; k < nT; k++) if (fscanf(f, "%lf", &T[k]) != 1) return 3;
    if (fscanf(f, "%d", &nq) != 1) return 3;
    for (int n = 0; n < nq; n++) if (fscanf(f, "%lf %d", &x[n], &idx[n]) != 2) return 3;
    if (fscanf(f, " lam_max %lf", &lam_max) != 1) return 3;
    printf("load %d grid %d nseg %d\n", pde_load_chain(&c, T, nT, x, idx, nq, lam_max), c.grid, c.nseg);
    pde_params q;
    while (fscanf(f, " solve %lf %lf %lf %lf %lf %lf %lf %lf", &q.kappa, &q.theta, &q.sigma, &q.rho, &q.v0, &q.lam,
                  &q.mu_j, &q.delta) == 8) {
        int r = pde_solve(&c, &q, p, dp);
        printf("solve %d status %u cycles %u\n", r, c.last_status, c.last_cycles);
        if (r) continue;
        for (int n = 0; n < nq; n++) printf("%.17g %.17g\n", p[n], dp[n]);
    }
    bus_close();
    return 0;
}
