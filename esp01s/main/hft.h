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
#define RX_RING    8192       /* the relay's: bytes from the FPGA waiting for the client; a power of two */
#define FETCH_RING 512        /* the fetcher's: the processor's counts (credit.h) */

/* ---- uart_link.c: UART0 and the two lines --------------------------------------------------- */
void   link_init(void);                         /* the pins and the UART; nothing kept from the FPGA yet */
bool   link_start(size_t ring, bool may_pause); /* ...now into a ring of this many bytes (a power of two) */
void   link_rx_discard(bool on);                /* drop what the FPGA sends (the relay without a client) */
void   link_console_allow(void);                /* the log may go out while RUN_n is high (not the fetcher's) */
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
    uint32_t dropped;                           /* ...and dropped on purpose (no client, or before the start) */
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
void status_start(bool fetching);

/* ---- logring.c: ESP_LOG into RAM, and to the console when nobody is connected ---------------- */
void   logring_init(void);
size_t logring_copy(char *dst, size_t cap);     /* the log so far, oldest line first */
void   logring_span(uint32_t *from, uint32_t *to); /* the positions the ring still holds, from a line's start */
size_t logring_read(uint32_t from, char *dst, size_t cap);  /* from there; 0 once it is overwritten */
void   logring_pump(void);                      /* send what the console has not had yet, if it may */

/* ---- fetch.c: the board's fetcher (fetch=1 in the settings; docs/all_on_board.md) ------------- */
struct hft_config;
void fetch_start(const struct hft_config *cfg);
void fetch_now(void);                           /* a cycle at once, whatever the market's clock says */
struct fetch_state {
    uint32_t cycles, cut, errors, bytes;        /* cycles sent, cut off, requests that failed, bytes to the board */
    uint32_t requests;                          /* HTTPS requests made */
    int64_t  last_start, last_end;              /* the last cycle's moment and end (UTC seconds) */
    volatile int under_way;                     /* a cycle under way: last_start is its, last_end the one before's */
    uint32_t start_ms;                          /* ms_now() when it began */
    int      keys_refused;                      /* Alpaca refused the keys: its HTTP status; -1 none saved; 0 fine */
    int64_t  clock_at, next_open, next_close;   /* Alpaca's clock, as last read */
    int      is_open, clock_ok;                 /* is_open: a session under way */
    int      session;                           /* the session: REC_SESSION_* (recenc.h) */
    int64_t  session_end;                       /* its end */
    uint32_t ext_mask;                          /* the symbols whose options trade early and late (bit i: sym[i]) */
    char     doing[72];                         /* what the fetcher is doing now */
    char     last_error[64];
    uint32_t stack_free;                        /* the fetch task's stack, the least it has had free */
};
extern struct fetch_state g_fetch;
void fetch_status(char *b, size_t cap, int *n);  /* the status page's lines about it */

/* ---- tls_mem.c: mbedTLS's memory (one cached block for the records; tls_mem.c) ---------------- */
void tls_mem_init(void);
void tls_mem_keep(void);                        /* a connection open (its handshake done): keep its record buffer */
void tls_mem_release(void);                     /* after a connection: the kept block back to the heap */
struct tls_mem_stats {
    uint32_t fails;                             /* allocations refused */
    uint32_t fail_len;                          /* the size of the last one refused */
    uint32_t big_max;                           /* the largest record buffer asked for */
    uint32_t free_min;                          /* the least heap free right after one of its allocations */
};
extern struct tls_mem_stats g_tls;

/* ---- main.c ---------------------------------------------------------------------------------- */
extern char g_host[32];
extern uint16_t g_port;
extern bool g_fetching;                         /* fetch=1: the board's fetcher */
uint32_t ms_now(void);

/* ---- wifi.c: joining a saved network, or the module's own setup network -------------------------- */
enum wifi_state { WIFI_NO_CONFIG, WIFI_JOINING, WIFI_REFUSED, WIFI_UP, WIFI_SETUP };
extern volatile enum wifi_state g_wifi;
extern volatile uint8_t g_wifi_reason;          /* the last disconnect's reason code */
extern char g_ssid[33];                         /* the network joined, or being tried */
#define SETUP_SSID "HFT-C5G-SETUP"
#ifndef SETUP_IP                                /* (esp01s/test/test_wifi.c: 127.0.0.1) */
#define SETUP_IP   "192.168.4.1"
#endif
#define WIFI_SEEN_MAX 10
struct wifi_seen {                              /* a network in range at the last look */
    char    ssid[33];
    int8_t  rssi;
    uint8_t login, open;                        /* WPA2-Enterprise; no password */
};
extern struct wifi_seen g_seen[WIFI_SEEN_MAX];
extern volatile int g_nseen;
#define WIFI_FAILS 4
struct wifi_fail {                              /* a saved network's last failed try */
    char     ssid[33];
    uint8_t  reason, login;
    uint32_t at_ms;                             /* ms_now() then; 0: an empty entry */
};
extern struct wifi_fail g_fails[WIFI_FAILS];
extern volatile int g_ap_clients;               /* on the setup network */
struct hft_net;
void wifi_start(void);                          /* the driver, and the task that joins */
const char *wifi_reason_text(uint8_t reason, bool login);
void wifi_setup_password(char out[64]);
int  wifi_saved(char names[][33], uint8_t login[]);  /* the saved networks' names (up to HFT_NETS) */
int  wifi_save(const struct hft_net *net, const char *forget, const char **why);  /* save one, or forget one */
void wifi_rejoin(void);                         /* the setup network closed (in 3 s) and the saved networks tried */
void wifi_keys_refused(void);                   /* the fetcher: Alpaca refused the keys (or there are none): the
                                                   network left for the setup network, open until new keys are saved */
bool wifi_keys_wanted(void);                    /* so: the setup page asks for them */
int  wifi_keys_hint(char out[16]);              /* the saved key ID as PK...ABCD: 1; none saved: 0; -1 the settings
                                                   cannot be read just now (no memory) */
int  wifi_save_keys(const char *key, const char *secret, const char **why);
void wifi_restart_soon(void);                   /* a restart in 3 s, once the page's answer has gone */
bool wifi_setup_open(void);
bool wifi_on_setup(int sock);                   /* this connection came in on the setup network */
