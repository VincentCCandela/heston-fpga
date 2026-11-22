/* The computer's side of tools/jitter.py in C: the jobs of the engines' float64 models, written for one core.
 *
 *   pf     one particle-filter observation              model/pf_float.py FloatPF.step (no jumps)
 *   adi    one Heston or Bates solve of a chain          model/adi_float.py solve, model/bates_float.py solve,
 *                                                        and the quotes sampled as the engine's sampler does
 *   rb     one rough Bergomi solve                       rbergomi/model/rb_float.py simulate_soe, the Gaussians
 *                                                        drawn here, every expiry's paths into the engine's
 *                                                        histograms (256 bins: paths and their sum of F/F0)
 *   lsv    one LSV march                                 lsv/model/lsv_float.py march: the smiles evaluated at
 *                                                        the grid (raw SVI plus the correction's cubic pieces,
 *                                                        as the engine gets them), the march, the prices
 *
 * The operations are the models', in their order; the host's share of a job (schedules, grids, the scheme's
 * coefficients, quote weights) is made in Python once, as the host makes it for the engines.  cj_series() runs
 * a job again and again and times every run (CLOCK_MONOTONIC, the thread's CPU time, getrusage, the CPU it ran
 * on) with nothing but C in the loop.  tools/cjobs.py builds this file and checks every job against its model.
 *
 *   cc -O3 -march=native -ffast-math -fno-finite-math-only -fPIC -shared -o build/libcjobs.so tools/cjobs.c -lm
 */
#define _GNU_SOURCE
#include <errno.h>
#include <math.h>
#include <sched.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

#define LN2 0.69314718055994530942
#define INV_SQRT_2PI 0.39894228040143267794

/* ------------------------------------------------------------------------------------------------------------
 * memory, hashing, clocks
 * ------------------------------------------------------------------------------------------------------------ */
static void *zalloc(size_t bytes)
{
    size_t b = (bytes + 63) & ~(size_t)63;
    void *p = aligned_alloc(64, b ? b : 64);
    if (p)
        memset(p, 0, b ? b : 64);
    return p;
}

static double *dalloc(size_t n) { return (double *)zalloc(n * sizeof(double)); }

static double *dcopy(const double *src, size_t n)
{
    double *p = dalloc(n);
    if (p && src)
        memcpy(p, src, n * sizeof(double));
    return p;
}

static int *icopy(const int *src, size_t n)
{
    int *p = (int *)zalloc(n * sizeof(int));
    if (p && src)
        memcpy(p, src, n * sizeof(int));
    return p;
}

#define FNV0 0xCBF29CE484222325ull
static uint64_t fnv(uint64_t h, const void *p, size_t n)
{
    const unsigned char *b = (const unsigned char *)p;
    for (size_t k = 0; k < n; k++) {
        h ^= b[k];
        h *= 0x100000001B3ull;
    }
    return h;
}

