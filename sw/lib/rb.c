/* The rough Bergomi engine from the board's processor (sw/lib/rb.h). */
#include <string.h>
#include "rb.h"
#include "black.h"
#include "bus.h"
#include "mlib.h"

#define LN2 0.69314718055994530942
/* rbergomi/model/rb_fixed.py */
#define CW 27
#define CF 23
#define DF 25
#define YF 21
#define BW 28
#define CQSW 24
#define RW 18
#define RF 16
#define MBW 18
#define MBF 16
#define FF 24
#define XW 36
#define XF 30
#define X0F 26
#define NB RB_NB
#define ID_ENGINE 0x52425247u        /* "RBRG" at 0x0008 */
/* the lighter kernel fit: kernel.soe_fit samples 600, checks 4800 and tries 9 node ranges */
#define SOE_SAMPLES 100
#define SOE_CHECK 400
#define SOE_NF_MAX 10                       /* the kernel's exponentials the fit takes (the builds have 8) */
#define NNLS_ITER 200

int rb_init(rb_cfg *cfg) {
    if (bus_read(0x0008) != ID_ENGINE) return -1;
    uint32_t c = bus_read(0xC002);                  /* {LNSTEP, LNSEG, LNB, LNM[19:16], NF[15:8], P[7:0]} */
    cfg->P = (int)(c & 0xFF);
    cfg->NF = (int)((c >> 8) & 0xFF);
    cfg->LNM = (int)((c >> 16) & 0xF);
    return (cfg->NF >= 1 && cfg->NF <= SOE_NF_MAX && cfg->P >= 1) ? 0 : -1;
}

int rb_schedule(const double *T, int n, int per_expiry, int min_steps, rb_sched *s) {
    if (n < 1 || n > RB_NSEG_MAX) return -1;
    double a = 0.0;
    int tot = 0;
    for (int i = 0; i < n; i++) {
        double b = T[i];
        int v = (int)m_ceil(per_expiry * (b - a) / b - 1e-9);
        s->nsteps[i] = v > min_steps ? v : min_steps;
        s->T[i] = b;
        tot += s->nsteps[i];
        a = b;
    }
    s->nseg = n;
    return tot > RB_NSTEP_MAX ? -1 : 0;
}

static double seg_h(const rb_sched *s, int i) { return (s->T[i] - (i ? s->T[i - 1] : 0.0)) / (double)s->nsteps[i]; }
static double log2_(double x) { return m_log(x) / LN2; }

static int to_fix(double v, int F, int w, int32_t *q) {     /* round half even, w-bit signed */
    double r = m_rint(v * (double)((int64_t)1 << F));
    double hi = (double)(((int64_t)1 << (w - 1)) - 1);
    if (!(r >= -hi - 1.0 && r <= hi)) return -1;
    *q = (int32_t)(int64_t)r;
    return 0;
}

/* ---- the kernel K(tau) = sqrt(2H) tau^(H - 1/2) as a sum of exponentials (kernel.soe_fit) ------------------- */
static double kern(double tau, double H) { return sqrt(2.0 * H) * m_pow(tau, H - 0.5); }

static void geom(double a, double b, int n, double *out) {            /* numpy.geomspace (natural logs) */
    double la = m_log(a), lb = m_log(b);
    for (int i = 0; i < n; i++) out[i] = m_exp(la + (lb - la) * i / (n - 1));
    out[0] = a;
    out[n - 1] = b;
}

/* least squares of A's columns cols[0 .. p) (m rows, A column-major) by Householder QR */
static void lstsq(const double *A, int m, const int *cols, int p, const double *b, double *z) {
    static double Q[SOE_SAMPLES * SOE_NF_MAX], y[SOE_SAMPLES];
    for (int c = 0; c < p; c++) memcpy(Q + c * m, A + cols[c] * m, m * sizeof(double));
    memcpy(y, b, m * sizeof(double));
    for (int c = 0; c < p; c++) {
        double *v = Q + c * m, nrm = 0.0;
        for (int i = c; i < m; i++) nrm += v[i] * v[i];
        nrm = sqrt(nrm);
        if (nrm == 0.0) continue;
        double alpha = v[c] > 0.0 ? -nrm : nrm;
        v[c] -= alpha;                                   /* v = x - alpha e1; R[c][c] = alpha */
        double vv = 0.0;
        for (int i = c; i < m; i++) vv += v[i] * v[i];
        for (int c2 = c + 1; c2 < p; c2++) {
            double *u = Q + c2 * m, d = 0.0;
            for (int i = c; i < m; i++) d += v[i] * u[i];
            d = 2.0 * d / vv;
            for (int i = c; i < m; i++) u[i] -= d * v[i];
        }
        double d = 0.0;
        for (int i = c; i < m; i++) d += v[i] * y[i];
        d = 2.0 * d / vv;
        for (int i = c; i < m; i++) y[i] -= d * v[i];
        v[c] = alpha;                                    /* keep R's diagonal where v began */
    }
    for (int c = p - 1; c >= 0; c--) {                   /* R z = (Q^T b)[0 .. p) */
        double s = y[c];
        for (int c2 = c + 1; c2 < p; c2++) s -= Q[c2 * m + c] * z[c2];
        z[c] = Q[c * m + c] != 0.0 ? s / Q[c * m + c] : 0.0;
    }
}

