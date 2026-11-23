/* The pipeline's bus on the board's processor (sw/lib/bus.h): its window onto the engines' register bus. */
#include "soc.h"
#include "lib/bus.h"

void bus_write(uint16_t addr, uint32_t v) { SOC_ENG(addr) = v; }

void bus_write_n(uint16_t addr, const uint32_t *v, int n) {
    for (int k = 0; k < n; k++) SOC_ENG((uint16_t)(addr + k)) = v[k];
}

uint32_t bus_read(uint16_t addr) { return SOC_ENG(addr); }

void bus_read_n(uint16_t addr, uint32_t *v, int n) {
    for (int k = 0; k < n; k++) v[k] = SOC_ENG((uint16_t)(addr + k));
}

void bus_wait(uint32_t mask) {
    while (SOC_BUSY & mask) { }
}

void bus_read_q(uint16_t addr, uint32_t *dst, int n) { bus_read_n(addr, dst, n); }

void bus_sync(void) { }

/* ---- the pipeline's streams (sw/lib/io.h) ---- */
#include "lib/io.h"

int io_getc(void) {
    for (;;) {
        uint32_t c = SOC_UART_RX;
        if (c & 0x100u) return (int)(c & 0xFFu);
    }
}

void io_put_word(uint32_t w) { soc_put(w); }
uint64_t io_clock(void) { return soc_cycles(); }
uint64_t io_clock_per_ms(void) { return 50000u; }
void io_progress(uint32_t w) { SOC_PROGRESS = w; }
