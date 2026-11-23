/* 64-bit integer division for a processor without a divider (the LSV build's: rtl/soc/soc.v CPU_DIV 0, sw/build.py
   --lite): shift and subtract, exact, and RISC-V's results for a zero divisor.  libgcc's own are built for the M
   extension's divide instructions; its 32-bit ones (div.S) use none. */
#include <stdint.h>

static uint64_t udivmod64(uint64_t n, uint64_t d, uint64_t *rem) {
    if (d == 0) { *rem = n; return ~(uint64_t)0; }
    uint64_t q = 0, r = 0;
    for (int i = 63; i >= 0; i--) {
        uint64_t top = r >> 63;                     /* r 2 + bit is then at least 2^64 > d */
        r = (r << 1) | ((n >> i) & 1u);
        if (top || r >= d) { r -= d; q |= (uint64_t)1 << i; }
    }
    *rem = r;
    return q;
}

uint64_t __udivdi3(uint64_t n, uint64_t d) { uint64_t r; return udivmod64(n, d, &r); }
uint64_t __umoddi3(uint64_t n, uint64_t d) { uint64_t r; udivmod64(n, d, &r); return r; }

int64_t __divdi3(int64_t n, int64_t d) {
    if (d == 0) return -1;
    uint64_t un = n < 0 ? -(uint64_t)n : (uint64_t)n, ud = d < 0 ? -(uint64_t)d : (uint64_t)d, r;
    uint64_t q = udivmod64(un, ud, &r);
    return (int64_t)(((n < 0) != (d < 0)) ? -q : q);
}

int64_t __moddi3(int64_t n, int64_t d) {
    if (d == 0) return n;
    uint64_t un = n < 0 ? -(uint64_t)n : (uint64_t)n, ud = d < 0 ? -(uint64_t)d : (uint64_t)d, r;
    udivmod64(un, ud, &r);
    return (int64_t)(n < 0 ? -r : r);
}
