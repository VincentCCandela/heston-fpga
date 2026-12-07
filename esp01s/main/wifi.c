/* Joining a network, or opening the module's own setup network when none can be joined (esp01s/README.md, Wi-Fi).
 *
 * The settings hold up to four networks (main/config.h).  The module looks at the networks in range and tries the
 * saved ones it sees, in the settings' order (the last one saved first), then the others (a hidden network), each
 * twice.  A WPA2-Enterprise network (user= set: eduroam) logs in with PEAP or TTLS and MSCHAPv2, the login server's
 * certificate checked against main/eap_roots.h unless nocheck=1.  The passwords are read from the flash for each try
 * and wiped after it: only the Wi-Fi driver keeps the one in use.
 *
 * A login server may hold its answer while a Duo request waits on the phone (Duo gives up after 60 s).  The driver
 * would hang up a login not finished 30 s after the module reached the access point, so that limit is lifted while a
 * login is under way (the login's progress, below) and a try on a network with a login lasts up to LOGIN_MS.  A login
 * refused is not tried again straight away: that would only be refused again, or send another Duo request.
 *
 * Joined, the task that joins ends, so that its stack is free for the fetch while the network holds; a disconnect
 * starts it again.  (On a WPA2-Enterprise network the SDK frees its own login task and state once the keys are set,
 * and logs in afresh at each join.  WPA2-Enterprise stays on while joined: off, the driver drops the network's key
 * updates.)
 *
 * When Alpaca refuses the module's keys, or there are none (main/fetch.c), the module leaves its network for the
 * setup network, open until new keys are saved on its page, which restarts the module (main/status.c).
 *
 * When none has been joined for 45 s (at once, if none is saved), the module opens its own network, HFT-C5G-SETUP,
 * password setup_psk or else c5g- and the last six hex digits of its address.  A Mac or phone that joins it is shown
 * the setup page (main/status.c), since every name looked up there leads to 192.168.4.1: a network is added there and
 * joined, or one forgotten.  With nobody on the setup network the module looks for its saved networks every minute,
 * and leaves the setup network for the first one it sees.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "config.h"
#include "eap_roots.h"
#include "portal.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_wpa2.h"
#include "freertos/event_groups.h"
#include "freertos/timers.h"
#include "lwip/sockets.h"
#include "nvs_flash.h"
#include "tcpip_adapter.h"

static const char *TAG = "wifi";

#ifndef JOIN_MS                     /* (esp01s/test/test_wifi.c shortens these) */
#define JOIN_MS      45000          /* the saved networks tried this long, then the setup network */
#define ATTEMPT_MS   30000          /* one try: an address within this, or it has failed */
#define LOGIN_MS     90000          /* one try on a network with a login: the login takes seconds, and a Duo request
                                       up to 60 s more */
#define REFUSED_MS   3000           /* a login refused: the access point's goodbye awaited this long, then our own */
#define LOOK_MS      60000          /* the setup network open and nobody on it: a look for the saved ones this often */
#define SETUP_MAX_MS (30 * 60000)   /* ...and after this long, a restart */
#endif
#define SETUP_CHANNEL 6

#define EV_UP     (1u << 0)
#define EV_DOWN   (1u << 1)
#define EV_REJOIN (1u << 2)
#define EV_NO     (1u << 3)                     /* the login server refused the login */

volatile enum wifi_state g_wifi = WIFI_JOINING;
volatile uint8_t g_wifi_reason;
char g_ssid[33];
struct wifi_seen g_seen[WIFI_SEEN_MAX];
volatile int g_nseen;
struct wifi_fail g_fails[WIFI_FAILS];
volatile int g_ap_clients;
_Static_assert(WIFI_FAILS >= HFT_NETS, "a failure kept for every saved network");

static EventGroupHandle_t s_ev;         /* EV_ bits: outlive the task, which ends while the network holds */
static TimerHandle_t s_again;           /* the task started again, when there was no memory for it just then */
static volatile bool s_idle;            /* joined, and the task has ended: a disconnect starts it */
static volatile bool s_lost;            /* a disconnect since this try began (with s_idle: under the critical section) */
static volatile uint32_t s_ap_left;     /* when the last one left the setup network (ms_now) */
static volatile bool s_dns_run;
static volatile bool s_keys;            /* Alpaca refused the keys: the setup network open until new ones are saved */
static bool s_ent;                      /* WPA2-Enterprise on in the driver */
static bool s_ap;                       /* the setup network open */