/* kernel.nnls: Lawson and Hanson, argmin |A x - b| with x >= 0 (A column-major, m rows, n columns) */
static void nnls(const double *A, int m, int n, const double *b, double *x) {
    int passive[RB_NF_MAX], cols[RB_NF_MAX];
    double w[RB_NF_MAX], z[RB_NF_MAX], zp[RB_NF_MAX];
    static double r[SOE_SAMPLES];
    double amax = 0.0, bmax = 0.0;
    for (int i = 0; i < m * n; i++) if (m_fabs(A[i]) > amax) amax = m_fabs(A[i]);
    for (int i = 0; i < m; i++) if (m_fabs(b[i]) > bmax) bmax = m_fabs(b[i]);
    double tol = 1e-12 * (amax * bmax > 1.0 ? amax * bmax : 1.0);
    for (int j = 0; j < n; j++) { passive[j] = 0; x[j] = 0.0; }
#define GRAD() do { for (int i = 0; i < m; i++) { double s = b[i]; for (int j = 0; j < n; j++) s -= A[j * m + i] * x[j]; r[i] = s; } \
                    for (int j = 0; j < n; j++) { double s = 0.0; for (int i = 0; i < m; i++) s += A[j * m + i] * r[i]; w[j] = s; } } while (0)
    GRAD();
    int it = 0;
    for (;;) {
        int jmax = -1;
        for (int j = 0; j < n; j++) if (!passive[j] && (jmax < 0 || w[j] > w[jmax])) jmax = j;
        if (jmax < 0 || !(w[jmax] > tol) || it >= NNLS_ITER) break;
        passive[jmax] = 1;
        for (;;) {
            it++;
            int p = 0;
            for (int j = 0; j < n; j++) if (passive[j]) cols[p++] = j;
            lstsq(A, m, cols, p, b, zp);
            for (int j = 0; j < n; j++) z[j] = 0.0;
            int allpos = 1;
            for (int c = 0; c < p; c++) { z[cols[c]] = zp[c]; allpos &= zp[c] > 0.0; }
            if (allpos) { for (int j = 0; j < n; j++) x[j] = z[j]; break; }
            double alpha = M_INF;
            for (int j = 0; j < n; j++)
                if (passive[j] && z[j] <= 0.0) { double a = x[j] / (x[j] - z[j]); if (a < alpha) alpha = a; }
            for (int j = 0; j < n; j++) x[j] += alpha * (z[j] - x[j]);
            for (int j = 0; j < n; j++) if (passive[j] && !(x[j] > 1e-300)) { passive[j] = 0; x[j] = 0.0; }
            if (it >= NNLS_ITER) break;
        }
        GRAD();
    }
#undef GRAD
}

typedef struct { int nf; double lam[RB_NF_MAX], w[RB_NF_MAX], err; } soe_t;

