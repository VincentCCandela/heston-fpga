/* sw/test_marks.c on this computer: the words to standard output, the time in nanoseconds. */
#include <stdint.h>
#include <stdio.h>
#include <time.h>
void test_marks(void (*put)(uint32_t), uint64_t (*clock)(void));
static void put(uint32_t w) { printf("0x%08x  %u\n", w, w); }
static uint64_t clock_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec; }
int main(void) { test_marks(put, clock_ns); return 0; }
