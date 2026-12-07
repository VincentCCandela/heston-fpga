/* main/wifi.c and main/status.c on the PC, for esp01s/test/test_wifi.py: the module's joining of its saved networks,
 * its setup network and the setup page, against a pretend Wi-Fi driver and a pretend world of networks
 * (stub_wifi/sdk_stub.h), with the settings partition in RAM and FreeRTOS's tasks as threads.  The timings are
 * shortened (JOIN_MS and the rest below); the setup network's address is 127.0.0.1, so that a request to 127.0.0.1
 * comes "from the setup network" while it is open and one to 127.0.0.2 from the joined network.
 *
 *     test_wifi SETTINGS_FILE PORT      then commands on stdin, one a line (see command() below)
 */
#define JOIN_MS      3000
#define ATTEMPT_MS   2000
#define LOGIN_MS     5000
#define REFUSED_MS   300
#define LOOK_MS      2000
#define SETUP_MAX_MS 15000
#define SETUP_IP     "127.0.0.1"

#include <errno.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "../main/wifi.c"
#include "../main/status.c"

/* ---- what main.c and the other files would give ---- */
char g_host[32] = "hft-c5g";
uint16_t g_port = 8266;
bool g_fetching = true;
struct relay_state g_relay;
volatile struct link_counters g_link;
bool relay_busy(void) { return false; }
void logring_span(uint32_t *from, uint32_t *to) { *from = *to = 0; }
size_t logring_read(uint32_t from, char *dst, size_t cap) { (void)from; (void)dst; (void)cap; return 0; }
void fetch_status(char *b, size_t cap, int *n) { *n += snprintf(b + *n, cap - (size_t)*n, "fetcher   (the test's)\n"); }
static int fetch_asked;
void fetch_now(void) { fetch_asked++; }
struct fetch_state g_fetch;

static struct timespec t_start;
uint32_t ms_now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint32_t)((t.tv_sec - t_start.tv_sec) * 1000 + (t.tv_nsec - t_start.tv_nsec) / 1000000);
}

static pthread_mutex_t log_mu = PTHREAD_MUTEX_INITIALIZER;
void test_log(char level, const char *tag, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    pthread_mutex_lock(&log_mu);
    fprintf(stderr, "%6u %c %s: ", ms_now(), level, tag);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    pthread_mutex_unlock(&log_mu);
    va_end(ap);
}

/* ---- FreeRTOS: tasks as threads, a task's notification as a mutex and a condition ---- */
struct task {
    pthread_mutex_t mu;
    pthread_cond_t cv;
    uint32_t value;
    int pending;
    void (*fn)(void *);
    void *arg;
    int is_wifi;
};
static __thread struct task *self;
static volatile int wifi_tasks;         /* the joining task alive: 0 while joined */
static volatile int fail_creates;       /* task creations to refuse (no memory) */
static pthread_mutex_t count_mu = PTHREAD_MUTEX_INITIALIZER;

static void task_ends(void)
{
    if (self != NULL && self->is_wifi) {
        pthread_mutex_lock(&count_mu);
        wifi_tasks--;
        pthread_mutex_unlock(&count_mu);
    }
}

static void *task_main(void *p)
{
    self = p;
    self->fn(self->arg);
    task_ends();
    return NULL;
}

BaseType_t xTaskCreate(void (*fn)(void *), const char *name, uint32_t stack, void *arg, UBaseType_t prio,
                       TaskHandle_t *out)
{
    (void)stack; (void)prio;
    pthread_mutex_lock(&count_mu);
    if (fail_creates > 0) {
        fail_creates--;
        pthread_mutex_unlock(&count_mu);
        test_log('W', "test", "xTaskCreate(%s) refused: no memory", name);
        return pdFAIL;
    }
    pthread_mutex_unlock(&count_mu);
    struct task *t = calloc(1, sizeof *t);
    t->is_wifi = strcmp(name, "wifi") == 0;
    if (t->is_wifi) {
        pthread_mutex_lock(&count_mu);
        wifi_tasks++;
        pthread_mutex_unlock(&count_mu);
    }
    pthread_mutex_init(&t->mu, NULL);
    pthread_cond_init(&t->cv, NULL);
    t->fn = fn;
    t->arg = arg;
    if (out != NULL) {
        *out = t;
    }
    pthread_t th;
    pthread_create(&th, NULL, task_main, t);
    pthread_detach(th);
    return pdPASS;
}

