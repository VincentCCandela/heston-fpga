/* The TCP side: one client at a time on the link port, its bytes to the
 * FPGA and the FPGA's back, unchanged.
 *
 *   listener  accepts; a client that comes while another is served gets
 *             "BUSY <address of that one>\n" and is closed
 *   downlink  socket -> UART; it also runs the session: before the first
 *             byte the FPGA is reset (RUN_n high, then low, with the
 *             console stopped and both directions emptied), afterwards
 *             RUN_n goes high again, which holds the engines in reset
 *   uplink    UART ring -> socket.  It ends the session if a byte from the
 *             FPGA was lost or garbled, so the client gets an error and
 *             never a stream with a hole in it.
 *
 * lwIP here is built with LWIP_NETCONN_FULLDUPLEX, so the downlink can sit
 * in recv() while the uplink sits in send() on the same socket; shutdown()
 * from either side wakes the other.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "esp_log.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "lwip/sockets.h"
#include "rom/ets_sys.h"

#define EV_GO      BIT0      /* a session has started: the uplink may send */
#define EV_UP_DONE BIT1      /* the uplink has stopped */

static const char *TAG = "relay";

struct relay_state g_relay;

static QueueHandle_t accepted;            /* sockets from the listener for the downlink */
static EventGroupHandle_t ev;
static SemaphoreHandle_t run_lock;        /* who may change RUN_n: the LED pattern or a session */
static volatile bool busy;                /* a client is being served (from accept to close) */
static volatile bool ending;
static volatile int sess;

static void ended(const char *why)        /* the first reason given is the one kept */
{
    portENTER_CRITICAL();
    if (g_relay.last_end[0] == '\0') {
        strncpy(g_relay.last_end, why, sizeof g_relay.last_end - 1);
    }
    portEXIT_CRITICAL();
}

bool relay_busy(void)
{
    return busy;
}

void relay_led(bool on)
{
    if (run_lock == NULL) {               /* no relay (no settings): nobody else touches RUN_n */
        link_run(on);
        return;
    }
    xSemaphoreTake(run_lock, portMAX_DELAY);
    if (!busy) {
        link_run(on);
    }
    xSemaphoreGive(run_lock);
}

static void uplink_task(void *arg)
{
    (void)arg;
    link_set_reader(xTaskGetCurrentTaskHandle());
    for (;;) {
        xEventGroupWaitBits(ev, EV_GO, pdTRUE, pdTRUE, portMAX_DELAY);
        const int s = sess;
        const uint32_t lost0 = g_link.lost, frm0 = g_link.framing;
        while (!ending) {
            if (g_link.lost != lost0) {
                ended("bytes from the board were lost (the UART overflowed)");
                break;
            }
            if (g_link.framing != frm0) {
                ended("a framing error on the line from the board (check its wires)");
                break;
            }
            const uint8_t *p;
            size_t n = link_rx_peek(&p);
            if (n == 0) {
                link_rx_wait(pdMS_TO_TICKS(20));
                continue;
            }
            int k = send(s, p, n, 0);
            if (k <= 0) {
                ended("sending to the client failed");
                break;
            }
            link_rx_take((size_t)k);
        }
        shutdown(s, SHUT_RDWR);           /* wakes the downlink's recv() */
        xEventGroupSetBits(ev, EV_UP_DONE);
    }
}

