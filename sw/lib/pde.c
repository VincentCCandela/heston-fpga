/* The PDE engine (Heston, Bates): host/hestonfpga/pde.py's PdeClient in C (sw/lib/pde.h), its words computed as
   the Python's model modules compute them (model/adi_float.py schedule_for, model/bates_float.py schedule_for,
   model/builder_fixed.py HostParams and HostSegment, model/engine_model.py make_quotes and v_weights,
   model/jump_fixed.py JumpWords and lmd_word), on the grids of sw/lib/gen/pde_grid.h. */
#include "pde.h"
#include "bus.h"
#include "mlib.h"
#include "gen/pde_grid.h"

#define REG_CTRL   0x000
#define REG_S2     0x001
#define REG_NSEG   0x005
#define REG_J0     0x007
#define REG_CYCLES 0x010
#define REG_MODE   0x012
#define REG_JMU    0x013
#define REG_CAPS   0x017
#define SCHED      0x100
#define QUOTE      0x400
#define RESULT     0x1000
#define FLAGS      0x1Cu                 /* STATUS: datapath overflow, builder clamp, jump kernel clamp */

#define SHORT_BELOW_DAYS 10.0
#define LAMDT_MAX   1.0
#define SHIFT_MAX   0.5
#define LAMDT_CLOCK 2.0
#define KAPPA_LO    0.05
#define KAPPA_HI    31.9
#define DELTA_MIN   0.004
#define DELTA_MAX   0.5
#define MU_MAX      0.75
#define EXP_MAX     15
#define TWO(n)      ((double)(1ull << (n)))

/* ---- fixed point, as model/fixed.py's to_fix: round half to even, w-bit two's complement ----------------------- */
static int to_fix(double a, int F, int w, int64_t *q) {
    double v = m_rint(a * TWO(F));
    double hi = (double)((1ll << (w - 1)) - 1), lo = -(double)(1ll << (w - 1));
    if (!(v >= lo && v <= hi)) return PDE_ERANGE;
    *q = (int64_t)v;
    return 0;
}

/* ---- the grid: bracket and lagrange4 of model/grid.py ----------------------------------------------------------- */
static int bracket(const double *nodes, int n, double x) {
    int k = 0;
    while (k < n && nodes[k] < x) k++;                  /* np.searchsorted(nodes, x): the nodes below x */
    k -= 1;
    k -= 1;
    if (k < 0) k = 0;
    if (k > n - 4) k = n - 4;
    return k;
}

static void lagrange4(const double *xs, double x, double w[4]) {
    for (int a = 0; a < 4; a++) {
        w[a] = 1.0;
        for (int b = 0; b < 4; b++)
            if (a != b) w[a] *= (x - xs[b]) / (xs[a] - xs[b]);
    }
}

/* engine_model.weights_fix: 4 weights in Q2.25 that sum to exactly one */
static int weights_fix(const double *nodes, int n, double x, int *i0, int32_t q[4]) {
    double w[4];
    int64_t v[4], sum = 0;
    *i0 = bracket(nodes, n, x);
    lagrange4(nodes + *i0, x, w);
    int big = 0;
    for (int a = 0; a < 4; a++) {
        if (to_fix(w[a], 25, 27, &v[a])) return PDE_ERANGE;
        sum += v[a];
        if (m_fabs(w[a]) > m_fabs(w[big])) big = a;
    }
    v[big] += (1ll << 25) - sum;
    for (int a = 0; a < 4; a++) q[a] = (int32_t)v[a];
    return 0;
}

/* ---- the schedule: adi_float.schedule_for, then bates_float.schedule_for's cap on the step ------------------------ */
static double np_round(double x) { return m_rint(x); }    /* numpy rounds half to even */