void vTaskDelete(TaskHandle_t t)
{
    if (t == NULL) {
        task_ends();
        pthread_exit(NULL);
    }
}
void vTaskDelay(TickType_t ticks) { usleep((useconds_t)ticks * 1000); }
TickType_t xTaskGetTickCount(void) { return ms_now(); }
TaskHandle_t xTaskGetCurrentTaskHandle(void) { return self; }
UBaseType_t uxTaskGetStackHighWaterMark(TaskHandle_t t) { (void)t; return 1000; }

BaseType_t xTaskNotify(TaskHandle_t h, uint32_t value, eNotifyAction action)
{
    struct task *t = h;
    (void)action;
    pthread_mutex_lock(&t->mu);
    t->value |= value;
    t->pending = 1;
    pthread_cond_signal(&t->cv);
    pthread_mutex_unlock(&t->mu);
    return pdPASS;
}

BaseType_t xTaskNotifyWait(uint32_t clear_on_entry, uint32_t clear_on_exit, uint32_t *value, TickType_t ticks)
{
    struct task *t = self;
    struct timespec dl;
    clock_gettime(CLOCK_REALTIME, &dl);
    dl.tv_sec += ticks / 1000;
    dl.tv_nsec += (long)(ticks % 1000) * 1000000;
    if (dl.tv_nsec >= 1000000000) {
        dl.tv_sec++;
        dl.tv_nsec -= 1000000000;
    }
    pthread_mutex_lock(&t->mu);
    t->value &= ~clear_on_entry;
    while (!t->pending) {
        if (ticks == portMAX_DELAY) {
            pthread_cond_wait(&t->cv, &t->mu);
        } else if (pthread_cond_timedwait(&t->cv, &t->mu, &dl) == ETIMEDOUT) {
            break;
        }
    }
    int got = t->pending;
    if (value != NULL) {
        *value = t->value;
    }
    if (got) {
        t->value &= ~clear_on_exit;
        t->pending = 0;
    }
    pthread_mutex_unlock(&t->mu);
    return got ? pdTRUE : pdFALSE;
}

/* event groups and timers */
struct egroup { pthread_mutex_t mu; pthread_cond_t cv; EventBits_t bits; };
EventGroupHandle_t xEventGroupCreate(void)
{
    struct egroup *g = calloc(1, sizeof *g);
    pthread_mutex_init(&g->mu, NULL);
    pthread_cond_init(&g->cv, NULL);
    return g;
}
EventBits_t xEventGroupSetBits(EventGroupHandle_t h, EventBits_t bits)
{
    struct egroup *g = h;
    pthread_mutex_lock(&g->mu);
    g->bits |= bits;
    EventBits_t r = g->bits;
    pthread_cond_broadcast(&g->cv);
    pthread_mutex_unlock(&g->mu);
    return r;
}
EventBits_t xEventGroupClearBits(EventGroupHandle_t h, EventBits_t bits)
{
    struct egroup *g = h;
    pthread_mutex_lock(&g->mu);
    EventBits_t r = g->bits;
    g->bits &= ~bits;
    pthread_mutex_unlock(&g->mu);
    return r;
}
EventBits_t xEventGroupGetBits(EventGroupHandle_t h)
{
    struct egroup *g = h;
    pthread_mutex_lock(&g->mu);
    EventBits_t r = g->bits;
    pthread_mutex_unlock(&g->mu);
    return r;
}
EventBits_t xEventGroupWaitBits(EventGroupHandle_t h, EventBits_t want, BaseType_t clear, BaseType_t all,
                                TickType_t ticks)
{
    struct egroup *g = h;
    struct timespec dl;
    clock_gettime(CLOCK_REALTIME, &dl);
    dl.tv_sec += ticks / 1000;
    dl.tv_nsec += (long)(ticks % 1000) * 1000000;
    if (dl.tv_nsec >= 1000000000) {
        dl.tv_sec++;
        dl.tv_nsec -= 1000000000;
    }
    pthread_mutex_lock(&g->mu);
    for (;;) {
        bool met = all ? (g->bits & want) == want : (g->bits & want) != 0;
        if (met) {
            break;
        }
        if (ticks == portMAX_DELAY) {
            pthread_cond_wait(&g->cv, &g->mu);
        } else if (pthread_cond_timedwait(&g->cv, &g->mu, &dl) == ETIMEDOUT) {
            break;
        }
    }
    EventBits_t r = g->bits;
    bool met = all ? (r & want) == want : (r & want) != 0;
    if (met && clear) {
        g->bits &= ~want;
    }
    pthread_mutex_unlock(&g->mu);
    return r;
}
struct timer { TickType_t period; void (*cb)(TimerHandle_t); };
TimerHandle_t xTimerCreate(const char *name, TickType_t period, UBaseType_t reload, void *id,
                           void (*cb)(TimerHandle_t))
{
    (void)name; (void)reload; (void)id;
    struct timer *t = calloc(1, sizeof *t);
    t->period = period;
    t->cb = cb;
    return t;
}
static void *timer_main(void *p)
{
    struct timer *t = p;
    usleep((useconds_t)t->period * 1000);
    t->cb(t);
    return NULL;
}
static int timer_starts;
BaseType_t xTimerStart(TimerHandle_t h, TickType_t wait)
{
    (void)wait;
    pthread_t th;
    timer_starts++;
    pthread_create(&th, NULL, timer_main, h);
    pthread_detach(th);
    return pdPASS;
}
static pthread_mutex_t crit_mu;
void test_critical(int enter)
{
    if (enter) {
        pthread_mutex_lock(&crit_mu);
    } else {
        pthread_mutex_unlock(&crit_mu);
    }
}

