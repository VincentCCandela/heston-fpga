/* A plain-text status page on port 80: what the module knows about Wi-Fi,
 * the link (or, as the board's fetcher, the fetching) and itself, and its
 * log.  Any request gets it:
 *
 *     curl http://hft-c5g.local/        (or a browser, or: nc hft-c5g.local 80)
 *     curl http://<its address>/        (the fetcher has no mDNS)
 *     curl http://<its address>/fetch   (the fetcher: a cycle now, whatever the market's clock says)
 *
 * and the Wi-Fi setup page (main/wifi.c): on the module's setup network every address but /status and /fetch
 * (a Mac or phone joining it opens the page by itself), and on the network it has joined http://<its address>/setup,
 * where saving or forgetting takes the setup network's password.  The page never shows a saved password.  On it too
 * (the stock build) the Alpaca keys: saving new ones restarts the module.  When Alpaca refuses the saved keys the
 * module leaves its network for the setup network, open until new keys are saved (main/fetch.c, main/wifi.c).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "hft.h"
#include "config.h"
#include "portal.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "lwip/sockets.h"
#include "tcpip_adapter.h"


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
    case WIFI_REFUSED:   return "refused (see the setup page)";
    case WIFI_UP:        return "connected";
    case WIFI_SETUP:     return "no saved network joined: the setup network " SETUP_SSID " is open, its page http://" SETUP_IP "/";
    }
    return "?";
}

/* The page, a piece at a time: the module's state (head, up to PIECE bytes), then the log straight from its ring,
 * so that asking for it never takes more than PIECE bytes from a heap that TLS needs (fetch.c). */