/* numpy's sum of doubles (pairwise_sum in its loops): left to right below 8 terms, else 8 running sums */
static double np_sum(const double *a, int n) {
    if (n < 8) {
        double r = 0.0;
        for (int i = 0; i < n; i++) r += a[i];
        return r;
    }
    if (n <= 128) {
        double r[8];
        int i;
        for (int j = 0; j < 8; j++) r[j] = a[j];
        for (i = 8; i < n - (n % 8); i += 8)
            for (int j = 0; j < 8; j++) r[j] += a[i + j];
        double res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
        for (; i < n; i++) res += a[i];
        return res;
    }
    int n2 = n / 2;
    n2 -= n2 % 8;
    return np_sum(a, n2) + np_sum(a + n2, n - n2);
}

static int schedule_for(const double *T, int nT, int total_steps, double max_dt, double damp_dt_max,
                        double min_dt, pde_seg *out, int *nseg) {
    const int damping_steps = 2, min_steps = 2;
    double edges[PDE_NSEG_MAX + 1], w[PDE_NSEG_MAX], wsum = 0.0;
    int n[PDE_NSEG_MAX];
    edges[0] = 0.0;
    for (int k = 0; k < nT; k++) edges[k + 1] = T[k];
    for (int k = 0; k < nT; k++) { w[k] = sqrt(edges[k + 1]) - sqrt(edges[k]); }
    wsum = np_sum(w, nT);
    int budget = total_steps - damping_steps, s = 0;
    for (int k = 0; k < nT; k++) {
        double r = np_round((double)budget * w[k] / wsum);
        n[k] = r > (double)min_steps ? (int)r : min_steps;
        s += n[k];
    }
    while (s > budget) {
        int a = 0;
        for (int k = 1; k < nT; k++) if (n[k] > n[a]) a = k;
        n[a] -= 1; s -= 1;
    }
    while (s < budget) {
        int a = 0;
        for (int k = 1; k < nT; k++) if (w[k] / n[k] > w[a] / n[a]) a = k;
        n[a] += 1; s += 1;
    }
    if (min_dt > 0.0) {
        for (int k = 0; k < nT; k++) {
            double span = edges[k + 1] - edges[k];
            int cap = k == 0 ? (int)m_floor(span / (2.0 * min_dt) + 1e-9) - (damping_steps + 1) / 2
                             : (int)m_floor(span / min_dt + 1e-9);
            if (cap < 1) return PDE_ESTEPS;
            if (n[k] > cap) n[k] = cap;
        }
    }
    double first_dt = (edges[1] - edges[0]) / (n[0] + damping_steps / 2.0);
    int nd = damping_steps;
    if (damp_dt_max > 0.0 && first_dt / 2.0 > damp_dt_max)
        nd = (int)m_ceil(damping_steps * first_dt / 2.0 / damp_dt_max - 1e-9);
    const double theta_hv = 0.5 + sqrt(3.0) / 6.0;
    int m = 0;
    out[m++] = (pde_seg){damping_steps * first_dt / 2.0 / nd, nd, 0, 1.0};
    out[m++] = (pde_seg){first_dt, n[0], 1, theta_hv};
    for (int k = 1; k < nT; k++) out[m++] = (pde_seg){(edges[k + 1] - edges[k]) / n[k], n[k], 1, theta_hv};
    if (max_dt > 0.0) {
        for (int k = 0; k < m; k++) {
            if (out[k].dt > max_dt) {
                double span = out[k].dt * out[k].nsteps;
                int nn = (int)m_ceil(span / max_dt - 1e-9);
                out[k].dt = span / nn;
                out[k].nsteps = nn;
            }
        }
    }
    *nseg = m;
    return 0;
}

/* adi_fixed.block_exponent: e with dt 2^e in [0.5, 1) */
static int block_exponent(double dt, int *e) {
    if (!(dt > 0.0 && dt < 1.0)) return PDE_ESTEPS;
    int k = 0;
    double m = dt;
    while (m < 0.5) { m *= 2.0; k++; }                 /* exact: scaling by two */
    if (k > EXP_MAX) return PDE_ESTEPS;
    *e = k;
    return 0;
}