/* ---- the system ---- */
static volatile int restarted;
void esp_restart(void)
{
    restarted = 1;
    test_log('W', "test", "esp_restart()");
    pthread_exit(NULL);
}
esp_reset_reason_t esp_reset_reason(void) { return ESP_RST_POWERON; }
uint32_t esp_get_free_heap_size(void) { return 40000; }
uint32_t esp_get_minimum_free_heap_size(void) { return 30000; }
size_t heap_caps_get_free_size(uint32_t caps) { (void)caps; return 30000; }
esp_err_t nvs_flash_init(void) { return ESP_OK; }
esp_err_t nvs_flash_erase(void) { return ESP_OK; }

/* ---- the settings partition: 4 KB of NOR flash in RAM (a write only clears bits) ---- */
static uint8_t part[HFT_CONFIG_SIZE];
static const esp_partition_t the_part;
static pthread_mutex_t part_mu = PTHREAD_MUTEX_INITIALIZER;
static int part_writes;

const esp_partition_t *esp_partition_find_first(esp_partition_type_t type, esp_partition_subtype_t subtype,
                                                const char *label)
{
    return type == 0x40 && subtype == 0 && strcmp(label, "hftcfg") == 0 ? &the_part : NULL;
}

esp_err_t esp_partition_read(const esp_partition_t *p, size_t off, void *dst, size_t n)
{
    if (p != &the_part || off + n > sizeof part) {
        return ESP_FAIL;
    }
    pthread_mutex_lock(&part_mu);
    memcpy(dst, part + off, n);
    pthread_mutex_unlock(&part_mu);
    return ESP_OK;
}

esp_err_t esp_partition_write(const esp_partition_t *p, size_t off, const void *src, size_t n)
{
    if (p != &the_part || off + n > sizeof part) {
        return ESP_FAIL;
    }
    pthread_mutex_lock(&part_mu);
    for (size_t i = 0; i < n; i++) {
        part[off + i] &= ((const uint8_t *)src)[i];
    }
    part_writes++;
    pthread_mutex_unlock(&part_mu);
    return ESP_OK;
}

esp_err_t esp_partition_erase_range(const esp_partition_t *p, size_t off, size_t n)
{
    if (p != &the_part || off + n > sizeof part || off % 4096 || n % 4096) {
        return ESP_FAIL;
    }
    pthread_mutex_lock(&part_mu);
    memset(part + off, 0xFF, n);
    pthread_mutex_unlock(&part_mu);
    return ESP_OK;
}

/* ---- events: one loop thread delivers them in time order, as the SDK's event task ---- */
esp_event_base_t const WIFI_EVENT = "WIFI_EVENT";
esp_event_base_t const IP_EVENT = "IP_EVENT";
static esp_event_handler_t h_wifi, h_ip;

/* an event, or (kind) the SDK's login telling the driver how it goes, or the driver's limit on a login running out */
enum { K_EVENT, K_LOGIN, K_LIMIT };
struct ev { uint32_t due; unsigned gen; int ip; int32_t id; uint8_t reason; int kind; };
static struct ev evq[64];
static int nev;
static pthread_mutex_t drv = PTHREAD_MUTEX_INITIALIZER;   /* the driver's state and the queue */
static pthread_cond_t drv_cv = PTHREAD_COND_INITIALIZER;
static unsigned gen;                    /* a connection try's number: a later try or a disconnect voids its events */
static int connected;                   /* the station has an address */
static int trying;                      /* on an access point, not yet with an address: a disconnect is an event too */

