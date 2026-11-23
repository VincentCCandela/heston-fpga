/* The PDE engine (Heston, Bates) from the pipeline: host/hestonfpga/pde.py's PdeClient in C, the same words on the
   bus (tools/check_pde_c.py checks them against the Python's), on the calendar clock and with one jump law (the
   lighter board version: no business-time clock, no jump law per expiry interval; docs/all_on_board.md).

     pde_client c;  pde_init(&c, PDE_GRID_AUTO, 50, 1);        // grid, total steps, otm
     pde_load_chain(&c, T, nT, x, idx, nq, lam_max);            // expiries (years), x = ln(F/K), expiry of each
     pde_solve(&c, &params, p, dp);                             // undiscounted puts p = E[(K - F_T)^+] / K, dp/dv0
   A function returns 0, or a negative PDE_E* code (and leaves the device as it was). */
#ifndef SW_LIB_PDE_H
#define SW_LIB_PDE_H
#include <stdint.h>

#define PDE_NQ_MAX   256
#define PDE_NSEG_MAX 16
#define PDE_GRID_AUTO (-1)

enum { PDE_OK = 0, PDE_EARG = -1, PDE_ERANGE = -2, PDE_ENOJUMP = -3, PDE_ESTEPS = -4, PDE_EGRID = -5,
       PDE_EV0 = -6, PDE_ELAM = -7, PDE_EDRIFT = -8, PDE_EKAPPA = -9, PDE_EFIT = -10 };

typedef struct { double kappa, theta, sigma, rho, v0, lam, mu_j, delta; } pde_params;

typedef struct {
    double dt; int nsteps; int hv; double theta;                   /* adi_float.Segment */
} pde_seg;

typedef struct {
    int nsteps, hv, e;                                             /* builder_fixed.HostSegment */
    uint32_t mdt, thm;
} pde_hseg;

typedef struct {
    int grid_choice, total_steps, otm;
    int jump_lanes, profiles, seg_laws;
    int grid;                                                      /* the profile the chain was loaded on */
    int nT; double T[PDE_NSEG_MAX - 1];
    int nq; double x[PDE_NQ_MAX]; int seg_of[PDE_NQ_MAX]; double side[PDE_NQ_MAX], z[PDE_NQ_MAX];
    int order[PDE_NQ_MAX];                                         /* device row k holds the caller's quote order[k] */
    int nseg; pde_seg sched[PDE_NSEG_MAX]; pde_hseg hs[PDE_NSEG_MAX];
    double lam_max;
    int jump_on; double jl_lam, jl_mu, jl_delta;                   /* the jump state the device holds */
    uint32_t last_status, last_cycles;
    int solves;
} pde_client;

int pde_init(pde_client *c, int grid, int total_steps, int otm);
int pde_load_chain(pde_client *c, const double *T, int nT, const double *x, const int *expiry_index, int nq,
                   double lam_max);
int pde_solve(pde_client *c, const pde_params *p, double *put, double *dput_dv0);
/* the grid's x range a quote may use, and the v0 range: for the callers' checks */
double pde_x_limit(const pde_client *c);
#endif
