/* The LSV engine's forward marches: plan, schedule, words, run (sw/lib/lsv.h). */
#include "lsv.h"
#include "bus.h"
#include "mlib.h"
#include "gen/lsv_grid.h"

/* lsv/model/lsv_float.py */
#define SHORT_DAYS 0.5
#define SHORT_STEPS 64
#define DT_MIN (1.0 / 262144.0)                   /* 2^-18 */
#define MIN_EXPIRY_DAYS (15.0 / 1440.0)
#define FIRST_MIN 40
#define DAMPING 4
#define D0_MAX 1.0
#define D0_OVER 1.5
#define LAM_MIN 1e-3
#define LAM_MAX 4096.0
#define G_FLOOR 1e-4
#define LV_CAP 400.0
#define EXTRAP_MAX 0.5
#define EXP_MAX 17                                /* lsv_fixed.EXP_MAX */
/* the words' formats: lsv_fixed.py, lfloat.py, builder_fixed.py */
#define DF 40
#define QWF 25
#define MB 26
#define HMW 24
#define PFR 21
#define PW 27
#define MDF 25
/* the register map (lsv/host/lsvfpga/program.py) */
#define REG_CTRL 0x00
#define REG_STATUS 0x00
#define REG_MODE 0x01
#define REG_NSEG 0x02
#define REG_S2 0x03
#define REG_J0 0x07
#define REG_M 0x08
#define REG_CYCLES 0x10
#define REG_ID 0x12
#define REG_NEXP 0x13
#define REG_LUNIT 0x20
#define SEG_BASE 0x400
#define QUOTE_BASE 0x1000
#define PRICE_BASE 0x2000
#define SMILE_BASE 0x4000
#define ID_LSV3 0x4C535633u
#define ID_LSVF 0x4C535646u

static double theta_hv(void) { return 0.5 + sqrt(3.0) / 6.0; }        /* adi_float.THETA_HV */

/* ---- lfloat: the host's float words --------------------------------------------------------------------------- */
static int bitlen64(uint64_t x) { int n = 0; while (x) { n++; x >>= 1; } return n; }
static int64_t lf_rnd(int64_t x, int s) { return s > 0 ? (x + ((int64_t)1 << (s - 1))) >> s : x; }

/* frexp: v = fr 2^ex, 0.5 <= |fr| < 1 (zero: 0, 0) */
static double frexp_(double v, int *ex) {
    union { double d; uint64_t u; } c;
    c.d = v;
    int be = (int)((c.u >> 52) & 0x7FF);
    if (v == 0.0 || be == 0x7FF) { *ex = 0; return v; }
    int adj = 0;
    if (be == 0) { c.d = v * 18014398509481984.0; be = (int)((c.u >> 52) & 0x7FF); adj = 54; }   /* subnormal */
    *ex = be - 1022 - adj;
    c.u = (c.u & ~(0x7FFull << 52)) | (1022ull << 52);
    return c.d;
}

/* lfloat.norm for |x| < 2^62 */
static void lf_norm(int64_t x, int64_t e, int64_t *mo, int64_t *eo) {
    if (x == 0) { *mo = 0; *eo = -512; return; }
    int n = bitlen64((uint64_t)(x < 0 ? -x : x));
    int sh = n - MB;
    int64_t m = sh > 0 ? lf_rnd(x, sh) : x * ((int64_t)1 << -sh);
    int64_t e2 = e + sh;
    if ((m < 0 ? -m : m) >= ((int64_t)1 << MB)) { m >>= 1; e2 += 1; }
    if (e2 > 255) { m = m < 0 ? -(((int64_t)1 << MB) - 1) : ((int64_t)1 << MB) - 1; e2 = 255; }
    else if (e2 < -255) { m = 0; e2 = -512; }
    *mo = m; *eo = e2;
}

/* lfloat.from_float: the nearest LF, half up */
static void lf_from_float(double v, int64_t *m, int64_t *e) {
    int ex;
    double fr = frexp_(v, &ex);
    int64_t q = (int64_t)m_floor(fr * 17179869184.0 + 0.5);      /* 2^(MB + 8) */
    lf_norm(q, (int64_t)ex - (MB + 8), m, e);
}

