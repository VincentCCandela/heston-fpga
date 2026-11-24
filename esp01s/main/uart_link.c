/* UART0 to the FPGA, 1 Mbaud 8N1, with an interrupt handler of its own
 * (the SDK's UART driver is not installed), and the RUN_n and HOLD_n lines.
 *
 * From the FPGA: the handler moves the hardware FIFO (128 bytes) into a
 * ring (link_start: 8 KB for the relay, 512 bytes for the fetcher, which
 * hears only the processor's counts) and wakes the uplink task when the
 * line has gone quiet, or every BATCH bytes while it is busy.  For the
 * relay, when less than an eighth of the ring is free it pulls HOLD_n low;
 * the FPGA finishes the byte it is sending and waits, so nothing is lost
 * however long Wi-Fi stalls.  The uplink task lets the line go again once
 * half the ring is free.  Should a byte still be lost (a FIFO overflow
 * while interrupts were off for too long) it is counted, and the relay ends
 * the session rather than pass on a stream with a hole in it.  While no
 * client is connected the relay has the bytes dropped (link_rx_discard):
 * the processor's builds talk on this line unasked, and a full ring would
 * hold HOLD_n - the boot-mode pin - low.  The fetcher never pulls it.
 *
 * To the FPGA: the downlink task fills the hardware FIFO directly and sleeps
 * on the FIFO-empty interrupt while it is full.
 *
 * The log goes out on the same TX line, but only while RUN_n is high: then
 * the FPGA's engines are held in reset (or the FT232R is listening, in
 * passthrough) and the bytes are harmless.  link_run() switches between
 * the two and makes sure that no log byte is still on its way when RUN_n
 * goes low.  Not before the settings have been read (link_console_allow),
 * and never for the fetcher: in the processor's builds this line is the
 * processor's, whatever RUN_n says.
 */
#include <stdlib.h>

#include "hft.h"

#include "esp_attr.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp8266/gpio_struct.h"
#include "esp8266/pin_mux_register.h"
#include "esp8266/uart_register.h"
#include "esp8266/uart_struct.h"
#include "rom/ets_sys.h"

#define RX_FULL_THRESH  32          /* interrupt when the FIFO holds more than this (96 bytes to spare) */
#define RX_TOUT_THRESH  2           /* ...or when the line has been quiet this many byte times */
#define TX_EMPTY_THRESH 32          /* refill the TX FIFO when it is down to this */
#define BATCH           1460        /* wake the uplink task at least every this many bytes (one TCP segment) */

#define RX_EVENTS (UART_RXFIFO_FULL_INT_ST_M | UART_RXFIFO_TOUT_INT_ST_M | UART_RXFIFO_OVF_INT_ST_M | UART_FRM_ERR_INT_ST_M)

volatile struct link_counters g_link;

static uint8_t *rx_ring;                     /* rx_size bytes, a power of two (link_start) */
static uint32_t rx_size;
static bool rx_may_pause;                    /* the relay's: HOLD_n low when the ring is nearly full */
static volatile bool rx_discard;             /* drop what arrives (the relay without a client) */
static volatile uint32_t rx_head, rx_tail;   /* free-running counts: head by the handler, tail by the reader */
static volatile uint32_t woke_at;            /* rx_head when the reader was last woken */
static volatile bool paused;                 /* HOLD_n is low */
static volatile bool console_ok = true;      /* RUN_n is high: the log may use the line... */
static volatile bool console_allowed;        /* ...and it may at all (link_console_allow) */
static TaskHandle_t reader, writer;

static inline void IRAM_ATTR hold_low(void)  { GPIO.out_w1tc = BIT(PIN_HOLD_N); }
static inline void IRAM_ATTR hold_free(void) { GPIO.out_w1ts = BIT(PIN_HOLD_N); }   /* open drain: let go */

