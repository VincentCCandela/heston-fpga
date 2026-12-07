/* The log: everything ESP_LOG prints goes into a ring in RAM, which the
 * status page shows, and from there to the console - UART0, the FPGA's
 * line - but only while RUN_n is high.  Then the FPGA's engines are held in
 * reset (or, in passthrough, the FT232R is listening: 1 Mbaud, 8N1), so a
 * log line can never reach the command interpreter.  What is logged while
 * a client is connected waits in the ring and goes out after it has left,
 * as far as the ring still holds it.
 */
#include <stdio.h>
#include <string.h>

#include "hft.h"
#include "esp_log.h"

#define LOG_RING 2048

static char ring[LOG_RING];
static volatile uint32_t pos;        /* characters logged in all */
static uint32_t cpos;                /* ...of which the console has had this many */
static bool cr_sent;                 /* the console's '\r' before the '\n' at cpos has gone out */

void logring_pump(void)
{
    for (int spins = 0; spins < 2000;) {           /* at most about 20 ms of waiting for the FIFO */
        portENTER_CRITICAL();
        uint32_t p = pos;
        if (p - cpos > LOG_RING) {                 /* overwritten before it could go out: skip ahead */
            cpos = p - LOG_RING;
            cr_sent = false;
        }
        if (cpos == p) {
            portEXIT_CRITICAL();
            return;
        }
        char c = ring[cpos % LOG_RING];
        int r;
        if (c == '\n' && !cr_sent) {
            r = link_console_put('\r');
            if (r == 1) {
                cr_sent = true;
            }
        } else {
            r = link_console_put((uint8_t)c);
            if (r == 1) {
                cpos++;
                cr_sent = false;
            }
        }
        portEXIT_CRITICAL();
        if (r < 0) {
            return;                                /* RUN_n is low: later */
        }
        if (r == 0) {
            ets_delay_us(10);
            spins++;
        }
    }
}

static int log_putchar(int c)
{
    portENTER_CRITICAL();
    ring[pos % LOG_RING] = (char)c;
    pos++;
    portEXIT_CRITICAL();
    if (c == '\n') {
        logring_pump();
    }
    return c;
}

/* printf and puts from anywhere (the SDK's WPA2-Enterprise code has a few left in): into the ring too, never straight
 * onto UART0, the line to the FPGA */
static _READ_WRITE_RETURN_TYPE std_write(struct _reent *r, void *cookie, const char *buf, _READ_WRITE_BUFSIZE_TYPE n)
{
    (void)r;
    (void)cookie;
    for (_READ_WRITE_BUFSIZE_TYPE i = 0; i < n; i++) {
        log_putchar((unsigned char)buf[i]);
    }
    return n;
}

void logring_init(void)
{
    esp_log_set_putchar(log_putchar);
    FILE *f[2] = {_GLOBAL_REENT->_stdout, _GLOBAL_REENT->_stderr};  /* every task's stdout and stderr are these */
    for (int i = 0; i < 2; i++) {
        if (f[i] != NULL) {
            fflush(f[i]);
            f[i]->_write = std_write;
        }
    }
}

size_t logring_copy(char *dst, size_t cap)
{
    uint32_t p = pos;
    uint32_t n = p < LOG_RING ? p : LOG_RING;
    if (cap == 0) {
        return 0;
    }
    if (n > cap - 1) {
        n = cap - 1;
    }
    for (uint32_t i = 0; i < n; i++) {
        dst[i] = ring[(p - n + i) % LOG_RING];
    }
    dst[n] = '\0';
    if (p > n) {                                    /* the oldest line is cut: start at the next one */
        char *nl = memchr(dst, '\n', n);
        if (nl != NULL) {
            size_t skip = (size_t)(nl + 1 - dst);
            memmove(dst, nl + 1, n - skip + 1);
            n -= skip;
        }
    }
    return n;
}

void logring_span(uint32_t *from, uint32_t *to)
{
    uint32_t p = pos;
    uint32_t f = p > LOG_RING ? p - LOG_RING : 0;
    if (f > 0) {                                    /* the oldest line is cut: from the next one */
        for (uint32_t i = f; i < p; i++) {
            if (ring[i % LOG_RING] == '\n') {
                f = i + 1;
                break;
            }
        }
    }
    *from = f;
    *to = p;
}

size_t logring_read(uint32_t from, char *dst, size_t cap)
{
    uint32_t p = pos;
    if (from >= p || p - from > LOG_RING) {
        return 0;
    }
    size_t n = p - from;
    if (n > cap) {
        n = cap;
    }
    for (size_t i = 0; i < n; i++) {
        dst[i] = ring[(from + i) % LOG_RING];
    }
    return n;
}
