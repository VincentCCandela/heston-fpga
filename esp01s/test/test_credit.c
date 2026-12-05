/* The processor's side of the credit (sw/plat_board.c, compiled here unchanged) against the module's (main/credit.c),
 * on a simulated line: 1 Mbaud each way, the processor's 1024-byte receive buffer, the processor computing for
 * seconds between reads; then its program restarting, the module restarting, and the computer feeding the processor
 * (the 0xB000 window) while the module has a cycle to send.  Checked: the buffer never overflows; every byte the
 * module sends arrives, in order; after each upset the module sends again within a few seconds; while the computer
 * feeds, no more than a buffer's worth of the module's arrives (what it had sent before it could tell); and when a
 * program starts after the processor stopped reading in the middle of a cycle (a program loaded, or the FPGA), what
 * waited in the buffer is dropped (io_start) and the program's first byte is the first of the module's next cycle.
 * With -DNO_DROP that last check shows the failure the dropping prevents.
 *
 *     gcc -O2 -I esp01s/main -o /tmp/test_credit esp01s/test/test_credit.c esp01s/main/credit.c && /tmp/test_credit
 */
#include <setjmp.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "credit.h"

/* ---- the simulated board: what sw/soc.h gives the processor ----------------------------------------------------- */
#define SOC_H
static uint32_t sim_rx(void);
static uint32_t sim_status(void);
static volatile uint32_t *sim_tx_slot(void);
static uint64_t sim_cycles(void);
static uint32_t sim_dummy;
#define SOC_UART_TX      (*sim_tx_slot())
#define SOC_UART_RX      (sim_rx())
#define SOC_UART_STATUS  (sim_status())
#define SOC_ENG(a)       (sim_dummy)
#define SOC_BUSY         (sim_dummy)
#define SOC_PROGRESS     (sim_dummy)
static volatile uint8_t sim_screen[2048];
#define SOC_SCREEN       (sim_screen)
static inline uint64_t soc_cycles(void) { return sim_cycles(); }
static inline void soc_put(uint32_t w) { (void)w; }

#include "../../sw/plat_board.c"

/* ---- the world, a microsecond a step ---------------------------------------------------------------------------- */
#define BYTE_US 10                     /* 1 Mbaud, 8N1 */
#define FIFO 1024
static uint64_t now_us, end_us;
static int time_up;
static jmp_buf done;

static uint8_t fifo[FIFO], fifo_src[FIFO];   /* the processor's receive buffer, and each byte's sender */
static uint32_t f_head, f_tail;
static int overflow;

static uint8_t m2p[256];               /* the module's UART FIFO (128 bytes) towards the processor */
static uint32_t m2p_head, m2p_tail;
static uint64_t m2p_done;              /* the byte on the line arrives then (0: the line is free) */

static uint32_t p2m_byte;              /* the processor's byte on the line */
static uint64_t p2m_done;
static uint8_t m_rx[4096];             /* the module's receive ring */
static uint32_t m_rx_head, m_rx_tail;

static struct credit K;
static uint32_t m_total;               /* every byte the module has sent: byte i is (i & 0xFF) */
static uint32_t m_cycle_left;          /* bytes of the cycle being sent (0: none) */
static uint32_t m_pending;             /* a cycle to send once in step (fetch.c starts one only then) */
static uint64_t m_next_poll, m_first_send, m_synced_at;
static uint32_t m_aborts;
static uint32_t m_cycle_first;         /* the index of the first byte of the cycle begun last */
static int track_first;                /* the next byte of the module's read: its index into first_read */
static uint32_t first_read;
static int m_was_synced;

static int foreign_on;                 /* the computer feeds the processor */
static uint64_t foreign_next;
static uint32_t foreign_bytes;

static uint32_t p_expect, p_got, p_bad;

static uint64_t rng = 88172645463325252ull;
static uint32_t rnd(uint32_t n) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return (uint32_t)(rng % n); }

