/* sw/test_marks.c on the board: the words into the orders ring, the time in cycles. */
#include "soc.h"
void test_marks(void (*put)(uint32_t), uint64_t (*clock)(void));
static void put(uint32_t w) { soc_put(w); }
static uint64_t clock(void) { return soc_cycles(); }
int main(void) { test_marks(put, clock); return 0; }