/* The driver's limit on a login: libnet80211's cnx_sta_associated arms a timer when the module reaches the access
 * point, 30 s for a WPA2-Enterprise login, and cnx_handshake_timeout hangs up when it runs out; here DRIVER_LOGIN_MS.
 * esp_wifi_disarm_sta_connection_timer_internal stops it (unless "nodisarm 1": the driver as if nobody did). */
#define DRIVER_LOGIN_MS 1500
static int limit_armed, no_disarm, disarms, hangups, eap_state;

static void push_kind(int kind, uint32_t delay, unsigned g, int ip, int32_t id, uint8_t reason)   /* drv held */
{
    if (nev < 64) {
        evq[nev++] = (struct ev){ms_now() + delay, g, ip, id, reason, kind};
        pthread_cond_signal(&drv_cv);
    }
}

static void push(uint32_t delay, unsigned g, int ip, int32_t id, uint8_t reason)   /* drv held */
{
    push_kind(K_EVENT, delay, g, ip, id, reason);
}

static void *event_loop(void *arg)
{
    (void)arg;
    pthread_mutex_lock(&drv);
    for (;;) {
        if (nev == 0) {
            pthread_cond_wait(&drv_cv, &drv);
            continue;
        }
        int k = 0;
        for (int i = 1; i < nev; i++) {
            if ((int32_t)(evq[i].due - evq[k].due) < 0) {
                k = i;
            }
        }
        int32_t wait = (int32_t)(evq[k].due - ms_now());
        if (wait > 0) {
            pthread_mutex_unlock(&drv);
            usleep((useconds_t)(wait < 20 ? wait : 20) * 1000);
            pthread_mutex_lock(&drv);
            continue;
        }
        struct ev e = evq[k];
        evq[k] = evq[--nev];
        if (e.gen != 0 && e.gen != gen) {
            continue;                   /* a try given up since */
        }
        if (e.kind == K_LOGIN) {        /* the SDK's login reporting to the driver, from its own task */
            pthread_mutex_unlock(&drv);
            __wrap_esp_wifi_set_wpa2_ent_state_internal(e.reason);
            pthread_mutex_lock(&drv);
            continue;
        }
        if (e.kind == K_LIMIT) {
            if (!limit_armed) {
                continue;               /* stopped */
            }
            limit_armed = 0;
            hangups++;
            gen++;                      /* hung up: the login server's answer comes to nothing */
            e = (struct ev){0, 0, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_HANDSHAKE_TIMEOUT, K_EVENT};
        }
        if (e.ip) {
            connected = 1;
            trying = 0;
        } else if (e.id == WIFI_EVENT_STA_DISCONNECTED) {
            connected = 0;
            trying = 0;
            limit_armed = 0;
        }
        pthread_mutex_unlock(&drv);
        if (e.ip && h_ip != NULL) {
            h_ip(NULL, IP_EVENT, IP_EVENT_STA_GOT_IP, NULL);
        } else if (!e.ip && h_wifi != NULL) {
            wifi_event_sta_disconnected_t d;
            memset(&d, 0, sizeof d);
            d.reason = e.reason;
            h_wifi(NULL, WIFI_EVENT, e.id, &d);
        }
        pthread_mutex_lock(&drv);
    }
    return NULL;
}

esp_err_t esp_event_loop_create_default(void)
{
    pthread_t th;
    pthread_create(&th, NULL, event_loop, NULL);
    pthread_detach(th);
    return ESP_OK;
}

esp_err_t esp_event_handler_register(esp_event_base_t base, int32_t id, esp_event_handler_t h, void *arg)
{
    (void)id; (void)arg;
    if (base == WIFI_EVENT) {
        h_wifi = h;
    } else {
        h_ip = h;
    }
    return ESP_OK;
}

/* ---- the pretend world of networks, and the driver ---- */
enum { W_OPEN, W_PSK, W_ENT };
enum { DUO_APPROVED, DUO_DENIED, DUO_SILENT };
struct wnet {
    char ssid[33]; int auth; char secret[97], user[65]; int in_range, rssi, certok;
    int hold_ms, duo, goodbye;          /* a login: the server's answer held hold_ms for a Duo request, which is
                                           approved, denied, or never answered; the access point's goodbye after a
                                           refusal, or none */
};
static struct wnet world[8];
static int nworld;
static wifi_mode_t mode;
static bool started;
static wifi_config_t sta_cfg, ap_cfg;
static bool ent_on, ca_set, tc_off;
static char ent_id[65], ent_user[65], ent_pass[97];
static int connects;
static const uint8_t fake_mac[6] = {0x4c, 0x11, 0xae, 0x11, 0x16, 0xd9};