static void soe_fit(double H, double tau_min, double tau_max, int nf, soe_t *soe) {
    static double tau[SOE_SAMPLES], K[SOE_SAMPLES], fine[SOE_CHECK], Kf[SOE_CHECK], A[SOE_SAMPLES * SOE_NF_MAX],
                  ones[SOE_SAMPLES];
    geom(tau_min, tau_max, SOE_SAMPLES, tau);
    geom(tau_min, tau_max, SOE_CHECK, fine);
    for (int i = 0; i < SOE_SAMPLES; i++) { K[i] = kern(tau[i], H); ones[i] = 1.0; }
    for (int i = 0; i < SOE_CHECK; i++) Kf[i] = kern(fine[i], H);
    static const double LO[3] = {0.1, 0.3, 1.0}, HI[3] = {1.0, 3.0, 10.0};
    soe->err = M_INF;
    soe->nf = nf;
    for (int c = 0; c < 3; c++) {
        double lam[RB_NF_MAX], w[RB_NF_MAX];
        lam[0] = 0.0;
        if (nf > 1) {
            if (nf == 2) lam[1] = LO[c] / tau_max;
            else geom(LO[c] / tau_max, HI[c] / tau_min, nf - 1, lam + 1);
        }
        for (int j = 0; j < nf; j++)
            for (int i = 0; i < SOE_SAMPLES; i++) A[j * SOE_SAMPLES + i] = m_exp(-tau[i] * lam[j]) / K[i];
        nnls(A, SOE_SAMPLES, nf, ones, w);
        double err = 0.0;
        for (int i = 0; i < SOE_CHECK; i++) {
            double s = 0.0;
            for (int j = 0; j < nf; j++) s += m_exp(-fine[i] * lam[j]) * w[j];
            double e = m_fabs(s / Kf[i] - 1.0);
            if (e > err) err = e;
        }
        if (err < soe->err) {
            soe->err = err;
            memcpy(soe->lam, lam, sizeof lam);
            memcpy(soe->w, w, sizeof w);
        }
        if (nf == 1) break;
    }
}

/* ---- the words of a solve (rb_fixed.make_words: the forward at every expiry, lev 1, no cutoff) ---------------- */
static double phi(double z) { return z > 1e-8 ? -m_expm1(-z) / z : 1.0 - 0.5 * z; }

void rb_plan_hist(const rb_sched *sch, const double *xi0, const double *k, const int *seg, int nq, rb_hist *hist) {
    double tv = 0.0;
    for (int s = 0; s < sch->nseg; s++) {
        double h = seg_h(sch, s);
        for (int i = 0; i < sch->nsteps[s]; i++) tv += xi0[s] * h;
        double sd = sqrt(tv) / LN2, c = -0.5 * tv / LN2;
        double lo = c - 9.0 * sd, hi = c + 7.0 * sd;
        for (int q = 0; q < nq; q++) {
            if (seg[q] != s) continue;
            double kq = k[q] / LN2;
            if (kq < lo) lo = kq;
            if (kq > hi) hi = kq;
        }
        int sh = (int)m_floor(log2_((NB - 6) / (hi - lo)));
        sh = sh < 0 ? 0 : (sh > 15 ? 15 : sh);
        double w = m_scalbn(1.0, -sh);
        double x0 = m_floor(lo / w) * w - 2.0 * w;
        double floor_x = -(double)(1 << (XW - XF - 1));
        hist[s].sh = sh;
        hist[s].x0 = x0 > floor_x ? x0 : floor_x;
    }
}

static int32_t c1q[RB_NSEG_MAX], c2q[RB_NSEG_MAX], dq[RB_NSEG_MAX][RB_NF_MAX], aq[RB_NSEG_MAX][RB_NF_MAX],
               mbq[RB_NSEG_MAX], cqsq[RB_NSEG_MAX], x0q[RB_NSEG_MAX];
static uint32_t Bw[RB_NSTEP_MAX];

static soe_t soe;                                  /* the last solve's kernel fit (rb_last_soe) */

void rb_last_soe(double *lam, double *w, int *nf, double *err) {
    *nf = soe.nf;
    for (int l = 0; l < soe.nf; l++) { lam[l] = soe.lam[l]; w[l] = soe.w[l]; }
    *err = soe.err;
}