static inline int64_t clock_ns(clockid_t c)
{
    struct timespec ts;
    clock_gettime(c, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

static void sleep_ns(int64_t ns)
{
    if (ns <= 0)
        return;
    struct timespec ts = {(time_t)(ns / 1000000000LL), (long)(ns % 1000000000LL)};
    while (nanosleep(&ts, &ts) == -1 && errno == EINTR) {
    }
}

/* ------------------------------------------------------------------------------------------------------------
 * random numbers: xoshiro256++, and normals by the ziggurat (Doornik's ZIGNOR, 128 blocks)
 * ------------------------------------------------------------------------------------------------------------ */
typedef struct {
    uint64_t s[4];
} rng_t;

static uint64_t splitmix64(uint64_t *x)
{
    uint64_t z = (*x += 0x9E3779B97F4A7C15ull);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ull;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBull;
    return z ^ (z >> 31);
}

static void rng_seed(rng_t *r, uint64_t seed)
{
    for (int k = 0; k < 4; k++)
        r->s[k] = splitmix64(&seed);
}

static inline uint64_t rotl(uint64_t x, int k) { return (x << k) | (x >> (64 - k)); }

static inline uint64_t rng_next(rng_t *r)
{
    uint64_t *s = r->s;
    const uint64_t result = rotl(s[0] + s[3], 23) + s[0];
    const uint64_t t = s[1] << 17;
    s[2] ^= s[0];
    s[3] ^= s[1];
    s[1] ^= s[2];
    s[0] ^= s[3];
    s[2] ^= t;
    s[3] = rotl(s[3], 45);
    return result;
}

static inline double rng_u01(rng_t *r) { return (double)(rng_next(r) >> 11) * 0x1.0p-53; }                 /* [0,1) */
static inline double rng_u01_open(rng_t *r) { return ((double)(rng_next(r) >> 11) + 0.5) * 0x1.0p-53; }     /* (0,1) */

#define ZIG_C 128
#define ZIG_R 3.442619855899
#define ZIG_V 9.91256303526217e-3
static double zig_x[ZIG_C + 1], zig_r[ZIG_C];
static int zig_ready;

static void zig_init(void)
{
    if (zig_ready)
        return;
    double f = exp(-0.5 * ZIG_R * ZIG_R);
    zig_x[0] = ZIG_V / f;
    zig_x[1] = ZIG_R;
    zig_x[ZIG_C] = 0.0;
    for (int i = 2; i < ZIG_C; i++) {
        zig_x[i] = sqrt(-2.0 * log(ZIG_V / zig_x[i - 1] + f));
        f = exp(-0.5 * zig_x[i] * zig_x[i]);
    }
    for (int i = 0; i < ZIG_C; i++)
        zig_r[i] = zig_x[i + 1] / zig_x[i];
    zig_ready = 1;
}

static double zig_tail(rng_t *r, double dmin, int neg)
{
    double x, y;
    do {
        x = log(rng_u01_open(r)) / dmin;
        y = log(rng_u01_open(r));
    } while (-2.0 * y < x * x);
    return neg ? x - dmin : dmin - x;
}

static inline double rng_normal(rng_t *r)
{
    for (;;) {
        uint64_t b = rng_next(r);
        double u = 2.0 * ((double)(b >> 11) * 0x1.0p-53) - 1.0;   /* the top 53 bits ... */
        unsigned i = (unsigned)(b & 0x7F);                          /* ... and the low 7: no bit used twice */
        if (fabs(u) < zig_r[i])
            return u * zig_x[i];
        if (i == 0)
            return zig_tail(r, ZIG_R, u < 0.0);
        double x = u * zig_x[i];
        double f0 = exp(-0.5 * (zig_x[i] * zig_x[i] - x * x));
        double f1 = exp(-0.5 * (zig_x[i + 1] * zig_x[i + 1] - x * x));
        if (f1 + rng_u01(r) * (f0 - f1) < 1.0)
            return x;
    }
}

/* n normals from a seed: for the generator's own checks */
void cj_normals(uint64_t seed, int64_t n, double *out)
{
    rng_t r;
    zig_init();
    rng_seed(&r, seed);
    for (int64_t k = 0; k < n; k++)
        out[k] = rng_normal(&r);
}

/* ------------------------------------------------------------------------------------------------------------
 * shared by the PDE jobs: the v operator (grid.Grid.v_operator), row-normalised PCR (adi_float.pcr_v_tables)
 * ------------------------------------------------------------------------------------------------------------ */
static void v_operator(int NV, const double *v, const double *dm, const double *dp, double kappa, double theta,
                       double sigma, double *a2, double *c2)
{
    double s2 = sigma * sigma;
    for (int j = 0; j < NV; j++)
        a2[j] = c2[j] = 0.0;
    for (int j = 1; j < NV - 1; j++) {
        double drift = kappa * (theta - v[j]);
        double den_a = dm[j] * (dm[j] + dp[j]), den_c = dp[j] * (dm[j] + dp[j]);
        double ac = (s2 * v[j] - drift * dp[j]) / den_a;
        double cc = (s2 * v[j] + drift * dm[j]) / den_c;
        if (ac >= 0.0 && cc >= 0.0) {
            a2[j] = ac;
            c2[j] = cc;
        } else {
            double da = s2 * v[j] / den_a, dc = s2 * v[j] / den_c;
            if (drift >= 0.0) {
                a2[j] = da;
                c2[j] = dc + drift / dp[j];
            } else {
                a2[j] = da - drift / dm[j];
                c2[j] = dc;
            }
        }
    }
    c2[0] = kappa * theta / dp[0];
    a2[NV - 1] = s2 * v[NV - 1] / (dm[NV - 1] * dm[NV - 1]);
}

/* levels of row-normalised PCR from the normalised rows (al towards j - s, ga towards j + s; overwritten) */
static void pcr_levels(int NV, int levels, double *al, double *ga, double *KC, double *K1, double *K2,
                       double *tmp /* 4 NV */)
{
    double *al_m = tmp, *ga_m = tmp + NV, *al_p = tmp + 2 * NV, *ga_p = tmp + 3 * NV;
    for (int lev = 0; lev < levels; lev++) {
        int s = 1 << lev;
        for (int j = 0; j < NV; j++) {
            al_m[j] = j >= s ? al[j - s] : 0.0;
            ga_m[j] = j >= s ? ga[j - s] : 0.0;
            al_p[j] = j < NV - s ? al[j + s] : 0.0;
            ga_p[j] = j < NV - s ? ga[j + s] : 0.0;
        }
        double *kc = KC + (size_t)lev * NV, *k1 = K1 + (size_t)lev * NV, *k2 = K2 + (size_t)lev * NV;
        for (int j = 0; j < NV; j++) {
            double n = 1.0 / (1.0 - al[j] * ga_m[j] - ga[j] * al_p[j]);
            kc[j] = n;
            k1[j] = n * al[j];
            k2[j] = n * ga[j];
        }
        for (int j = 0; j < NV; j++) {
            al[j] = k1[j] * al_m[j];
            ga[j] = k2[j] * ga_p[j];
        }
    }
}

/* one row through the levels: a holds the prescaled row inside zero padding of PAD on each side; b the same
 * size; the result is left in *res (a or b) */
static void pcr_row(int NV, int levels, const double *KC, const double *K1, const double *K2, double *a, double *b,
                    double **res)
{
    for (int lev = 0; lev < levels; lev++) {
        int s = 1 << lev;
        const double *kc = KC + (size_t)lev * NV, *k1 = K1 + (size_t)lev * NV, *k2 = K2 + (size_t)lev * NV;
        for (int j = 0; j < NV; j++)
            b[j] = kc[j] * a[j] + k1[j] * a[j - s] + k2[j] * a[j + s];
        double *t = a;
        a = b;
        b = t;
    }
    *res = a;
}

static int log2i(int n)
{
    int l = 0;
    while ((1 << l) < n)
        l++;
    return l;
}

/* ------------------------------------------------------------------------------------------------------------
 * pf: one observation of the bootstrap filter (pf_float.FloatPF.step without jumps)
 * ------------------------------------------------------------------------------------------------------------ */
typedef struct {
    int n;
    double kappa, theta, sigma, rho, dt, ret_sd;
    double *h, *w, *c, *hp;
    rng_t rng, rret;
    double est;
} pf_t;

void *cj_pf_new(int n, double kappa, double theta, double sigma, double rho, double dt, double v0, double spread,
                uint64_t seed, uint64_t seed_ret, double ret_sd)
{
    zig_init();
    pf_t *p = (pf_t *)zalloc(sizeof(pf_t));
    p->n = n;
    p->kappa = kappa;
    p->theta = theta;
    p->sigma = sigma;
    p->rho = rho;
    p->dt = dt;
    p->ret_sd = ret_sd;
    p->h = dalloc(n);
    p->w = dalloc(n);
    p->c = dalloc(n);
    p->hp = dalloc(n);
    rng_seed(&p->rng, seed);
    rng_seed(&p->rret, seed_ret);
    for (int k = 0; k < n; k++)
        p->h[k] = log(v0) + spread * rng_normal(&p->rng);
    return p;
}

void cj_pf_set_h(void *ctx, const double *h) { memcpy(((pf_t *)ctx)->h, h, ((pf_t *)ctx)->n * sizeof(double)); }
void cj_pf_get_h(void *ctx, double *h) { memcpy(h, ((pf_t *)ctx)->h, ((pf_t *)ctx)->n * sizeof(double)); }

/* z: the n normals of the propagation, or NULL to draw them */
static double pf_step(pf_t *p, double r, double U1, const double *z)
{
    const int n = p->n;
    double *restrict h = p->h, *restrict w = p->w, *restrict c = p->c, *restrict hp = p->hp;
    const double y = r / sqrt(p->dt);
    double mx = -INFINITY;
    for (int k = 0; k < n; k++) {
        double lw = -0.5 * h[k] - 0.5 * y * y / exp(h[k]);
        w[k] = lw;
        mx = lw > mx ? lw : mx;
    }
    double sum = 0.0;
    for (int k = 0; k < n; k++) {
        w[k] = exp(w[k] - mx);
        sum += w[k];
    }
    double est = 0.0, acc = 0.0;
    for (int k = 0; k < n; k++) {
        w[k] /= sum;
        est += w[k] * (-0.5 * h[k] / LN2);
        acc += w[k];
        c[k] = acc;
    }
    int i = 0;                                   /* systematic resampling: searchsorted(c, u, "left") */
    for (int k = 0; k < n; k++) {
        double u = (k + U1) / n;
        while (i < n - 1 && c[i] < u)
            i++;
        hp[k] = h[i];
    }
    const double sq = sqrt(1.0 - p->rho * p->rho), sdt = sqrt(p->dt);
    const double drift0 = p->kappa * p->theta - 0.5 * p->sigma * p->sigma;
    const double lo = log(0x1.0p-16), hi = log(16.0);
    for (int k = 0; k < n; k++) {
        double vp = exp(hp[k]), svp = sqrt(vp);
        double zz = z ? z[k] : rng_normal(&p->rng);
        double dW = sdt * (p->rho * (y / svp) + sq * zz);
        double hn = hp[k] + (drift0 / vp - p->kappa) * p->dt + p->sigma / svp * dW;
        h[k] = hn < lo ? lo : (hn > hi ? hi : hn);
    }
    p->est = est;
    return est;
}

double cj_pf_step_given(void *ctx, double r, double U1, const double *z) { return pf_step((pf_t *)ctx, r, U1, z); }

static uint64_t pf_run(void *ctx)
{
    pf_t *p = (pf_t *)ctx;
    double r = rng_normal(&p->rret) * p->ret_sd;   /* a new trade's return, as tools/jitter.py feeds the board */
    pf_step(p, r, rng_u01(&p->rng), NULL);
    return 0;                                      /* new data every run: no digest */
}

void cj_pf_free(void *ctx)
{
    pf_t *p = (pf_t *)ctx;
    free(p->h);
    free(p->w);
    free(p->c);
    free(p->hp);
    free(p);
}

/* ------------------------------------------------------------------------------------------------------------
 * adi: one Heston or Bates solve (adi_float.solve, bates_float.solve) and the quotes sampled at their expiries
 * ------------------------------------------------------------------------------------------------------------ */
typedef struct {
    int NX, NV, levels, nseg, nq, jumps, keep;
    double kappa, theta, sigma, rho, lam, mu, delta;
    double *x, *v, *l, *r, *gm, *gp, *dvm, *dvp, *hm, *hp, *xmid, *idm, *idp, *omega, *payoff;
    double *seg_dt, *seg_th;
    int *seg_n, *seg_hv;
    int *q_seg, *q_i0, j0;
    double *q_wx, wv[8];
    double *res, *snap;
    /* work */
    double *U, *D0, *D2, *Y, *FY, *E, *T1, *P, *Q, *CP, *G3, *kap, *jrow;
    double *vdt, *Ea, *Ec, *Mm, *Mp, *a2, *c2, *N0, *KC, *K1, *K2, *al, *ga, *tmp, *rowU, *rowG, *pa, *pb;
    int pad;
} adi_t;

void *cj_adi_new(int NX, int NV, const double *grid /* 15 x NX/NV arrays, see cjobs.py */, int nseg,
                 const double *seg_dt, const double *seg_th, const int *seg_n, const int *seg_hv, double kappa,
                 double theta, double sigma, double rho, int jumps, double lam, double mu, double delta, int nq,
                 const int *q_seg, const int *q_i0, const double *q_wx, int j0, const double *wv, int keep)
{
    adi_t *c = (adi_t *)zalloc(sizeof(adi_t));
    c->NX = NX;
    c->NV = NV;
    c->levels = log2i(NV);
    c->nseg = nseg;
    c->nq = nq;
    c->jumps = jumps;
    c->keep = keep;
    c->kappa = kappa;
    c->theta = theta;
    c->sigma = sigma;
    c->rho = rho;
    c->lam = lam;
    c->mu = mu;
    c->delta = delta;
    const double *g = grid;          /* x, l, r, gm, gp, xmid, idm, idp, omega, payoff (NX); v, dvm, dvp, hm, hp (NV) */
    c->x = dcopy(g, NX);
    g += NX;
    c->l = dcopy(g, NX);
    g += NX;
    c->r = dcopy(g, NX);
    g += NX;
    c->gm = dcopy(g, NX);
    g += NX;
    c->gp = dcopy(g, NX);
    g += NX;
    c->xmid = dcopy(g, NX);
    g += NX;
    c->idm = dcopy(g, NX);
    g += NX;
    c->idp = dcopy(g, NX);
    g += NX;
    c->omega = dcopy(g, NX);
    g += NX;
    c->payoff = dcopy(g, NX);
    g += NX;
    c->v = dcopy(g, NV);
    g += NV;
    c->dvm = dcopy(g, NV);
    g += NV;
    c->dvp = dcopy(g, NV);
    g += NV;
    c->hm = dcopy(g, NV);
    g += NV;
    c->hp = dcopy(g, NV);
    c->seg_dt = dcopy(seg_dt, nseg);
    c->seg_th = dcopy(seg_th, nseg);
    c->seg_n = icopy(seg_n, nseg);
    c->seg_hv = icopy(seg_hv, nseg);
    c->q_seg = icopy(q_seg, nq);
    c->q_i0 = icopy(q_i0, nq);
    c->q_wx = dcopy(q_wx, 4 * (size_t)nq);
    c->j0 = j0;
    memcpy(c->wv, wv, 8 * sizeof(double));
    c->res = dalloc(2 * (size_t)nq + 1);
    size_t F = (size_t)NX * NV;
    if (keep)
        c->snap = dalloc(F * nseg);
    c->U = dalloc(F);
    c->D0 = dalloc(F);
    c->D2 = dalloc(F);
    c->Y = dalloc(F);
    c->FY = dalloc(F);
    c->E = dalloc(F);
    c->T1 = dalloc(F);
    c->P = dalloc(F);
    c->Q = dalloc(F);
    c->CP = dalloc(F);
    c->kap = dalloc(F);
    c->jrow = dalloc(NV);
    c->G3 = jumps ? dalloc((size_t)NX * NX) : NULL;
    c->vdt = dalloc(NV);
    c->Ea = dalloc(NV);
    c->Ec = dalloc(NV);
    c->Mm = dalloc(NV);
    c->Mp = dalloc(NV);
    c->a2 = dalloc(NV);
    c->c2 = dalloc(NV);
    c->N0 = dalloc(NV);
    c->al = dalloc(NV);
    c->ga = dalloc(NV);
    c->tmp = dalloc(4 * (size_t)NV);
    c->KC = dalloc((size_t)c->levels * NV);
    c->K1 = dalloc((size_t)c->levels * NV);
    c->K2 = dalloc((size_t)c->levels * NV);
    c->rowU = dalloc(NV + 2);
    c->rowG = dalloc(NV + 2);
    c->pad = NV;
    c->pa = dalloc(3 * (size_t)NV);
    c->pb = dalloc(3 * (size_t)NV);
    return c;
}

static double ndtr(double x) { return 0.5 * erfc(-x * M_SQRT1_2); }

static double kfun(double a, double mu, double delta)        /* bates_float.kfun */
{
    double s = a + mu, t = fabs(s / delta);
    double R = exp(-0.5 * t * t) * INV_SQRT_2PI - t * ndtr(-t);
    return delta * R + (s > 0.0 ? s : 0.0) - (a > 0.0 ? a : 0.0);
}

static void adi_jump_coeffs(adi_t *c)                         /* bates_float.jump_coeffs3 */
{
    const int N = c->NX;
    for (int i = 0; i < N; i++) {
        double *row = c->G3 + (size_t)i * N;
        double kp_prev = 0.0;
        for (int m = 0; m < N; m++) {
            double k0 = kfun(c->x[i] - c->x[m], c->mu, c->delta);
            double kp = kfun(c->x[i] - c->xmid[m], c->mu, c->delta);
            double km = m > 0 ? kp_prev : 0.0;
            row[m] = k0 + 2.0 * kp + c->omega[m] * (km - kp);
            kp_prev = kp;
        }
        row[0] = 3.0 * c->mu;
        row[N - 1] = 0.0;
    }
}

/* D += a (G3 @ curvature(U)) / 3 */
static void adi_jump_add(adi_t *c, const double *U, double *D, double a)
{
    const int NX = c->NX, NV = c->NV;
    for (int m = 0; m < NX; m++) {
        double *k = c->kap + (size_t)m * NV;
        const double *u = U + (size_t)m * NV;
        double im = c->idm[m], ip = c->idp[m];
        for (int j = 0; j < NV; j++) {
            double dm = m > 0 ? u[j - NV] - u[j] : 0.0;
            double dp = m < NX - 1 ? u[j + NV] - u[j] : 0.0;
            k[j] = im * dm + ip * dp;
        }
    }
    double *restrict row = c->jrow;
    for (int i = 0; i < NX; i++) {
        const double *g = c->G3 + (size_t)i * NX;
        for (int j = 0; j < NV; j++)
            row[j] = 0.0;
        for (int m = 0; m < NX; m++) {
            const double gm = g[m];
            const double *restrict k = c->kap + (size_t)m * NV;
            for (int j = 0; j < NV; j++)
                row[j] += gm * k[j];
        }
        double *d = D + (size_t)i * NV;
        for (int j = 0; j < NV; j++)
            d[j] += a * (row[j] / 3.0);
    }
}

/* out = dt F(U) (adi_float.explicit) */
static void adi_explicit(adi_t *c, const double *U, double *out)
{
    const int NX = c->NX, NV = c->NV;
    double *restrict G = c->rowG + 1, *restrict u = c->rowU + 1;
    const double *vdt = c->vdt, *Mm = c->Mm, *Mp = c->Mp, *Ea = c->Ea, *Ec = c->Ec;
    for (int i = 0; i < NX; i++) {
        const double *ui = U + (size_t)i * NV;
        double *restrict o = out + (size_t)i * NV;
        if (i > 0 && i < NX - 1) {
            const double *um = ui - NV, *up = ui + NV;
            double li = c->l[i], ri = c->r[i], gmi = c->gm[i], gpi = c->gp[i];
            for (int j = 0; j < NV; j++) {
                double dm = um[j] - ui[j], dp = up[j] - ui[j];
                o[j] = li * dm + ri * dp;
                G[j] = gmi * dm + gpi * dp;
            }
        } else {
            for (int j = 0; j < NV; j++)
                o[j] = G[j] = 0.0;    /* the Dirichlet rows carry no x weights */
        }
        G[-1] = G[0];
        G[NV] = G[NV - 1];
        memcpy(u, ui, NV * sizeof(double));
        u[-1] = u[0];
        u[NV] = u[NV - 1];
        for (int j = 0; j < NV; j++)
            o[j] = vdt[j] * o[j] + Mm[j] * (G[j - 1] - G[j]) + Mp[j] * (G[j + 1] - G[j]) + Ea[j] * (u[j - 1] - u[j]) +
                   Ec[j] * (u[j + 1] - u[j]);
    }
}

/* Y = (I - th dt A1)^-1 D along x (adi_float.solve_x) */
static void adi_solve_x(adi_t *c, const double *D, double *Y)
{
    const int NX = c->NX, NV = c->NV;
    for (int j = 0; j < NV; j++)
        Y[j] = c->P[j] * D[j];
    for (int i = 1; i < NX; i++) {
        const double *restrict P = c->P + (size_t)i * NV, *restrict Q = c->Q + (size_t)i * NV;
        const double *restrict d = D + (size_t)i * NV, *restrict fp = Y + (size_t)(i - 1) * NV;
        double *restrict f = Y + (size_t)i * NV;
        for (int j = 0; j < NV; j++)
            f[j] = P[j] * d[j] + Q[j] * fp[j];
    }
    for (int i = NX - 2; i >= 0; i--) {
        const double *restrict CP = c->CP + (size_t)i * NV, *restrict yn = Y + (size_t)(i + 1) * NV;
        double *restrict y = Y + (size_t)i * NV;
        for (int j = 0; j < NV; j++)
            y[j] = y[j] + CP[j] * yn[j];
    }
}

/* Y = (I - th dt A2)^-1 D along v (adi_float.solve_v) */
static void adi_solve_v(adi_t *c, const double *D, double *Y)
{
    const int NX = c->NX, NV = c->NV, pad = c->pad;
    double *a = c->pa + pad, *b = c->pb + pad, *res;
    for (int i = 0; i < NX; i++) {
        const double *d = D + (size_t)i * NV;
        for (int j = 0; j < NV; j++)
            a[j] = d[j] * c->N0[j];
        pcr_row(NV, c->levels, c->KC, c->K1, c->K2, a, b, &res);
        memcpy(Y + (size_t)i * NV, res, NV * sizeof(double));
    }
}

static void adi_tables(adi_t *c, double dt, double th)
{
    const int NX = c->NX, NV = c->NV;
    double thdt = th * dt;
    v_operator(NV, c->v, c->dvm, c->dvp, c->kappa, c->theta, c->sigma, c->a2, c->c2);
    for (int j = 0; j < NV; j++) {                             /* explicit_tables */
        c->vdt[j] = c->v[j] * dt;
        c->Ea[j] = c->a2[j] * dt;
        c->Ec[j] = c->c2[j] * dt;
        c->Mm[j] = c->rho * c->sigma * c->v[j] * dt * c->hm[j];
        c->Mp[j] = c->rho * c->sigma * c->v[j] * dt * c->hp[j];
    }
    double *cp = c->tmp;                                       /* thomas_x_tables */
    for (int j = 0; j < NV; j++)
        cp[j] = 0.0;
    for (int i = 0; i < NX; i++) {
        double *P = c->P + (size_t)i * NV, *Q = c->Q + (size_t)i * NV, *CP = c->CP + (size_t)i * NV;
        for (int j = 0; j < NV; j++) {
            double s = thdt * c->v[j], A = s * c->l[i], C = s * c->r[i];
            double den = 1.0 + C + A * (1.0 - cp[j]);
            P[j] = 1.0 / den;
            Q[j] = A / den;
            CP[j] = C / den;
            cp[j] = CP[j];
        }
    }
    for (int j = 0; j < NV; j++) {                             /* pcr_v_tables */
        double A = thdt * c->a2[j], C = thdt * c->c2[j], B = 1.0 + A + C;
        c->N0[j] = 1.0 / B;
        c->al[j] = A / B;
        c->ga[j] = C / B;
    }
    pcr_levels(NV, c->levels, c->al, c->ga, c->KC, c->K1, c->K2, c->tmp);
}

static void adi_sample(adi_t *c, int seg, const double *U)
{
    const int NV = c->NV;
    for (int q = 0; q < c->nq; q++) {
        if (c->q_seg[q] != seg)
            continue;
        const double *wx = c->q_wx + 4 * (size_t)q;
        for (int set = 0; set < 2; set++) {
            const double *wv = c->wv + 4 * set;
            double acc = 0.0;
            for (int a = 0; a < 4; a++) {
                const double *u = U + (size_t)(c->q_i0[q] + a) * NV + c->j0;
                acc += wx[a] * (wv[0] * u[0] + wv[1] * u[1] + wv[2] * u[2] + wv[3] * u[3]);
            }
            c->res[2 * q + set] = acc;
        }
    }
}

static void adi_solve(adi_t *c)
{
    const int NX = c->NX, NV = c->NV;
    const size_t F = (size_t)NX * NV;
    double *U = c->U, *D0 = c->D0, *D2 = c->D2, *Y = c->Y, *FY = c->FY, *E = c->E, *T1 = c->T1;
    for (int i = 0; i < NX; i++)
        for (int j = 0; j < NV; j++)
            U[(size_t)i * NV + j] = c->payoff[i];
    int on = c->jumps && c->lam > 0.0;
    if (on)
        adi_jump_coeffs(c);
    for (int s = 0; s < c->nseg; s++) {
        double dt = c->seg_dt[s];
        adi_tables(c, dt, c->seg_th[s]);
        double a = on ? c->lam * dt : 0.0;
        for (int k = 0; k < c->seg_n[s]; k++) {
            adi_explicit(c, U, D0);
            if (on)
                adi_jump_add(c, U, D0, a);
            adi_solve_x(c, D0, T1);
            adi_solve_v(c, T1, D2);
            for (size_t n = 0; n < F; n++)
                Y[n] = U[n] + D2[n];
            if (c->seg_hv[s]) {
                adi_explicit(c, Y, FY);
                if (on)
                    adi_jump_add(c, Y, FY, a);
                for (size_t n = 0; n < F; n++)
                    E[n] = -D2[n] + 0.5 * D0[n] + 0.5 * FY[n];
                adi_solve_x(c, E, T1);
                adi_solve_v(c, T1, E);
                for (size_t n = 0; n < F; n++)
                    U[n] = Y[n] + E[n];
            } else {
                double *t = U;
                U = Y;
                Y = t;
            }
        }
        if (c->keep)
            memcpy(c->snap + F * s, U, F * sizeof(double));
        adi_sample(c, s, U);
    }
    c->U = U;                                                   /* the buffers may have traded places */
    c->Y = Y;
}

static uint64_t adi_run(void *ctx)
{
    adi_t *c = (adi_t *)ctx;
    adi_solve(c);
    return fnv(FNV0, c->res, 2 * (size_t)c->nq * sizeof(double));
}

void cj_adi_results(void *ctx, double *res, double *snap)
{
    adi_t *c = (adi_t *)ctx;
    memcpy(res, c->res, 2 * (size_t)c->nq * sizeof(double));
    if (snap && c->keep)
        memcpy(snap, c->snap, (size_t)c->NX * c->NV * c->nseg * sizeof(double));
}

void cj_adi_free(void *ctx)
{
    adi_t *c = (adi_t *)ctx;
    double *bufs[] = {c->x, c->v, c->l, c->r, c->gm, c->gp, c->dvm, c->dvp, c->hm, c->hp, c->xmid, c->idm, c->idp,
                      c->omega, c->payoff, c->seg_dt, c->seg_th, c->q_wx, c->res, c->snap, c->U, c->D0, c->D2, c->Y,
                      c->FY, c->E, c->T1, c->P, c->Q, c->CP, c->G3, c->kap, c->jrow, c->vdt, c->Ea, c->Ec, c->Mm,
                      c->Mp, c->a2, c->c2, c->N0, c->KC, c->K1, c->K2, c->al, c->ga, c->tmp, c->rowU, c->rowG, c->pa,
                      c->pb};
    for (size_t k = 0; k < sizeof bufs / sizeof bufs[0]; k++)
        free(bufs[k]);
    free(c->seg_n);
    free(c->seg_hv);
    free(c->q_seg);
    free(c->q_i0);
    free(c);
}

/* ------------------------------------------------------------------------------------------------------------
 * rb: one rough Bergomi solve (rb_float.simulate_soe, antithetic pairs), the paths into histograms per expiry
 * ------------------------------------------------------------------------------------------------------------ */
typedef struct {
    int npaths, nstep, nseg, nf, nb;
    int *step_seg, *seg_end;
    double *c1, *c2, *d, *a, *vh, *cvar, *mb, *nrm, *x0, *wid;
    double eta, rho, rr;
    uint64_t seed;
    int64_t *cnt;
    double *s1;
    double *X, *Y, *G, *sumH, *z1, *z2, *z3, *xout;
    const double *given1, *given2, *given3;   /* checks: the Gaussians from outside, [step][path] */
} rb_t;

void *cj_rb_new(int npaths, int nstep, int nseg, int nf, int nb, const int *step_seg, const int *seg_end,
                const double *c1, const double *c2, const double *d, const double *a, const double *vh,
                const double *varY, const double *mb, const double *nrm, double eta, double rho, const double *x0,
                const double *wid, uint64_t seed)
{
    zig_init();
    rb_t *c = (rb_t *)zalloc(sizeof(rb_t));
    c->npaths = npaths;
    c->nstep = nstep;
    c->nseg = nseg;
    c->nf = nf;
    c->nb = nb;
    c->step_seg = icopy(step_seg, nstep);
    c->seg_end = icopy(seg_end, nseg);
    c->c1 = dcopy(c1, nseg);
    c->c2 = dcopy(c2, nseg);
    c->d = dcopy(d, (size_t)nseg * nf);
    c->a = dcopy(a, (size_t)nseg * nf);
    c->vh = dcopy(vh, nstep);
    c->cvar = dalloc(nstep);
    for (int i = 0; i < nstep; i++)
        c->cvar[i] = 0.5 * eta * eta * varY[i];
    c->mb = dcopy(mb, nstep);
    c->nrm = dcopy(nrm, nstep);
    c->eta = eta;
    c->rho = rho;
    c->rr = sqrt(fmax(1.0 - rho * rho, 0.0));
    c->x0 = dcopy(x0, nseg);
    c->wid = dcopy(wid, nseg);
    c->seed = seed;
    c->cnt = (int64_t *)zalloc((size_t)nseg * nb * sizeof(int64_t));
    c->s1 = dalloc((size_t)nseg * nb);
    c->X = dalloc(npaths);
    c->Y = dalloc(npaths);
    c->G = dalloc((size_t)nf * npaths);
    c->sumH = dalloc(npaths);
    c->z1 = dalloc(npaths);
    c->z2 = dalloc(npaths);
    c->z3 = dalloc(npaths);
    c->xout = dalloc((size_t)npaths * nseg);
    return c;
}

static void rb_solve(rb_t *c)
{
    const int np = c->npaths, nf = c->nf, nb = c->nb;
    double *restrict X = c->X, *restrict Y = c->Y, *restrict G = c->G, *restrict sumH = c->sumH;
    rng_t rng;
    rng_seed(&rng, c->seed);
    memset(X, 0, np * sizeof(double));
    memset(Y, 0, np * sizeof(double));
    memset(G, 0, (size_t)nf * np * sizeof(double));
    memset(c->cnt, 0, (size_t)c->nseg * nb * sizeof(int64_t));
    memset(c->s1, 0, (size_t)c->nseg * nb * sizeof(double));
    int seg_out = 0;
    for (int i = 0; i < c->nstep; i++) {
        const int s = c->step_seg[i];
        const double *restrict z1, *restrict z2, *restrict z3;
        if (c->given1) {
            z1 = c->given1 + (size_t)i * np;
            z2 = c->given2 + (size_t)i * np;
            z3 = c->given3 + (size_t)i * np;
        } else {                                    /* the engine draws its own: antithetic pairs */
            for (int m = 0; m < np; m += 2) {
                double a1 = rng_normal(&rng), a2 = rng_normal(&rng), a3 = rng_normal(&rng);
                c->z1[m] = a1;
                c->z1[m + 1] = -a1;
                c->z2[m] = a2;
                c->z2[m + 1] = -a2;
                c->z3[m] = a3;
                c->z3[m + 1] = -a3;
            }
            z1 = c->z1;
            z2 = c->z2;
            z3 = c->z3;
        }
        const double vhi = c->vh[i], cv = c->cvar[i], nr = c->nrm[i], mbi = c->mb[i], eta = c->eta, rho = c->rho,
                     rr = c->rr;
        for (int p = 0; p < np; p++) {             /* the forward over the cell, with Y at its start */
            double v = vhi * exp(eta * Y[p] - cv);
            double x1 = z1[p];
            X[p] += sqrt(v) * nr * (rho * x1 + rr * z3[p] + mbi * (x1 * x1 - 1.0)) - 0.5 * v;
        }
        for (int p = 0; p < np; p++)
            sumH[p] = 0.0;
        for (int f = 0; f < nf; f++) {              /* the history factors, then Y at the cell's end */
            const double df = c->d[(size_t)s * nf + f], af = c->a[(size_t)s * nf + f];
            double *restrict g = G + (size_t)f * np;
            for (int p = 0; p < np; p++) {
                double hh = g[p] * df;
                sumH[p] += hh;
                g[p] = hh + z1[p] * af;
            }
        }
        const double c1 = c->c1[s], c2 = c->c2[s];
        for (int p = 0; p < np; p++)
            Y[p] = c1 * z1[p] + c2 * z2[p] + sumH[p];
        while (seg_out < c->nseg && i + 1 == c->seg_end[seg_out]) {   /* an expiry: its histogram */
            int64_t *cnt = c->cnt + (size_t)seg_out * nb;
            double *s1 = c->s1 + (size_t)seg_out * nb;
            const double x0 = c->x0[seg_out], iw = 1.0 / c->wid[seg_out];
            double *xo = c->xout + (size_t)seg_out * np;
            for (int p = 0; p < np; p++) {
                double x = X[p];
                xo[p] = x;
                int j = (int)floor((x / LN2 - x0) * iw);
                j = j < 0 ? 0 : (j >= nb ? nb - 1 : j);
                cnt[j] += 1;
                s1[j] += exp(x);
            }
            seg_out++;
        }
    }
}

static uint64_t rb_run(void *ctx)
{
    rb_t *c = (rb_t *)ctx;
    rb_solve(c);
    uint64_t h = fnv(FNV0, c->cnt, (size_t)c->nseg * c->nb * sizeof(int64_t));
    return fnv(h, c->s1, (size_t)c->nseg * c->nb * sizeof(double));
}

/* checks: the solve from given Gaussians ([step][path] each); X at every expiry ([expiry][path]), histograms */
void cj_rb_given(void *ctx, const double *z1, const double *z2, const double *z3, double *xout, int64_t *cnt,
                 double *s1)
{
    rb_t *c = (rb_t *)ctx;
    c->given1 = z1;
    c->given2 = z2;
    c->given3 = z3;
    rb_solve(c);
    c->given1 = c->given2 = c->given3 = NULL;
    memcpy(xout, c->xout, (size_t)c->npaths * c->nseg * sizeof(double));
    memcpy(cnt, c->cnt, (size_t)c->nseg * c->nb * sizeof(int64_t));
    memcpy(s1, c->s1, (size_t)c->nseg * c->nb * sizeof(double));
}

void cj_rb_hist(void *ctx, int64_t *cnt, double *s1)
{
    rb_t *c = (rb_t *)ctx;
    memcpy(cnt, c->cnt, (size_t)c->nseg * c->nb * sizeof(int64_t));
    memcpy(s1, c->s1, (size_t)c->nseg * c->nb * sizeof(double));
}

void cj_rb_free(void *ctx)
{
    rb_t *c = (rb_t *)ctx;
    double *bufs[] = {c->c1, c->c2, c->d, c->a, c->vh, c->cvar, c->mb, c->nrm, c->x0, c->wid, c->s1, c->X, c->Y,
                      c->G, c->sumH, c->z1, c->z2, c->z3, c->xout};
    for (size_t k = 0; k < sizeof bufs / sizeof bufs[0]; k++)
        free(bufs[k]);
    free(c->step_seg);
    free(c->seg_end);
    free(c->cnt);
    free(c);
}

/* ------------------------------------------------------------------------------------------------------------
 * lsv: one LSV march (lsv_float.march): smiles, leverage at every step, the HV steps of the masses, prices
 * ------------------------------------------------------------------------------------------------------------ */
#define LAM_MIN 1e-3
#define LAM_MAX 4096.0
#define EXTRAP_MAX 0.5
#define EXTRAP_REL 0.2
#define G_FLOOR 1e-4
#define LV_CAP 400.0

typedef struct {
    int NX, NV, levels, nseg, nexp, extrap, nq_total, npc_total;
    double kappa, theta, xi, rho, eps;
    double *x, *v, *l, *r, *gm, *gp, *dvm, *dvp, *hm, *hp, *ex;
    double *seg_dt, *seg_th;
    int *seg_n, *seg_hv, *seg_price;
    double *T, *svi;               /* per expiry: T, raw SVI a b rho m sigma */
    int *pc_off, *pc_n;            /* per expiry: its pieces (t_left, t_right, s0, s1, s2, s3) */
    double *pc;
    int *q_off, *q_n, *q_i0, *q_call;   /* per expiry: its quotes (window start, call?) and weights */
    double *q_w;
    double *m0, *prices;
    /* work */
    double *W, *W1, *W2, *m, *D0, *D2, *Y, *E0, *T1, *T2, *fbuf, *Fx, *CPx, *lam, *L, *E, *Eh0, *Eh1, *sig2, *S0, *S1;
    double *vdt, *Ea, *Ec, *mix, *s, *a2, *c2, *al, *be, *N0, *KC, *K1, *K2, *alpha, *gamma, *tmp, *pa, *pb, *rhs;
    double *M, *C, *P;
    int pad;
} lsv_t;

void *cj_lsv_new(int NX, int NV, const double *grid /* x l r gm gp (NX); v dvm dvp hm hp (NV) */, int nseg,
                 const double *seg_dt, const double *seg_th, const int *seg_n, const int *seg_hv, const int *seg_price,
                 double kappa, double theta, double xi, double rho, double eps, int extrap, int nexp, const double *T,
                 const double *svi, const int *pc_n, const double *pc, const int *q_n, const int *q_i0,
                 const int *q_call, const double *q_w, const double *m0)
{
    lsv_t *c = (lsv_t *)zalloc(sizeof(lsv_t));
    c->NX = NX;
    c->NV = NV;
    c->levels = log2i(NV);
    c->nseg = nseg;
    c->nexp = nexp;
    c->extrap = extrap;
    c->kappa = kappa;
    c->theta = theta;
    c->xi = xi;
    c->rho = rho;
    c->eps = eps;
    const double *g = grid;
    c->x = dcopy(g, NX);
    g += NX;
    c->l = dcopy(g, NX);
    g += NX;
    c->r = dcopy(g, NX);
    g += NX;
    c->gm = dcopy(g, NX);
    g += NX;
    c->gp = dcopy(g, NX);
    g += NX;
    c->v = dcopy(g, NV);
    g += NV;
    c->dvm = dcopy(g, NV);
    g += NV;
    c->dvp = dcopy(g, NV);
    g += NV;
    c->hm = dcopy(g, NV);
    g += NV;
    c->hp = dcopy(g, NV);
    c->ex = dalloc(NX);
    for (int i = 0; i < NX; i++)
        c->ex[i] = exp(c->x[i]);
    c->seg_dt = dcopy(seg_dt, nseg);
    c->seg_th = dcopy(seg_th, nseg);
    c->seg_n = icopy(seg_n, nseg);
    c->seg_hv = icopy(seg_hv, nseg);
    c->seg_price = icopy(seg_price, nseg);
    c->T = dcopy(T, nexp);
    c->svi = dcopy(svi, 5 * (size_t)nexp);
    c->pc_n = icopy(pc_n, nexp);
    c->pc_off = (int *)zalloc(nexp * sizeof(int));
    c->q_n = icopy(q_n, nexp);
    c->q_off = (int *)zalloc(nexp * sizeof(int));
    int np_ = 0, nq = 0;
    for (int e = 0; e < nexp; e++) {
        c->pc_off[e] = np_;
        np_ += pc_n[e];
        c->q_off[e] = nq;
        nq += q_n[e];
    }
    c->npc_total = np_;
    c->nq_total = nq;
    c->pc = dcopy(pc, 6 * (size_t)np_);
    c->q_i0 = icopy(q_i0, nq);
    c->q_call = icopy(q_call, nq);
    c->q_w = dcopy(q_w, 4 * (size_t)nq);
    size_t F = (size_t)NX * NV;
    c->m0 = dcopy(m0, F);
    c->prices = dalloc(nq + 1);
    c->W = dalloc((size_t)nexp * NX);
    c->W1 = dalloc((size_t)nexp * NX);
    c->W2 = dalloc((size_t)nexp * NX);
    c->m = dalloc(F);
    c->D0 = dalloc(F);
    c->D2 = dalloc(F);
    c->Y = dalloc(F);
    c->E0 = dalloc(F);
    c->T1 = dalloc(F);
    c->T2 = dalloc(F);
    c->fbuf = dalloc(F);
    c->Fx = dalloc(F);
    c->CPx = dalloc(F);
    double **nx[] = {&c->lam, &c->L, &c->E, &c->Eh0, &c->Eh1, &c->sig2, &c->S0, &c->S1, &c->M, &c->C, &c->P};
    for (size_t k = 0; k < sizeof nx / sizeof nx[0]; k++)
        *nx[k] = dalloc(NX);
    double **nv[] = {&c->vdt, &c->Ea, &c->Ec, &c->mix, &c->s, &c->a2, &c->c2, &c->al, &c->be, &c->N0, &c->alpha,
                     &c->gamma, &c->rhs};
    for (size_t k = 0; k < sizeof nv / sizeof nv[0]; k++)
        *nv[k] = dalloc(NV);
    c->tmp = dalloc(4 * (size_t)NV);
    c->KC = dalloc((size_t)c->levels * NV);
    c->K1 = dalloc((size_t)c->levels * NV);
    c->K2 = dalloc((size_t)c->levels * NV);
    c->pad = NV;
    c->pa = dalloc(3 * (size_t)NV);
    c->pb = dalloc(3 * (size_t)NV);
    return c;
}

/* every expiry's w, w', w'' at the nodes: raw SVI plus the correction's cubic piece (smiles.Smile.w_derivs) */
static void lsv_smiles(lsv_t *c)
{
    const int NX = c->NX;
    for (int e = 0; e < c->nexp; e++) {
        const double *sv = c->svi + 5 * (size_t)e;
        const double a = sv[0], b = sv[1], rho = sv[2], m = sv[3], sig = sv[4];
        const double *pc = c->pc + 6 * (size_t)c->pc_off[e];
        const int npc = c->pc_n[e];
        double *W = c->W + (size_t)e * NX, *W1 = c->W1 + (size_t)e * NX, *W2 = c->W2 + (size_t)e * NX;
        int k = 0;
        for (int i = 0; i < NX; i++) {
            double x = c->x[i], y = x - m, dd = sqrt(y * y + sig * sig);
            double w = a + b * (rho * y + dd), w1 = b * (rho + y / dd), w2 = b * sig * sig / (dd * dd * dd);
            while (k < npc && x >= pc[6 * k + 1])                     /* past this piece's right knot */
                k++;
            const double *row = NULL;
            if (k < npc && x >= pc[6 * k])
                row = pc + 6 * k;
            else if (k == npc && npc > 0 && x == pc[6 * (npc - 1) + 1])  /* the closed right end */
                row = pc + 6 * (npc - 1);
            if (row) {
                double u = x - row[0];
                w += row[2] + u * (row[3] + u * (row[4] + u * row[5]));
                w1 += row[3] + u * (2.0 * row[4] + 3.0 * u * row[5]);
                w2 += 2.0 * row[4] + 6.0 * u * row[5];
            }
            W[i] = w;
            W1[i] = w1;
            W2[i] = w2;
        }
    }
}

/* Dupire's local variance at the nodes at time t (smiles.Slices.local_var) */
static void lsv_local_var(lsv_t *c, double t, double *out)
{
    const int NX = c->NX, ne = c->nexp;
    const double *T = c->T;
    const double *Wa, *W1a, *W2a, *Wb, *W1b, *W2b;
    double wa, wb, T0, Tn;
    if (t >= T[ne - 1]) {
        double a = t / T[ne - 1];
        const double *W = c->W + (size_t)(ne - 1) * NX, *W1 = c->W1 + (size_t)(ne - 1) * NX,
                     *W2 = c->W2 + (size_t)(ne - 1) * NX;
        for (int i = 0; i < NX; i++) {
            double w = a * W[i], w1 = a * W1[i], w2 = a * W2[i], wT = W[i] / T[ne - 1];
            double ws = w > 1e-12 ? w : 1e-12, k = c->x[i];
            double u = 1.0 - k * w1 / (2.0 * ws);
            double g = u * u - w1 * w1 / 4.0 * (1.0 / ws + 0.25) + w2 / 2.0;
            double lv = (wT > 0.0 ? wT : 0.0) / (g > G_FLOOR ? g : G_FLOOR);
            out[i] = lv < 0.0 ? 0.0 : (lv > LV_CAP ? LV_CAP : lv);
        }
        return;
    }
    int n = 0;
    while (n < ne && T[n] <= t)                    /* T[n-1] <= t < T[n] */
        n++;
    T0 = n > 0 ? T[n - 1] : 0.0;
    Tn = T[n];
    wb = (t - T0) / (Tn - T0);
    wa = 1.0 - wb;
    Wb = c->W + (size_t)n * NX;
    W1b = c->W1 + (size_t)n * NX;
    W2b = c->W2 + (size_t)n * NX;
    Wa = n > 0 ? c->W + (size_t)(n - 1) * NX : NULL;
    W1a = n > 0 ? c->W1 + (size_t)(n - 1) * NX : NULL;
    W2a = n > 0 ? c->W2 + (size_t)(n - 1) * NX : NULL;
    for (int i = 0; i < NX; i++) {
        double w0 = Wa ? Wa[i] : 0.0, w10 = W1a ? W1a[i] : 0.0, w20 = W2a ? W2a[i] : 0.0;
        double w = wa * w0 + wb * Wb[i], w1 = wa * w10 + wb * W1b[i], w2 = wa * w20 + wb * W2b[i];
        double wT = (Wb[i] - w0) / (Tn - T0);
        double ws = w > 1e-12 ? w : 1e-12, k = c->x[i];
        double u = 1.0 - k * w1 / (2.0 * ws);
        double g = u * u - w1 * w1 / 4.0 * (1.0 / ws + 0.25) + w2 / 2.0;
        double lv = (wT > 0.0 ? wT : 0.0) / (g > G_FLOOR ? g : G_FLOOR);
        out[i] = lv < 0.0 ? 0.0 : (lv > LV_CAP ? LV_CAP : lv);
    }
}

static void lsv_tables(lsv_t *c, double dt, double th)    /* lsv_float.seg_tables, vflux_tables */
{
    const int NV = c->NV;
    double thdt = th * dt;
    v_operator(NV, c->v, c->dvm, c->dvp, c->kappa, c->theta, c->xi, c->a2, c->c2);
    for (int j = 0; j < NV; j++) {
        c->vdt[j] = c->v[j] * dt;
        c->Ea[j] = c->a2[j] * dt;
        c->Ec[j] = c->c2[j] * dt;
        c->mix[j] = c->rho * c->xi * c->v[j] * dt;
        c->s[j] = th * dt * c->v[j];
        c->al[j] = j < NV - 1 ? thdt * c->c2[j] : 0.0;
        c->be[j] = j < NV - 1 ? thdt * c->a2[j + 1] : 0.0;
        double B = 1.0 + c->al[j] + c->be[j];
        c->N0[j] = 1.0 / B;
        c->alpha[j] = c->al[j] / B;
        c->gamma[j] = c->be[j] / B;
    }
    c->alpha[0] = 0.0;
    pcr_levels(NV, c->levels, c->alpha, c->gamma, c->KC, c->K1, c->K2, c->tmp);
}

/* out = dt A^T a as interface fluxes (lsv_float.explicit_T) */
static void lsv_explicit(lsv_t *c, const double *A, double *out)
{
    const int NX = c->NX, NV = c->NV;
    const size_t F = (size_t)NX * NV;
    const double *lam = c->lam, *vdt = c->vdt;
    memset(out, 0, F * sizeof(double));
    for (int i = 0; i < NX - 1; i++) {                       /* x fluxes */
        const double rl = c->r[i] * lam[i], ll = c->l[i + 1] * lam[i + 1];
        const double *restrict a0 = A + (size_t)i * NV, *restrict a1 = a0 + NV;
        double *restrict o0 = out + (size_t)i * NV, *restrict o1 = o0 + NV;
        for (int j = 0; j < NV; j++) {
            double J = rl * vdt[j] * a0[j] - ll * vdt[j] * a1[j];
            o1[j] += J;
            o0[j] -= J;
        }
    }
    double *restrict f = c->fbuf;
    for (int i = 0; i < NX; i++) {                           /* v fluxes, and the mixed term's v part */
        const double *a = A + (size_t)i * NV;
        double *o = out + (size_t)i * NV, *fi = f + (size_t)i * NV;
        for (int j = 0; j < NV; j++)
            fi[j] = 0.0;
        for (int j = 0; j < NV - 1; j++) {
            double Jv = c->Ec[j] * a[j] - c->Ea[j + 1] * a[j + 1];
            o[j + 1] += Jv;
            o[j] -= Jv;
            double K = c->hp[j] * (c->mix[j] * a[j]) - c->hm[j + 1] * (c->mix[j + 1] * a[j + 1]);
            fi[j + 1] += K;
            fi[j] -= K;
        }
        const double Li = c->L[i];
        for (int j = 0; j < NV; j++)
            fi[j] *= Li;
    }
    for (int i = 0; i < NX - 1; i++) {                       /* the mixed term's x part */
        const double gp = c->gp[i], gm = c->gm[i + 1];
        const double *restrict f0 = f + (size_t)i * NV, *restrict f1 = f0 + NV;
        double *restrict o0 = out + (size_t)i * NV, *restrict o1 = o0 + NV;
        for (int j = 0; j < NV; j++) {
            double G = gp * f0[j] - gm * f1[j];
            o1[j] += G;
            o0[j] -= G;
        }
    }
}

/* Z = (I - th dt A1^T)^-1 R along x, in flux form (lsv_float.xsolve_T) */
static void lsv_xsolve(lsv_t *c, const double *R, double *Z)
{
    const int NX = c->NX, NV = c->NV, n = NX - 1;
    const double *lam = c->lam, *s = c->s;
    double *restrict Fx = c->Fx, *restrict CPx = c->CPx;
    for (int m = 0; m < n; m++) {
        const double lr = lam[m] * c->r[m], ll = lam[m + 1] * c->l[m + 1];
        const double *restrict r0 = R + (size_t)m * NV, *restrict r1 = r0 + NV;
        double *restrict f = Fx + (size_t)m * NV, *restrict cp = CPx + (size_t)m * NV;
        const double *restrict fprev = m > 0 ? f - NV : NULL, *restrict cprev = m > 0 ? cp - NV : NULL;
        for (int j = 0; j < NV; j++) {
            double am = lr * s[j], bm = ll * s[j];
            double rhs = am * r0[j] - bm * r1[j];
            double cpv = cprev ? cprev[j] : 0.0, fiv = fprev ? fprev[j] : 0.0;
            double P = 1.0 / (1.0 + bm + am * (1.0 - cpv));
            f[j] = P * rhs + am * P * fiv;
            cp[j] = bm * P;
        }
    }
    for (int m = n - 2; m >= 0; m--) {                       /* phi, in place of f */
        double *restrict f = Fx + (size_t)m * NV;
        const double *restrict fn = f + NV, *restrict cp = CPx + (size_t)m * NV;
        for (int j = 0; j < NV; j++)
            f[j] = f[j] + cp[j] * fn[j];
    }
    for (int i = 0; i < NX; i++) {
        const double *restrict r = R + (size_t)i * NV;
        double *restrict z = Z + (size_t)i * NV;
        const double *restrict pm = i > 0 ? Fx + (size_t)(i - 1) * NV : NULL;
        const double *restrict pi = i < n ? Fx + (size_t)i * NV : NULL;
        for (int j = 0; j < NV; j++)
            z[j] = (r[j] + (pm ? pm[j] : 0.0)) - (pi ? pi[j] : 0.0);
    }
}

/* Y = (I - th dt A2^T)^-1 R along v, in flux form (lsv_float.vsolve_T) */
static void lsv_vsolve(lsv_t *c, const double *R, double *Y)
{
    const int NX = c->NX, NV = c->NV, pad = c->pad;
    double *a = c->pa + pad, *b = c->pb + pad, *res;
    for (int i = 0; i < NX; i++) {
        const double *r = R + (size_t)i * NV;
        for (int j = 0; j < NV - 1; j++)
            a[j] = (c->al[j] * r[j] - c->be[j] * r[j + 1]) * c->N0[j];
        a[NV - 1] = 0.0;
        pcr_row(NV, c->levels, c->KC, c->K1, c->K2, a, b, &res);
        double *y = Y + (size_t)i * NV;
        y[0] = r[0] - res[0];
        for (int j = 1; j < NV - 1; j++)
            y[j] = (r[j] + res[j - 1]) - res[j];
        y[NV - 1] = r[NV - 1] + res[NV - 2];
    }
}

static void lsv_step(lsv_t *c, int hv)
{
    const size_t F = (size_t)c->NX * c->NV;
    double *m = c->m, *D0 = c->D0, *D2 = c->D2, *Y = c->Y, *E0 = c->E0, *T1 = c->T1, *T2 = c->T2;
    lsv_explicit(c, m, D0);
    lsv_xsolve(c, D0, T1);
    lsv_vsolve(c, T1, D2);
    for (size_t n = 0; n < F; n++)
        Y[n] = m[n] + D2[n];
    if (!hv) {
        memcpy(m, Y, F * sizeof(double));
        return;
    }
    lsv_explicit(c, Y, T2);
    for (size_t n = 0; n < F; n++)
        E0[n] = 0.5 * (D0[n] + T2[n]) - D2[n];
    lsv_xsolve(c, E0, T1);
    lsv_vsolve(c, T1, T2);
    for (size_t n = 0; n < F; n++)
        m[n] = Y[n] + T2[n];
}

static void lsv_prices(lsv_t *c, int e)          /* node_prices, then each quote's 4-point interpolation */
{
    const int NX = c->NX, NV = c->NV;
    double *M = c->M, *C = c->C, *P = c->P;
    for (int i = 0; i < NX; i++) {
        const double *mi = c->m + (size_t)i * NV;
        double s = 0.0;
        for (int j = 0; j < NV; j++)
            s += mi[j];
        M[i] = s;
    }
    double below = 0.0;
    P[0] = 0.0;
    for (int k = 1; k < NX; k++) {
        below += M[k - 1];
        P[k] = P[k - 1] + (c->ex[k] - c->ex[k - 1]) * below;
    }
    double above = 0.0;
    C[NX - 1] = 0.0;
    for (int k = NX - 2; k >= 0; k--) {
        above += M[k + 1];
        C[k] = C[k + 1] + (c->ex[k + 1] - c->ex[k]) * above;
    }
    for (int q = c->q_off[e]; q < c->q_off[e] + c->q_n[e]; q++) {
        const double *w = c->q_w + 4 * (size_t)q, *src = (c->q_call[q] ? C : P) + c->q_i0[q];
        c->prices[q] = w[0] * src[0] + w[1] * src[1] + w[2] * src[2] + w[3] * src[3];
    }
}

static void lsv_march(lsv_t *c)
{
    const int NX = c->NX, NV = c->NV;
    const size_t F = (size_t)NX * NV;
    lsv_smiles(c);
    memcpy(c->m, c->m0, F * sizeof(double));
    double t = 0.0, th0 = 0.0, th1 = 0.0;
    int nh = 0;
    for (int sg = 0; sg < c->nseg; sg++) {
        const double dt = c->seg_dt[sg];
        lsv_tables(c, dt, c->seg_th[sg]);
        for (int k = 0; k < c->seg_n[sg]; k++) {
            double S0t = 0.0, S1t = 0.0;                          /* cond_mean_v */
            for (int i = 0; i < NX; i++) {
                const double *mi = c->m + (size_t)i * NV;
                double s0 = 0.0, s1 = 0.0;
                for (int j = 0; j < NV; j++) {
                    s0 += mi[j];
                    s1 += mi[j] * c->v[j];
                }
                c->S0[i] = s0;
                c->S1[i] = s1;
                S0t += s0;
                S1t += s1;
            }
            const double vbar = S1t / S0t;
            for (int i = 0; i < NX; i++)
                c->E[i] = (c->S1[i] + c->eps * vbar) / (c->S0[i] + c->eps);
            lsv_local_var(c, t + 0.5 * dt, c->sig2);
            const double *Eb = NULL;                             /* extrapolated: the trend over `extrap` steps */
            double tb = 0.0;
            if (c->extrap > 0 && nh >= c->extrap) {              /* hist[-extrap]: Eh0 older, Eh1 newer */
                int newer = c->extrap == 1 && nh == 2;
                Eb = newer ? c->Eh1 : c->Eh0;
                tb = newer ? th1 : th0;
            }
            double fx = Eb ? fmin(0.5 * dt / (t - tb), EXTRAP_MAX) : 0.0;
            for (int i = 0; i < NX; i++) {
                double E = c->E[i], Ex = E;
                if (Eb) {
                    Ex = E + fx * (E - Eb[i]);
                    double lo = (1.0 - EXTRAP_REL) * E, hi = (1.0 + EXTRAP_REL) * E;
                    Ex = Ex < lo ? lo : (Ex > hi ? hi : Ex);
                }
                double lam = c->sig2[i] / Ex;
                lam = lam < LAM_MIN ? LAM_MIN : (lam > LAM_MAX ? LAM_MAX : lam);
                c->lam[i] = lam;
                c->L[i] = sqrt(lam);
            }
            if (nh < 2) {                                         /* the history keeps the last two (E, t) */
                memcpy(nh == 0 ? c->Eh0 : c->Eh1, c->E, NX * sizeof(double));
                if (nh == 0)
                    th0 = t;
                else
                    th1 = t;
                nh++;
            } else {
                double *old = c->Eh0;
                c->Eh0 = c->Eh1;
                th0 = th1;
                c->Eh1 = old;
                memcpy(c->Eh1, c->E, NX * sizeof(double));
                th1 = t;
            }
            lsv_step(c, c->seg_hv[sg]);
            t += dt;
        }
        if (c->seg_price[sg] >= 0)
            lsv_prices(c, c->seg_price[sg]);
    }
}

static uint64_t lsv_run(void *ctx)
{
    lsv_t *c = (lsv_t *)ctx;
    lsv_march(c);
    return fnv(FNV0, c->prices, (size_t)c->nq_total * sizeof(double));
}

void cj_lsv_results(void *ctx, double *prices, double *W, double *W1, double *W2)
{
    lsv_t *c = (lsv_t *)ctx;
    memcpy(prices, c->prices, (size_t)c->nq_total * sizeof(double));
    if (W) {
        memcpy(W, c->W, (size_t)c->nexp * c->NX * sizeof(double));
        memcpy(W1, c->W1, (size_t)c->nexp * c->NX * sizeof(double));
        memcpy(W2, c->W2, (size_t)c->nexp * c->NX * sizeof(double));
    }
}

void cj_lsv_free(void *ctx)
{
    lsv_t *c = (lsv_t *)ctx;
    double *bufs[] = {c->x, c->v, c->l, c->r, c->gm, c->gp, c->dvm, c->dvp, c->hm, c->hp, c->ex, c->seg_dt,
                      c->seg_th, c->T, c->svi, c->pc, c->q_w, c->m0, c->prices, c->W, c->W1, c->W2, c->m, c->D0,
                      c->D2, c->Y, c->E0, c->T1, c->T2, c->fbuf, c->Fx, c->CPx, c->lam, c->L, c->E, c->Eh0, c->Eh1,
                      c->sig2, c->S0, c->S1, c->vdt, c->Ea, c->Ec, c->mix, c->s, c->a2, c->c2, c->al, c->be, c->N0,
                      c->KC, c->K1, c->K2, c->alpha, c->gamma, c->tmp, c->pa, c->pb, c->rhs, c->M, c->C, c->P};
    for (size_t k = 0; k < sizeof bufs / sizeof bufs[0]; k++)
        free(bufs[k]);
    int *ibufs[] = {c->seg_n, c->seg_hv, c->seg_price, c->pc_off, c->pc_n, c->q_off, c->q_n, c->q_i0, c->q_call};
    for (size_t k = 0; k < sizeof ibufs / sizeof ibufs[0]; k++)
        free(ibufs[k]);
    free(c);
}

/* ------------------------------------------------------------------------------------------------------------
 * the harness: warm up, then time every run
 * ------------------------------------------------------------------------------------------------------------ */
typedef uint64_t (*run_fn)(void *);
static const run_fn RUNS[] = {pf_run, adi_run, rb_run, lsv_run};

/* One run of a job, untimed (the checks).  Returns its digest. */
uint64_t cj_run(int kind, void *ctx) { return RUNS[kind](ctx); }

/* Warm up for warm_s seconds (at least three runs), then run up to nmax times, stopping once budget_s seconds
 * have passed (after at least nmin runs); after every run a pause of gap_share of it, at least gap_min seconds.
 * Per run: wall and thread-CPU nanoseconds, the CPU at its start and end, involuntary and voluntary context
 * switches, minor page faults, the digest of its results.  Returns the number of runs. */
int cj_series(int kind, void *ctx, int nmin, int nmax, double budget_s, double warm_s, double gap_min,
              double gap_share, int64_t *wall, int64_t *cpu, int32_t *cpu0, int32_t *cpu1, int64_t *nivcsw,
              int64_t *nvcsw, int64_t *minflt, uint64_t *dig)
{
    run_fn run = RUNS[kind];
    int64_t gmin = (int64_t)(gap_min * 1e9);
    int64_t t_end = clock_ns(CLOCK_MONOTONIC) + (int64_t)(warm_s * 1e9);
    for (int k = 0; k < 3 || clock_ns(CLOCK_MONOTONIC) < t_end; k++) {
        int64_t t0 = clock_ns(CLOCK_MONOTONIC);
        run(ctx);
        int64_t d = clock_ns(CLOCK_MONOTONIC) - t0;
        sleep_ns((int64_t)(gap_share * d) > gmin ? (int64_t)(gap_share * d) : gmin);
    }
    int64_t t_stop = clock_ns(CLOCK_MONOTONIC) + (int64_t)(budget_s * 1e9);
    int n = 0;
    struct rusage r0, r1;
    while (n < nmax && (n < nmin || clock_ns(CLOCK_MONOTONIC) < t_stop)) {
        int c0 = sched_getcpu();
        getrusage(RUSAGE_THREAD, &r0);
        int64_t k0 = clock_ns(CLOCK_THREAD_CPUTIME_ID);
        int64_t t0 = clock_ns(CLOCK_MONOTONIC);
        uint64_t h = run(ctx);
        int64_t t1 = clock_ns(CLOCK_MONOTONIC);
        int64_t k1 = clock_ns(CLOCK_THREAD_CPUTIME_ID);
        getrusage(RUSAGE_THREAD, &r1);
        int c1 = sched_getcpu();
        wall[n] = t1 - t0;
        cpu[n] = k1 - k0;
        cpu0[n] = c0;
        cpu1[n] = c1;
        nivcsw[n] = r1.ru_nivcsw - r0.ru_nivcsw;
        nvcsw[n] = r1.ru_nvcsw - r0.ru_nvcsw;
        minflt[n] = r1.ru_minflt - r0.ru_minflt;
        dig[n] = h;
        n++;
        int64_t gap = (int64_t)(gap_share * (double)(t1 - t0));
        sleep_ns(gap > gmin ? gap : gmin);
    }
    return n;
}