static void module_step(void)
{
    /* its task runs every millisecond or so: the processor's bytes, then as much of the cycle as it may send */
    if (now_us < m_next_poll) return;
    m_next_poll = now_us + 500 + rnd(1500);
    while (m_rx_tail != m_rx_head) {
        uint8_t b = m_rx[m_rx_tail++ % sizeof m_rx];
        credit_feed(&K, &b, 1);
    }
    if (K.synced && !m_was_synced) m_synced_at = now_us;
    m_was_synced = K.synced;
    if (K.abort) {
        K.abort = false;
        if (m_cycle_left) { m_aborts++; m_cycle_left = 0; }
    }
    if (!m_cycle_left && m_pending && K.synced) { m_cycle_left = m_pending; m_pending = 0; m_cycle_first = m_total; }
    if (!m_cycle_left) return;
    uint32_t room = credit_room(&K);
    uint32_t hw = 128 - (m2p_head - m2p_tail);
    uint32_t n = room < hw ? room : hw;
    if (n > m_cycle_left) n = m_cycle_left;
    for (uint32_t i = 0; i < n; i++) m2p[m2p_head++ % sizeof m2p] = (uint8_t)(m_total++ & 0xFF);
    if (n) {
        if (!m_first_send) m_first_send = now_us;
        credit_sent(&K, n);
        m_cycle_left -= n;
    }
}

static void fifo_put(uint8_t b, uint8_t src)
{
    if (f_head - f_tail >= FIFO) { overflow++; return; }
    fifo[f_head % FIFO] = b;
    fifo_src[f_head % FIFO] = src;
    f_head++;
}

static void step(void)
{
    now_us++;
    if (now_us >= end_us) time_up = 1;
    if (m2p_done && now_us >= m2p_done) {                   /* module -> processor */
        fifo_put(m2p[m2p_tail++ % sizeof m2p], 0);
        m2p_done = 0;
    }
    if (!m2p_done && m2p_tail != m2p_head) m2p_done = now_us + BYTE_US;
    if (p2m_done && now_us >= p2m_done) {                   /* processor -> module */
        m_rx[m_rx_head++ % sizeof m_rx] = (uint8_t)p2m_byte;
        p2m_done = 0;
    }
    if (foreign_on && now_us >= foreign_next && f_head - f_tail + 4 <= FIFO - 16) {   /* cpu.py's feed */
        for (int i = 0; i < 4; i++) fifo_put(0xEE, 1);
        foreign_bytes += 4;
        foreign_next = now_us + 40;
    }
    module_step();
}

static uint32_t sim_rx(void)                                /* io_getc's poll: where a run may stop */
{
    step();
    if (time_up) { time_up = 0; longjmp(done, 1); }
    if (f_tail == f_head) return 0;
    uint8_t b = fifo[f_tail % FIFO], src = fifo_src[f_tail % FIFO];
    f_tail++;
    if (!src) {
        if (track_first) { first_read = p_expect; track_first = 0; }
        if (b != (p_expect & 0xFF)) p_bad++;
        p_expect++;
        p_got++;
    }
    return 0x100u | b;
}

static uint32_t sim_status(void) { step(); return p2m_done ? 2u : 0u; }

static volatile uint32_t *sim_tx_slot(void)               /* the byte is stored after this returns */
{
    step();
    p2m_done = now_us + BYTE_US;
    return &p2m_byte;
}

static uint64_t sim_cycles(void) { return now_us * 50; }

static void compute(uint64_t us) { for (uint64_t t = 0; t < us; t++) step(); }   /* nothing read meanwhile */

static int computes;
static void program(void)
{
    for (;;) {
        (void)io_getc();
        if (computes && rnd(20000) == 0) compute(1000000 + rnd(10000000));    /* 1 to 11 s */
    }
}

static void run_for(uint64_t us)
{
    end_us = now_us + us;
    if (!setjmp(done)) program();
}

static int fails;
static void check(int ok, const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    printf("[%s] ", ok ? "ok  " : "FAIL");
    vprintf(fmt, a);
    printf("\n");
    va_end(a);
    if (!ok) fails++;
}

