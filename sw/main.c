/* The strategy's program, the same source on both targets (sw/lib/cycle.c, sw/lib/io.h): cycle after cycle from
   the input records, with the model of the build (MODEL_HESTON or MODEL_BATES: the PDE engine). */
#include "lib/cycle.h"
#include "lib/io.h"

#ifndef BUILD_MODEL
#define BUILD_MODEL MODEL_HESTON
#endif

static strategy_t S;
static pde_pricer P;

#ifdef HOST_BUILD
int strategy_main(void) {
#else
int main(void) {
#endif
    st_config cfg;
    st_default_config(&cfg);
    cfg.model = BUILD_MODEL == MODEL_BATES ? M_BATES : M_HESTON;
    st_init(&S, &cfg, cycle_emit, io_clock, io_clock_per_ms());
    P.model = BUILD_MODEL;
    if (pde_init(&P.cl, PDE_GRID_AUTO, 50, 1)) return 1;
    int n = 0;
    for (;;) {
        io_progress(0x43590000u | (uint32_t)n);       /* "CY" and the cycles done */
        int r = cycle_run(&S, st_price_pde, &P);
        if (r <= 0) return r < 0 ? 2 : 0;
        n++;
    }
}