static int host_segment(const pde_seg *s, pde_hseg *h) {
    int e, r;
    if ((r = block_exponent(s->dt, &e))) return r;
    double m = s->dt * TWO(e);
    int64_t mdt, thm;
    if (to_fix(m, 25, 27, &mdt) || to_fix(s->theta * m, 25, 27, &thm)) return PDE_ERANGE;
    h->nsteps = s->nsteps; h->hv = s->hv; h->e = e;
    h->mdt = (uint32_t)mdt; h->thm = (uint32_t)thm;
    return 0;
}

/* jump_fixed.lmd_word: lam dt 2^e / 3 in Q7.20 */
static int lmd_word(double lam, double dt, int e, uint32_t *w) {
    double x = lam * dt * TWO(e) / 3.0;
    double q = m_rint(x * TWO(20));
    if (!(q >= 0.0 && q < TWO(26))) return PDE_ERANGE;
    *w = (uint32_t)q;
    return 0;
}

static double jump_kbar(double mu, double delta) { return m_expm1(mu + 0.5 * delta * delta); }

/* jump_fixed.JumpWords.from_model: mu Q3.24, 1/delta Q9.18, delta Q1.24, the coefficient shift */
static int jump_words(double mu, double delta, uint32_t w[4]) {
    if (!(delta >= DELTA_MIN && delta <= DELTA_MAX) || m_fabs(mu) > MU_MAX) return PDE_ERANGE;
    double t = mu / delta;
    double mean_abs = delta * (2.0 * m_exp(-0.5 * t * t) / sqrt(2.0 * 3.14159265358979311600) +
                               t * (2.0 * m_ndtr(t) - 1.0));
    double bound = 3.0 * mean_abs * 1.001 + 1e-5;
    /* floor(-log2(bound)), exactly: bound = m 2^E with m in [0.5, 1) gives -E, or 1 - E for m = 0.5 */
    int E = 0;
    double m = bound;
    while (m >= 1.0) { m *= 0.5; E++; }
    while (m < 0.5) { m *= 2.0; E--; }
    int jsh = (m == 0.5 ? 1 - E : -E) + 2;
    if (jsh < 0) return PDE_ERANGE;
    if (jsh > 11) jsh = 11;
    w[0] = (uint32_t)(int32_t)m_rint(mu * TWO(24));
    w[1] = (uint32_t)(int32_t)m_rint(TWO(18) / delta);
    w[2] = (uint32_t)(int32_t)m_rint(delta * TWO(24));
    w[3] = (uint32_t)jsh;
    return 0;
}

double pde_x_limit(const pde_client *c) { return 0.75 * pde_x[c->grid][PDE_NX - 1]; }

int pde_init(pde_client *c, int grid, int total_steps, int otm) {
    uint32_t caps = bus_read(REG_CAPS);
    c->grid_choice = grid;
    c->total_steps = total_steps;
    c->otm = otm;
    c->jump_lanes = (caps & 0xF) ? 1 << (caps & 0xF) : 0;
    c->profiles = ((caps >> 4) & 0xF) > 1 ? (int)((caps >> 4) & 0xF) : 1;
    c->seg_laws = (caps >> 8) & 1;
    c->grid = 0;
    c->nq = 0;
    c->nT = 0;
    c->jump_on = 0;
    c->solves = 0;
    if (grid == 1 && c->profiles < 2) return PDE_EGRID;
    return 0;
}

/* engine_model.make_quotes: the quotes sorted by segment (stably), each with its x weights */
static int write_quotes(pde_client *c) {
    static uint32_t words[8 * PDE_NQ_MAX];
    for (int k = 0; k < c->nq; k++) {
        int n = c->order[k], i0;
        int32_t q[4];
        if (weights_fix(pde_x[c->grid], PDE_NX, c->z[n], &i0, q)) return PDE_ERANGE;
        uint32_t *w = words + 8 * k;
        w[0] = ((uint32_t)c->seg_of[n] << 8) | (uint32_t)i0;
        for (int a = 0; a < 4; a++) w[1 + a] = (uint32_t)q[a];
        w[5] = w[6] = w[7] = 0;
    }
    if (c->nq) bus_write_n(QUOTE, words, 8 * c->nq);
    return 0;
}

