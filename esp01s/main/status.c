/* A plain-text status page on port 80: what the module knows about Wi-Fi,
 * the link and itself, and its log.  Any request gets it:
 *
 *     curl http://hft-c5g.local/        (or a browser, or: nc hft-c5g.local 80)
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "lwip/sockets.h"
#include "tcpip_adapter.h"

#define PAGE 6144

static const char *reset_text(esp_reset_reason_t r)
{
    switch (r) {
    case ESP_RST_POWERON:   return "power-on";
    case ESP_RST_EXT:       return "its reset pin";
    case ESP_RST_SW:        return "a software restart";
    case ESP_RST_PANIC:     return "a crash (exception)";
    case ESP_RST_INT_WDT:   return "the interrupt watchdog";
    case ESP_RST_TASK_WDT:  return "the task watchdog";
    case ESP_RST_WDT:       return "a watchdog";
    case ESP_RST_BROWNOUT:  return "a brownout (supply too weak?)";
    case ESP_RST_DEEPSLEEP: return "deep sleep";
    default:                return "unknown";
    }
}

static const char *wifi_text(void)
{
    switch (g_wifi) {
    case WIFI_NO_CONFIG: return "not configured";
    case WIFI_JOINING:   return "joining";
    case WIFI_REFUSED:   return "the network refuses the password";
    case WIFI_UP:        return "connected";
    }
    return "?";
}

static int page(char *b, size_t cap)
{
    int n = 0;
#define OUT(...) do { if ((size_t)n < cap) n += snprintf(b + n, cap - (size_t)n, __VA_ARGS__); } while (0)
    uint32_t up = ms_now() / 1000;
    OUT("%s: the C5G's link over Wi-Fi (hft_fpga esp01s firmware %s, built %s %s)\n", g_host, HFT_VERSION,
        __DATE__, __TIME__);
    OUT("up %u h %02u min %02u s; started by %s\n\n", (unsigned)(up / 3600), (unsigned)(up / 60 % 60),
        (unsigned)(up % 60), reset_text(esp_reset_reason()));

    wifi_ap_record_t ap;
    tcpip_adapter_ip_info_t ip;
    uint8_t mac[6];
    esp_wifi_get_mac(ESP_IF_WIFI_STA, mac);
    tcpip_adapter_get_ip_info(TCPIP_ADAPTER_IF_STA, &ip);
    if (g_wifi == WIFI_UP && esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        OUT("Wi-Fi     \"%s\", channel %u, signal %d dBm, address %s\n", g_ssid, ap.primary, ap.rssi,
            ip4addr_ntoa(&ip.ip));
    } else {
        OUT("Wi-Fi     \"%s\": %s (last reason code %u)\n", g_ssid, wifi_text(), g_wifi_reason);
    }
    OUT("          module %02x:%02x:%02x:%02x:%02x:%02x\n", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    if (relay_busy() && g_relay.client[0]) {
        OUT("link      port %u: client %s, connected %u s ago\n", g_port, g_relay.client,
            (unsigned)((ms_now() - g_relay.since_ms) / 1000));
    } else {
        OUT("link      port %u: no client (the board's engines are held in reset)\n", g_port);
    }
    OUT("sessions  %u, and %u turned away while another had the board\n", (unsigned)g_relay.sessions,
        (unsigned)g_relay.turned_away);
    if (g_relay.last_end[0]) {
        OUT("          the last one ended: %s\n", g_relay.last_end);
    }
    OUT("bytes     to the board %u, from the board %u\n", (unsigned)g_link.to_fpga, (unsigned)g_link.from_fpga);
    OUT("pauses    %u (the receive buffer was at most %u of %u bytes full)\n", (unsigned)g_link.pauses,
        (unsigned)g_link.ring_max, (unsigned)RX_RING);
    OUT("problems  bytes from the board lost: %u, framing errors: %u%s\n", (unsigned)g_link.lost,
        (unsigned)g_link.framing, g_link.framing ? " (wires, or SW0 moved during a session?)" : "");
    OUT("memory    %u bytes free, at least %u since the start\n\n", (unsigned)esp_get_free_heap_size(),
        (unsigned)esp_get_minimum_free_heap_size());
    OUT("log, newest last:\n");
    if ((size_t)n < cap) {
        n += (int)logring_copy(b + n, cap - (size_t)n);
    }
#undef OUT
    return n < (int)cap ? n : (int)cap - 1;
}

static void status_task(void *arg)
{
    (void)arg;
    const int one = 1;
    int ls = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(80), .sin_addr.s_addr = htonl(INADDR_ANY)};
    if (ls < 0 || bind(ls, (struct sockaddr *)&a, sizeof a) != 0 || listen(ls, 2) != 0) {
        ESP_LOGE("status", "cannot listen on port 80");
        vTaskDelete(NULL);
    }
    for (;;) {
        int c = accept(ls, NULL, NULL);
        if (c < 0) {
            vTaskDelay(10);
            continue;
        }
        /* read whatever request there is (or nothing, from nc), then answer */
        struct timeval tv = {.tv_sec = 0, .tv_usec = 300000};
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        char req[256];
        int got = 0, r;
        while (got < (int)sizeof req - 1 && (r = recv(c, req + got, sizeof req - 1 - (size_t)got, 0)) > 0) {
            got += r;
            req[got] = '\0';
            if (strstr(req, "\r\n\r\n") || strstr(req, "\n\n")) {
                break;
            }
        }
        char *b = malloc(PAGE);
        if (b != NULL) {
            static const char hdr[] = "HTTP/1.0 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                                      "Cache-Control: no-store\r\nConnection: close\r\n\r\n";
            int n = page(b, PAGE);
            send(c, hdr, sizeof hdr - 1, 0);
            send(c, b, (size_t)n, 0);
            free(b);
        }
        shutdown(c, SHUT_WR);
        close(c);
    }
}

void status_start(void)
{
    xTaskCreate(status_task, "status", 3072, NULL, 3, NULL);
}
