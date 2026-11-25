/* The strategy's program, the same source on both targets (sw/lib/cycle.c, sw/lib/io.h): cycle after cycle from
   the input records, with the model of the build: BUILD_LSV, the LSV engine (sw/lib/model_lsv.h); BUILD_RB, the
   rough Bergomi engine (sw/lib/model_rb.h); else BUILD_MODEL, MODEL_HESTON or MODEL_BATES, the PDE engine
   (sw/lib/model_pde.h). */
#include "lib/cycle.h"
#include "lib/io.h"
#ifdef BUILD_LSV
#include "lib/model_lsv.h"
#elif defined(BUILD_RB)
#include "lib/model_rb.h"
#else
#include "lib/model_pde.h"
#endif

#ifndef BUILD_MODEL
#define BUILD_MODEL MODEL_HESTON
#endif

static strategy_t S;
#ifdef BUILD_LSV
static lsv_pricer P;
#elif defined(BUILD_RB)
static rb_pricer P;
#else
static pde_pricer P;
#endif

#ifdef HOST_BUILD
int strategy_main(void) {
#else
int main(void) {
#endif
    st_config cfg;
    io_start();
    st_default_config(&cfg);
#ifdef BUILD_LSV
    cfg.model = M_LSV;
    st_init(&S, &cfg, cycle_emit, io_clock, io_clock_per_ms());
    if (lsv_check()) return 1;
    st_price_fn price = st_price_lsv;
#elif defined(BUILD_RB)
    cfg.model = M_RB;
    st_init(&S, &cfg, cycle_emit, io_clock, io_clock_per_ms());
    if (rb_init(&P.cfg)) return 1;
    P.ok = 1;
    st_price_fn price = st_price_rb;
#else
    cfg.model = BUILD_MODEL == MODEL_BATES ? M_BATES : M_HESTON;
    st_init(&S, &cfg, cycle_emit, io_clock, io_clock_per_ms());
    P.model = BUILD_MODEL;
    if (pde_init(&P.cl, PDE_GRID_AUTO, 50, 1)) return 1;
    st_price_fn price = st_price_pde;
#endif
    int n = 0;
#ifndef HOST_BUILD
    int resyncs = 0;
#endif
    for (;;) {
        io_progress(0x43590000u | (uint32_t)n);       /* "CY" and the cycles done */
        int r = cycle_run(&S, price, &P);
#ifndef HOST_BUILD
        if (r < 0) {                                  /* a malformed input: on from the module's next cycle */
            long dropped = cycle_resync();
            if (dropped < 0) return 2;
            out_say o = {SAY_RESYNC, "", ++resyncs, (double)dropped, 0};
            cycle_emit(OUT_SAY, &o, sizeof o);
            continue;
        }
#endif
        if (r <= 0) return r < 0 ? 2 : 0;
        n++;
        if (S.trading) io_again();
    }
}