static int head(char *b, size_t cap, bool fetching)
{
    int n = 0;
#define OUT(...) do { if ((size_t)n < cap) n += snprintf(b + n, cap - (size_t)n, __VA_ARGS__); } while (0)
    uint32_t up = ms_now() / 1000;
    OUT("%s: %s (hft_fpga esp01s firmware %s, built %s %s)\n", g_host,
        fetching ? "the board's fetcher" : "the C5G's link over Wi-Fi", HFT_VERSION, __DATE__, __TIME__);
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
    if (!fetching) {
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
    } else {
        OUT("line      to the processor %u bytes, from it %u (%u not kept: its counts are absolute), framing "
            "errors %u\n", (unsigned)g_link.to_fpga, (unsigned)g_link.from_fpga,
            (unsigned)(g_link.lost + g_link.dropped), (unsigned)g_link.framing);
    }
    OUT("memory    %u bytes free (%u of them where bytes can be read: DRAM), at least %u since the start\n",
        (unsigned)esp_get_free_heap_size(), (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
        (unsigned)esp_get_minimum_free_heap_size());
#undef OUT
    return n < (int)cap ? n : (int)cap - 1;
}

#define PIECE 1536
#define MSG   384                       /* the setup page's answer to a form */

static void send_page(int c, bool fetching, const char *note)
{
    char *b = malloc(PIECE);
    if (b == NULL) {
        static const char busy[] = "HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\nno memory just now\n";
        send(c, busy, sizeof busy - 1, 0);
        return;
    }
    static const char hdr[] = "HTTP/1.0 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                              "Cache-Control: no-store\r\nConnection: close\r\n\r\n";
    send(c, hdr, sizeof hdr - 1, 0);
    if (note != NULL) {
        send(c, note, strlen(note), 0);
    }
    int n = head(b, PIECE, fetching);
    send(c, b, (size_t)n, 0);
    if (fetching) {
        b[0] = '\n';
        n = 1;
        fetch_status(b, PIECE, &n);
        send(c, b, (size_t)(n < PIECE ? n : PIECE - 1), 0);
    }
    static const char lh[] = "\nlog, newest last:\n";
    send(c, lh, sizeof lh - 1, 0);
    uint32_t from, to;
    logring_span(&from, &to);
    while (from < to) {
        size_t k = logring_read(from, b, PIECE);
        if (k == 0) {
            break;
        }
        send(c, b, k, 0);
        from += (uint32_t)k;
    }
    free(b);
}

static bool fetching_mode;

/* ---- the Wi-Fi setup page ------------------------------------------------------------------------------------ */

#define REQ_MAX 2048        /* a request's head and body: a browser's head is under 1 KB, the form's body under 600 B */

static void send_str(int c, const char *s)
{
    send(c, s, strlen(s), 0);
}

/* the request's path is p: exactly, or followed by a query */
static bool path_is(const char *req, const char *p)
{
    const char *sp = strchr(req, ' ');
    size_t n = strlen(p);
    return sp != NULL && strncmp(sp + 1, p, n) == 0 && (sp[1 + n] == ' ' || sp[1 + n] == '?' || sp[1 + n] == '\0');
}

static const char PAGE_TOP[] =
    "HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
    "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,"
    "initial-scale=1\"><title>The board's Wi-Fi</title><style>body{font:16px -apple-system,Helvetica,Arial,"
    "sans-serif;max-width:36em;margin:1em auto;padding:0 1em;color:#111}h1{font-size:1.4em}h2{font-size:1.1em;"
    "margin-top:1.6em}input[type=text],input[type=password]{width:100%;font-size:16px;padding:.45em;"
    "box-sizing:border-box;margin-top:.2em}label{display:block;margin-top:.9em}.n{color:#555;font-size:.9em}"
    ".m{background:#eef4ff;border:1px solid #9bd;padding:.6em}.e{background:#fff0f0;border-color:#d99}"
    "button{font-size:16px;padding:.45em 1.1em}td{padding:.25em .8em .25em 0;vertical-align:top}</style></head>"
    "<body><h1>The board's Wi-Fi</h1>";

/* the setup password's field, for a form sent from the joined network (not from the setup network itself) */
static const char SETUP_FIELD[] =
    "<label>The setup password <span class=\"n\">(the setup network's: c5g- and the last six hex digits of the "
    "module's address, unless it was changed)</span><input type=\"password\" name=\"setup\" required></label>";

static void setup_page(int c, bool on_ap, const char *msg, bool err)
{
    char *b = malloc(PIECE);
    if (b == NULL) {
        send_str(c, "HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\nno memory just now\n");
        return;
    }
    int n = 0;
#define OUT(...) do { if ((size_t)n < PIECE) n += snprintf(b + n, PIECE - (size_t)n, __VA_ARGS__); } while (0)
#define HTML(s) portal_html(b, PIECE, &n, (s))
#define FLUSH() do { send(c, b, (size_t)(n < PIECE ? n : PIECE - 1), 0); n = 0; b[0] = '\0'; } while (0)
    send_str(c, PAGE_TOP);
    b[0] = '\0';
    if (msg != NULL) {
        OUT("<p class=\"m%s\">", err ? " e" : "");
        HTML(msg);
        OUT("</p>");
    }
    if (wifi_keys_wanted() && g_fetch.keys_refused > 0) {
        OUT("<p class=\"m e\">Alpaca refused the module's API keys (HTTP %d), so it stopped fetching and opened this "
            "setup network. Enter new keys under <b>Alpaca keys</b> below (from alpaca.markets: your account's API "
            "keys): the module then restarts and fetches again.</p>", g_fetch.keys_refused);
    } else if (wifi_keys_wanted()) {
        OUT("<p class=\"m e\">The module has no Alpaca API keys, so it cannot fetch. Enter them under <b>Alpaca "
            "keys</b> below: the module then restarts and fetches.</p>");
    } else switch (g_wifi) {
    case WIFI_UP:
        OUT("<p>Joined <b>");
        HTML(g_ssid);
        OUT("</b>.</p>");
        break;
    case WIFI_SETUP:
        OUT("<p>None of the saved networks could be joined, so the module opened this setup network. Add the network "
            "here (or fix it): the module then closes the setup network and joins it. Your computer goes back to its "
            "own network by itself.</p>");
        break;
    default:
        OUT("<p>Joining <b>");
        HTML(g_ssid);
        OUT("</b>...</p>");
        break;
    }
    FLUSH();

    char names[HFT_NETS][33];
    uint8_t login[HFT_NETS];
    int saved = wifi_saved(names, login);
    OUT("<h2>Saved networks</h2>");
    if (saved == 0) {
        OUT("<p>None yet.</p>");
    } else {
        OUT("<form method=\"post\" action=\"/forget\"><table>");
        for (int i = 0; i < saved; i++) {
            OUT("<tr><td><b>");
            HTML(names[i]);
            OUT("</b>%s</td><td>", login[i] ? " (login)" : "");
            const struct wifi_fail *f = NULL;
            for (int k = 0; k < WIFI_FAILS; k++) {
                if (g_fails[k].at_ms != 0 && strcmp(g_fails[k].ssid, names[i]) == 0) {
                    f = &g_fails[k];
                }
            }
            if (g_wifi == WIFI_UP && strcmp(g_ssid, names[i]) == 0) {
                OUT("joined");
            } else if (f != NULL) {
                OUT("last try %u min ago: ", (unsigned)((ms_now() - f->at_ms) / 60000));
                HTML(wifi_reason_text(f->reason, f->login));
            }
            OUT("</td><td><button name=\"ssid\" value=\"");
            HTML(names[i]);
            OUT("\">Forget</button></td></tr>");
            FLUSH();
        }
        OUT("</table>%s</form>", on_ap ? "" : SETUP_FIELD);
    }
    OUT("<h2>Networks in range</h2>");
    if (g_nseen == 0) {
        OUT("<p>None seen yet (the module has 2.4 GHz only).</p>");
    } else {
        OUT("<table>");
        for (int i = 0; i < g_nseen && i < WIFI_SEEN_MAX; i++) {
            OUT("<tr><td>");
            HTML(g_seen[i].ssid);
            OUT("</td><td>%d dBm</td><td>%s</td></tr>", g_seen[i].rssi,
                g_seen[i].login ? "login" : g_seen[i].open ? "open" : "password");
        }
        OUT("</table>");
    }
    FLUSH();

    OUT("<h2>Add a network</h2><form method=\"post\" action=\"/save\"><label>Its name<input type=\"text\" "
        "name=\"ssid\" list=\"seen\" maxlength=\"32\" autocapitalize=\"off\" autocorrect=\"off\" spellcheck=\"false\" "
        "required></label><datalist id=\"seen\">");
    for (int i = 0; i < g_nseen && i < WIFI_SEEN_MAX; i++) {
        OUT("<option value=\"");
        HTML(g_seen[i].ssid);
        OUT("\">");
    }
    OUT("</datalist>");
    FLUSH();
    OUT("<label>Login <span class=\"n\">(only for a network with a login, such as eduroam: your full address, e.g. "
        "yourname@bu.edu; empty for a home network or a phone's hotspot. With a login, keep your phone at hand: a Duo "
        "request may come after you save, to approve)</span><input type=\"text\" name=\"user\" "
        "maxlength=\"64\" autocapitalize=\"off\" autocorrect=\"off\" spellcheck=\"false\"></label>"
        "<label>Password<input type=\"password\" name=\"psk\" maxlength=\"96\"></label>"
        "<label><input type=\"checkbox\" name=\"nocheck\" value=\"1\"> Do not check the login server's certificate "
        "<span class=\"n\">(only if joining keeps failing with the right password)</span></label>%s"
        "<p><button type=\"submit\">Save and join</button></p></form>", on_ap ? "" : SETUP_FIELD);
#ifndef HFT_BTC
    if (fetching_mode) {                        /* the stock fetcher's keys (the bitcoin build needs none) */
        char hint[16];
        int saved_keys = wifi_keys_hint(hint);
        FLUSH();
        OUT("<h2>Alpaca keys</h2><p class=\"n\">");
        if (saved_keys > 0) {
            OUT("Saved: key ID <b>");
            HTML(hint);
            OUT("</b>. ");
        } else if (saved_keys == 0) {
            OUT("None saved. ");
        }
        OUT("The secret key is never shown. New keys replace the saved ones, and the module restarts to use them."
            "</p><form method=\"post\" action=\"/keys\"><label>API key ID<input type=\"text\" name=\"key\" "
            "maxlength=\"64\" autocapitalize=\"off\" autocorrect=\"off\" spellcheck=\"false\" required></label>"
            "<label>Secret key<input type=\"password\" name=\"secret\" maxlength=\"96\" required></label>%s"
            "<p><button type=\"submit\">Save the keys</button></p></form>", on_ap ? "" : SETUP_FIELD);
    }
#endif
    OUT("<p class=\"n\">The module's state and log: <a href=\"/status\">/status</a>.</p></body></html>");
    FLUSH();
#undef OUT
#undef HTML
#undef FLUSH
    free(b);
}

static void short_page(int c, const char *msg)
{
    char *b = malloc(PIECE);
    if (b == NULL) {
        return;
    }
    int n = 0;
    send_str(c, PAGE_TOP);
    b[0] = '\0';
    portal_html(b, PIECE, &n, msg);
    send(c, "<p>", 3, 0);
    send(c, b, (size_t)(n < PIECE ? n : PIECE - 1), 0);
    send_str(c, "</p></body></html>");
    free(b);
}

/* the form's setup password, when it came from the joined network */
static bool setup_ok(bool on_ap, const char *body, size_t blen)
{
    if (on_ap) {
        return true;
    }
    char got[64], want[64];
    bool ok = portal_form_field(body, blen, "setup", got, sizeof got) > 0;
    wifi_setup_password(want);
    ok = ok && strcmp(got, want) == 0;
    memset(got, 0, sizeof got);
    memset(want, 0, sizeof want);
    return ok;
}

static void do_save(int c, bool on_ap, const char *body, size_t blen)
{
    struct hft_net *w = calloc(1, sizeof *w);
    char *msg = malloc(MSG);
    if (w == NULL || msg == NULL) {
        free(w);
        free(msg);
        send_str(c, "HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\nno memory just now\n");
        return;
    }
    bool saved = false;
    const char *why = NULL;
    char nc[4];
    int a = portal_form_field(body, blen, "ssid", w->ssid, sizeof w->ssid);
    int u = portal_form_field(body, blen, "user", w->user, sizeof w->user);
    int k = portal_form_field(body, blen, "psk", w->psk, sizeof w->psk);
    w->nocheck = portal_form_field(body, blen, "nocheck", nc, sizeof nc) == 1 && nc[0] == '1';
    bool needs_login = false;
    for (int i = 0; a > 0 && i < g_nseen && i < WIFI_SEEN_MAX; i++) {
        needs_login |= g_seen[i].login && strcmp(g_seen[i].ssid, w->ssid) == 0;
    }
    if (!setup_ok(on_ap, body, blen)) {
        why = "the setup password is not right";
    } else if (a <= 0) {
        why = "the network's name is missing, or longer than 32 bytes";
    } else if (u == -2 || k == -2) {
        why = "the login or the password is too long";
    } else if (u <= 0 && needs_login) {
        why = "this network needs a login (for eduroam: your full address, e.g. yourname@bu.edu)";
    } else if (u > 0 && strcmp(w->ssid, "eduroam") == 0 && strchr(w->user, '@') == NULL) {
        why = "on eduroam the login is your full address, e.g. yourname@bu.edu";
    } else if (wifi_save(w, NULL, &why) == 0) {
        saved = true;
    }
    if (saved && on_ap && wifi_keys_wanted()) {
        snprintf(msg, MSG, "Saved \"%s\". Now the Alpaca keys below: once they are saved the module restarts and "
                 "joins it.", w->ssid);
        setup_page(c, on_ap, msg, false);
    } else if (saved && on_ap) {
        snprintf(msg, MSG, "Saved \"%s\". The module now closes this setup network and joins it.%s If it cannot, the "
                 "setup network comes back within about %s, with the reason here.", w->ssid,
                 w->user[0] ? " If a Duo request comes to your phone, approve it: the module waits up to 90 s for it."
                            : "", w->user[0] ? "3 minutes" : "a minute");
        short_page(c, msg);
        wifi_rejoin();
    } else if (saved) {
        snprintf(msg, MSG, "Saved \"%s\": tried whenever the module next joins a network.", w->ssid);
        setup_page(c, on_ap, msg, false);
    } else {
        snprintf(msg, MSG, "Not saved: %s.", why);
        setup_page(c, on_ap, msg, true);
    }
    memset(w, 0, sizeof *w);
    free(w);
    free(msg);
}

#ifndef HFT_BTC
/* a form's value without the spaces a paste can bring at either end (a line break is refused: portal_form_field) */
static void trim(char *s)
{
    size_t n = strlen(s), a = 0;
    while (n > 0 && (unsigned char)s[n - 1] <= ' ') {
        n--;
    }
    while (a < n && (unsigned char)s[a] <= ' ') {
        a++;
    }
    memmove(s, s + a, n - a);
    s[n - a] = '\0';
}

static void do_keys(int c, bool on_ap, const char *body, size_t blen)
{
    struct { char key[80], secret[112], hint[16], msg[MSG]; } *k = calloc(1, sizeof *k);
    if (k == NULL) {
        send_str(c, "HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\nno memory just now\n");
        return;
    }
    const char *why = "";
    bool saved = false;
    int a = portal_form_field(body, blen, "key", k->key, sizeof k->key);
    int s = portal_form_field(body, blen, "secret", k->secret, sizeof k->secret);
    if (a > 0) {
        trim(k->key);
    }
    if (s > 0) {
        trim(k->secret);
    }
    if (!fetching_mode) {
        why = "this module is not the board's fetcher";
    } else if (!setup_ok(on_ap, body, blen)) {
        why = "the setup password is not right";
    } else if (a == -2 || s == -2) {
        why = "the key ID or the secret key is too long, or has a line break in it";
    } else {
        saved = wifi_save_keys(k->key, k->secret, &why) == 0;
    }
    if (saved) {
        hft_key_hint(k->key, k->hint);
        snprintf(k->msg, MSG, "Saved the Alpaca keys (key ID %s). The module restarts in a few seconds to use them%s.",
                 k->hint, g_wifi == WIFI_UP ? "" : ", and joins your network");
        short_page(c, k->msg);
        wifi_restart_soon();
    } else {
        snprintf(k->msg, MSG, "Keys not saved: %s.", why);
        setup_page(c, on_ap, k->msg, true);
    }
    memset(k, 0, sizeof *k);
    free(k);
}
#endif

static void do_forget(int c, bool on_ap, const char *body, size_t blen)
{
    char ssid[33], msg[96];
    const char *why = "";
    bool ok = setup_ok(on_ap, body, blen);
    if (!ok) {
        why = "the setup password is not right";
    } else if (portal_form_field(body, blen, "ssid", ssid, sizeof ssid) <= 0) {
        why = "no network named";
        ok = false;
    } else {
        ok = wifi_save(NULL, ssid, &why) == 0;
    }
    if (ok) {
        snprintf(msg, sizeof msg, "Forgot \"%s\".", ssid);
    } else {
        snprintf(msg, sizeof msg, "Nothing forgotten: %s.", why);
    }
    setup_page(c, on_ap, msg, !ok);
}

/* The request into req (REQ_MAX bytes): its head, and a POST's body as far as its Content-Length says (and fits);
 * *body is where the body starts, *blen its length. */
static void read_request(int c, char *req, char **body, size_t *blen)
{
    int got = 0, r;
    char *end = NULL;
    req[0] = '\0';
    while (got < REQ_MAX - 1 && (r = recv(c, req + got, REQ_MAX - 1 - (size_t)got, 0)) > 0) {
        got += r;
        req[got] = '\0';
        if ((end = strstr(req, "\r\n\r\n")) != NULL) {
            end += 4;
            break;
        }
        if ((end = strstr(req, "\n\n")) != NULL) {
            end += 2;
            break;
        }
    }
    *body = end != NULL ? end : req + got;
    *blen = (size_t)(req + got - *body);
    long cl = end != NULL && strncmp(req, "POST ", 5) == 0 ? portal_content_length(req) : -1;
    if (cl > 0) {
        size_t want = (size_t)(end - req) + (size_t)cl;
        if (want > REQ_MAX - 1) {
            want = REQ_MAX - 1;
        }
        struct timeval tv = {.tv_sec = 2, .tv_usec = 0};
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        while ((size_t)got < want && (r = recv(c, req + got, want - (size_t)got, 0)) > 0) {
            got += r;
        }
        req[got] = '\0';
        *blen = (size_t)(req + got - end);
    }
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
        char *req = malloc(REQ_MAX), *body = NULL;
        size_t blen = 0;
        if (req == NULL) {
            send_str(c, "HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\nno memory just now\n");
            shutdown(c, SHUT_WR);
            close(c);
            continue;
        }
        read_request(c, req, &body, &blen);
        bool ap = wifi_on_setup(c), post = strncmp(req, "POST ", 5) == 0;
        if (post && path_is(req, "/save")) {
            do_save(c, ap, body, blen);
        } else if (post && path_is(req, "/forget")) {
            do_forget(c, ap, body, blen);
#ifndef HFT_BTC
        } else if (post && path_is(req, "/keys")) {
            do_keys(c, ap, body, blen);
#endif
        } else if (ap ? !path_is(req, "/status") && !path_is(req, "/fetch") : path_is(req, "/setup")) {
            setup_page(c, ap, NULL, false);
        } else {
            const char *note = NULL;
            if (fetching_mode && strncmp(req, "GET /fetch", 10) == 0) {          /* a cycle now (fetch.c) */
                fetch_now();
                note = "a cycle has been asked for: it begins once the processor is in step (see below)\n\n";
            }
            send_page(c, fetching_mode, note);
        }
        memset(req, 0, REQ_MAX);                /* a form's password */
        free(req);
        shutdown(c, SHUT_WR);
        close(c);
    }
}

void status_start(bool fetching)
{
    fetching_mode = fetching;
    xTaskCreate(status_task, "status", 3072, NULL, 3, NULL);
}