static void notify(uint32_t bits)
{
    xEventGroupSetBits(s_ev, bits);
}

/* the events that came, of those in want, waiting up to ms for one; those returned are cleared */
static uint32_t wait_events(uint32_t want, uint32_t ms)
{
    return xEventGroupWaitBits(s_ev, want, pdTRUE, pdFALSE,
                               ms == portMAX_DELAY ? portMAX_DELAY : pdMS_TO_TICKS(ms)) & want;
}

static void forget_events(uint32_t which)
{
    xEventGroupClearBits(s_ev, which);
}

/* ---- the login's progress ------------------------------------------------------------------------------------- */

/* The SDK's WPA2-Enterprise code (components/wpa_supplicant, esp_wpa2.c) tells the driver how a login goes through
 * esp_wifi_set_wpa2_ent_state_internal; the link (main/CMakeLists.txt, --wrap) brings each report here first.  The
 * driver hangs up a login not finished 30 s after the module reached the access point (libnet80211's
 * cnx_sta_associated arms that timer just before the login begins): when the login begins, the timer is stopped, as
 * the SDK's own WPS does for its long exchange (esp_wps.c), and try_network's LOGIN_MS is the limit.  A login refused
 * (EAP-Failure: the password, the certificate, a Duo request denied or not approved in time) is told to try_network
 * at once, the access point being slow to say goodbye, or silent. */
#define EAP_UNDER_WAY 1                         /* the SDK's wpa2_ent_eap_state_t */
#define EAP_REFUSED   3
esp_err_t __real_esp_wifi_set_wpa2_ent_state_internal(int state);
esp_err_t __wrap_esp_wifi_set_wpa2_ent_state_internal(int state);
int esp_wifi_disarm_sta_connection_timer_internal(void);

esp_err_t __wrap_esp_wifi_set_wpa2_ent_state_internal(int state)
{
    esp_err_t r = __real_esp_wifi_set_wpa2_ent_state_internal(state);
    if (state == EAP_UNDER_WAY) {
        esp_wifi_disarm_sta_connection_timer_internal();
    } else if (state == EAP_REFUSED && s_ev != NULL) {
        notify(EV_NO);
    }
    return r;
}

static void wifi_task(void *arg);

static void start_task(void)
{
    static int refused;
    if (xTaskCreate(wifi_task, "wifi", 2560, NULL, 4, NULL) == pdPASS) {
        refused = 0;
    } else if (++refused >= 60) {
        ESP_LOGE("hft", "Wi-Fi: no memory to join again for a minute: restarting");
        esp_restart();
    } else {
        xTimerStart(s_again, 0);        /* no memory just now (a fetch under way): in a second */
    }
}

static void again_cb(TimerHandle_t t)
{
    (void)t;
    start_task();
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT) {
        switch (id) {
        case WIFI_EVENT_STA_START:
            tcpip_adapter_set_hostname(TCPIP_ADAPTER_IF_STA, g_host);
            break;
        case WIFI_EVENT_STA_DISCONNECTED: {
            g_wifi_reason = ((const wifi_event_sta_disconnected_t *)data)->reason;
            portENTER_CRITICAL();
            bool idle = s_idle;
            s_idle = false;
            s_lost = true;
            portEXIT_CRITICAL();
            notify(EV_DOWN);
            if (idle) {
                g_wifi = WIFI_JOINING;
                ESP_LOGW("hft", "Wi-Fi: lost \"%s\": reason %u, %s; joining again", g_ssid, g_wifi_reason,
                         wifi_reason_text(g_wifi_reason, s_ent));
                start_task();
            }
            break;
        }
        case WIFI_EVENT_AP_STACONNECTED:
            g_ap_clients++;
            break;
        case WIFI_EVENT_AP_STADISCONNECTED:
            if (g_ap_clients > 0) {
                g_ap_clients--;
            }
            s_ap_left = ms_now();
            break;
        default:
            break;
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        notify(EV_UP);
    }
}