int main(void)
{
    credit_init(&K);

    /* 1: a cycle of 300 KB, the processor computing 1 to 11 s every 20 000 bytes or so */
    computes = 1;
    m_pending = 300000;
    run_for(200000000ull);
    computes = 0;
    check(p_got == 300000 && !p_bad && !overflow && !m_cycle_left && !m_pending,
          "300 KB, the processor computing between reads: %u bytes read in order, %u out of order, overflows %d",
          p_got, p_bad, overflow);

    /* 2: the processor's program restarts during a cycle: that cycle dropped, the next one whole */
    m_pending = 100000;
    run_for(300000);
    uint32_t a0 = m_aborts;
    started = 0;                                            /* plat_board.c's state: a fresh program */
    consumed = told = 0;
    uint64_t t = now_us;
    m_synced_at = 0;
    run_for(4000000);
    int dropped = m_aborts == a0 + 1 && !m_cycle_left;
    double back = m_synced_at ? (double)(m_synced_at - t) / 1e6 : -1;
    m_pending = 50000;
    run_for(6000000);
    check(dropped && back > 0 && back < 3 && !m_cycle_left && !m_pending && !p_bad && !overflow,
          "the processor restarts: the cycle dropped (%s), the module in step %.1f s later, the next cycle whole (%s); "
          "%u out of order, overflows %d", dropped ? "yes" : "no", back, !m_cycle_left ? "yes" : "no", p_bad,
          overflow);

    /* 3: the module restarts (its counts gone) while the processor waits; then a cycle */
    m_cycle_left = 0;
    run_for(100000);                                        /* its UART empty */
    credit_init(&K);
    m_was_synced = 0;
    m_synced_at = 0;
    t = now_us;
    m_pending = 80000;
    run_for(8000000);
    back = m_synced_at ? (double)(m_synced_at - t) / 1e6 : -1;
    check(back > 0 && back < 3 && !m_cycle_left && !m_pending && !p_bad && !overflow,
          "the module restarts: in step %.1f s later from the processor's idle counts, the cycle whole (%s); %u out "
          "of order, overflows %d", back, !m_cycle_left ? "yes" : "no", p_bad, overflow);

    /* 4: the computer feeds the processor for 10 s; the module has a cycle to send all along */
    m_pending = 60000;
    run_for(200000);                                        /* under way when the feed begins */
    foreign_on = 1;
    uint32_t got0 = p_got, a1 = m_aborts;
    run_for(10000000);
    foreign_on = 0;
    uint32_t during = p_got - got0;
    int stopped = m_aborts == a1 + 1 && !m_cycle_left;
    m_synced_at = 0;
    t = now_us;
    m_pending = 60000;
    run_for(8000000);
    back = m_synced_at ? (double)(m_synced_at - t) / 1e6 : -1;
    check(stopped && during <= 1024 && back > 0 && back < 3 && !m_cycle_left && !m_pending && !p_bad && !overflow,
          "the computer feeds for 10 s (%u bytes): %u of the module's read meanwhile (sent before it could tell), "
          "its cycle dropped (%s); in step %.1f s after the feed, the next cycle whole (%s); %u out of order, "
          "overflows %d", foreign_bytes, during, stopped ? "yes" : "no", back, !m_cycle_left ? "yes" : "no", p_bad,
          overflow);

    /* 5: the processor stops reading in the middle of a cycle (its program being loaded, or the FPGA) and a new
       program starts: what waits in the buffer is the dropped cycle's; the program's first byte is the next cycle's */
    m_pending = 100000;
    run_for(300000);                                        /* under way */
    end_us = UINT64_MAX;                                    /* no run under way: nothing to stop */
    time_up = 0;
    compute(3000000);                                       /* nothing read for 3 s: the load */
    uint32_t waiting = f_head - f_tail;
    started = 0;                                            /* a fresh program */
    consumed = told = 0;
#ifndef NO_DROP
    drop_waiting();                                         /* io_start's first step */
#endif
    uint32_t dropped_n = consumed;
    track_first = 1;
    m_pending = 50000;                                      /* the next cycle, once in step */
    run_for(8000000);
    int first_ok = !track_first && first_read == m_cycle_first;
    check(waiting > 0 && dropped_n == waiting && first_ok && !m_cycle_left && !m_pending && !p_bad && !overflow,
          "a program starts after a load in the middle of a cycle: %u bytes waiting, %u dropped; its first byte read "
          "the first of the next cycle (%s: byte %u, the cycle's first %u); the cycle whole (%s); %u out of order, "
          "overflows %d", waiting, dropped_n, first_ok ? "yes" : "no", first_read, m_cycle_first,
          !m_cycle_left ? "yes" : "no", p_bad, overflow);

    printf(fails ? "FAIL\n" : "PASS\n");
    return fails ? 1 : 0;
}
