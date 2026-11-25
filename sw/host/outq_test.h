/* sw/lib/outq.c in sw/host/test_outq.c: its window and its clock. */
#ifndef OUTQ_TEST_H
#define OUTQ_TEST_H
#include <stdint.h>
void win_put(int i, uint32_t w);
uint32_t win_clock(void);
#define WIN_PUT(i, w) win_put(i, w)
#define WIN_CLOCK() win_clock()
#endif