static int make_words(const rb_cfg *cfg, const rb_sched *sch, const rb_params *p, const rb_hist *hist,
                      int32_t *r1, int32_t *r3) {
    const int nf = cfg->NF, ns = sch->nseg;
    double hmin = M_INF;
    for (int s = 0; s < ns; s++) { double h = seg_h(sch, s); if (h < hmin) hmin = h; }
    double tau_max = sch->T[ns - 1], tau_min = hmin;
    if (tau_min >= tau_max) tau_min = 0.5 * tau_max;
    soe_fit(p->H, tau_min, tau_max, nf, &soe);
    double keta = p->eta / LN2;
    for (int s = 0; s < ns; s++) {
        double h = seg_h(sch, s), hH = m_pow(h, p->H);
        double c1 = sqrt(2.0 * p->H) * hH / (p->H + 0.5);
        double rr = 2.0 * p->H / ((p->H + 0.5) * (p->H + 0.5));
        double c2 = hH * sqrt(1.0 - rr > 0.0 ? 1.0 - rr : 0.0);
        if (to_fix(keta * c1, CF, CW, &c1q[s]) || to_fix(keta * c2, CF, CW, &c2q[s])) return -1;
        for (int l = 0; l < nf; l++) {
            double d = m_exp(-h * soe.lam[l]), a = soe.w[l] * phi(h * soe.lam[l]) * sqrt(h);
            if (to_fix(d, DF, CW, &dq[s][l]) || to_fix(keta * a, CF, CW, &aq[s][l])) return -1;
        }
    }
    /* Var Yh at every step's start for the rounded coefficients (kernel.scheme_variance) */
    static double C[RB_NF_MAX][RB_NF_MAX], Hc[RB_NF_MAX][RB_NF_MAX], var[RB_NSTEP_MAX + 1];
    memset(C, 0, sizeof C);
    var[0] = 0.0;
    int i = 0;
    for (int s = 0; s < ns; s++) {
        double cc1 = c1q[s] / (double)(1 << CF), cc2 = c2q[s] / (double)(1 << CF), d[RB_NF_MAX], a[RB_NF_MAX];
        for (int l = 0; l < nf; l++) { d[l] = dq[s][l] / (double)(1 << DF); a[l] = aq[s][l] / (double)(1 << CF); }
        for (int n = 0; n < sch->nsteps[s]; n++, i++) {
            double sum = 0.0;
            for (int l = 0; l < nf; l++)
                for (int m = 0; m < nf; m++) { Hc[l][m] = d[l] * C[l][m] * d[m]; sum += Hc[l][m]; }
            var[i + 1] = cc1 * cc1 + cc2 * cc2 + sum;
            for (int l = 0; l < nf; l++) for (int m = 0; m < nf; m++) C[l][m] = Hc[l][m] + a[l] * a[m];
        }
    }
    if (to_fix(p->rho / LN2, RF, RW, r1)) return -1;
    double s3 = 1.0 - p->rho * p->rho;
    if (to_fix(sqrt(s3 > 0.0 ? s3 : 0.0) / LN2, RF, RW, r3)) return -1;
    double nrm[RB_NSEG_MAX];
    for (int s = 0; s < ns; s++) {
        double h = seg_h(sch, s);
        double beta = 0.5 * p->eta * sqrt(2.0 * p->H) * m_pow(h, p->H) / ((p->H + 0.5) * (p->H + 1.5));
        if (to_fix(p->rho * beta / LN2, MBF, MBW, &mbq[s])) return -1;
        double rf = (double)(1 << RF), mf = (double)(1 << MBF);
        nrm[s] = LN2 * LN2 * ((*r1 / rf) * (*r1 / rf) + (*r3 / rf) * (*r3 / rf) + 2.0 * (mbq[s] / mf) * (mbq[s] / mf));
        if (to_fix(log2_(2.0 * LN2) - log2_(nrm[s]), YF, CQSW, &cqsq[s])) return -1;
        if (to_fix(hist[s].x0, X0F, 32, &x0q[s])) return -1;
    }
    i = 0;
    for (int s = 0; s < ns; s++) {
        double h = seg_h(sch, s);
        for (int n = 0; n < sch->nsteps[s]; n++, i++) {
            int32_t b;
            if (to_fix(log2_(p->xi0[s] * h) - log2_(nrm[s]) - 0.5 * LN2 * var[i], YF, BW, &b)) return -1;
            Bw[i] = (uint32_t)b;
        }
    }
    return 0;
}

/* ---- a solve (client.solve, edge_interp) ---------------------------------------------------------------------- */
static double ivol(double p, double k, double T, int call) {         /* client.implied_vols, by Newton's method */
    double w = implied_w(p, m_exp(k), call);
    return (m_isfinite(w) && w > 0.0) ? sqrt(w / T) : M_NAN;
}