const char *wifi_reason_text(uint8_t r, bool login)
{
    switch (r) {
    case WIFI_REASON_NO_AP_FOUND:            return "not in range (the module has 2.4 GHz only)";
    case WIFI_REASON_802_1X_AUTH_FAILED:     return "the login was refused: the login or the password, or the server's "
                                                    "certificate, or a Duo request denied or not approved in time";
    case WIFI_REASON_AUTH_FAIL:              return login ? "the login was refused" : "the password was refused";
    case WIFI_REASON_AUTH_EXPIRE:
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_HANDSHAKE_TIMEOUT:      return login ? "the login failed: the login or the password, or the server's "
                                                            "certificate, or a Duo request not approved in time"
                                                          : "the handshake failed: a wrong password?";
    case WIFI_REASON_ASSOC_FAIL:             return "the network did not let the module in";
    case WIFI_REASON_BEACON_TIMEOUT:         return "the network was lost (too far?)";
    case 0:                                  return login ? "no answer in 90 s" : "no answer in 30 s";
    default:                                 return "refused or lost";
    }
}

static bool refused(uint8_t r)
{
    return r == WIFI_REASON_AUTH_FAIL || r == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
           r == WIFI_REASON_HANDSHAKE_TIMEOUT || r == WIFI_REASON_802_1X_AUTH_FAILED || r == WIFI_REASON_AUTH_EXPIRE;
}

/* ---- the settings' networks ------------------------------------------------------------------------------------ */

static const esp_partition_t *settings_partition(void)
{
    return esp_partition_find_first((esp_partition_type_t)0x40, (esp_partition_subtype_t)0x00, "hftcfg");
}

/* The partition's bytes into buf (HFT_CONFIG_SIZE); false if it cannot be read. */
static bool read_settings(char *buf)
{
    const esp_partition_t *p = settings_partition();
    return p != NULL && esp_partition_read(p, 0, buf, HFT_CONFIG_SIZE) == ESP_OK;
}

/* The saved networks, from the flash (to wipe and free); NULL if there are none (*why says so) or no memory. */
static struct hft_nets *read_nets(const char **why)
{
    char *buf = malloc(HFT_CONFIG_SIZE);
    struct hft_nets *nets = malloc(sizeof *nets);
    *why = "no memory";
    if (buf != NULL && nets != NULL) {
        if (!read_settings(buf)) {
            *why = "the settings partition cannot be read";
        } else if (hft_nets_parse(buf, HFT_CONFIG_SIZE, nets, why) == 0) {
            memset(buf, 0, HFT_CONFIG_SIZE);
            free(buf);
            return nets;
        }
    }
    if (buf != NULL) {
        memset(buf, 0, HFT_CONFIG_SIZE);
        free(buf);
    }
    if (nets != NULL) {
        memset(nets, 0, sizeof *nets);
        free(nets);
    }
    return NULL;
}

static void drop_nets(struct hft_nets *nets)
{
    if (nets != NULL) {
        memset(nets, 0, sizeof *nets);
        free(nets);
    }
}

void wifi_setup_password(char out[64])
{
    const char *why;
    struct hft_nets *nets = read_nets(&why);
    if (nets != NULL && nets->setup_psk[0]) {
        strcpy(out, nets->setup_psk);
    } else {
        uint8_t mac[6];
        esp_wifi_get_mac(ESP_IF_WIFI_STA, mac);
        snprintf(out, 64, "c5g-%02x%02x%02x", mac[3], mac[4], mac[5]);
    }
    drop_nets(nets);
}

int wifi_saved(char names[][33], uint8_t login[])
{
    const char *why;
    struct hft_nets *nets = read_nets(&why);
    int n = nets != NULL ? nets->n : 0;
    for (int i = 0; i < n; i++) {
        strcpy(names[i], nets->net[i].ssid);
        login[i] = nets->net[i].user[0] != '\0';
    }
    drop_nets(nets);
    return n;
}

/* The new settings text (len bytes of out, HFT_CONFIG_SIZE of room) into the partition, read back into check to be
 * sure; false with *why if that failed. */
static bool write_settings(const esp_partition_t *p, char *out, size_t len, char *check, const char **why)
{
    memset(out + len, 0xFF, HFT_CONFIG_SIZE - len);
    if (esp_partition_erase_range(p, 0, HFT_CONFIG_SIZE) != ESP_OK ||
        esp_partition_write(p, 0, out, HFT_CONFIG_SIZE) != ESP_OK ||
        esp_partition_read(p, 0, check, HFT_CONFIG_SIZE) != ESP_OK || memcmp(check, out, HFT_CONFIG_SIZE) != 0) {
        *why = "writing the flash failed";
        ESP_LOGE(TAG, "settings: writing the flash failed");
        return false;
    }
    return true;
}