uint32_t lsv_host_word(double v) {
    int64_t m, e;
    lf_from_float(v, &m, &e);
    int64_t r = lf_rnd(m, MB - (HMW - 1));                        /* 26 -> 23 significant bits */
    int64_t e2 = e + (MB - (HMW - 1));
    if ((r < 0 ? -r : r) >= ((int64_t)1 << (HMW - 1))) { r >>= 1; e2 += 1; }
    if (r == 0) return 0x80u;                                     /* zero: exponent -128 */
    return ((uint32_t)(r & 0xFFFFFF) << 8) | (uint32_t)(e2 & 0xFF);
}

static uint32_t tw27(int64_t v) { return (uint32_t)(v & ((1 << 27) - 1)); }

/* builder.HostParams: Q5.21 */
static int64_t qpar(double x) { return (int64_t)m_floor(x * (double)(1 << PFR) + 0.5); }

/* lsv_fixed.block_exponent: dt 2^e in [0.5, 1) (floor(log2 dt) from the binary exponent) */
static int block_exponent(double dt) {
    int ex;
    frexp_(dt, &ex);
    return -(ex - 1) - 1;
}

/* ---- the grid: bracket_lo (lsv_float), bracket and lagrange4 (model/grid.py) ----------------------------------- */
static int bracket_lo(const double *nodes, int n, double x) {
    int k = 0, hi = n;                                            /* searchsorted right: the first node above x */
    while (k < hi) { int mid = (k + hi) >> 1; if (nodes[mid] <= x) k = mid + 1; else hi = mid; }
    k -= 1;
    if (k < 0) k = 0;
    if (k > n - 2) k = n - 2;
    return k;
}

