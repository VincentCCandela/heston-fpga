/* The ESP-01S as the C5G's network link (esp01s/README.md).
 *
 * Start-up: the two lines to the FPGA first (RUN_n high: its engines stay in
 * reset), then UART0 and the log, the settings partition, Wi-Fi, mDNS (the
 * name <host>.local), the relay on the link port and the status page on 80.
 *
 * The blue LED is RUN_n.  While a client is connected it is on.  Otherwise
 * it says how Wi-Fi is doing (blinking RUN_n is harmless: nothing is sent
 * to the FPGA then, and every client starts with a fresh reset anyway):
 *     a short flash every 2 s     on the network, waiting for a client
 *     on and off twice a second   joining the network
 *     two flashes, a pause        the network refuses the password
 *     three flashes, a pause      no settings (esp01s/scripts/flash.py --ssid)
 * As the board's fetcher (fetch=1) it never lights it: RUN_n stays high.
 */
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "config.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "freertos/timers.h"
#include "mdns.h"
#include "nvs_flash.h"
#include "tcpip_adapter.h"

static const char *TAG = "hft";

volatile enum wifi_state g_wifi = WIFI_JOINING;
volatile uint8_t g_wifi_reason;
char g_ssid[33], g_host[32];
uint16_t g_port;

static struct hft_config cfg;
static TimerHandle_t retry;
static int refused_in_row;

uint32_t ms_now(void)
{
    return (uint32_t)(xTaskGetTickCount() * portTICK_PERIOD_MS);
}

static const char *reason_text(uint8_t r)
{
    switch (r) {
    case WIFI_REASON_NO_AP_FOUND:             return "network not found (2.4 GHz only, and in range?)";
    case WIFI_REASON_AUTH_FAIL:               return "authentication refused";
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:  return "handshake timed out (wrong password?)";
    case WIFI_REASON_HANDSHAKE_TIMEOUT:       return "handshake timed out (wrong password?)";
    case WIFI_REASON_ASSOC_FAIL:              return "association failed";
    case WIFI_REASON_BEACON_TIMEOUT:          return "lost the network's beacons";
    default:                                  return "";
    }
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        tcpip_adapter_set_hostname(TCPIP_ADAPTER_IF_STA, g_host);
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        const wifi_event_sta_disconnected_t *d = data;
        bool refused = d->reason == WIFI_REASON_AUTH_FAIL || d->reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
                       d->reason == WIFI_REASON_HANDSHAKE_TIMEOUT;
        g_wifi_reason = d->reason;
        refused_in_row = refused ? refused_in_row + 1 : 0;
        g_wifi = refused_in_row >= 2 ? WIFI_REFUSED : WIFI_JOINING;
        ESP_LOGW(TAG, "Wi-Fi: not connected to \"%s\", reason %u %s; trying again", g_ssid, d->reason,
                 reason_text(d->reason));
        xTimerStart(retry, 0);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const ip_event_got_ip_t *e = data;
        refused_in_row = 0;
        g_wifi = WIFI_UP;
        if (cfg.fetch) {
            ESP_LOGI(TAG, "Wi-Fi: on \"%s\" as %s; the status page is http://%s/", g_ssid,
                     ip4addr_ntoa(&e->ip_info.ip), ip4addr_ntoa(&e->ip_info.ip));
        } else {
            ESP_LOGI(TAG, "Wi-Fi: on \"%s\" as %s; the link is tcp:%s.local:%u (or tcp:%s:%u)", g_ssid,
                     ip4addr_ntoa(&e->ip_info.ip), g_host, g_port, ip4addr_ntoa(&e->ip_info.ip), g_port);
        }
    }
}

static void retry_cb(TimerHandle_t t)
{
    (void)t;
    esp_wifi_connect();
}

static bool load_settings(void)
{
    const char *why = "";
    char *buf = malloc(HFT_CONFIG_SIZE);  /* once, at start-up: no need to keep 4 KB for it */
    bool ok = false;
    if (buf == NULL) {
        ESP_LOGE(TAG, "no memory for the settings");
        return false;
    }
    const esp_partition_t *p = esp_partition_find_first((esp_partition_type_t)0x40, (esp_partition_subtype_t)0x00,
                                                        "hftcfg");
    if (p == NULL) {
        ESP_LOGE(TAG, "no \"hftcfg\" partition: the partition table is not this firmware's");
    } else if (esp_partition_read(p, 0, buf, HFT_CONFIG_SIZE) != ESP_OK) {
        ESP_LOGE(TAG, "cannot read the settings partition");
    } else if (hft_config_parse(buf, HFT_CONFIG_SIZE, &cfg, &why) != 0) {
        ESP_LOGE(TAG, "settings: %s", why);
    } else {
        strcpy(g_ssid, cfg.ssid);
        strcpy(g_host, cfg.host);
        g_port = cfg.port;
        ok = true;
    }
    memset(buf, 0, HFT_CONFIG_SIZE);      /* the password stays only in cfg and in the Wi-Fi driver */
    free(buf);
    return ok;
}