int wifi_save(const struct hft_net *net, const char *forget, const char **why)
{
    const esp_partition_t *p = settings_partition();
    char *old = malloc(HFT_CONFIG_SIZE), *out = malloc(HFT_CONFIG_SIZE);
    struct hft_nets *nets = malloc(sizeof *nets);
    int ret = -1;
    *why = "no memory just now";
    if (p == NULL || old == NULL || out == NULL || nets == NULL) {
        goto done;
    }
    if (net != NULL && hft_net_check(net, why) != 0) {
        goto done;
    }
    if (!read_settings(old)) {
        *why = "the settings partition cannot be read";
        goto done;
    }
    const char *w;
    if (hft_nets_parse(old, HFT_CONFIG_SIZE, nets, &w) != 0) {
        memset(nets, 0, sizeof *nets);          /* none saved yet (or none readable): this one alone */
    }
    if (forget != NULL && hft_nets_forget(nets, forget) != 0) {
        *why = "that network is not saved";
        goto done;
    }
    if (net != NULL) {
        hft_nets_put(nets, net);
    }
    size_t len = hft_config_with_nets(old, HFT_CONFIG_SIZE, nets, out, HFT_CONFIG_SIZE);
    if (len == 0) {
        *why = "the settings would not fit in their 4 KB";
        goto done;
    }
    if (!write_settings(p, out, len, old, why)) {
        goto done;
    }
    ESP_LOGI(TAG, "settings: %s \"%s\"; %d network%s saved", net != NULL ? "saved" : "forgot",
             net != NULL ? net->ssid : forget, nets->n, nets->n == 1 ? "" : "s");
    *why = "";
    ret = 0;
done:
    if (old != NULL) {
        memset(old, 0, HFT_CONFIG_SIZE);
        free(old);
    }
    if (out != NULL) {
        memset(out, 0, HFT_CONFIG_SIZE);
        free(out);
    }
    drop_nets(nets);
    return ret;
}

void wifi_rejoin(void)
{
    notify(EV_REJOIN);
}

/* ---- the Alpaca keys: saved here from the setup page; the setup network kept open while Alpaca refuses them ------ */

int wifi_save_keys(const char *key, const char *secret, const char **why)
{
    const esp_partition_t *p = settings_partition();
    char *old = malloc(HFT_CONFIG_SIZE), *out = malloc(HFT_CONFIG_SIZE);
    int ret = -1;
    *why = "no memory just now";
    if (p == NULL || old == NULL || out == NULL) {
        goto done;
    }
    if (hft_keys_check(key, secret, why) != 0) {
        goto done;
    }
    if (!read_settings(old)) {
        *why = "the settings partition cannot be read";
        goto done;
    }
    size_t len = hft_config_with_keys(old, HFT_CONFIG_SIZE, key, secret, out, HFT_CONFIG_SIZE);
    if (len == 0) {
        *why = "the settings would not fit in their 4 KB";
        goto done;
    }
    if (!write_settings(p, out, len, old, why)) {
        goto done;
    }
    ESP_LOGI(TAG, "settings: new Alpaca keys saved");
    *why = "";
    ret = 0;
done:
    if (old != NULL) {
        memset(old, 0, HFT_CONFIG_SIZE);
        free(old);
    }
    if (out != NULL) {
        memset(out, 0, HFT_CONFIG_SIZE);
        free(out);
    }
    return ret;
}

int wifi_keys_hint(char out[16])
{
    char *buf = malloc(HFT_CONFIG_SIZE);
    struct hft_config *cfg = malloc(sizeof *cfg);
    const char *why;
    int r = -1;
    out[0] = '\0';
    if (buf != NULL && cfg != NULL && read_settings(buf) && hft_config_parse(buf, HFT_CONFIG_SIZE, cfg, &why) == 0) {
        hft_key_hint(cfg->apca_key, out);
        r = out[0] != '\0';
    }
    if (buf != NULL) {
        memset(buf, 0, HFT_CONFIG_SIZE);
        free(buf);
    }
    if (cfg != NULL) {
        memset(cfg, 0, sizeof *cfg);
        free(cfg);
    }
    return r;
}

/* The fetcher's: Alpaca refused the keys.  Joined, the task (ended) is started again to leave the network for the
 * setup network; joining, it goes there once joined (wifi_task).  Whichever sees s_idle first takes it. */
