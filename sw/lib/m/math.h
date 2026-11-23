/* The header FreeBSD's msun files here include as "math.h" (sw/lib/m/README.md): their functions under the
   names m_exp, m_log, ... so that neither this computer's libm nor the board's newlib is shadowed. */
#ifndef SW_LIB_M_SHIM_MATH_H
#define SW_LIB_M_SHIM_MATH_H
#define exp    m_exp
#define log    m_log
#define expm1  m_expm1
#define log1p  m_log1p
#define erf    m_erf
#define erfc   m_erfc
#define pow    m_pow
#define scalbn m_scalbn
#define floor  m_floor
#define ceil   m_ceil
#define fabs(x) __builtin_fabs(x)
typedef double double_t;
typedef float float_t;
double exp(double), log(double), expm1(double), log1p(double), erf(double), erfc(double), pow(double, double),
       scalbn(double, int), floor(double), ceil(double);
double sqrt(double);            /* correctly rounded on both: the board's unit (sw/fpu.c), this computer's */
#endif
