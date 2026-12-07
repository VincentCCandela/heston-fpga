/* The ESP-01S as the C5G's network link (esp01s/README.md).
 *
 * Start-up: the two lines to the FPGA first (RUN_n high: its engines stay in
 * reset), then UART0 and the log, the settings partition, Wi-Fi (main/wifi.c:
 * a saved network, or the module's own setup network), mDNS (the name
 * <host>.local), the relay on the link port and the status page on 80.
 *
 * The blue LED is RUN_n.  While a client is connected it is on.  Otherwise
 * it says how Wi-Fi is doing (blinking RUN_n is harmless: nothing is sent
 * to the FPGA then, and every client starts with a fresh reset anyway):
 *     a short flash every 2 s     on the network, waiting for a client
 *     on and off twice a second   joining the network
 *     two flashes, a pause        the network refuses the password
 *     three flashes, a pause      no network saved
 *     four flashes, a pause       the setup network is open (main/wifi.c)
 * As the board's fetcher (fetch=1) it never lights it: RUN_n stays high.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "config.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "mdns.h"

static const char *TAG = "hft";

char g_host[32];
uint16_t g_port;
bool g_fetching;

static struct hft_config cfg;

uint32_t ms_now(void)
{
    return (uint32_t)(xTaskGetTickCount() * portTICK_PERIOD_MS);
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
        strcpy(g_host, cfg.host);
        g_port = cfg.port;
        ok = true;
    }
    memset(buf, 0, HFT_CONFIG_SIZE);      /* the Alpaca keys stay only in cfg; the passwords are wifi.c's */
    free(buf);
    return ok;
}

static void start_mdns(void)
{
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
        case WIFI_SETUP:
            flashes(4);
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
    if (!load_settings()) {               /* the defaults: the link, and the setup network to save a network on */
        memset(&cfg, 0, sizeof cfg);
        strcpy(g_host, "hft-c5g");
        g_port = 8266;
    }
    g_fetching = cfg.fetch;
    /* With fetch=1 the module is the processor's (sw/plat_board.c): its line carries records and nothing else -
     * no log, no relay - and the RAM the relay and mDNS would take goes to TLS (fetch.c). */
    if (cfg.fetch) {
        link_start(FETCH_RING, false);
    } else {
        link_start(RX_RING, true);
        link_console_allow();
    }
    char names[HFT_NETS][33], list[HFT_NETS * 36] = "";
    uint8_t login[HFT_NETS];
    int n = wifi_saved(names, login);
    for (int i = 0; i < n; i++) {
        snprintf(list + strlen(list), sizeof list - strlen(list), "%s\"%s\"", i ? ", " : "", names[i]);
    }
    ESP_LOGI(TAG, "settings: network%s %s, name %s, %s", n == 1 ? "" : "s", n ? list : "none", g_host,
             cfg.fetch ? "the board's fetcher" : "the link");
    wifi_start();                         /* also starts the TCP/IP stack, which the relay's sockets need */
    if (!cfg.fetch) {                     /* no mDNS for the fetcher: its RAM goes to TLS (the page by address) */
        start_mdns();
        relay_start(g_port);
    }
    fetch_start(&cfg);                    /* with fetch=1: the board's inputs */
    status_start(cfg.fetch);
    if (!cfg.fetch) {                     /* the fetcher runs dark (its state is on the status page) */
        xTaskCreate(indicator_task, "led", 1536, NULL, 2, NULL);
    }
}