void wifi_keys_refused(void)
{
    s_keys = true;
    portENTER_CRITICAL();
    bool idle = s_idle;
    s_idle = false;
    portEXIT_CRITICAL();
    if (idle) {
        ESP_LOGW("hft", "Wi-Fi: Alpaca refused the keys: leaving \"%s\" for the setup network", g_ssid);
        start_task();
    }
}

bool wifi_keys_wanted(void)
{
    return s_keys;
}

static void restart_cb(TimerHandle_t t)
{
    (void)t;
    esp_restart();
}

void wifi_restart_soon(void)
{
    static TimerHandle_t t;
    if (t == NULL) {
        t = xTimerCreate("restart", pdMS_TO_TICKS(3000), pdFALSE, NULL, restart_cb);
    }
    if (t == NULL || xTimerStart(t, 0) != pdPASS) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        esp_restart();
    }
}

/* ---- looking, and joining ------------------------------------------------------------------------------------- */

/* The networks in range into g_seen, the strongest of each name, strongest first.  Whoever is on the setup network
 * loses it for the 2 s or so this takes. */
static void scan(void)
{
    wifi_scan_config_t sc;
    memset(&sc, 0, sizeof sc);
    if (esp_wifi_scan_start(&sc, true) != ESP_OK) {
        return;
    }
    uint16_t n = 0;
    esp_wifi_scan_get_ap_num(&n);
    if (n > 24) {
        n = 24;
    }
    wifi_ap_record_t one, *r = n > 1 ? calloc(n, sizeof *r) : NULL;
    if (r == NULL) {
        r = &one;
        n = n ? 1 : 0;
    }
    esp_wifi_scan_get_ap_records(&n, r);        /* also frees the driver's list */
    struct wifi_seen s[WIFI_SEEN_MAX];
    int k = 0;
    for (int i = 0; i < n; i++) {
        const char *name = (const char *)r[i].ssid;
        if (name[0] == '\0') {
            continue;                           /* a hidden network */
        }
        int j = 0;
        while (j < k && strcmp(s[j].ssid, name) != 0) {
            j++;
        }
        if (j == k) {
            if (k == WIFI_SEEN_MAX) {
                continue;
            }
            snprintf(s[k].ssid, sizeof s[k].ssid, "%s", name);
            s[k].rssi = r[i].rssi;
            s[k].login = r[i].authmode == WIFI_AUTH_WPA2_ENTERPRISE;
            s[k].open = r[i].authmode == WIFI_AUTH_OPEN;
            k++;
        } else if (r[i].rssi > s[j].rssi) {
            s[j].rssi = r[i].rssi;
        }
    }
    if (r != &one) {
        free(r);
    }
    for (int i = 1; i < k; i++) {               /* strongest first */
        struct wifi_seen t = s[i];
        int j = i;
        for (; j > 0 && s[j - 1].rssi < t.rssi; j--) {
            s[j] = s[j - 1];
        }
        s[j] = t;
    }
    memcpy(g_seen, s, sizeof s);
    g_nseen = k;
}

static bool seen(const char *ssid)
{
    for (int i = 0; i < g_nseen; i++) {
        if (strcmp(g_seen[i].ssid, ssid) == 0) {
            return true;
        }
    }
    return false;
}

/* The driver set up for saved network i; false if it is not there. */
static bool configure(int i)
{
    const char *why;
    struct hft_nets *nets = read_nets(&why);
    if (nets == NULL || i >= nets->n) {
        drop_nets(nets);
        return false;
    }
    const struct hft_net *w = &nets->net[i];
    wifi_config_t c;
    memset(&c, 0, sizeof c);
    memcpy(c.sta.ssid, w->ssid, strlen(w->ssid));
    strcpy(g_ssid, w->ssid);
    if (w->user[0]) {
        const char *id = w->anon[0] ? w->anon : w->user;
        c.sta.pmf_cfg.capable = true;
        esp_wifi_set_config(ESP_IF_WIFI_STA, &c);
        esp_wifi_sta_wpa2_ent_set_identity((const unsigned char *)id, (int)strlen(id));
        esp_wifi_sta_wpa2_ent_set_username((const unsigned char *)w->user, (int)strlen(w->user));
        esp_wifi_sta_wpa2_ent_set_password((const unsigned char *)w->psk, (int)strlen(w->psk));
        if (w->nocheck) {
            esp_wifi_sta_wpa2_ent_clear_ca_cert();
        } else {
            esp_wifi_sta_wpa2_ent_set_ca_cert((const unsigned char *)EAP_ROOTS_PEM, (int)sizeof EAP_ROOTS_PEM);
        }
        esp_wifi_sta_wpa2_ent_set_disable_time_check(true);     /* no clock before the network: dates unknown */
        if (!s_ent) {
            esp_wifi_sta_wpa2_ent_enable();
            s_ent = true;
        }
    } else {
        if (s_ent) {
            esp_wifi_sta_wpa2_ent_disable();
            esp_wifi_sta_wpa2_ent_clear_password();
            s_ent = false;
        }
        memcpy(c.sta.password, w->psk, strlen(w->psk));
        c.sta.threshold.authmode = w->psk[0] ? WIFI_AUTH_WPA_PSK : WIFI_AUTH_OPEN;
        esp_wifi_set_config(ESP_IF_WIFI_STA, &c);
    }
    memset(&c, 0, sizeof c);
    drop_nets(nets);
    return true;
}

