/* The README's timing jobs (tools/jitter.py) on the board alone: the board's processor makes a job's words, starts the
   engine on the register bus, reads the results back and turns them into prices - what the computer's clients do over
   USB - with the computer out of it: the samples stay in the board's memory until every run is done.
   tools/jitter_alone.py builds this with the jobs' inputs (timing_jobs.h), loads it and reads the samples out; built
   for a computer (HOST_BUILD) the same jobs run on the bit-accurate simulators, for the results' hashes.

     JOBS_PDE   the PDE engine's processor builds: a filter observation (the build with the filter), the Heston solve
                and the Bates solve (the build with the jump unit)
     JOBS_RB    rough Bergomi's: the calibration solve, and of it the fit of the kernel's exponentials
     JOBS_LSV   LSV's: the fine and the coarse march

   Once every job is done, into the ring: per job "TJOB", its number, the runs, the hash of a run's results, how many
   runs gave another, the engine's status after the last one, and per run two words: its clock cycles, from the first
   word made to the last result had, and the engine's own count of its cycles; then "TEND" and 0 (or what failed). */
#include "lib/bus.h"
#include "lib/io.h"
#include "lib/mlib.h"
#include "timing_jobs.h"
#ifdef HOST_BUILD
#define NOW() ((uint32_t)io_clock())
#else
#include "soc.h"
#define NOW() SOC_CYCLES_LO
#endif

#ifndef WARM
#define WARM 5                                      /* runs before the timed ones */
#endif
enum { JOB_PF = 1, JOB_HESTON, JOB_BATES, JOB_RB, JOB_RB_FIT, JOB_FINE, JOB_COARSE };
#define MAGIC_JOB 0x544A4F42u                       /* "TJOB" */
#define MAGIC_END 0x54454E44u                       /* "TEND" */

static uint32_t samples[2 * (J_RUNS_ALL)];           /* per run: its cycles, the engine's */
static struct { int job, runs; uint32_t hash, differ, status; } done[4];
static int ndone, nsample;
static uint32_t status;                              /* the engine's, after a run */

/* ---- a hash of a run's results (FNV-1a over their words) ------------------------------------------------------- */
static uint32_t fnv;
static void h_word(uint32_t w) { for (int k = 0; k < 4; k++) { fnv = (fnv ^ (w & 0xFFu)) * 16777619u; w >>= 8; } }
#ifndef JOBS_LSV                                    /* (its results are words) */
static void h_doubles(const double *v, int n) {
    for (int i = 0; i < n; i++) {
        union { double d; uint32_t w[2]; } u = {v[i]};
        h_word(u.w[0]);
        h_word(u.w[1]);
    }
}
#endif

/* ---- one job: warm-up runs, then `runs` timed ones --------------------------------------------------------------
   run(i, &engine cycles) -> 0; hash() adds the run's results to the hash; vary: the inputs differ every time, one hash
   over all runs' results */
static int measure(int job, int runs, int (*run)(int, uint32_t *), void (*hash)(void), int vary) {
    uint32_t first = 0, differ = 0, e;
    io_progress(0x544A0000u | (uint32_t)job);
    for (int i = 0; i < WARM; i++) if (run(i, &e)) return job;
    fnv = 2166136261u;
    for (int i = 0; i < runs; i++) {
        uint32_t t0 = NOW();
        int r = run(WARM + i, &e);
        samples[nsample++] = NOW() - t0;
        samples[nsample++] = e;
        if (r) return job;
        if (!vary) fnv = 2166136261u;
        hash();
        if (!vary) {
            if (i == 0) first = fnv;
            else if (fnv != first) differ++;
        }
    }
    done[ndone].job = job;
    done[ndone].runs = runs;
    done[ndone].hash = vary ? fnv : first;
    done[ndone].status = status;
    done[ndone++].differ = differ;
    return 0;
}

#ifdef JOBS_PDE
#include "lib/pde.h"

static pde_client cl;
static double put[PDE_NQ_MAX], dput[PDE_NQ_MAX];
static void hash_pde(void) { h_doubles(put, J_NQ); h_doubles(dput, J_NQ); }
static int run_heston(int i, uint32_t *e) {
    (void)i;
    static const pde_params p = J_HESTON;
    int r = pde_solve(&cl, &p, put, dput);
    *e = cl.last_cycles;
    status = cl.last_status;
    return r;
}
static int run_bates(int i, uint32_t *e) {
    (void)i;
    static const pde_params p = J_BATES;
    int r = pde_solve(&cl, &p, put, dput);
    *e = cl.last_cycles;
    status = cl.last_status;
    return r;
}

