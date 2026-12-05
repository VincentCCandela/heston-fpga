/* The pipeline's streams on this computer (sw/lib/io.h): the input records from IO_IN (a file), the output words
   to IO_OUT (a file), a clock in nanoseconds. */
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include "../lib/io.h"

static FILE *fin, *fout;

static void open_once(void) {
    if (fin) return;
    const char *in = getenv("IO_IN"), *out = getenv("IO_OUT");
    fin = in ? fopen(in, "rb") : stdin;
    fout = out ? fopen(out, "wb") : stdout;
    if (!fin || !fout) { perror("io"); exit(2); }
}

int io_getc(void) { open_once(); return fgetc(fin); }
void io_start(void) { }
void io_record(int type, int urgent, uint32_t *f, int n) {
    (void)urgent;
    io_put_word((uint32_t)type | (uint32_t)n << 16);
    for (int i = 0; i < n; i++) io_put_word(f[IO_HEAD + i]);
}
void io_lend(void *m, int bytes) { (void)m; (void)bytes; }
void io_return(void) { }
void io_put_word(uint32_t w) { open_once(); fwrite(&w, 4, 1, fout); fflush(fout); }
uint64_t io_clock(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec; }
uint64_t io_clock_per_ms(void) { return 1000000u; }
void io_progress(uint32_t w) { (void)w; }
void io_sync(void) { }
void io_again(void) { }
void io_screen(int at, const char *s, int n) { (void)at; (void)s; (void)n; }