static void IRAM_ATTR uart_isr(void *arg)
{
    uint32_t st = uart0.int_st.val;
    BaseType_t woken = pdFALSE;
    (void)arg;

    if (st & RX_EVENTS) {
        uint32_t n = uart0.status.rxfifo_cnt;
        /* Unless the line has gone quiet, leave one byte in the FIFO: then the receive timeout still
         * fires when the FPGA stops sending, and the end of every reply is passed on at once. */
        if (!(st & (UART_RXFIFO_TOUT_INT_ST_M | UART_RXFIFO_OVF_INT_ST_M)) && n > 0) {
            n--;
        }
        uint32_t h = rx_head;
        const uint32_t t = rx_tail;
        while (n--) {
            uint8_t b = uart0.fifo.rw_byte;
            if (rx_ring == NULL || rx_discard) {
                g_link.dropped++;
            } else if (h - t < rx_size) {
                rx_ring[h & (rx_size - 1)] = b;
                h++;
            } else {
                g_link.lost++;
            }
        }
        rx_head = h;
        g_link.from_fpga = h;
        uint32_t level = h - t;
        if (level > g_link.ring_max) {
            g_link.ring_max = level;
        }
        if (rx_may_pause && !paused && rx_size - level < rx_size / 8) {
            hold_low();
            paused = true;
            g_link.pauses++;
        }
        if (st & UART_RXFIFO_OVF_INT_ST_M) {
            g_link.lost++;                   /* at least one; the FIFO does not say how many */
        }
        if (st & UART_FRM_ERR_INT_ST_M) {
            g_link.framing++;
        }
        uart0.int_clr.val = st & RX_EVENTS;
        if (reader != NULL && ((st & ~UART_RXFIFO_FULL_INT_ST_M & RX_EVENTS) || h - woke_at >= BATCH)) {
            woke_at = h;
            vTaskNotifyGiveFromISR(reader, &woken);
        }
    }
    if (st & UART_TXFIFO_EMPTY_INT_ST_M) {
        uart0.int_ena.txfifo_empty = 0;
        uart0.int_clr.val = UART_TXFIFO_EMPTY_INT_ST_M;
        if (writer != NULL) {
            vTaskNotifyGiveFromISR(writer, &woken);
        }
    }
    if (woken == pdTRUE) {
        portYIELD_FROM_ISR();
    }
}

void link_init(void)
{
    /* RUN_n high (no client) and HOLD_n let go, before either pin becomes an output */
    GPIO.out_w1ts = BIT(PIN_RUN_N) | BIT(PIN_HOLD_N);
    gpio_config_t run = {.pin_bit_mask = BIT(PIN_RUN_N), .mode = GPIO_MODE_OUTPUT,
                         .pull_up_en = GPIO_PULLUP_DISABLE, .pull_down_en = GPIO_PULLDOWN_DISABLE,
                         .intr_type = GPIO_INTR_DISABLE};
    gpio_config(&run);
    gpio_config_t hold = {.pin_bit_mask = BIT(PIN_HOLD_N), .mode = GPIO_MODE_OUTPUT_OD,
                          .pull_up_en = GPIO_PULLUP_ENABLE, .pull_down_en = GPIO_PULLDOWN_DISABLE,
                          .intr_type = GPIO_INTR_DISABLE};
    gpio_config(&hold);
    GPIO.out_w1ts = BIT(PIN_RUN_N) | BIT(PIN_HOLD_N);

    uart_config_t uc = {.baud_rate = LINK_BAUD, .data_bits = UART_DATA_8_BITS, .parity = UART_PARITY_DISABLE,
                        .stop_bits = UART_STOP_BITS_1, .flow_ctrl = UART_HW_FLOWCTRL_DISABLE};
    uart_param_config(UART_NUM_0, &uc);
    PIN_PULLUP_EN(PERIPHS_IO_MUX_U0RXD_U);          /* a loose wire reads as an idle line */
    uart_isr_register(UART_NUM_0, uart_isr, NULL);
    uart_intr_config_t ic = {.intr_enable_mask = UART_RXFIFO_FULL_INT_ENA_M | UART_RXFIFO_TOUT_INT_ENA_M |
                                                 UART_RXFIFO_OVF_INT_ENA_M | UART_FRM_ERR_INT_ENA_M,
                             .rxfifo_full_thresh = RX_FULL_THRESH, .rx_timeout_thresh = RX_TOUT_THRESH,
                             .txfifo_empty_intr_thresh = TX_EMPTY_THRESH};
    uart_intr_config(UART_NUM_0, &ic);
    uart0.conf1.txfifo_empty_thrhd = TX_EMPTY_THRESH;
}