/* ---- the particle filter: one observation, host/hestonfpga/pf.py run (model/pf_fixed.py make_obs) ----------------- */
#define PF_BASE   0x4000u
#define PF_CTRL   (PF_BASE + 0)
#define PF_L0     (PF_BASE + 1)
#define PF_NOBS   (PF_BASE + 3)
#define PF_CYCLES (PF_BASE + 5)
#define PF_LOG    (PF_BASE + 0x1000u)
#define PF_OBS    (PF_BASE + 0x2000u)
#define LN2    0.69314718055994530942
#define LN2X2  (2.0 * LN2)

static double pf_v, pf_sd;
static uint32_t pf_log[2];
static const double pf_par[4] = J_PF_PAR;                        /* kappa, theta, sigma, rho */

static int32_t clip32(double v) {
    if (v < -2147483648.0) return -2147483647 - 1;
    if (v > 2147483647.0) return 2147483647;
    return (int32_t)v;
}

static void pf_start(void) {
    static const uint32_t w[4] = J_PF_INIT;                      /* L0, the spread, nothing, the seed */
    bus_write_n(PF_L0, w, 4);
    bus_write(PF_CTRL, 1);
    bus_wait(BUS_BUSY_FILTER);
}

static int run_pf(int i, uint32_t *e) {
    const double dt = J_PF_DT, r = J_PF_R[i];
    const double kappa = pf_par[0], theta = pf_par[1], sigma = pf_par[2], rho = pf_par[3];
    double y = r / sqrt(dt);
    double yc = y * y / LN2X2;
    double ly = yc < 5.877471754111438e-39 ? -128.0 : m_log(yc) / LN2;
    if (ly < -128.0) ly = -128.0;
    uint32_t w[4];
    w[0] = (uint32_t)clip32(m_rint(ly * 16777216.0));
    double c1 = -(kappa * theta - 0.5 * sigma * sigma) * dt / LN2X2;
    double c2 = -sigma * rho * sqrt(dt) / LN2X2;
    w[1] = (uint32_t)clip32(m_rint((c1 + c2 * y) * 2147483648.0));
    w[2] = (uint32_t)clip32(m_rint(kappa * dt / LN2X2 * 2147483648.0));
    double c3 = m_rint(sigma * sqrt((1.0 - rho * rho) * dt) / LN2X2 * 4294967296.0);
    w[3] = c3 < 0.0 ? 0u : c3 > 4294967295.0 ? 0xFFFFFFFFu : (uint32_t)c3;
    bus_write_n(PF_OBS, w, 4);
    if (J_PF_HAS_JUMPS) bus_write(PF_BASE + 8, 0);
    bus_write(PF_NOBS, 1);
    bus_write(PF_CTRL, 2);
    bus_wait(BUS_BUSY_FILTER);
    uint32_t degenerate;
    bus_read_q(PF_CYCLES, e, 1);
    bus_read_q(PF_BASE + 7, &degenerate, 1);
    bus_read_q(PF_LOG, pf_log, 2);
    bus_sync();
    double mean = (double)(int32_t)pf_log[0] / 67108864.0, m2 = (double)pf_log[1] / 4194304.0;
    pf_v = m_exp(-2.0 * mean * LN2);
    double s = m2 - mean * mean;
    pf_sd = sqrt(s > 0.0 ? s : 0.0);
    return 0;
}
static void hash_pf(void) { h_word(pf_log[0]); h_word(pf_log[1]); }

static int jobs(void) {
    int r;
    if ((r = pde_init(&cl, PDE_GRID_AUTO, 50, 0))) return 100;
    static const double T[] = J_T, x[] = J_X;
    static const int idx[] = J_IDX;
    if (J_RUNS_PF) {
        pf_start();
        if ((r = measure(JOB_PF, J_RUNS_PF, run_pf, hash_pf, 1))) return r;
    }
    if (J_RUNS_HESTON) {
        if (pde_load_chain(&cl, T, J_NT, x, idx, J_NQ, 0.0)) return 101;
        if ((r = measure(JOB_HESTON, J_RUNS_HESTON, run_heston, hash_pde, 0))) return r;
    }
    if (J_RUNS_BATES) {
        if (pde_load_chain(&cl, T, J_NT, x, idx, J_NQ, J_LAM_MAX)) return 102;
        if ((r = measure(JOB_BATES, J_RUNS_BATES, run_bates, hash_pde, 0))) return r;
    }
    return 0;
}
#endif

#ifdef JOBS_RB
#include "lib/rb.c"                                 /* (its kernel fit timed by itself as well) */

static rb_cfg cfg;
static rb_sched sch;
static rb_hist hist[RB_NSEG_MAX];
static rb_result res;
static double price[RB_Q_MAX], iv[RB_Q_MAX];
static const double J_K_[] = J_K;
static const int J_SEG_[] = J_SEG, J_CALL_[] = J_CALL;
static const rb_params par = {J_RB_H, J_RB_ETA, J_RB_RHO, J_XI0};