static void downlink_task(void *arg)
{
    uint8_t *buf = malloc(1460);          /* only with the relay: the fetcher's module has no room to spare */
    (void)arg;
    if (buf == NULL) {
        ESP_LOGE(TAG, "no memory for the relay");
        vTaskDelete(NULL);
    }
    for (;;) {
        int s;
        xQueueReceive(accepted, &s, portMAX_DELAY);
        g_relay.last_end[0] = '\0';
        ending = false;
        sess = s;

        /* A fresh FPGA: RUN_n high long enough for the engines to be reset whatever the LED was
         * doing, then low - link_run() lets the console's last byte leave first - and nothing left
         * over in either direction. */
        link_run(false);
        vTaskDelay(2);
        link_run(true);
        ets_delay_us(2000);               /* the FPGA's RUN filter (20 us) and reset release */
        link_rx_reset();
        link_rx_discard(false);
        xEventGroupClearBits(ev, EV_UP_DONE);
        xEventGroupSetBits(ev, EV_GO);

        for (;;) {
            int n = recv(s, buf, 1460, 0);
            if (n <= 0) {
                ended(n == 0 ? "the client closed the connection" : "the connection broke");
                break;
            }
            link_write(buf, (size_t)n);
        }

        ending = true;
        link_rx_discard(true);            /* nobody to give the FPGA's bytes to */
        link_run(false);                  /* engines back in reset, console back */
        shutdown(s, SHUT_RDWR);
        xEventGroupWaitBits(ev, EV_UP_DONE, pdTRUE, pdTRUE, portMAX_DELAY);
        close(s);
        ESP_LOGI(TAG, "client %s gone after %u s: %s", g_relay.client,
                 (unsigned)((ms_now() - g_relay.since_ms) / 1000), g_relay.last_end);
        g_relay.client[0] = '\0';
        vTaskDelay(2);                    /* RUN_n stays high a while before the next client */
        xSemaphoreTake(run_lock, portMAX_DELAY);
        busy = false;
        xSemaphoreGive(run_lock);
    }
}

static void turn_away(int c, const char *who)
{
    char msg[32];
    int n = snprintf(msg, sizeof msg, "BUSY %s\n", g_relay.client);
    send(c, msg, (size_t)n, 0);
    shutdown(c, SHUT_WR);                 /* FIN after the message, so that it is read before any reset */
    struct timeval tv = {.tv_sec = 0, .tv_usec = 200000};
    setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    char junk[64];
    while (recv(c, junk, sizeof junk, 0) > 0) {
    }
    close(c);
    g_relay.turned_away++;
    ESP_LOGW(TAG, "%s turned away: %s has the board", who, g_relay.client);
}

static void listener_task(void *arg)
{
    const uint16_t port = (uint16_t)(uintptr_t)arg;
    const int one = 1;
    int ls = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(INADDR_ANY)};
    if (ls < 0 || bind(ls, (struct sockaddr *)&a, sizeof a) != 0 || listen(ls, 2) != 0) {
        ESP_LOGE(TAG, "cannot listen on port %u", port);
        vTaskDelete(NULL);
    }
    for (;;) {
        struct sockaddr_in from;
        socklen_t fl = sizeof from;
        int c = accept(ls, (struct sockaddr *)&from, &fl);
        if (c < 0) {
            vTaskDelay(10);
            continue;
        }
        char who[16];
        inet_ntoa_r(from.sin_addr, who, sizeof who);
        xSemaphoreTake(run_lock, portMAX_DELAY);
        bool taken = busy;
        busy = true;                      /* from now on the LED pattern leaves RUN_n alone */
        xSemaphoreGive(run_lock);
        if (taken) {
            turn_away(c, who);
            continue;
        }
        int idle = 10, intvl = 5, cnt = 3;  /* a client that vanished frees the board in about 25 s */
        setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        setsockopt(c, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof one);
        setsockopt(c, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof idle);
        setsockopt(c, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof intvl);
        setsockopt(c, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof cnt);
        strncpy(g_relay.client, who, sizeof g_relay.client - 1);
        g_relay.since_ms = ms_now();
        g_relay.sessions++;
        ESP_LOGI(TAG, "client %s", who);
        xQueueSend(accepted, &c, portMAX_DELAY);
    }
}

void relay_start(uint16_t port)
{
    link_rx_discard(true);                /* until a client comes */
    accepted = xQueueCreate(1, sizeof(int));
    ev = xEventGroupCreate();
    run_lock = xSemaphoreCreateMutex();
    /* just under lwIP's tcpip task (8), above everything else of ours */
    xTaskCreate(downlink_task, "down", 2560, NULL, 7, NULL);
    xTaskCreate(uplink_task, "up", 2048, NULL, 7, NULL);
    xTaskCreate(listener_task, "listen", 2560, (void *)(uintptr_t)port, 6, NULL);
}
