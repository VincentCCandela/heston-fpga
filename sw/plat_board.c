/* The pipeline's bus on the board's processor (sw/lib/bus.h): its window onto the engines' register bus. */
#include "soc.h"
#include "lib/bus.h"
#include "lib/io.h"

void bus_write(uint16_t addr, uint32_t v) { SOC_ENG(addr) = v; }

void bus_write_n(uint16_t addr, const uint32_t *v, int n) {
    for (int k = 0; k < n; k++) SOC_ENG((uint16_t)(addr + k)) = v[k];
}

uint32_t bus_read(uint16_t addr) { return SOC_ENG(addr); }

void bus_read_n(uint16_t addr, uint32_t *v, int n) {
    for (int k = 0; k < n; k++) v[k] = SOC_ENG((uint16_t)(addr + k));
}

void bus_wait(uint32_t mask) {
    while (SOC_BUSY & mask) IO_IDLE();
}

void bus_read_q(uint16_t addr, uint32_t *dst, int n) { bus_read_n(addr, dst, n); }

void bus_sync(void) { }

/* ---- the pipeline's streams (sw/lib/io.h) ---- */

/* The ESP-01S sends only what the processor has room for (esp01s/main/fetch.c), since the processor may compute for
   minutes between reads and the receive buffer holds RX_ROOM bytes.  On the module's line, five bytes:

       'K' c0 c1 w0 w1     the bytes read so far (c, mod 65536) and the room past them (w): the module may have
                           at most w bytes sent and not yet read
       'S' c0 c1 w0 w1     the same, the first after the program starts: the module drops a cycle it was sending

   told again whenever half the room has been read, and every second while nothing arrives (a module that has
   restarted learns the count that way); and 'Y' for a REC_SYNC read (io_sync).  The counts are absolute, so a
   lost or repeated one does no harm.  Bytes the computer feeds (host/hestonfpga/cpu.py, the 0xB000 window) are
   counted as read too: the module then sees more read than it sent and stays away until the next start. */
#define RX_ROOM 1024
#define WINDOW (RX_ROOM - 64)
#define TELL_EVERY 50000000ull                      /* cycles: a second */
static uint32_t consumed, told;
static uint64_t told_at;
static int started;

static void esp_byte(uint32_t b) {
    while (SOC_UART_STATUS & 2u) { }                /* sending */
    SOC_UART_TX = b & 0xFFu;
}

static void tell(uint32_t what) {
    esp_byte(what);
    esp_byte(consumed);
    esp_byte(consumed >> 8);
    esp_byte(WINDOW & 0xFFu);
    esp_byte(WINDOW >> 8);
    told = consumed;
    told_at = soc_cycles();
}

int io_getc(void) {
    if (!started) { started = 1; tell('S'); }
    for (;;) {
        uint32_t c = SOC_UART_RX;
        if (c & 0x100u) {
            consumed++;
            if (!(consumed & 0xFFu)) IO_IDLE();
            return (int)(c & 0xFFu);
        }
        if (consumed - told >= WINDOW / 2 || soc_cycles() - told_at >= TELL_EVERY) tell('K');
        IO_IDLE();
    }
}

void io_sync(void) { esp_byte('Y'); }

/* What waits in the receive buffer when a program starts is the rest of a cycle the module was sending when the
   processor stopped (a program being loaded) or the FPGA was loaded.  The module drops that cycle at the program's
   'S' and sends nothing more until it is in step again, so those bytes are dropped here too, counted as read: read
   as records, four of them could make a record's head with a length to skip, and the skip would take the module's
   next cycle and its REC_SYNC with it (5 December 2026, 00:39: the module and the program waited on each other). */
static inline void drop_waiting(void) {
    while (SOC_UART_RX & 0x100u) consumed++;
}

/* To the module the program has started: while the market is open it begins a cycle within seconds of that, rather than
   at its next quarter of an hour (esp01s/main/fetch.c). */
void io_again(void) { tell('S'); }

#ifdef OUTQ
#include "lib/outq.h"
_Static_assert(IO_HEAD == OUTQ_HEAD && IO_TAIL == OUTQ_TAIL, "a record's room");
void io_start(void) {
    drop_waiting();              /* before the ring buffers: the computer feeds only once they are this program's */
    uint64_t t = soc_cycles();
    outq_start(((uint32_t)(t >> 32) * 2654435761u) ^ (uint32_t)t);
}
void io_record(int type, int urgent, uint32_t *f, int n) { outq_record(urgent ? 0 : 1, type, f, n); }
void io_lend(void *m, int bytes) { outq_lend(m, bytes / 4); }
void io_return(void) { outq_return(); }
#endif

void io_put_word(uint32_t w) { soc_put(w); }
uint64_t io_clock(void) { return soc_cycles(); }
uint64_t io_clock_per_ms(void) { return 50000u; }
void io_progress(uint32_t w) { SOC_PROGRESS = w; }
void io_screen(int at, const char *s, int n) { for (int i = 0; i < n; i++) SOC_SCREEN[at + i] = (uint8_t)s[i]; }
