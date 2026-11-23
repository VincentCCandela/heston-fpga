# The math library of the board's programs

`exp`, `log`, `expm1`, `log1p`, `erf`, `erfc`, `pow`, `scalbn`, `floor`, `ceil` from FreeBSD's msun
(`lib/msun/src` of freebsd-src, main branch, fetched 23 November 2026; fdlibm's algorithms under Sun's notice,
and `s_scalbn.c` musl's under the MIT licence, each kept at the top of its file), unchanged. Only these files are
compiled with `-I sw/lib/m`, so that their `<math.h>` is the one here. `math.h` and `math_private.h` here are this directory's own:
the functions are named `m_exp`, `m_log`, ... and the words of a double are read as the little-endian machines
both targets are.

Why a math library of its own: the pipeline is built twice from one source, for this computer (to develop it and
check it against the Python) and for the board's processor (sw/build.py). With the same math functions and IEEE
754 arithmetic on both (the board's floating-point unit, rtl/soc/fpu.v; this computer's SSE2, with
`-ffp-contract=off`), the two builds compute the same bits.
