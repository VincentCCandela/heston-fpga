/* The board's processor: its address map (rtl/soc/soc.v, docs/all_on_board.md). */
#ifndef SOC_H
#define SOC_H
#include <stdint.h>

#define SOC_UART_TX      (*(volatile uint32_t *)0x10000000u)   /* write: send a byte to the ESP-01S */
#define SOC_UART_RX      (*(volatile uint32_t *)0x10000004u)   /* read: bit 8 set with a byte received */
#define SOC_UART_STATUS  (*(volatile uint32_t *)0x10000008u)   /* bit 0 a byte waiting, 1 sending, 2 lost */
#define SOC_ENG(a)       (*(volatile uint32_t *)(0x20000000u + ((uint32_t)(a) << 2)))  /* engine bus word */
#define SOC_BUSY         (*(volatile uint32_t *)0x30000000u)   /* the engines' busy flags */
#define SOC_CYCLES_LO    (*(volatile uint32_t *)0x30000004u)
#define SOC_CYCLES_HI    (*(volatile uint32_t *)0x30000008u)
#define SOC_RING_W       (*(volatile uint32_t *)0x3000000cu)   /* the orders ring: our write pointer */
#define SOC_RING_R       (*(volatile uint32_t *)0x30000010u)   /* the host's read pointer */
#define SOC_PROGRESS     (*(volatile uint32_t *)0x30000014u)   /* any word, for the host */
#define SOC_ID           (*(volatile uint32_t *)0x30000018u)   /* the build's ID */
#define SOC_RING(i)      (*(volatile uint32_t *)(0x30001000u + ((uint32_t)(i) << 2)))
#define SOC_RING_WORDS   512u
#define SOC_SCREEN       ((volatile uint8_t *)0x50000000u)     /* the status screen's text, written a byte at a
                                                                 time: 256 page + 32 row + column */

static inline uint64_t soc_cycles(void) {
    uint32_t hi, lo;
    do { hi = SOC_CYCLES_HI; lo = SOC_CYCLES_LO; } while (hi != SOC_CYCLES_HI);
    return ((uint64_t)hi << 32) | lo;
}

/* one word into the orders ring; waits while the ring is full */
static inline void soc_put(uint32_t w) {
    uint32_t wp = SOC_RING_W;
    while (((wp + 1u) & (SOC_RING_WORDS - 1u)) == SOC_RING_R) { }
    SOC_RING(wp) = w;
    SOC_RING_W = (wp + 1u) & (SOC_RING_WORDS - 1u);
}

static inline void soc_uart_putc(char c) { SOC_UART_TX = (uint8_t)c; }
static inline void soc_uart_puts(const char *s) { while (*s) soc_uart_putc(*s++); }
#endif