/* the network's last failure, for the setup page: in its own entry, else the oldest one's */
static void note_failure(uint8_t reason)
{
    int k = 0;
    for (int i = 0; i < WIFI_FAILS; i++) {
        if (strcmp(g_fails[i].ssid, g_ssid) == 0) {
            k = i;
            break;
        }
        if (g_fails[i].at_ms == 0 || (int32_t)(g_fails[i].at_ms - g_fails[k].at_ms) < 0) {
            k = i;
        }
    }
    snprintf(g_fails[k].ssid, sizeof g_fails[k].ssid, "%s", g_ssid);
    g_fails[k].reason = reason;
    g_fails[k].login = s_ent;
    g_fails[k].at_ms = ms_now() | 1;            /* never 0: 0 is an empty entry */
}

/* One try at saved network i: 0 if it failed; 1 if it was joined and the task may end (the event handler starts it
 * again when the network is lost); 2 if it was joined and lost at once; 3 if the login server refused its login. */
static int try_network(int i)
{
    if (!configure(i)) {
        return 0;
    }
    if (g_wifi != WIFI_REFUSED) {
        g_wifi = WIFI_JOINING;
    }
    portENTER_CRITICAL();
    s_lost = false;
    portEXIT_CRITICAL();
    forget_events(EV_UP | EV_DOWN | EV_NO);
    g_wifi_reason = 0;
    esp_wifi_connect();
    uint32_t ev = wait_events(EV_UP | EV_DOWN | EV_NO, s_ent ? LOGIN_MS : ATTEMPT_MS);
    bool said_no = (ev & EV_NO) != 0;
    if (ev == EV_NO) {                                  /* refused, and still on the access point */
        ev = wait_events(EV_UP | EV_DOWN, REFUSED_MS);  /* its goodbye, with its reason */
        if (ev == 0) {
            esp_wifi_disconnect();
            wait_events(EV_DOWN, 3000);
            g_wifi_reason = WIFI_REASON_802_1X_AUTH_FAILED;
            ev = EV_DOWN;
        }
    }
    if (!(ev & EV_UP)) {
        if (!(ev & EV_DOWN)) {                          /* no answer: stop trying */
            esp_wifi_disconnect();
            wait_events(EV_DOWN, 3000);
            g_wifi_reason = 0;
        }
        uint8_t r = g_wifi_reason;
        ESP_LOGW(TAG, "not joined \"%s\": reason %u, %s", g_ssid, r, wifi_reason_text(r, s_ent));
        note_failure(r);
        if (refused(r)) {
            g_wifi = WIFI_REFUSED;
        }
        return said_no && refused(r) ? 3 : 0;
    }
    tcpip_adapter_ip_info_t ip;
    tcpip_adapter_get_ip_info(TCPIP_ADAPTER_IF_STA, &ip);
    g_wifi = WIFI_UP;
    if (g_fetching) {
        ESP_LOGI("hft", "Wi-Fi: on \"%s\" as %s; the status page is http://%s/", g_ssid, ip4addr_ntoa(&ip.ip),
                 ip4addr_ntoa(&ip.ip));
    } else {
        ESP_LOGI("hft", "Wi-Fi: on \"%s\" as %s; the link is tcp:%s.local:%u (or tcp:%s:%u)", g_ssid,
                 ip4addr_ntoa(&ip.ip), g_host, g_port, ip4addr_ntoa(&ip.ip), g_port);
    }
    portENTER_CRITICAL();                               /* either this sees the loss, or the loss sees s_idle */
    bool lost = s_lost;
    s_idle = !lost;
    portEXIT_CRITICAL();
    return lost ? 2 : 1;
}

