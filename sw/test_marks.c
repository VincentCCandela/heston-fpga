/* The pipeline's carry, European equivalents and desk surface on a recorded chain (tools/gen_test_chain.py: the
   build directory's test_chain.h), the same source for both targets: on the board (sw/build.py; host/cpu.py run) the
   results go into the orders ring, on this computer (sw/host/test_marks_main.c) to standard output.  The two must
   be the same bits: "MRKS", a hash of every double the stages produced, the forwards', rows' and smiles' counts,
   then the cycles (the board) or nanoseconds (this computer) of each stage. */
#include <stdint.h>
#include <string.h>
#include "lib/carry.h"
#include "lib/chain.h"
#include "lib/marks.h"
#include "lib/surface.h"
#include "lib/tm.h"
#include "test_chain.h"

static quote_t quotes[TEST_NQ];
static chain_t ch;
static rate_curve curve;
static carry_t cr;
static row_t rows[ROW_MAX];
static surface_t sf;
static uint64_t hash = 1469598103934665603ull;          /* FNV-1a over the doubles' bytes */

static void mix(double x) {
    uint64_t u;
    memcpy(&u, &x, 8);
    for (int i = 0; i < 8; i++) { hash ^= (u >> (8 * i)) & 0xFF; hash *= 1099511628211ull; }
}

void test_marks(void (*put)(uint32_t), uint64_t (*clock)(void)) {
    for (int i = 0; i < TEST_NQ; i++) {
        const rec_quote *r = &TEST_Q[i];
        quote_t *q = &quotes[i];
        q->day = r->day;
        q->expiry = tm_expiry(r->day);
        q->strike_milli = r->strike_milli;
        q->strike = r->strike_milli / 1000.0;
        q->call = r->call;
        q->root = r->root;
        q->bid = r->bid ? r->bid / 10000.0 : 0.0;
        q->ask = r->ask ? r->ask / 10000.0 : 0.0;
        q->bid_size = r->bid_size; q->ask_size = r->ask_size; q->oi = r->oi; q->volume = r->volume;
        q->last = 0.0; q->last_time = 0;
    }
    memcpy(ch.sym, TEST_SYM, 8);
    ch.q = quotes; ch.nq = TEST_NQ; ch.now = TEST_NOW; ch.spot = TEST_SPOT / 10000.0;
    chain_index(&ch);
    double y[TEST_NCURVE];
    for (int i = 0; i < TEST_NCURVE; i++) y[i] = TEST_YIELD[i] / 10000.0;
    curve_from_treasury(&curve, TEST_TENOR, y, TEST_NCURVE);
    uint64_t t0 = clock();
    carry_fit(&cr, &ch, &curve, 0, 0, 0, 0, 50);
    uint64_t t1 = clock();
    int64_t sel[SEL_MAX];
    int ns = select_expiries(&ch, 16, 15.0 / 1440.0, 400.0, 5, 6, 0, 0, sel);
    int nr = european_rows(&ch, &cr, sel, ns, 1.0, 45, 3, 0, 0, 50, rows, ROW_MAX);
    uint64_t t2 = clock();
    int nsm = surface_fit(&sf, rows, nr, sel, ns);
    uint64_t t3 = clock();
    mix(cr.spot);
    for (int i = 0; i < cr.nimp; i++) mix(cr.imp_F[i]);
    for (int i = 0; i < nr; i++) { mix(rows[i].bid_e); mix(rows[i].ask_e); mix(rows[i].mid); mix(rows[i].iv); }
    for (int i = 0; i < nsm; i++) {
        const svi_t *s = &sf.s[i];
        mix(s->a); mix(s->b); mix(s->rho); mix(s->m); mix(s->sig); mix(s->rms);
    }
    put(0x534B524Du);                                   /* "MRKS" */
    put((uint32_t)hash); put((uint32_t)(hash >> 32));
    put((uint32_t)cr.nimp); put((uint32_t)nr); put((uint32_t)nsm);
    put((uint32_t)(t1 - t0)); put((uint32_t)(t2 - t1)); put((uint32_t)(t3 - t2));
    /* a few values to read: the implied spot (in millionths), the first smile's a and b (in 1e-9) */
    put((uint32_t)(int64_t)(cr.spot * 1e6));
    put(nsm ? (uint32_t)(int64_t)(sf.s[0].a * 1e9) : 0u);
    put(nsm ? (uint32_t)(int64_t)(sf.s[0].b * 1e9) : 0u);
}