static int bracket(const double *nodes, int n, double x) {
    int k = 0, hi = n;                                            /* searchsorted left: the first node at or above x */
    while (k < hi) { int mid = (k + hi) >> 1; if (nodes[mid] < x) k = mid + 1; else hi = mid; }
    k -= 2;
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

void lsv_make_quote(int profile, double k, int call, lsv_quote *q) {
    const double *x = lsv_x[profile];
    q->i0 = bracket(x, LSV_NX, k);
    double w[4];
    lagrange4(x + q->i0, k, w);
    for (int t = 0; t < 4; t++) q->w[t] = (int32_t)(int64_t)m_floor(w[t] * (double)(1 << QWF) + 0.5);
    q->call = call != 0;
}

/* ---- the schedule (lsv_float.schedule: steps about uniform in sqrt(t)) ----------------------------------------- */
static double np_sum(const double *a, int n) {        /* numpy's pairwise sum, as sw/lib/pde.c (n <= 128 here) */
    if (n < 8) {
        double r = 0.0;
        for (int i = 0; i < n; i++) r += a[i];
        return r;
    }
    double r[8];
    int i;
    for (int j = 0; j < 8; j++) r[j] = a[j];
    for (i = 8; i < n - (n % 8); i += 8)
        for (int j = 0; j < 8; j++) r[j] += a[i + j];
    double res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
    for (; i < n; i++) res += a[i];
    return res;
}

int lsv_schedule(const double *T, int n, int total_steps, int damping, int min_steps, int first_min,
                 double damp_dt_max, double damp_over, lsv_seg *out) {
    if (n < 1 || n + 1 > LSV_SEG_MAX) return -2;
    static double edges[LSV_SEG_MAX + 1], w[LSV_SEG_MAX];
    static int ns[LSV_SEG_MAX];
    edges[0] = 0.0;
    for (int k = 0; k < n; k++) edges[k + 1] = T[k];
    for (int k = 0; k < n; k++) w[k] = sqrt(edges[k + 1]) - sqrt(edges[k]);
    double wsum = np_sum(w, n);
    int budget = total_steps - damping, sum = 0;
    for (int k = 0; k < n; k++) {
        int r = (int)m_rint((double)budget * w[k] / wsum);
        ns[k] = r > min_steps ? r : min_steps;
    }
    if (ns[0] < first_min) ns[0] = first_min;
    for (int k = 0; k < n; k++) sum += ns[k];
    while (sum > budget) {                                        /* the longest after the first gives one up */
        int best = 0, bv = 0;
        for (int k = 1; k < n; k++) if (ns[k] > bv) { bv = ns[k]; best = k; }
        ns[best]--; sum--;
    }
    while (sum < budget) {                                        /* the one with the most time per step gains one */
        int best = 0;
        double bv = w[0] / ns[0];
        for (int k = 1; k < n; k++) { double v = w[k] / ns[k]; if (v > bv) { bv = v; best = k; } }
        ns[best]++; sum++;
    }
    for (int k = 0; k < n; k++) if (ns[k] < 1) return -2;
    double first_dt = (edges[1] - edges[0]) / (ns[0] + damping / 2.0);
    int nd = damping;
    if (!m_isnan(damp_dt_max) && first_dt / 2.0 > damp_dt_max) {
        double span = damping * first_dt / 2.0;
        nd = (int)m_ceil(span / damp_dt_max - 1e-9);
        if (span / nd < DT_MIN * (1.0 - 1e-9) && damp_over > 1.0) {
            int f = (int)m_floor(span / DT_MIN + 1e-9);
            nd = f > damping ? f : damping;
            if (span / nd > damp_over * damp_dt_max * (1.0 + 1e-9)) return -1;
        }
    }
    double th = theta_hv();
    out[0] = (lsv_seg){damping * first_dt / 2.0 / nd, nd, 0, 1.0};
    out[1] = (lsv_seg){first_dt, ns[0], 1, th};
    for (int k = 1; k < n; k++) out[k + 1] = (lsv_seg){(edges[k + 1] - edges[k]) / ns[k], ns[k], 1, th};
    for (int s = 0; s <= n; s++) if (out[s].dt < DT_MIN * (1.0 - 1e-9)) return -1;
    return n + 1;
}

/* ---- the damping cap (lsv_float.damping_cap from x = 0) ------------------------------------------------------- */
/* grid.Grid.v_operator: A2's rows in difference form */
static void v_operator(double kappa, double theta, double sigma, double *a2, double *c2) {
    const double *v = lsv_v, *dm = lsv_dvm, *dp = lsv_dvp;
    for (int j = 0; j < LSV_NV; j++) { a2[j] = 0.0; c2[j] = 0.0; }
    double s2 = sigma * sigma;
    for (int j = 1; j < LSV_NV - 1; j++) {
        double drift = kappa * (theta - v[j]);
        double ac = (s2 * v[j] - drift * dp[j]) / (dm[j] * (dm[j] + dp[j]));
        double cc = (s2 * v[j] + drift * dm[j]) / (dp[j] * (dm[j] + dp[j]));
        if (ac >= 0.0 && cc >= 0.0) {
            a2[j] = ac; c2[j] = cc;
        } else {
            double diff_a = s2 * v[j] / (dm[j] * (dm[j] + dp[j]));
            double diff_c = s2 * v[j] / (dp[j] * (dm[j] + dp[j]));
            if (drift >= 0.0) { a2[j] = diff_a; c2[j] = diff_c + drift / dp[j]; }
            else { a2[j] = diff_a - drift / dm[j]; c2[j] = diff_c; }
        }
    }
    c2[0] = kappa * theta / dp[0];
    a2[LSV_NV - 1] = s2 * v[LSV_NV - 1] / (dm[LSV_NV - 1] * dm[LSV_NV - 1]);
}

/* smiles._rawsvi */
static void rawsvi(const double *s, double k, double *w, double *w1, double *w2) {
    double y = k - s[3];
    double d = sqrt(y * y + s[4] * s[4]);
    *w = s[0] + s[1] * (s[2] * y + d);
    *w1 = s[1] * (s[2] + y / d);
    *w2 = s[1] * s[4] * s[4] / m_pow(d, 3.0);
}

/* smiles.Slices.local_var at the node x, time t: the smiles sm->svi[first ..] at sm->T[first ..] */
static double local_var(const lsv_smiles *sm, int first, double t, double x) {
    const double *T = sm->T + first;
    int n = sm->n - first;
    double w, w1, w2, wT;
    double W, W1, W2;
    if (t >= T[n - 1]) {
        double a = t / T[n - 1];
        rawsvi(sm->svi[first + n - 1], x, &W, &W1, &W2);
        w = a * W; w1 = a * W1; w2 = a * W2; wT = W / T[n - 1];
    } else {
        int k = 0;
        while (k < n && T[k] <= t) k++;                           /* T[k-1] <= t < T[k] */
        double T0 = k > 0 ? T[k - 1] : 0.0, V0 = 0.0, V10 = 0.0, V20 = 0.0;
        if (k > 0) rawsvi(sm->svi[first + k - 1], x, &V0, &V10, &V20);
        rawsvi(sm->svi[first + k], x, &W, &W1, &W2);
        double a = (t - T0) / (T[k] - T0);
        w = (1.0 - a) * V0 + a * W; w1 = (1.0 - a) * V10 + a * W1; w2 = (1.0 - a) * V20 + a * W2;
        wT = (W - V0) / (T[k] - T0);
    }
    double ws = w > 1e-12 ? w : 1e-12;
    double u = 1.0 - x * w1 / (2.0 * ws);
    double g = u * u - w1 * w1 / 4.0 * (1.0 / ws + 0.25) + w2 / 2.0;
    double lv = (wT > 0.0 ? wT : 0.0) / (g > G_FLOOR ? g : G_FLOOR);
    return lv < 0.0 ? 0.0 : (lv > LV_CAP ? LV_CAP : lv);
}

/* explicit_T on the start's point mass, node by node (numpy's order of operations), in the rows and lines it reaches */
typedef struct {
    const double *gl, *gr, *gm, *gp;           /* the weights' window: row i at [i - (i0 - 4)] */
    int i0, j0;
    double mass[2][2];
    double lam[10], L[10];                         /* rows i0 - 4 .. i0 + 5 */
    double a2[LSV_NV], c2[LSV_NV], rx;
} cap_ctx;

static double cap_a(const cap_ctx *c, int i, int j) {
    return (i >= c->i0 && i <= c->i0 + 1 && j >= c->j0 && j <= c->j0 + 1) ? c->mass[i - c->i0][j - c->j0] : 0.0;
}
static double cap_lam(const cap_ctx *c, int i) { return c->lam[i - c->i0 + 4]; }
static double cap_J(const cap_ctx *c, int i, int j) {       /* the x flux across i + 1/2: R_i a_i - Lw_(i+1) a_(i+1) */
    int w = i - c->i0 + 4;
    return (c->gr[w] * cap_lam(c, i)) * (lsv_v[j] * 1.0) * cap_a(c, i, j)
         - (c->gl[w + 1] * cap_lam(c, i + 1)) * (lsv_v[j] * 1.0) * cap_a(c, i + 1, j);
}
static double cap_K(const cap_ctx *c, int i, int j) {       /* the mixed flux along v across j + 1/2 */
    return lsv_hp[j] * ((c->rx * lsv_v[j] * 1.0) * cap_a(c, i, j))
         - lsv_hm[j + 1] * ((c->rx * lsv_v[j + 1] * 1.0) * cap_a(c, i, j + 1));
}
static double cap_f(const cap_ctx *c, int i, int j) {
    if (i < 0 || i >= LSV_NX) return 0.0;
    double v = 0.0;
    if (j >= 1) v += cap_K(c, i, j - 1);
    if (j <= LSV_NV - 2) v -= cap_K(c, i, j);
    return v * c->L[i - c->i0 + 4];
}

double lsv_damping_cap(int profile, const lsv_sv *p, const lsv_smiles *sm, int first) {
    static cap_ctx cc;
    cap_ctx *c = &cc;
    const double *x = lsv_x[profile];
    c->gl = lsv_lw[profile]; c->gr = lsv_rw[profile]; c->gm = lsv_gmw[profile]; c->gp = lsv_gpw[profile];
    /* the start (lsv_float.initial_masses at x = 0, v0) */
    c->i0 = lsv_i0[profile];
    double ex0 = lsv_npex0[profile], ex1 = lsv_npex1[profile];
    double wx1 = (1.0 - ex0) / (ex1 - ex0);
    c->j0 = bracket_lo(lsv_v, LSV_NV, p->v0);
    double wv1 = (p->v0 - lsv_v[c->j0]) / (lsv_v[c->j0 + 1] - lsv_v[c->j0]);
    c->mass[0][0] = (1.0 - wx1) * (1.0 - wv1); c->mass[0][1] = (1.0 - wx1) * wv1;
    c->mass[1][0] = wx1 * (1.0 - wv1); c->mass[1][1] = wx1 * wv1;
    /* the leverage at t = 1 min over v0 in the rows the start reaches, and its square root */
    for (int q = 0; q < 10; q++) {
        int i = c->i0 - 4 + q;
        c->lam[q] = 1.0;
        if (sm && i >= 0 && i < LSV_NX) {
            double r = local_var(sm, first, 1.0 / 525600.0, x[i]) / p->v0;
            c->lam[q] = r < LAM_MIN ? LAM_MIN : (r > LAM_MAX ? LAM_MAX : r);
        }
        c->L[q] = sqrt(c->lam[q]);
    }
    v_operator(p->kappa, p->theta, p->xi, c->a2, c->c2);   /* seg_tables at dt = 1: Ea = a2, Ec = c2 */
    c->rx = p->rho * p->xi;
    double rate = 0.0;
    for (int i = c->i0 - 2; i <= c->i0 + 3; i++) {
        if (i < 0 || i >= LSV_NX) continue;
        for (int j = c->j0 - 2; j <= c->j0 + 3; j++) {
            if (j < 0 || j >= LSV_NV) continue;
            double o = 0.0;
            if (i >= 1) o += cap_J(c, i - 1, j);
            if (i <= LSV_NX - 2) o -= cap_J(c, i, j);
            if (j >= 1) o += c->c2[j - 1] * cap_a(c, i, j - 1) - c->a2[j] * cap_a(c, i, j);
            if (j <= LSV_NV - 2) o -= c->c2[j] * cap_a(c, i, j) - c->a2[j + 1] * cap_a(c, i, j + 1);
            double f0 = cap_f(c, i - 1, j), f1 = cap_f(c, i, j), f2 = cap_f(c, i + 1, j);
            int w = i - c->i0 + 4;
            if (i >= 1) o += c->gp[w - 1] * f0 - c->gm[w] * f1;
            if (i <= LSV_NX - 2) o -= c->gp[w] * f1 - c->gm[w + 1] * f2;
            double ao = o < 0.0 ? -o : o;
            if (ao > rate) rate = ao;
        }
    }
    return D0_MAX / rate;
}

/* ---- the plan (lsv_float.plan) ------------------------------------------------------------------------------- */
int lsv_plan(const double *T, int n, const lsv_sv *p, const lsv_smiles *sm, int fine_steps, int coarse_steps,
             double cut_days, lsv_march *out) {
    int nm = 0;
    double over = D0_OVER / D0_MAX;
    int f0 = 0;
    while (f0 < n && T[f0] * 365.0 < SHORT_DAYS) f0++;
    int last_short = -1, last_long = -1;
    for (int k = f0; k < n; k++) { if (T[k] * 365.0 <= cut_days) last_short = k; else last_long = k; }
    if (f0 > 0) {
        if (T[0] < MIN_EXPIRY_DAYS / 365.0 * (1.0 - 1e-9)) return -2;
        int a = (int)(T[0] / (2.0 * DT_MIN)) + DAMPING / 2;
        int ns = a > DAMPING + 1 ? a : DAMPING + 1;
        if (ns > SHORT_STEPS) ns = SHORT_STEPS;
        lsv_march *m = &out[nm];
        int fm = FIRST_MIN < ns - DAMPING ? FIRST_MIN : ns - DAMPING;
        int r = lsv_schedule(T, f0, ns, DAMPING, 2, fm, lsv_damping_cap(LSV_FINE, p, sm, 0), over, m->seg);
        if (r == -2) return -2;
        if (r > 0) {
            m->profile = LSV_FINE; m->name = 0; m->first = 0; m->extrapolate = 2; m->nseg = r;
            m->nexp = 0;
            for (int k = 0; k < f0; k++) m->exps[m->nexp++] = k;
            nm++;
        }
    }
    if (last_short >= 0) {
        lsv_march *m = &out[nm];
        int r = lsv_schedule(T + f0, last_short + 1 - f0, fine_steps, DAMPING, 2, FIRST_MIN,
                             lsv_damping_cap(LSV_FINE, p, sm, f0), over, m->seg);
        if (r < 0) return r;
        m->profile = LSV_FINE; m->name = 1; m->first = f0; m->extrapolate = 2; m->nseg = r;
        m->nexp = 0;
        for (int k = f0; k < n; k++) if (T[k] * 365.0 <= cut_days) m->exps[m->nexp++] = k;
        nm++;
    }
    if (last_long >= 0) {
        lsv_march *m = &out[nm];
        int r = lsv_schedule(T + f0, last_long + 1 - f0, coarse_steps, DAMPING, 1, 0,
                             lsv_damping_cap(LSV_COARSE, p, sm, f0), over, m->seg);
        if (r < 0) return r;
        m->profile = LSV_COARSE; m->name = 2; m->first = f0; m->extrapolate = 2; m->nseg = r;
        m->nexp = 0;
        for (int k = f0; k < n; k++) if (T[k] * 365.0 > cut_days) m->exps[m->nexp++] = k;
        nm++;
    }
    return nm;
}

/* the fit's march (lsv/host/lsvfpga/calib.py heston_program): coarse, the leverage off, through the expiries idx
   (ascending) from the first one past SHORT_DAYS */
int lsv_fit_march(const double *T, int n, const lsv_sv *p, const int *idx, int nidx, int steps, lsv_march *mr) {
    int f0 = 0;
    while (f0 < n && T[f0] * 365.0 < SHORT_DAYS) f0++;
    int last = idx[nidx - 1];
    if (last < f0 || nidx > LSV_SMILE_MAX) return -2;
    int need = last + 1 - f0 + DAMPING;
    if (steps < need) steps = need;
    int r = lsv_schedule(T + f0, last + 1 - f0, steps, DAMPING, 1, 0, lsv_damping_cap(LSV_COARSE, p, 0, 0), 1.0,
                         mr->seg);
    if (r < 0) return r;
    mr->profile = LSV_COARSE; mr->name = 2; mr->first = f0; mr->extrapolate = 0; mr->nseg = r;
    mr->nexp = nidx;
    for (int k = 0; k < nidx; k++) mr->exps[k] = idx[k];
    return 0;
}

/* ---- a march on the bus (lsv_fixed.make_program, program.program_words, client.run) ---------------------------- */
int lsv_check(void) {
    uint32_t id = bus_read(REG_ID);
    return (id == ID_LSVF || id == ID_LSV3) ? 0 : -1;
}

static double step_dt(const lsv_march *mr, int g) {          /* the dt of the march's global step g */
    for (int s = 0; s < mr->nseg; s++) {
        if (g < mr->seg[s].nsteps) return mr->seg[s].dt;
        g -= mr->seg[s].nsteps;
    }
    return mr->seg[mr->nseg - 1].dt;
}

int lsv_run(const lsv_march *mr, const lsv_sv *p, const double *T, const lsv_smiles *sm,
            const lsv_quote *const *quotes, const int *nq, double lam_unit, uint32_t *prices, lsv_result *res) {
    const int npriced = mr->nexp;
    const int profile = mr->profile;
    const double *Ts = T + mr->first;                             /* the march's surface: its expiries from first */
    /* the start masses (lsv_fixed.start_masses at x = 0: the fixed point's, math.exp; the engine knows the x nodes
       i0, i0 + 1 from its grid) */
    double ex0 = lsv_ex0[profile], ex1 = lsv_ex1[profile];
    double wx1 = (1.0 - ex0) / (ex1 - ex0);
    int j0 = bracket_lo(lsv_v, LSV_NV, p->v0);
    double wv1 = (p->v0 - lsv_v[j0]) / (lsv_v[j0 + 1] - lsv_v[j0]);
    double w3[3] = {(1 - wx1) * (1 - wv1), (1 - wx1) * wv1, wx1 * (1 - wv1)};
    int64_t q4[4], one = (int64_t)1 << DF, sum = 0;
    for (int k = 0; k < 3; k++) { q4[k] = (int64_t)m_floor(w3[k] * (double)one + 0.5); sum += q4[k]; }
    q4[3] = one - sum;
    /* the first v line with mass (make_program's j0) and the four masses from there */
    int64_t m4[4];
    if (q4[0] == 0 && q4[2] == 0) {                              /* only at j0 + 1 */
        int64_t z[4] = {q4[1], 0, q4[3], 0};
        for (int k = 0; k < 4; k++) m4[k] = z[k];
        j0 += 1;
    } else {
        for (int k = 0; k < 4; k++) m4[k] = q4[k];
    }
    int lev = sm != 0;
    bus_write(REG_MODE, (uint32_t)((lev << 1) | profile));
    bus_write(REG_NSEG, (uint32_t)mr->nseg);
    bus_write(REG_LUNIT, lsv_host_word(lam_unit));
    uint32_t hp[4] = {tw27(qpar(p->xi * p->xi)), tw27(qpar(p->kappa * p->theta)), tw27(qpar(p->kappa)),
                      tw27(qpar(p->rho * p->xi))};
    bus_write_n(REG_S2, hp, 4);
    bus_write(REG_J0, (uint32_t)j0);
    for (int q = 0; q < 4; q++) {
        uint64_t m = (uint64_t)m4[q] & (((uint64_t)1 << 42) - 1);
        uint32_t mw[2] = {(uint32_t)(m & 0xFFFFFFFFu), (uint32_t)(m >> 32)};
        bus_write_n((uint16_t)(REG_M + 2 * q), mw, 2);
    }
    /* the segments, and the quotes of the priced ones */
    int ntot = 0, r = 0, kmax = 0, gstep = 0;
    double t = 0.0;
    for (int si = 0; si < mr->nseg; si++) {
        const lsv_seg *sg = &mr->seg[si];
        int k = si >= 1 ? si - 1 : 0;
        double Tlo = k > 0 ? Ts[k - 1] : 0.0, Thi = Ts[k];
        if (k > kmax) kmax = k;
        int price = 0;
        if (si >= 1) for (int e = 0; e < mr->nexp; e++) price |= mr->exps[e] - mr->first == si - 1;
        int qs = ntot, qn = 0;
        if (price) {
            if (r < npriced) {
                qn = nq[r];
                if (ntot + qn > LSV_QUOTE_MAX) return -1;
                for (int j = 0; j < qn; j++) {
                    const lsv_quote *q = &quotes[r][j];
                    uint32_t qw[5] = {(uint32_t)((q->call << 8) | q->i0), tw27(q->w[0]), tw27(q->w[1]),
                                      tw27(q->w[2]), tw27(q->w[3])};
                    bus_write_n((uint16_t)(QUOTE_BASE + 8 * (qs + j)), qw, 5);
                }
            }
            ntot += qn;
            r++;
        }
        int e = block_exponent(sg->dt);
        if (e < 0 || e > EXP_MAX) return -3;
        double mdt = sg->dt * (double)(1 << e);
        int64_t md = (int64_t)m_floor(mdt * (double)(1 << MDF) + 0.5);
        int64_t th = (int64_t)m_floor(sg->theta * mdt * (double)(1 << MDF) + 0.5);
        uint32_t f[3];
        for (int q = 0; q < 3; q++) {
            int gn = gstep + q;
            if (mr->extrapolate == 0 || gn < 2 || q >= sg->nsteps) {
                f[q] = 0x80u;
            } else {
                double v = 0.5 * step_dt(mr, gn) / (step_dt(mr, gn - 1) + step_dt(mr, gn - 2));
                f[q] = lsv_host_word(v < EXTRAP_MAX ? v : EXTRAP_MAX);
            }
        }
        uint32_t sw[13] = {
            ((uint32_t)price << 31) | ((uint32_t)(sg->hv != 0) << 30) | ((uint32_t)e << 16) | (uint32_t)sg->nsteps,
            tw27(md), tw27(th), (uint32_t)k,
            lsv_host_word((t + 0.5 * sg->dt - Tlo) / (Thi - Tlo)), lsv_host_word(sg->dt / (Thi - Tlo)),
            lsv_host_word(1.0 / (Thi - Tlo)), f[0], f[1], f[2], ((uint32_t)qn << 16) | (uint32_t)qs, 0u, 0u};
        bus_write_n((uint16_t)(SEG_BASE + 16 * si), sw, 13);
        t += sg->dt * sg->nsteps;
        gstep += sg->nsteps;
    }
    /* the smiles the march reaches (lfp.smile_words: SVI, no pieces) */
    if (lev) {
        bus_write(REG_NEXP, (uint32_t)(kmax + 1));
        for (int e = 0; e <= kmax; e++) {
            uint32_t sw[6];
            for (int k = 0; k < 5; k++) sw[k] = lsv_host_word(sm->svi[mr->first + e][k]);
            sw[5] = 0;
            bus_write_n((uint16_t)(SMILE_BASE + 256 * e), sw, 6);
        }
    } else {
        bus_write(REG_NEXP, 0);
    }
    bus_write(REG_CTRL, 1);
    bus_wait(BUS_BUSY_ENGINE);
    uint32_t st[3];
    bus_read_q(REG_STATUS, st, 1);
    bus_read_q(REG_CYCLES, st + 1, 2);
    if (ntot) bus_read_q(PRICE_BASE, prices, ntot);
    bus_sync();
    if (res) { res->status = st[0]; res->cycles = st[1]; res->steps = st[2]; }
    return (st[0] & LSV_ST_DONE) ? 0 : -2;
}
