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

/* The ESP-01S sends only what the processor has asked for (esp01s/main/fetch.c): 'K' and a 16-bit count whenever
   the receive buffer has room for more, since the processor may compute for a minute between reads and the
   buffer holds RX_ROOM bytes.  The computer's feed (host/hestonfpga/cpu.py, the 0xB000 window) needs none: its
   bytes are counted as read all the same, and the count resynchronises. */
#define RX_ROOM 1024
static uint32_t granted, consumed;

static void esp_byte(uint32_t b) {
    while (SOC_UART_STATUS & 2u) { }                /* sending */
    SOC_UART_TX = b & 0xFFu;
}

int io_getc(void) {
    for (;;) {
        uint32_t c = SOC_UART_RX;
        if (c & 0x100u) { consumed++; return (int)(c & 0xFFu); }
        int32_t out = (int32_t)(granted - consumed);  /* asked for and not yet read */
        if (out < 0) { granted = consumed; out = 0; }
        if (out < RX_ROOM / 2) {
            uint32_t n = RX_ROOM - 64 - (uint32_t)out;
            esp_byte('K');
            esp_byte(n);
            esp_byte(n >> 8);
            granted += n;
        }
    }
}

void io_put_word(uint32_t w) { soc_put(w); }
uint64_t io_clock(void) { return soc_cycles(); }
uint64_t io_clock_per_ms(void) { return 50000u; }
void io_progress(uint32_t w) { SOC_PROGRESS = w; }