/* The saved networks tried until one is joined (true: the task ends), or none has been for JOIN_MS. */
static bool join_phase(void)
{
    uint32_t start = ms_now();
    uint32_t said_no = 0;                               /* saved networks whose login was refused: not again now */
    for (;;) {
        const char *why;
        struct hft_nets *nets = read_nets(&why);
        if (nets == NULL) {
            ESP_LOGW(TAG, "%s: opening the setup network", why);
            g_wifi = WIFI_NO_CONFIG;
            return false;
        }
        scan();
        int order[HFT_NETS], n = 0;
        for (int i = 0; i < nets->n; i++) {             /* those in range first, in the settings' order */
            if (seen(nets->net[i].ssid)) {
                order[n++] = i;
            }
        }
        for (int i = 0; i < nets->n; i++) {
            if (!seen(nets->net[i].ssid)) {
                order[n++] = i;
            }
        }
        drop_nets(nets);
        int tried = 0;
        for (int k = 0; k < n; k++) {
            if (said_no & (1u << order[k])) {
                continue;
            }
            for (int t = 0; t < 2; t++) {
                tried++;
                int r = try_network(order[k]);
                if (r == 1) {
                    return true;
                }
                if (r == 2) {
                    start = ms_now();                   /* joined, then lost at once: from the start again */
                    goto again;
                }
                if (r == 3) {
                    said_no |= 1u << order[k];
                    break;
                }
            }
        }
        if (tried == 0 || (int32_t)(ms_now() - start) >= JOIN_MS) {
            return false;
        }
    again:;
    }
}

/* ---- the setup network ---------------------------------------------------------------------------------------- */

/* Every name looked up on the setup network is the module: a Mac or phone joining it then finds its "is there a
 * login page?" address leading here, and shows the setup page by itself. */
static void dns_task(void *arg)
{
    (void)arg;
    /* any address: nothing else comes in while the setup network is open (the station joins nothing then) */
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(53), .sin_addr.s_addr = htonl(INADDR_ANY)};
    struct timeval tv = {.tv_sec = 1, .tv_usec = 0};
    int s = -1;
    for (int tries = 0; s < 0 && tries < 5 && s_dns_run; tries++) {
        s = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (s >= 0 && bind(s, (struct sockaddr *)&a, sizeof a) != 0) {
            close(s);
            s = -1;
        }
        if (s < 0) {
            vTaskDelay(pdMS_TO_TICKS(500));
        }
    }
    if (s < 0) {
        ESP_LOGE(TAG, "the setup network's names: cannot listen on port 53 (open http://%s/ by hand)", SETUP_IP);
        vTaskDelete(NULL);
    }
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    const uint8_t ip[4] = {192, 168, 4, 1};
    uint8_t *b = malloc(512);
    while (b != NULL && s_dns_run) {
        struct sockaddr_in from;
        socklen_t fl = sizeof from;
        int n = recvfrom(s, b, 512, 0, (struct sockaddr *)&from, &fl);
        if (n <= 0) {
            continue;
        }
        size_t len = portal_dns_answer(b, (size_t)n, 512, ip);
        if (len > 0) {
            sendto(s, b, len, 0, (struct sockaddr *)&from, fl);
        }
    }
    free(b);
    close(s);
    vTaskDelete(NULL);
}

static void open_setup(void)
{
    wifi_config_t c;
    memset(&c, 0, sizeof c);
    char pw[64];
    wifi_setup_password(pw);
    strcpy((char *)c.ap.ssid, SETUP_SSID);
    c.ap.ssid_len = (uint8_t)strlen(SETUP_SSID);
    strcpy((char *)c.ap.password, pw);
    c.ap.channel = SETUP_CHANNEL;
    c.ap.authmode = WIFI_AUTH_WPA2_PSK;
    c.ap.max_connection = 2;
    c.ap.beacon_interval = 100;
    esp_wifi_disconnect();
    esp_wifi_stop();                    /* so that the network starts with its own name and password at once */
    esp_wifi_set_mode(WIFI_MODE_APSTA);
    esp_wifi_set_config(ESP_IF_WIFI_AP, &c);
    esp_wifi_start();
    memset(&c, 0, sizeof c);
    memset(pw, 0, sizeof pw);
    s_ap = true;
    g_ap_clients = 0;
    s_ap_left = ms_now();
    forget_events(EV_REJOIN);           /* only a network saved from now on closes it */
    s_dns_run = true;
    xTaskCreate(dns_task, "dns", 1536, NULL, 3, NULL);
    g_wifi = WIFI_SETUP;
    ESP_LOGW("hft", "Wi-Fi: %s: the setup network \"%s\" is open; on it, http://%s/",
             s_keys ? "new Alpaca keys wanted" : "no saved network joined", SETUP_SSID, SETUP_IP);
}