int pde_load_chain(pde_client *c, const double *T, int nT, const double *x, const int *expiry_index, int nq,
                   double lam_max) {
    if (!(nT > 0 && nT <= PDE_NSEG_MAX - 1 && T[0] > 0.0)) return PDE_EARG;
    for (int k = 1; k < nT; k++) if (!(T[k] > T[k - 1])) return PDE_EARG;
    if (nq > PDE_NQ_MAX || nq < 0) return PDE_EARG;
    if (c->total_steps < 2 * nT + 2 || c->total_steps > 255) return PDE_ESTEPS;
    if (lam_max < 0.0) return PDE_EARG;
    if (lam_max > 0.0 && !c->jump_lanes) return PDE_ENOJUMP;
    int g = c->grid_choice;
    if (g == PDE_GRID_AUTO) g = (T[0] * 365.0 < SHORT_BELOW_DAYS && c->profiles > 1) ? 1 : 0;
    double lim = 0.75 * pde_x[g][PDE_NX - 1];
    for (int n = 0; n < nq; n++) {
        if (m_fabs(x[n]) > lim) return PDE_EGRID;
        if (expiry_index[n] < 0 || expiry_index[n] >= nT) return PDE_EARG;
    }
    pde_seg sched[PDE_NSEG_MAX];
    int nseg, r;
    if ((r = schedule_for(T, nT, c->total_steps, lam_max > 0.0 ? LAMDT_MAX / lam_max : 0.0, pde_damp_cap[g],
                          PDE_DT_MIN, sched, &nseg)))
        return r;
    pde_hseg hs[PDE_NSEG_MAX];
    for (int k = 0; k < nseg; k++) {
        if (sched[k].nsteps > 255) return PDE_ESTEPS;
        if ((r = host_segment(&sched[k], &hs[k]))) return r;
    }
    /* accepted: the chain becomes the client's */
    c->grid = g;
    c->nT = nT;
    for (int k = 0; k < nT; k++) c->T[k] = T[k];
    c->nq = nq;
    for (int n = 0; n < nq; n++) {
        c->x[n] = x[n];
        c->seg_of[n] = expiry_index[n] + 1;
        c->side[n] = (c->otm && x[n] < 0.0) ? -1.0 : 1.0;
        c->z[n] = c->side[n] * x[n];
    }
    int k = 0;                                          /* np.argsort(seg_of, kind="stable") */
    for (int s = 1; s <= nT; s++)
        for (int n = 0; n < nq; n++)
            if (c->seg_of[n] == s) c->order[k++] = n;
    c->nseg = nseg;
    for (int j = 0; j < nseg; j++) { c->sched[j] = sched[j]; c->hs[j] = hs[j]; }
    c->lam_max = lam_max;
    uint32_t two[2] = {(uint32_t)nseg, (uint32_t)nq};
    bus_write_n(REG_NSEG, two, 2);
    if (c->profiles > 1) bus_write(REG_MODE, (uint32_t)g);
    static uint32_t words[4 * PDE_NSEG_MAX];
    for (int j = 0; j < nseg; j++) {
        words[4 * j] = ((uint32_t)hs[j].hv << 12) | ((uint32_t)hs[j].nsteps << 4) | (uint32_t)hs[j].e;
        words[4 * j + 1] = hs[j].mdt;
        words[4 * j + 2] = hs[j].thm;
        words[4 * j + 3] = 0;
    }
    bus_write_n(SCHED, words, 4 * nseg);
    if ((r = write_quotes(c))) return r;
    c->jump_on = 0;
    return 0;
}