bool link_start(size_t ring, bool may_pause)
{
    uint8_t *r = malloc(ring);
    if (r == NULL) {
        return false;
    }
    portENTER_CRITICAL();
    rx_size = (uint32_t)ring;
    rx_may_pause = may_pause;
    rx_tail = rx_head;
    woke_at = rx_head;
    rx_ring = r;
    portEXIT_CRITICAL();
    return true;
}

void link_rx_discard(bool on)
{
    rx_discard = on;
}

void link_console_allow(void)
{
    console_allowed = true;
    logring_pump();
}

void link_run(bool on)
{
    if (!console_allowed) {                          /* the fetcher's (or before the settings): the LED alone */
        if (on) {
            GPIO.out_w1tc = BIT(PIN_RUN_N);
        } else {
            GPIO.out_w1ts = BIT(PIN_RUN_N);
        }
        return;
    }
    if (on) {
        portENTER_CRITICAL();
        console_ok = false;                          /* from here on no log byte enters the FIFO */
        portEXIT_CRITICAL();
        while (uart0.status.txfifo_cnt != 0) {      /* the ones already in it leave... */
        }
        ets_delay_us(12);                            /* ...including the last, from the shift register */
        GPIO.out_w1tc = BIT(PIN_RUN_N);
    } else {
        GPIO.out_w1ts = BIT(PIN_RUN_N);
        ets_delay_us(200);                           /* past the FPGA's RUN filter (20 us): engines in reset */
        portENTER_CRITICAL();
        console_ok = true;
        portEXIT_CRITICAL();
        logring_pump();                              /* what was logged meanwhile */
    }
}

void link_rx_reset(void)
{
    portENTER_CRITICAL();
    uart0.conf0.rxfifo_rst = 1;
    uart0.conf0.rxfifo_rst = 0;
    rx_tail = rx_head;
    woke_at = rx_head;
    paused = false;
    hold_free();
    uart0.int_clr.val = RX_EVENTS;
    portEXIT_CRITICAL();
}

size_t link_rx_level(void)
{
    return rx_head - rx_tail;
}

size_t link_rx_peek(const uint8_t **p)
{
    uint32_t t = rx_tail;
    uint32_t n = rx_head - t;
    uint32_t off = t & (rx_size - 1);
    if (rx_ring == NULL) {
        n = 0;
    } else if (n > rx_size - off) {
        n = rx_size - off;
    }
    *p = &rx_ring[off];
    return n;
}

void link_rx_take(size_t n)
{
    portENTER_CRITICAL();
    rx_tail += n;
    if (paused && rx_size - (rx_head - rx_tail) >= rx_size / 2) {
        paused = false;
        hold_free();
    }
    portEXIT_CRITICAL();
}

void link_set_reader(TaskHandle_t t)
{
    reader = t;
}

bool link_rx_wait(TickType_t ticks)
{
    if (link_rx_level() > 0) {
        return true;
    }
    ulTaskNotifyTake(pdTRUE, ticks);
    return link_rx_level() > 0;
}

void link_write(const uint8_t *p, size_t n)
{
    writer = xTaskGetCurrentTaskHandle();
    while (n > 0) {
        uint32_t room = UART_FIFO_LEN - uart0.status.txfifo_cnt;
        if (room == 0) {
            portENTER_CRITICAL();
            uart0.int_clr.val = UART_TXFIFO_EMPTY_INT_ST_M;
            uart0.int_ena.txfifo_empty = 1;          /* fires at once if it has drained meanwhile */
            portEXIT_CRITICAL();
            ulTaskNotifyTake(pdTRUE, 2);
            continue;
        }
        if (room > n) {
            room = n;
        }
        for (uint32_t i = 0; i < room; i++) {
            uart0.fifo.rw_byte = p[i];
        }
        p += room;
        n -= room;
        g_link.to_fpga += room;
    }
}

int link_console_put(uint8_t c)
{
    int r;
    portENTER_CRITICAL();
    if (!console_ok || !console_allowed) {
        r = -1;
    } else if (uart0.status.txfifo_cnt >= UART_FIFO_LEN - 2) {
        r = 0;
    } else {
        uart0.fifo.rw_byte = c;
        r = 1;
    }
    portEXIT_CRITICAL();
    return r;
}
