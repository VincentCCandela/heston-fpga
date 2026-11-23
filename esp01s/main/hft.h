/* The ESP-01S between Wi-Fi and the C5G's FPGA (esp01s/README.md).
 *
 * The module passes the bytes of one TCP connection to its UART, which is
 * wired to the FPGA (1 Mbaud 8N1), and the FPGA's bytes back - nothing is
 * looked at or changed on the way.  Two of its pins tell the FPGA what is
 * going on (rtl/top/esp_link.v):
 *
 *   GPIO2  RUN_n   low while a client is connected; high holds the FPGA's
 *                  engines in reset.  Also the blue LED (on while low).
 *   GPIO0  HOLD_n  low asks the FPGA to pause after the byte it is sending,
 *                  because the receive buffer here is nearly full.  Open
 *                  drain: high, the boot-mode level, whenever it is let go.
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#define HFT_VERSION "1.0"

#define PIN_RUN_N  2
#define PIN_HOLD_N 0

#define LINK_BAUD  1000000
#define RX_RING    8192       /* bytes from the FPGA waiting for the client; a power of two */
#define RX_PAUSE   1024       /* pause the FPGA when less than this is free... */
#define RX_RESUME  (RX_RING / 2)   /* ...and let it go on when this much is free again */

/* ---- uart_link.c: UART0 and the two lines --------------------------------------------------- */
void   link_init(void);
void   link_run(bool on);                       /* RUN_n low (true) or high; the console follows */
void   link_rx_reset(void);                     /* drop whatever came from the FPGA */
size_t link_rx_peek(const uint8_t **p);         /* bytes waiting, in one piece (up to the ring's end) */
void   link_rx_take(size_t n);                  /* ...of which n have gone to the client */
size_t link_rx_level(void);
bool   link_rx_wait(TickType_t ticks);          /* until bytes are waiting; false on timeout */
void   link_set_reader(TaskHandle_t t);         /* the task link_rx_wait wakes */
void   link_write(const uint8_t *p, size_t n);  /* to the FPGA; returns when all are in the FIFO */
int    link_console_put(uint8_t c);             /* the log's way out: 1 sent, 0 FIFO full, -1 not now
                                                  (only while RUN_n is high) */

struct link_counters {
    uint32_t from_fpga, to_fpga;                /* bytes */
    uint32_t lost;                              /* bytes from the FPGA lost: FIFO or ring overflow */
    uint32_t framing;                           /* framing errors on the line from the FPGA */
    uint32_t pauses;                            /* times the FPGA was asked to pause */
    uint32_t ring_max;                          /* fullest the receive ring has been */
};
extern volatile struct link_counters g_link;

/* ---- relay.c: the TCP side ----------------------------------------------------------------- */
void relay_start(uint16_t port);
bool relay_busy(void);
void relay_led(bool on);                        /* the blue LED (RUN_n), only while there is no client */

struct relay_state {
    uint32_t sessions, turned_away;
    char     client[16];                        /* the connected client's address, or "" */
    uint32_t since_ms;                          /* when it connected */
    char     last_end[64];                      /* why the last session ended */
};
extern struct relay_state g_relay;              /* written by the relay's tasks, read by the page */

/* ---- status.c: the page on port 80 --------------------------------------------------------- */
void status_start(void);

/* ---- logring.c: ESP_LOG into RAM, and to the console when nobody is connected ---------------- */
void   logring_init(void);
size_t logring_copy(char *dst, size_t cap);     /* the log so far, oldest line first */
void   logring_pump(void);                      /* send what the console has not had yet, if it may */

/* ---- fetch.c: the board's fetcher (fetch=1 in the settings; docs/all_on_board.md) ------------- */
struct hft_config;
void fetch_start(const struct hft_config *cfg);
struct fetch_state {
    uint32_t cycles, errors, bytes;             /* cycles sent, requests that failed, bytes to the board */
    uint32_t last_start;                        /* the last cycle's moment (UTC seconds) */
};
extern struct fetch_state g_fetch;

/* ---- main.c ---------------------------------------------------------------------------------- */
enum wifi_state { WIFI_NO_CONFIG, WIFI_JOINING, WIFI_REFUSED, WIFI_UP };
extern volatile enum wifi_state g_wifi;
extern volatile uint8_t g_wifi_reason;          /* the last disconnect's reason code */
extern char g_ssid[33], g_host[32];
extern uint16_t g_port;
uint32_t ms_now(void);