/* engine_model.v_weights: the v window and the weight sets for v0 and v0 + dv */
static int v_weights(double v0, double dv, int *j0, int32_t ws[2][4]) {
    *j0 = bracket(pde_v, PDE_NV, v0);
    for (int s = 0; s < 2; s++) {
        double w[4];
        int64_t v[4], sum = 0;
        lagrange4(pde_v + *j0, s ? v0 + dv : v0, w);
        int big = 0;
        for (int a = 0; a < 4; a++) {
            if (to_fix(w[a], 25, 27, &v[a])) return PDE_ERANGE;
            sum += v[a];
            if (m_fabs(w[a]) > m_fabs(w[big])) big = a;
        }
        v[big] += (1ll << 25) - sum;
        for (int a = 0; a < 4; a++) ws[s][a] = (int32_t)v[a];
    }
    return 0;
}

typedef struct { double kappa, theta, sigma, rho, lam, mu; uint32_t jw[4]; int64_t s2, kth, kap, rs; } run_t;

/* _set_jumps: the device's jump state to (lam, mu, delta), the quotes in the frame moving with the jumps' drift */
static int set_jumps(pde_client *c, const run_t *r, double delta, double shift) {
    int on = r->lam > 0.0;
    int same = on ? (c->jump_on && c->jl_lam == r->lam && c->jl_mu == r->mu && c->jl_delta == delta) : !c->jump_on;
    if (!same) {
        double old_lam = c->jump_on ? c->jl_lam : -1.0;
        if (!on) {
            bus_write(REG_MODE, (uint32_t)c->grid);
        } else {
            bus_write(REG_MODE, (uint32_t)c->grid | 2u);
            bus_write_n(REG_JMU, r->jw, 4);
            if (r->lam != old_lam) {
                for (int k = 0; k < c->nseg; k++) {
                    uint32_t w;
                    if (lmd_word(r->lam, c->sched[k].dt, c->hs[k].e, &w)) return PDE_ERANGE;
                    bus_write((uint16_t)(SCHED + 4 * k + 3), w);
                }
            }
        }
        c->jump_on = on;
        c->jl_lam = r->lam; c->jl_mu = r->mu; c->jl_delta = delta;
    }
    int moved = 0;
    for (int n = 0; n < c->nq; n++) {
        double z = c->side[n] * (c->x[n] - shift * c->T[c->seg_of[n] - 1]);
        if (z != c->z[n]) moved = 1;
        c->z[n] = z;
    }
    if (moved) return write_quotes(c);
    return 0;
}