static struct wnet *find(const char *ssid)
{
    for (int i = 0; i < nworld; i++) {
        if (strcmp(world[i].ssid, ssid) == 0) {
            return &world[i];
        }
    }
    return NULL;
}

esp_err_t esp_wifi_init(const wifi_init_config_t *c) { (void)c; return ESP_OK; }
esp_err_t esp_wifi_set_storage(wifi_storage_t s) { (void)s; return ESP_OK; }
esp_err_t esp_wifi_set_ps(wifi_ps_type_t t) { (void)t; return ESP_OK; }
esp_err_t esp_wifi_get_mac(wifi_interface_t i, uint8_t mac[6]) { (void)i; memcpy(mac, fake_mac, 6); return ESP_OK; }
void tcpip_adapter_init(void) {}
esp_err_t tcpip_adapter_set_hostname(tcpip_adapter_if_t i, const char *name) { (void)i; (void)name; return ESP_OK; }

esp_err_t esp_wifi_set_mode(wifi_mode_t m)
{
    pthread_mutex_lock(&drv);
    mode = m;
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}

esp_err_t esp_wifi_set_config(wifi_interface_t i, wifi_config_t *c)
{
    pthread_mutex_lock(&drv);
    esp_err_t r = ESP_OK;
    if (i == ESP_IF_WIFI_AP && mode != WIFI_MODE_AP && mode != WIFI_MODE_APSTA) {
        r = ESP_FAIL;                   /* as the SDK: no access point in this mode */
    } else if (i == ESP_IF_WIFI_AP) {
        ap_cfg = *c;
    } else {
        sta_cfg = *c;
    }
    pthread_mutex_unlock(&drv);
    return r;
}

esp_err_t esp_wifi_start(void)
{
    pthread_mutex_lock(&drv);
    started = true;
    pthread_mutex_unlock(&drv);
    if (h_wifi != NULL) {
        h_wifi(NULL, WIFI_EVENT, WIFI_EVENT_STA_START, NULL);
    }
    return ESP_OK;
}

esp_err_t esp_wifi_stop(void)
{
    pthread_mutex_lock(&drv);
    started = false;
    if (connected) {
        gen++;
        push(5, 0, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_ASSOC_LEAVE);
    }
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}

esp_err_t esp_wifi_connect(void)
{
    pthread_mutex_lock(&drv);
    unsigned g = ++gen;
    connects++;
    char ssid[33];
    memcpy(ssid, sta_cfg.sta.ssid, 32);
    ssid[32] = '\0';
    struct wnet *w = find(ssid);
    if (!started || (mode != WIFI_MODE_STA && mode != WIFI_MODE_APSTA)) {
        pthread_mutex_unlock(&drv);
        return ESP_FAIL;
    }
    trying = w != NULL && w->in_range;
    if (w == NULL || !w->in_range) {
        push(30, g, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_NO_AP_FOUND);
    } else if (w->auth == W_OPEN) {
        push(30, g, 1, 0, 0);
    } else if (w->auth == W_PSK) {
        if (strncmp((const char *)sta_cfg.sta.password, w->secret, 64) == 0) {
            push(30, g, 1, 0, 0);
        } else {
            push(60, g, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT);
        }
    } else if (!ent_on) {
        push(60, g, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_AUTH_EXPIRE);
    } else {
        /* on the access point at 20 ms: the driver's limit armed, then the login begun (the SDK's EAPOL-Start); the
           login server's answer at 80 ms, later by its hold for a Duo request */
        limit_armed = 1;
        push_kind(K_LIMIT, 20 + DRIVER_LOGIN_MS, g, 0, 0, 0);
        push_kind(K_LOGIN, 25, g, 0, 0, EAP_UNDER_WAY);
        bool good = strcmp(ent_user, w->user) == 0 && strcmp(ent_pass, w->secret) == 0 && ent_id[0] != '\0' &&
                    !(ca_set && (!w->certok || !tc_off));
        uint32_t at = 80 + (good ? (uint32_t)w->hold_ms : 0);
        if (good && w->duo == DUO_APPROVED) {
            push_kind(K_LOGIN, at, g, 0, 0, 2);         /* WPA2_ENT_EAP_STATE_SUCCESS */
            push(at + 10, g, 1, 0, 0);
        } else if (!good || w->duo == DUO_DENIED) {
            push_kind(K_LOGIN, at, g, 0, 0, EAP_REFUSED);
            if (w->goodbye) {
                push(at + 20, g, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_802_1X_AUTH_FAILED);
            }
        }
    }
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}

esp_err_t esp_wifi_disconnect(void)
{
    pthread_mutex_lock(&drv);
    gen++;
    if (connected || trying) {
        push(5, 0, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_ASSOC_LEAVE);
    }
    trying = 0;
    limit_armed = 0;
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}

