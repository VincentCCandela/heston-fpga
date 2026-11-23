/* The board's processor's speed on what the computer does now: cycles per double-precision operation (soft
   float: RV32IM has no floating-point unit), per libm function, per Black-Scholes price, and per float32 one.
   Into the orders ring: "BNCH", then for each test its code and its cycles per call (the empty loop's taken
   off). */
#include <math.h>
#include "soc.h"

static volatile double va = 1.2345, vb = 0.9876, sink;
static volatile float fa = 1.2345f, fb = 0.9876f, fsink;

static double bs_call(double s, double k, double t, double r, double vol) {
    double sd = vol * sqrt(t);
    double d1 = (log(s / k) + (r + 0.5 * vol * vol) * t) / sd;
    double d2 = d1 - sd;
    return s * 0.5 * erfc(-d1 * M_SQRT1_2) - k * exp(-r * t) * 0.5 * erfc(-d2 * M_SQRT1_2);
}

#define TIME(code, n, body) do {                                               \
        uint64_t t0 = soc_cycles();                                            \
        for (int i = 0; i < (n); i++) { body; }                                \
        uint32_t dt = (uint32_t)(soc_cycles() - t0);                           \
        soc_put(code); soc_put(dt / (n) > empty ? dt / (n) - empty : 0);       \
    } while (0)

int main(void) {
    uint32_t empty;
    {
        uint64_t t0 = soc_cycles();
        for (int i = 0; i < 16; i++) { sink = va; }
        empty = (uint32_t)(soc_cycles() - t0) / 16;
    }
    soc_put(0x424E4348u);                       /* "BNCH" */
    soc_put(empty);
    TIME(1, 16, sink = va + vb);
    TIME(2, 16, sink = va * vb);
    TIME(3, 16, sink = va / vb);
    TIME(4, 8, sink = sqrt(va));
    TIME(5, 8, sink = exp(va));
    TIME(6, 8, sink = log(va));
    TIME(7, 8, sink = erfc(va));
    TIME(8, 4, sink = bs_call(va * 10.0, 12.0, vb * 0.1, 0.04, 0.6));
    TIME(9, 16, fsink = fa + fb);
    TIME(10, 16, fsink = fa * fb);
    TIME(11, 8, fsink = expf(fa));
    TIME(12, 16, { uint32_t x = SOC_ENG(0xC001); (void)x; });   /* one read of an engine register */
    return 0;
}