int rb_solve(const rb_cfg *cfg, const rb_sched *sch, const rb_params *p, int npaths, uint32_t seed, int anti,
             const rb_hist *hist, const double *k, const int *seg, const int *call, int nq, double *price,
             double *iv, rb_result *res) {
    int32_t r1, r3;
    if (make_words(cfg, sch, p, hist, &r1, &r3)) return -1;
    const int ns = sch->nseg, nf = cfg->NF;
    int batch = cfg->P << cfg->LNM;
    int nbatch = (npaths + batch - 1) / batch;
    if (nbatch < 1) nbatch = 1;
    /* every quote's bin, within edges 1 .. NB - 2 */
    static int jq[RB_Q_MAX];
    for (int q = 0; q < nq; q++) {
        int s = seg[q];
        double w = m_scalbn(1.0, -hist[s].sh), x0 = x0q[s] / (double)(1 << X0F);
        jq[q] = (int)m_floor((k[q] / LN2 - x0) / w);
        if (jq[q] < 1 || jq[q] > NB - 2) return -2;
    }
    uint32_t regs[6] = {(uint32_t)ns, (uint32_t)nbatch, seed, (uint32_t)(anti != 0), (uint32_t)r1, (uint32_t)r3};
    bus_write_n(0x0001, regs, 6);
    for (int s = 0; s < ns; s++) {
        uint16_t base = (uint16_t)(0x400 + 64 * s);
        uint32_t sw[9] = {((uint32_t)hist[s].sh << 16) | (uint32_t)sch->nsteps[s], (uint32_t)x0q[s], (uint32_t)c1q[s],
                          (uint32_t)c2q[s], (uint32_t)mbq[s], (uint32_t)cqsq[s], 0u, 0u, 0u};
        bus_write_n(base, sw, 9);
        uint32_t dw[RB_NF_MAX], aw[RB_NF_MAX];
        for (int l = 0; l < nf; l++) { dw[l] = (uint32_t)dq[s][l]; aw[l] = (uint32_t)aq[s][l]; }
        bus_write_n((uint16_t)(base + 16), dw, nf);
        bus_write_n((uint16_t)(base + 32), aw, nf);
    }
    int nstep = 0;
    for (int s = 0; s < ns; s++) nstep += sch->nsteps[s];
    bus_write_n(0x0800, Bw, nstep);
    bus_write(0x0000, 1);
    bus_wait(BUS_BUSY_ENGINE);
    uint32_t st[2], id;
    bus_read_q(0x0000, st, 1);
    bus_read_q(0x0007, st + 1, 1);
    /* the entries: each quote's two edges, every segment's last */
    static uint32_t ent[RB_Q_MAX][2][3], last[RB_NSEG_MAX][3];
    for (int q = 0; q < nq; q++) {
        int e = seg[q] * NB + jq[q];
        bus_read_q((uint16_t)(0x4000 + 4 * (e - 1)), ent[q][0], 3);
        bus_read_q((uint16_t)(0x4000 + 4 * e), ent[q][1], 3);
    }
    for (int s = 0; s < ns; s++) bus_read_q((uint16_t)(0x4000 + 4 * (s * NB + NB - 1)), last[s], 3);
    bus_read_q(0x0008, &id, 1);
    bus_sync();
    if (res) { res->status = st[0]; res->cycles = st[1]; res->npaths = nbatch * batch; }
    if (id != ID_ENGINE) return -3;
    const double ff = (double)(1 << FF);
    for (int q = 0; q < nq; q++) {
        int s = seg[q];
        double w = m_scalbn(1.0, -hist[s].sh), x0 = x0q[s] / (double)(1 << X0F), T = sch->T[s];
        double ntot = (double)last[s][0];
        double stot = (double)(((uint64_t)last[s][2] << 32) | last[s][1]);
        double ke[2], pe[2], ive[2];
        for (int side = 0; side < 2; side++) {
            int jj = jq[q] + side;
            double c = (double)ent[q][side][0];
            double sj = (double)(((uint64_t)ent[q][side][2] << 32) | ent[q][side][1]);
            double k2 = x0 + jj * w, e2 = m_exp(-k2 * LN2);
            double put = (c - e2 * sj / ff) / ntot;               /* per unit of strike (the client's) */
            double cl = (e2 * (stot - sj) / ff - (ntot - c)) / ntot;
            ke[side] = k2 * LN2;
            pe[side] = call[q] ? cl : put;
            ive[side] = ivol(pe[side] * m_exp(ke[side]), ke[side], T, call[q]);   /* in the forward's units */
        }
        double t = (k[q] - ke[0]) / (ke[1] - ke[0]);
        double v = (1.0 - t) * ive[0] + t * ive[1];
        if (m_isfinite(v)) {
            price[q] = black(m_exp(k[q]), v * v * T, call[q]);
            iv[q] = v;
        } else {                                                    /* an edge without a vol: the price itself */
            price[q] = ((1.0 - t) * pe[0] + t * pe[1]) * m_exp(k[q]);
            iv[q] = ivol(price[q], k[q], T, call[q]);
        }
    }
    return 0;
}