static wifi_ap_record_t scanned[16];
static uint16_t nscanned;
static int scans;
esp_err_t esp_wifi_scan_start(const wifi_scan_config_t *c, bool block)
{
    (void)c; (void)block;
    pthread_mutex_lock(&drv);
    nscanned = 0;
    scans++;
    for (int i = 0; i < nworld && nscanned < 15; i++) {
        if (!world[i].in_range) {
            continue;
        }
        for (int copy = 0; copy < (world[i].auth == W_ENT ? 2 : 1); copy++) {   /* a campus has many APs */
            wifi_ap_record_t *r = &scanned[nscanned++];
            memset(r, 0, sizeof *r);
            snprintf((char *)r->ssid, sizeof r->ssid, "%s", world[i].ssid);
            r->rssi = (int8_t)(world[i].rssi - 7 * copy);
            r->authmode = world[i].auth == W_ENT ? WIFI_AUTH_WPA2_ENTERPRISE
                        : world[i].auth == W_PSK ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
        }
    }
    pthread_mutex_unlock(&drv);
    usleep(50000);
    return ESP_OK;
}

esp_err_t esp_wifi_scan_get_ap_num(uint16_t *n) { *n = nscanned; return ESP_OK; }
esp_err_t esp_wifi_scan_get_ap_records(uint16_t *n, wifi_ap_record_t *r)
{
    pthread_mutex_lock(&drv);
    if (*n > nscanned) {
        *n = nscanned;
    }
    memcpy(r, scanned, *n * sizeof *r);
    nscanned = 0;
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}

esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *r)
{
    memset(r, 0, sizeof *r);
    r->primary = 6;
    r->rssi = -50;
    return connected ? ESP_OK : ESP_FAIL;
}

esp_err_t tcpip_adapter_get_ip_info(tcpip_adapter_if_t i, tcpip_adapter_ip_info_t *info)
{
    memset(info, 0, sizeof *info);
    if (i == TCPIP_ADAPTER_IF_STA && connected) {
        info->ip.addr = inet_addr("192.168.12.194");
    }
    return ESP_OK;
}