static void start_wifi(void)
{
    esp_err_t e = nvs_flash_init();      /* the Wi-Fi driver keeps its RF calibration there */
    if (e != ESP_OK) {                    /* full, left by another firmware, or damaged: start it afresh */
        ESP_LOGW(TAG, "nvs: error %d, erased", (int)e);
        nvs_flash_erase();
        nvs_flash_init();
    }
    tcpip_adapter_init();
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    retry = xTimerCreate("wifi-retry", pdMS_TO_TICKS(1000), pdFALSE, NULL, retry_cb);
    wifi_init_config_t wc = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&wc));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));    /* the settings partition is the only copy */
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &on_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &on_event, NULL));

    wifi_config_t w;
    memset(&w, 0, sizeof w);
    memcpy(w.sta.ssid, cfg.ssid, strlen(cfg.ssid));
    memcpy(w.sta.password, cfg.psk, strlen(cfg.psk));
    w.sta.threshold.authmode = cfg.psk[0] ? WIFI_AUTH_WPA_PSK : WIFI_AUTH_OPEN;
    memset(cfg.psk, 0, sizeof cfg.psk);
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(ESP_IF_WIFI_STA, &w));
    memset(&w, 0, sizeof w);
    ESP_ERROR_CHECK(esp_wifi_start());
    /* No modem sleep: asleep, the module hears the network only at beacons, every 100 ms or so,
     * and every round trip to the board would take that long. */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    if (cfg.fetch) {
        return;                           /* no mDNS for the fetcher: its RAM goes to TLS (the page by address) */
    }
    if (mdns_init() == ESP_OK) {
        mdns_hostname_set(g_host);
        mdns_instance_name_set("C5G link (hft_fpga)");
        mdns_service_add(NULL, "_hftlink", "_tcp", g_port, NULL, 0);
        mdns_service_add(NULL, "_http", "_tcp", 80, NULL, 0);
    } else {
        ESP_LOGW(TAG, "mDNS did not start: use the module's IP address");
    }
}

static void flashes(int n)
{
    for (int i = 0; i < n; i++) {
        relay_led(true);
        vTaskDelay(pdMS_TO_TICKS(120));
        relay_led(false);
        vTaskDelay(pdMS_TO_TICKS(180));
    }
    vTaskDelay(pdMS_TO_TICKS(1200));
}

static void indicator_task(void *arg)
{
    (void)arg;
    for (;;) {
        if (relay_busy()) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        switch (g_wifi) {
        case WIFI_NO_CONFIG:
            flashes(3);
            break;
        case WIFI_REFUSED:
            flashes(2);
            break;
        case WIFI_JOINING:
            relay_led(true);
            vTaskDelay(pdMS_TO_TICKS(250));
            relay_led(false);
            vTaskDelay(pdMS_TO_TICKS(250));
            break;
        case WIFI_UP:
            relay_led(true);
            vTaskDelay(pdMS_TO_TICKS(30));
            relay_led(false);
            vTaskDelay(pdMS_TO_TICKS(1970));
            break;
        }
        logring_pump();
    }
}

void app_main(void)
{
    link_init();                          /* RUN_n high and HOLD_n let go before anything else */
    logring_init();
    ESP_LOGI(TAG, "hft_fpga esp01s firmware %s: the C5G's link over Wi-Fi; started by reset reason %d",
             HFT_VERSION, (int)esp_reset_reason());
    if (!load_settings()) {
        g_wifi = WIFI_NO_CONFIG;
        strcpy(g_host, "hft-c5g");
        link_console_allow();
        xTaskCreate(indicator_task, "led", 1536, NULL, 2, NULL);
        return;
    }
    /* With fetch=1 the module is the processor's (sw/plat_board.c): its line carries records and nothing else -
     * no log, no relay - and the RAM the relay and mDNS would take goes to TLS (fetch.c). */
    if (cfg.fetch) {
        link_start(FETCH_RING, false);
    } else {
        link_start(RX_RING, true);
        link_console_allow();
    }
    ESP_LOGI(TAG, "settings: network \"%s\", name %s, %s", g_ssid, g_host,
             cfg.fetch ? "the board's fetcher" : "the link");
    start_wifi();                         /* also starts the TCP/IP stack, which the relay's sockets need */
    if (!cfg.fetch) {
        relay_start(g_port);
    }
    fetch_start(&cfg);                    /* with fetch=1: the board's inputs */
    status_start(cfg.fetch);
    if (!cfg.fetch) {                     /* the fetcher runs dark (its state is on the status page) */
        xTaskCreate(indicator_task, "led", 1536, NULL, 2, NULL);
    }
}