static int run_rb(int i, uint32_t *e) {
    (void)i;
    int r = rb_solve(&cfg, &sch, &par, J_NPATHS, 0x5EED1234u, 1, hist, J_K_, J_SEG_, J_CALL_, J_NQ, price, iv, &res);
    *e = res.cycles;
    status = res.status;
    return r;
}
static void hash_rb(void) { h_doubles(price, J_NQ); h_doubles(iv, J_NQ); }

static soe_t fit;
static int run_fit(int i, uint32_t *e) {            /* as make_words asks for it */
    (void)i;
    double hmin = M_INF;
    for (int s = 0; s < sch.nseg; s++) { double h = seg_h(&sch, s); if (h < hmin) hmin = h; }
    double tau_max = sch.T[sch.nseg - 1], tau_min = hmin;
    if (tau_min >= tau_max) tau_min = 0.5 * tau_max;
    soe_fit(par.H, tau_min, tau_max, cfg.NF, &fit);
    *e = status = 0;
    return 0;
}
static void hash_fit(void) { h_doubles(fit.lam, fit.nf); h_doubles(fit.w, fit.nf); }

static int jobs(void) {
    int r;
    static const double T[] = J_T;
    if (rb_init(&cfg)) return 100;
    if (rb_schedule(T, J_NT, 32, cfg.P > 4 ? cfg.P : 4, &sch)) return 101;
    rb_plan_hist(&sch, par.xi0, J_K_, J_SEG_, J_NQ, hist);
    if ((r = measure(JOB_RB, J_RUNS_RB, run_rb, hash_rb, 0))) return r;
    return measure(JOB_RB_FIT, J_RUNS_RB, run_fit, hash_fit, 0);
}
#endif

#ifdef JOBS_LSV
#include "lib/lsv.h"

static const lsv_sv sv = J_SV;
static const lsv_smiles sm = {J_NE, J_T, J_SVI};
static const lsv_march fine = J_FINE, coarse = J_COARSE;
static const double J_K_[] = J_K;                   /* every expiry's quotes in turn */
static const int J_CALL_[] = J_CALL, J_FROM_[] = J_FROM;
static lsv_quote quotes[LSV_QUOTE_MAX];
static const lsv_quote *qp[LSV_SMILE_MAX];
static int qn[LSV_SMILE_MAX], ntot;
static uint32_t prices[LSV_QUOTE_MAX];
static lsv_result res;

static void prepare(const lsv_march *m) {           /* the quotes' weights, once, as the Python's program holds them */
    ntot = 0;
    for (int r = 0; r < m->nexp; r++) {
        int e = m->exps[r];
        qp[r] = quotes + ntot;
        qn[r] = J_FROM_[e + 1] - J_FROM_[e];
        for (int j = 0; j < qn[r]; j++)
            lsv_make_quote(m->profile, J_K_[J_FROM_[e] + j], J_CALL_[J_FROM_[e] + j], &quotes[ntot++]);
    }
}
static int march(const lsv_march *m, uint32_t *e) {
    int r = lsv_run(m, &sv, sm.T, &sm, qp, qn, 1.0, prices, &res);
    *e = res.cycles;
    status = res.status;
    return r;
}
static int run_fine(int i, uint32_t *e) { (void)i; return march(&fine, e); }
static int run_coarse(int i, uint32_t *e) { (void)i; return march(&coarse, e); }
static void hash_lsv(void) { for (int q = 0; q < ntot; q++) h_word(prices[q]); }

static int jobs(void) {
    int r;
    if (lsv_check()) return 100;
    prepare(&fine);
    if ((r = measure(JOB_FINE, J_RUNS_FINE, run_fine, hash_lsv, 0))) return r;
    prepare(&coarse);
    return measure(JOB_COARSE, J_RUNS_COARSE, run_coarse, hash_lsv, 0);
}
#endif

#ifdef HOST_BUILD
int strategy_main(void) {                           /* sw/host/main_host.c's */
#else
int main(void) {
#endif
    int r = jobs(), at = 0;
    io_progress(0x544AFFFFu);
    for (int j = 0; j < ndone; j++) {
        io_put_word(MAGIC_JOB);
        io_put_word((uint32_t)done[j].job);
        io_put_word((uint32_t)done[j].runs);
        io_put_word(done[j].hash);
        io_put_word(done[j].differ);
        io_put_word(done[j].status);
        for (int i = 0; i < 2 * done[j].runs; i++) io_put_word(samples[at++]);
    }
    io_put_word(MAGIC_END);
    io_put_word((uint32_t)r);
    return r;
}