char *ip4addr_ntoa(const ip4_addr_t *a)
{
    static __thread char s[16];
    const uint8_t *b = (const uint8_t *)&a->addr;
    snprintf(s, sizeof s, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
    return s;
}

static int ent_off_joined;              /* WPA2-Enterprise switched off while joined to such a network: the real
                                           driver would then drop the network's key updates (sta_rx_eapol) */
esp_err_t esp_wifi_sta_wpa2_ent_enable(void) { ent_on = true; return ESP_OK; }
esp_err_t esp_wifi_sta_wpa2_ent_disable(void)
{
    pthread_mutex_lock(&drv);
    char ssid[33];
    memcpy(ssid, sta_cfg.sta.ssid, 32);
    ssid[32] = '\0';
    struct wnet *w = find(ssid);
    if (connected && w != NULL && w->auth == W_ENT) {
        ent_off_joined++;
    }
    ent_on = false;
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}
esp_err_t esp_wifi_sta_wpa2_ent_set_identity(const unsigned char *s, int n)
{
    snprintf(ent_id, sizeof ent_id, "%.*s", n, (const char *)s);
    return ESP_OK;
}
esp_err_t esp_wifi_sta_wpa2_ent_set_username(const unsigned char *s, int n)
{
    snprintf(ent_user, sizeof ent_user, "%.*s", n, (const char *)s);
    return ESP_OK;
}
esp_err_t esp_wifi_sta_wpa2_ent_set_password(const unsigned char *s, int n)
{
    snprintf(ent_pass, sizeof ent_pass, "%.*s", n, (const char *)s);
    return ESP_OK;
}
void esp_wifi_sta_wpa2_ent_clear_password(void) { memset(ent_pass, 0, sizeof ent_pass); }
esp_err_t esp_wifi_sta_wpa2_ent_set_ca_cert(const unsigned char *pem, int len)
{
    ca_set = pem != NULL && len > 0 && pem[len - 1] == '\0' && strstr((const char *)pem, "BEGIN CERTIFICATE");
    return ESP_OK;
}
void esp_wifi_sta_wpa2_ent_clear_ca_cert(void) { ca_set = false; }
esp_err_t esp_wifi_sta_wpa2_ent_set_disable_time_check(bool d) { tc_off = d; return ESP_OK; }

/* the driver's side of the login's progress (main/wifi.c's wrapper calls these, as on the module) */
esp_err_t __real_esp_wifi_set_wpa2_ent_state_internal(int state)
{
    pthread_mutex_lock(&drv);
    eap_state = state;
    pthread_mutex_unlock(&drv);
    return ESP_OK;
}
int esp_wifi_disarm_sta_connection_timer_internal(void)
{
    pthread_mutex_lock(&drv);
    disarms++;
    if (!no_disarm) {
        limit_armed = 0;
    }
    pthread_mutex_unlock(&drv);
    return 0;
}

static int test_port;
uint16_t test_htons(uint16_t port)
{
    return (uint16_t)__builtin_bswap16(port == 80 ? (uint16_t)test_port :     /* the pages */
                                       port == 53 ? (uint16_t)(test_port + 1) :   /* the setup network's names */
                                       port);
}

/* ---- the commands ---- */
static const char *state_name(int s)
{
    static const char *const n[] = {"NO_CONFIG", "JOINING", "REFUSED", "UP", "SETUP"};
    return s >= 0 && s < 5 ? n[s] : "?";
}

static void command(char *line)
{
    char a[8][100];
    memset(a, 0, sizeof a);
    int n = sscanf(line, "%99s %99s %99s %99s %99s %99s %99s %99s", a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7]);
    if (n <= 0) {
        return;
    }
#define ARG(i) (strcmp(a[i], "-") == 0 ? "" : a[i])
    if (strcmp(a[0], "start") == 0) {                       /* as app_main: Wi-Fi, then the page */
        wifi_start();
        status_start(g_fetching);
        printf("ok\n");
    } else if (strcmp(a[0], "world") == 0 && n == 8) {      /* world SSID open|psk|ent SECRET USER IN_RANGE RSSI CERTOK */
        pthread_mutex_lock(&drv);
        struct wnet *w = find(a[1]);
        if (w == NULL) {
            w = &world[nworld++];
            memset(w, 0, sizeof *w);
            w->goodbye = 1;                                 /* no hold, approved, the usual goodbye */
        }
        snprintf(w->ssid, sizeof w->ssid, "%s", a[1]);
        w->auth = strcmp(a[2], "ent") == 0 ? W_ENT : strcmp(a[2], "psk") == 0 ? W_PSK : W_OPEN;
        snprintf(w->secret, sizeof w->secret, "%s", ARG(3));
        snprintf(w->user, sizeof w->user, "%s", ARG(4));
        w->in_range = atoi(a[5]);
        w->rssi = atoi(a[6]);
        w->certok = atoi(a[7]);
        pthread_mutex_unlock(&drv);
        printf("ok\n");
    } else if (strcmp(a[0], "duo") == 0 && n == 5) {        /* duo SSID HOLD_MS approved|denied|silent GOODBYE */
        pthread_mutex_lock(&drv);
        struct wnet *w = find(a[1]);
        if (w != NULL) {
            w->hold_ms = atoi(a[2]);
            w->duo = strcmp(a[3], "denied") == 0 ? DUO_DENIED : strcmp(a[3], "silent") == 0 ? DUO_SILENT
                                                                                            : DUO_APPROVED;
            w->goodbye = atoi(a[4]);
        }
        pthread_mutex_unlock(&drv);
        printf(w != NULL ? "ok\n" : "no such network\n");
    } else if (strcmp(a[0], "keysrefused") == 0 && n == 2) {    /* the fetcher's: Alpaca said this (401, 403; -1 none) */
        g_fetch.keys_refused = atoi(a[1]);
        wifi_keys_refused();
        printf("ok\n");
    } else if (strcmp(a[0], "nodisarm") == 0 && n == 2) {   /* 1: the driver's limit cannot be stopped */
        pthread_mutex_lock(&drv);
        no_disarm = atoi(a[1]);
        pthread_mutex_unlock(&drv);
        printf("ok\n");
    } else if (strcmp(a[0], "range") == 0 && n == 3) {      /* range SSID 0|1 */
        pthread_mutex_lock(&drv);
        struct wnet *w = find(a[1]);
        if (w != NULL) {
            w->in_range = atoi(a[2]);
        }
        pthread_mutex_unlock(&drv);
        printf(w != NULL ? "ok\n" : "no such network\n");
    } else if (strcmp(a[0], "failcreates") == 0 && n == 2) {
        pthread_mutex_lock(&count_mu);
        fail_creates = atoi(a[1]);
        pthread_mutex_unlock(&count_mu);
        printf("ok\n");
    } else if (strcmp(a[0], "drop") == 0) {                 /* the joined network lost */
        pthread_mutex_lock(&drv);
        if (connected) {
            gen++;
            push(5, 0, 0, WIFI_EVENT_STA_DISCONNECTED, WIFI_REASON_BEACON_TIMEOUT);
        }
        pthread_mutex_unlock(&drv);
        printf("ok\n");
    } else if (strcmp(a[0], "apjoin") == 0 || strcmp(a[0], "apleave") == 0) {   /* someone on the setup network */
        h_wifi(NULL, WIFI_EVENT, a[0][2] == 'j' ? WIFI_EVENT_AP_STACONNECTED : WIFI_EVENT_AP_STADISCONNECTED, NULL);
        printf("ok\n");
    } else if (strcmp(a[0], "wait") == 0 && n == 3) {       /* wait STATE MS */
        uint32_t t0 = ms_now(), ms = (uint32_t)atoi(a[2]);
        while (strcmp(state_name(g_wifi), a[1]) != 0 && ms_now() - t0 < ms) {
            usleep(10000);
        }
        if (strcmp(state_name(g_wifi), a[1]) == 0) {
            printf("ok %u\n", ms_now() - t0);
        } else {
            printf("timeout %s\n", state_name(g_wifi));
        }
    } else if (strcmp(a[0], "sleep") == 0 && n == 2) {
        usleep((useconds_t)atoi(a[1]) * 1000);
        printf("ok\n");
    } else if (strcmp(a[0], "state") == 0) {
        pthread_mutex_lock(&drv);
        char ap_ssid[33], ap_pw[65];
        snprintf(ap_ssid, sizeof ap_ssid, "%.32s", (const char *)ap_cfg.ap.ssid);
        snprintf(ap_pw, sizeof ap_pw, "%.64s", (const char *)ap_cfg.ap.password);
        printf("state %s ssid=%s mode=%d started=%d ap=%s,%s,%d,%d ent=%d ca=%d tcoff=%d pmf=%d id=%s connects=%d "
               "restarted=%d nseen=%d scans=%d writes=%d sta_auth=%d apclients=%d tasks=%d entoff=%d pass=%s "
               "timers=%d disarms=%d hangups=%d eap=%d reason=%u keys=%d\n", state_name(g_wifi),
               g_ssid[0] ? g_ssid : "-", (int)mode, (int)started, ap_ssid[0] ? ap_ssid : "-", ap_pw[0] ? ap_pw : "-",
               (int)ap_cfg.ap.authmode, ap_cfg.ap.channel, ent_on, ca_set, tc_off, (int)sta_cfg.sta.pmf_cfg.capable,
               ent_id[0] ? ent_id : "-", connects, restarted, g_nseen, scans, part_writes,
               (int)sta_cfg.sta.threshold.authmode, g_ap_clients, wifi_tasks, ent_off_joined,
               ent_pass[0] ? "set" : "-", timer_starts, disarms, hangups, eap_state, (unsigned)g_wifi_reason,
               (int)wifi_keys_wanted());
        pthread_mutex_unlock(&drv);
    } else if (strcmp(a[0], "seen") == 0) {
        printf("seen");
        for (int i = 0; i < g_nseen; i++) {
            printf(" %s/%d/%d/%d", g_seen[i].ssid, g_seen[i].rssi, g_seen[i].login, g_seen[i].open);
        }
        printf("\n");
    } else if (strcmp(a[0], "settings") == 0) {             /* the partition, up to its NUL, in hex */
        pthread_mutex_lock(&part_mu);
        printf("settings ");
        for (size_t i = 0; i < sizeof part && part[i] != 0; i++) {
            printf("%02x", part[i]);
        }
        printf("\n");
        pthread_mutex_unlock(&part_mu);
    } else if (strcmp(a[0], "quit") == 0) {
        exit(0);
    } else {
        printf("? %s\n", line);
    }
    fflush(stdout);
}

int main(int argc, char **argv)
{
    clock_gettime(CLOCK_MONOTONIC, &t_start);
    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_settype(&ma, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&crit_mu, &ma);
    if (argc != 3) {
        fprintf(stderr, "usage: test_wifi SETTINGS_FILE PORT\n");
        return 2;
    }
    memset(part, 0xFF, sizeof part);
    FILE *f = fopen(argv[1], "rb");
    if (f != NULL) {
        size_t n = fread(part, 1, sizeof part, f);
        (void)n;
        fclose(f);
    }
    test_port = atoi(argv[2]);
    setvbuf(stdout, NULL, _IOLBF, 0);
    char line[512];
    while (fgets(line, sizeof line, stdin) != NULL) {
        line[strcspn(line, "\n")] = '\0';
        command(line);
    }
    return 0;
}
