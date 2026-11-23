/* The board's floating-point unit (rtl/soc/fpu.v) behind the compiler's own soft-float routines: RV32IM has no
   floating-point instructions, so GCC calls __adddf3, __muldf3, __ltdf2, __fixdfsi, ... for every operation on a
   double; these definitions take the place of libgcc's (and serve newlib's libm too), each one a few custom
   instructions:  FA (A = {hi, lo}), FOP n (B = {hi, lo}, the operation n, the result's low word), FHI (its high
   word).  sqrt goes to the unit as well.  The results are IEEE 754's, rounded to nearest even, as this computer's
   (tb/run_soc.py --test fpu).  sw/build.py links this file into every program for the board.  No output needs
   an early clobber: each block reads all its inputs before it writes a result. */
#include <stdint.h>

typedef union { double d; uint64_t u; struct { uint32_t lo, hi; } w; } dw_t;
typedef union { float f; uint32_t u; } fw_t;

/* a op b -> double */
#define BIN(op, a, b) ({                                                                         \
        dw_t x_ = {.d = (a)}, y_ = {.d = (b)}, r_;                                               \
        __asm__ (".insn r 0x0B, 0, 0, x0, %2, %3\n\t"                                           \
                 ".insn r 0x0B, 1, " #op ", %0, %4, %5\n\t"                                     \
                 ".insn r 0x0B, 2, 0, %1, x0, x0"                                               \
                 : "=r"(r_.w.lo), "=r"(r_.w.hi)                                                 \
                 : "r"(x_.w.lo), "r"(x_.w.hi), "r"(y_.w.lo), "r"(y_.w.hi));                       \
        r_.d; })
/* op a -> a 32-bit result */
#define UN32(op, a) ({                                                                           \
        dw_t x_ = {.d = (a)}; uint32_t r_;                                                       \
        __asm__ (".insn r 0x0B, 0, 0, x0, %1, %2\n\t"                                           \
                 ".insn r 0x0B, 1, " #op ", %0, x0, x0"                                          \
                 : "=r"(r_) : "r"(x_.w.lo), "r"(x_.w.hi));                                      \
        r_; })
/* op a -> a 64-bit result */
#define UN64(op, a) ({                                                                           \
        dw_t x_ = {.d = (a)}, r_;                                                                \
        __asm__ (".insn r 0x0B, 0, 0, x0, %2, %3\n\t"                                           \
                 ".insn r 0x0B, 1, " #op ", %0, x0, x0\n\t"                                      \
                 ".insn r 0x0B, 2, 0, %1, x0, x0"                                               \
                 : "=r"(r_.w.lo), "=r"(r_.w.hi) : "r"(x_.w.lo), "r"(x_.w.hi));                 \
        r_; })
/* op on the integer {hi, lo} -> double */
#define FROM(op, l_, h_) ({                                                                      \
        dw_t r_;                                                                                 \
        __asm__ (".insn r 0x0B, 1, " #op ", %0, %2, %3\n\t"                                     \
                 ".insn r 0x0B, 2, 0, %1, x0, x0"                                               \
                 : "=r"(r_.w.lo), "=r"(r_.w.hi) : "r"(l_), "r"(h_));                           \
        r_.d; })

double __adddf3(double a, double b) { return BIN(0, a, b); }
double __subdf3(double a, double b) { return BIN(1, a, b); }
double __muldf3(double a, double b) { return BIN(2, a, b); }
double __divdf3(double a, double b) { return BIN(3, a, b); }
double sqrt(double a) { return UN64(4, a).d; }

/* comparisons: the unit gives {unordered, gt, eq, lt}; GCC tests __ltdf2 < 0, __ledf2 <= 0, __gtdf2 > 0,
   __gedf2 >= 0, __eqdf2 == 0, __nedf2 != 0, so unordered must make each of these false (and != true) */
static inline uint32_t cmp(double a, double b) {
    dw_t x = {.d = a}, y = {.d = b};
    uint32_t r;
    __asm__ (".insn r 0x0B, 0, 0, x0, %1, %2\n\t"
             ".insn r 0x0B, 1, 5, %0, %3, %4"
             : "=r"(r) : "r"(x.w.lo), "r"(x.w.hi), "r"(y.w.lo), "r"(y.w.hi));
    return r;
}
int __eqdf2(double a, double b) { return (cmp(a, b) & 2) ? 0 : 1; }
int __nedf2(double a, double b) { return (cmp(a, b) & 2) ? 0 : 1; }
int __ltdf2(double a, double b) { uint32_t c = cmp(a, b); return (c & 8) ? 1 : (c & 1) ? -1 : (c & 2) ? 0 : 1; }
int __ledf2(double a, double b) { uint32_t c = cmp(a, b); return (c & 8) ? 1 : (c & 1) ? -1 : (c & 2) ? 0 : 1; }
int __gtdf2(double a, double b) { uint32_t c = cmp(a, b); return (c & 8) ? -1 : (c & 4) ? 1 : (c & 2) ? 0 : -1; }
int __gedf2(double a, double b) { uint32_t c = cmp(a, b); return (c & 8) ? -1 : (c & 4) ? 1 : (c & 2) ? 0 : -1; }
int __unorddf2(double a, double b) { return (cmp(a, b) >> 3) & 1; }

/* conversions (to integers toward zero; out of range they saturate, as RISC-V's do) */
double __floatsidf(int32_t i) { return FROM(6, (uint32_t)i, 0u); }
double __floatunsidf(uint32_t i) { return FROM(7, i, 0u); }
#ifndef FPU_NARROW       /* the unit without them (rtl/soc/fpu.v NARROW): libgcc's exact soft-float routines */
double __floatdidf(int64_t i) { return FROM(8, (uint32_t)i, (uint32_t)((uint64_t)i >> 32)); }
double __floatundidf(uint64_t i) { return FROM(9, (uint32_t)i, (uint32_t)(i >> 32)); }
#endif
int32_t __fixdfsi(double a) { return (int32_t)UN32(10, a); }
uint32_t __fixunsdfsi(double a) { return UN32(11, a); }
#ifndef FPU_NARROW
int64_t __fixdfdi(double a) { return (int64_t)UN64(12, a).u; }
uint64_t __fixunsdfdi(double a) { return UN64(13, a).u; }
double __extendsfdf2(float f) { fw_t v = {.f = f}; return FROM(14, v.u, 0u); }
float __truncdfsf2(double a) { fw_t v = {.u = UN32(15, a)}; return v.f; }
#endif