static void close_setup(void)
{
    s_dns_run = false;                  /* the DNS task ends within a second */
    esp_wifi_set_mode(WIFI_MODE_STA);
    s_ap = false;
    g_ap_clients = 0;
    g_wifi = WIFI_JOINING;
    ESP_LOGI("hft", "Wi-Fi: the setup network closed; joining");
}

/* The setup network open until a network is saved on it, or nobody is on it and a saved network is in range; while
 * the keys are wanted, until they are saved (which restarts the module), or a restart. */
static void setup_phase(void)
{
    open_setup();
    uint32_t opened = ms_now(), looked = ms_now();
    for (;;) {
        if ((wait_events(EV_REJOIN, 1000) & EV_REJOIN) && !s_keys) {
            vTaskDelay(pdMS_TO_TICKS(3000));    /* the page's answer on its way first */
            close_setup();
            return;
        }
        bool nobody = g_ap_clients == 0 && ms_now() - s_ap_left >= LOOK_MS;
        if (nobody && !s_keys && ms_now() - looked >= LOOK_MS) {
            looked = ms_now();
            const char *why;
            struct hft_nets *nets = read_nets(&why);
            bool any = false;
            if (nets != NULL) {
                scan();
                for (int i = 0; i < nets->n; i++) {
                    any |= seen(nets->net[i].ssid);
                }
            }
            drop_nets(nets);
            if (any) {
                close_setup();
                return;
            }
        }
        if (nobody && ms_now() - opened >= SETUP_MAX_MS) {
            ESP_LOGW("hft", "Wi-Fi: the setup network open %u min with nobody on it: restarting",
                     (unsigned)(SETUP_MAX_MS / 60000));
            vTaskDelay(pdMS_TO_TICKS(500));
            esp_restart();
        }
    }
}

bool wifi_setup_open(void)
{
    return s_ap;
}

bool wifi_on_setup(int sock)
{
    struct sockaddr_in a;
    socklen_t l = sizeof a;
    return s_ap && getsockname(sock, (struct sockaddr *)&a, &l) == 0 && a.sin_addr.s_addr == inet_addr(SETUP_IP);
}

static void wifi_task(void *arg)
{
    (void)arg;
    for (;;) {
        if (!s_keys && join_phase()) {
            if (!s_keys) {
                vTaskDelete(NULL);              /* joined: started again by the disconnect (on_event) */
            }
            portENTER_CRITICAL();               /* joined as the keys were refused: on to the setup network, unless */
            bool mine = s_idle;                 /* wifi_keys_refused or a disconnect took it (and started a task) */
            s_idle = false;
            portEXIT_CRITICAL();
            if (!mine) {
                vTaskDelete(NULL);
            }
        }
        setup_phase();
    }
}

void wifi_start(void)
{
    esp_err_t e = nvs_flash_init();      /* the Wi-Fi driver keeps its RF calibration there */
    if (e != ESP_OK) {                    /* full, left by another firmware, or damaged: start it afresh */
        ESP_LOGW(TAG, "nvs: error %d, erased", (int)e);
        nvs_flash_erase();
        nvs_flash_init();
    }
    tcpip_adapter_init();
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    wifi_init_config_t wc = WIFI_INIT_CONFIG_DEFAULT();
    s_ev = xEventGroupCreate();
    s_again = xTimerCreate("wifi-again", pdMS_TO_TICKS(1000), pdFALSE, NULL, again_cb);
    ESP_ERROR_CHECK(esp_wifi_init(&wc));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));    /* the settings partition is the only copy */
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &on_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &on_event, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    /* No modem sleep: asleep, the module hears the network only at beacons, every 100 ms or so,
     * and every round trip to the board would take that long. */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    start_task();
}