int pde_solve(pde_client *c, const pde_params *p, double *put, double *dput) {
    if (!c->nT) return PDE_EARG;
    const double *v = pde_v;
    if (!(v[1] < p->v0 && p->v0 < 0.6 * v[PDE_NV - 1])) return PDE_EV0;
    if (p->lam < 0.0) return PDE_ELAM;
    if (p->lam > 0.0) {
        if (!c->jump_lanes) return PDE_ENOJUMP;
        if (p->lam > c->lam_max * (1.0 + 1e-12)) return PDE_ELAM;
    }
    run_t runs[2];
    int nrun = 1;
    double shift = 0.0, kbar = 0.0;
    runs[0] = (run_t){p->kappa, p->theta, p->sigma, p->rho, p->lam, p->mu_j, {0, 0, 0, 0}, 0, 0, 0, 0};
    if (p->lam > 0.0) {
        if (jump_words(p->mu_j, p->delta, runs[0].jw)) return PDE_ERANGE;
        kbar = jump_kbar(p->mu_j, p->delta);
        shift = p->lam * kbar * 1.0;
        if (m_fabs(shift) * c->T[c->nT - 1] > SHIFT_MAX) return PDE_EDRIFT;
    }
    int any_mirror = 0;
    for (int n = 0; n < c->nq; n++) if (c->side[n] < 0.0) any_mirror = 1;
    if (c->otm && any_mirror) {
        double km = p->kappa - p->rho * p->sigma;
        if (!(KAPPA_LO <= km && km < KAPPA_HI)) return PDE_EKAPPA;
        double lm = 0.0, mm = 0.0;
        if (p->lam > 0.0) { lm = p->lam * (1.0 + kbar); mm = -p->mu_j - p->delta * p->delta; }
        runs[1] = (run_t){km, p->kappa * p->theta / km, p->sigma, -p->rho, lm, mm, {0, 0, 0, 0}, 0, 0, 0, 0};
        if (p->lam > 0.0 && jump_words(mm, p->delta, runs[1].jw)) return PDE_ERANGE;
        nrun = 2;
    }
    double max_dt = 0.0;
    for (int k = 0; k < c->nseg; k++) if (c->sched[k].dt > max_dt) max_dt = c->sched[k].dt;
    for (int i = 0; i < nrun; i++) {
        run_t *r = &runs[i];
        if (to_fix(r->sigma * r->sigma, 21, 27, &r->s2) || to_fix(r->kappa * r->theta, 21, 27, &r->kth) ||
            to_fix(r->kappa, 21, 27, &r->kap) || to_fix(r->rho * r->sigma, 21, 27, &r->rs))
            return PDE_ERANGE;
        if (r->lam > 0.0 && r->lam * max_dt > LAMDT_CLOCK * (1.0 + 1e-12)) return PDE_ELAM;
    }
    double dv = 1e-3 * (p->v0 > 0.02 ? p->v0 : 0.02);
    int j0;
    int32_t wv[2][4];
    if (v_weights(p->v0, dv, &j0, wv)) return PDE_ERANGE;
    static uint32_t res[2][2 * PDE_NQ_MAX];
    uint32_t st[2], cyc[2];
    for (int i = 0; i < nrun; i++) {
        run_t *r = &runs[i];
        int e;
        if ((e = set_jumps(c, r, p->delta, shift))) return e;
        uint32_t hp[4] = {(uint32_t)r->s2, (uint32_t)r->kth, (uint32_t)r->kap, (uint32_t)r->rs};
        bus_write_n(REG_S2, hp, 4);
        uint32_t jw[9] = {(uint32_t)j0};
        for (int a = 0; a < 4; a++) { jw[1 + a] = (uint32_t)wv[0][a]; jw[5 + a] = (uint32_t)wv[1][a]; }
        bus_write_n(REG_J0, jw, 9);
        bus_write(REG_CTRL, 1);
        bus_wait(BUS_BUSY_ENGINE);
        bus_read_q(REG_CTRL, &st[i], 1);
        bus_read_q(REG_CYCLES, &cyc[i], 1);
        if (c->nq) bus_read_q(RESULT, res[i], 2 * c->nq);
        bus_sync();
        if (st[i] & FLAGS) bus_write(REG_CTRL, 2);       /* clear the sticky flags for the next solve */
        c->solves++;
    }
    c->last_status = st[0] | (nrun > 1 ? st[1] : 0);
    c->last_cycles = cyc[0] + (nrun > 1 ? cyc[1] : 0);
    for (int k = 0; k < c->nq; k++) {
        int n = c->order[k];
        double a = (double)(int32_t)res[0][2 * k] / TWO(31), b = (double)(int32_t)res[0][2 * k + 1] / TWO(31);
        put[n] = a;
        dput[n] = (b - a) / dv;
        if (nrun > 1 && c->side[n] < 0.0) {
            double am = (double)(int32_t)res[1][2 * k] / TWO(31), bm = (double)(int32_t)res[1][2 * k + 1] / TWO(31);
            double ex = m_exp(c->x[n]);
            put[n] = ex * am - ex + 1.0;
            dput[n] = ex * ((bm - am) / dv);
        }
    }
    return 0;
}
