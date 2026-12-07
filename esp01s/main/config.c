#include "config.h"

#include <stdio.h>
#include <string.h>

static int is_hex(char c)
{
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
}

static int host_ok(const char *h)
{
    size_t n = strlen(h);
    if (n == 0 || n > 31 || h[0] == '-' || h[n - 1] == '-') {
        return 0;
    }
    for (size_t i = 0; i < n; i++) {
        char c = h[i];
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-')) {
            return 0;
        }
    }
    return 1;
}

int hft_config_parse(const char *buf, size_t len, struct hft_config *out, const char **why)
{
    static const char magic[] = "HFTCFG 1\n";
    const char *nul = memchr(buf, '\0', len);
    int have_end = 0;

    memset(out, 0, sizeof *out);
    strcpy(out->host, "hft-c5g");
    out->port = 8266;
    out->every = 15;

    if (len >= 1 && (unsigned char)buf[0] == 0xFF) {
        *why = "the settings partition is empty (esp01s/scripts/flash.py --ssid writes it)";
        return -1;
    }
    if (len < sizeof magic - 1 || memcmp(buf, magic, sizeof magic - 1) != 0) {
        *why = "the settings partition does not start with \"HFTCFG 1\"";
        return -1;
    }
    if (nul == NULL) {
        *why = "the settings text has no terminating NUL";
        return -1;
    }
    const char *p = buf + sizeof magic - 1;
    while (p < nul) {
        const char *eol = memchr(p, '\n', (size_t)(nul - p));
        if (eol == NULL) {
            *why = "the last settings line has no newline (cut off?)";
            return -1;
        }
        size_t n = (size_t)(eol - p);
        if (n == 3 && memcmp(p, "end", 3) == 0) {
            have_end = 1;
            break;
        }
        const char *eq = memchr(p, '=', n);
        if (eq != NULL) {
            size_t klen = (size_t)(eq - p), vlen = n - klen - 1;
            const char *v = eq + 1;
            if (klen == 5 && memcmp(p, "fetch", 5) == 0) {
                out->fetch = vlen == 1 && v[0] == '1';
            } else if (klen == 5 && memcmp(p, "every", 5) == 0) {
                unsigned m = 0;
                for (size_t i = 0; i < vlen; i++) {
                    if (v[i] < '0' || v[i] > '9' || m > 1000) { m = 0; break; }
                    m = m * 10 + (unsigned)(v[i] - '0');
                }
                if (m < 1 || m > 240) {
                    *why = "every must be 1 to 240 minutes";
                    return -1;
                }
                out->every = (uint16_t)m;
            } else if (klen == 7 && memcmp(p, "symbols", 7) == 0) {
                out->nsym = 0;
                size_t a = 0;
                while (a <= vlen) {
                    size_t b = a;
                    while (b < vlen && v[b] != ',') b++;
                    size_t sl = b - a;
                    if (sl < 1 || sl > 7 || out->nsym == HFT_SYMBOLS) {
                        *why = "symbols: 1 to 6 of 1 to 7 letters, comma-separated";
                        return -1;
                    }
                    for (size_t i = 0; i < sl; i++) {
                        char c = v[a + i];
                        if (!((c >= 'A' && c <= 'Z') || c == '.')) {
                            *why = "symbols: capital letters";
                            return -1;
                        }
                    }
                    memcpy(out->sym[out->nsym], v + a, sl);
                    out->sym[out->nsym][sl] = '\0';
                    out->nsym++;
                    a = b + 1;
                }
            } else if (klen == 8 && memcmp(p, "apca_key", 8) == 0) {
                if (vlen < 1 || vlen > 64) {
                    *why = "apca_key must be 1 to 64 characters";
                    return -1;
                }
                memcpy(out->apca_key, v, vlen);
                out->apca_key[vlen] = '\0';
            } else if (klen == 11 && memcmp(p, "apca_secret", 11) == 0) {
                if (vlen < 1 || vlen > 96) {
                    *why = "apca_secret must be 1 to 96 characters";
                    return -1;
                }
                memcpy(out->apca_secret, v, vlen);
                out->apca_secret[vlen] = '\0';
            } else if (klen == 4 && memcmp(p, "host", 4) == 0) {
                char h[32];
                if (vlen < 1 || vlen > 31) {
                    *why = "host must be 1 to 31 characters";
                    return -1;
                }
                memcpy(h, v, vlen);
                h[vlen] = '\0';
                if (!host_ok(h)) {
                    *why = "host may only have a-z, 0-9 and '-' (not at either end)";
                    return -1;
                }
                strcpy(out->host, h);
            } else if (klen == 4 && memcmp(p, "port", 4) == 0) {
                unsigned long port = 0;
                if (vlen < 1 || vlen > 5) {
                    *why = "port must be a number from 1 to 65535";
                    return -1;
                }
                for (size_t i = 0; i < vlen; i++) {
                    if (v[i] < '0' || v[i] > '9') {
                        *why = "port must be a number from 1 to 65535";
                        return -1;
                    }
                    port = port * 10 + (unsigned long)(v[i] - '0');
                }
                if (port < 1 || port > 65535 || port == 80) {
                    *why = "port must be from 1 to 65535, and not 80 (the status page)";
                    return -1;
                }
                out->port = (uint16_t)port;
            }
        }
        p = eol + 1;
    }
    if (!have_end) {
        *why = "the settings have no \"end\" line (cut off?)";
        return -1;
    }
    *why = "";
    return 0;
}

/* ---- the networks ---------------------------------------------------------------------------------------- */

static int printable(const char *v, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        if ((unsigned char)v[i] < 0x20 || (unsigned char)v[i] > 0x7E) {
            return 0;
        }
    }
    return 1;
}

int hft_net_check(const struct hft_net *net, const char **why)
{
    size_t sl = strlen(net->ssid), pl = strlen(net->psk), ul = strlen(net->user), al = strlen(net->anon);
    if (sl < 1 || sl > 32 || memchr(net->ssid, '\n', sl)) {
        *why = "ssid must be 1 to 32 bytes";
        return -1;
    }
    if (ul > 0) {                                   /* WPA2-Enterprise: a login and its password */
        if (ul > 64 || !printable(net->user, ul) || al > 64 || !printable(net->anon, al)) {
            *why = "user and anon must be 1 to 64 printable ASCII characters";
            return -1;
        }
        if (pl < 1 || pl > 96 || !printable(net->psk, pl)) {
            *why = "with user, psk (the login's password) must be 1 to 96 printable ASCII characters";
            return -1;
        }
        return 0;
    }
    if (al > 0) {
        *why = "anon without user";
        return -1;
    }
    if (pl != 0 && (pl < 8 || pl > 64 || !printable(net->psk, pl))) {
        *why = "psk must be 8 to 63 characters, 64 hex digits, or empty";
        return -1;
    }
    if (pl == 64) {
        for (size_t i = 0; i < 64; i++) {
            if (!is_hex(net->psk[i])) {
                *why = "a 64-character psk must be hex digits (it is the key itself)";
                return -1;
            }
        }
    }
    return 0;
}

/* "ssid", "psk", "user", "anon", "nocheck", each alone (network 0) or with a digit 1 to 3; *idx the network */
static int net_key(const char *k, size_t klen, int *idx)
{
    static const char *const names[] = {"ssid", "psk", "user", "anon", "nocheck"};
    for (int f = 0; f < 5; f++) {
        size_t nl = strlen(names[f]);
        if (klen < nl || klen > nl + 1 || memcmp(k, names[f], nl) != 0) {
            continue;
        }
        if (klen == nl) {
            *idx = 0;
            return f;
        }
        if (k[nl] >= '1' && k[nl] < '0' + HFT_NETS) {
            *idx = k[nl] - '0';
            return f;
        }
    }
    return -1;
}

int hft_nets_parse(const char *buf, size_t len, struct hft_nets *out, const char **why)
{
    static const char magic[] = "HFTCFG 1\n";
    const char *nul = memchr(buf, '\0', len);

    memset(out, 0, sizeof *out);                /* net[i]: the network of ssid<i>= (ssid= is 0), gaps closed after */
    if (nul == NULL || len < sizeof magic - 1 || memcmp(buf, magic, sizeof magic - 1) != 0) {
        *why = "no settings";
        return -1;
    }
    for (const char *p = buf + sizeof magic - 1; p < nul;) {
        const char *eol = memchr(p, '\n', (size_t)(nul - p));
        if (eol == NULL) {
            break;
        }
        size_t n = (size_t)(eol - p);
        if (n == 3 && memcmp(p, "end", 3) == 0) {
            break;
        }
        const char *eq = memchr(p, '=', n);
        if (eq != NULL) {
            size_t klen = (size_t)(eq - p), vlen = n - klen - 1;
            const char *v = eq + 1;
            int idx = 0, f = net_key(p, klen, &idx);
            struct hft_net *w = &out->net[idx];
            char *dst = NULL;
            size_t cap = 0;
            switch (f) {
            case 0: dst = w->ssid; cap = sizeof w->ssid; break;
            case 1: dst = w->psk;  cap = sizeof w->psk;  break;
            case 2: dst = w->user; cap = sizeof w->user; break;
            case 3: dst = w->anon; cap = sizeof w->anon; break;
            case 4: w->nocheck = vlen == 1 && v[0] == '1'; break;
            default:
                if (klen == 9 && memcmp(p, "setup_psk", 9) == 0) {
                    if (vlen < 8 || vlen > 63 || !printable(v, vlen)) {
                        *why = "setup_psk must be 8 to 63 printable ASCII characters";
                        goto bad;
                    }
                    memcpy(out->setup_psk, v, vlen);
                    out->setup_psk[vlen] = '\0';
                }
                break;
            }
            if (dst != NULL) {
                if (vlen >= cap) {
                    *why = f == 0 ? "ssid must be 1 to 32 bytes"
                         : f == 1 ? "psk must be 8 to 63 characters, 64 hex digits, or empty (with user: 1 to 96)"
                                  : "user and anon must be 1 to 64 printable ASCII characters";
                    goto bad;
                }
                memcpy(dst, v, vlen);
                dst[vlen] = '\0';
            }
        }
        p = eol + 1;
    }
    for (int i = 0; i < HFT_NETS; i++) {
        struct hft_net *w = &out->net[i];
        if (w->ssid[0] == '\0') {
            if (w->psk[0] || w->user[0] || w->anon[0]) {
                *why = "a network's psk, user or anon with no ssid";
                goto bad;
            }
            continue;
        }
        if (hft_net_check(w, why) != 0) {
            goto bad;
        }
        if (out->n != i) {
            out->net[out->n] = *w;
        }
        out->n++;
    }
    for (int i = out->n; i < HFT_NETS; i++) {
        memset(&out->net[i], 0, sizeof out->net[i]);
    }
    if (out->n == 0) {
        *why = "no ssid in the settings";
        return -1;
    }
    *why = "";
    return 0;
bad:
    memset(out, 0, sizeof *out);
    return -1;
}

void hft_nets_put(struct hft_nets *nets, const struct hft_net *net)
{
    int at = nets->n < HFT_NETS ? nets->n : HFT_NETS - 1;  /* the slot that goes: its own, else the last */
    for (int i = 0; i < nets->n; i++) {
        if (strcmp(nets->net[i].ssid, net->ssid) == 0) {
            at = i;
            break;
        }
    }
    if (at == nets->n) {
        nets->n++;
    }
    for (int i = at; i > 0; i--) {
        nets->net[i] = nets->net[i - 1];
    }
    nets->net[0] = *net;
}

int hft_nets_forget(struct hft_nets *nets, const char *ssid)
{
    for (int i = 0; i < nets->n; i++) {
        if (strcmp(nets->net[i].ssid, ssid) == 0) {
            for (int j = i; j + 1 < nets->n; j++) {
                nets->net[j] = nets->net[j + 1];
            }
            nets->n--;
            memset(&nets->net[nets->n], 0, sizeof nets->net[0]);
            return 0;
        }
    }
    return -1;
}

size_t hft_config_with_nets(const char *old, size_t len, const struct hft_nets *nets, char *out, size_t cap)
{
    static const char magic[] = "HFTCFG 1\n";
    size_t n = 0;
#define PUT(s, l) do { if (n + (l) > cap) return 0; memcpy(out + n, (s), (l)); n += (l); } while (0)
    PUT(magic, sizeof magic - 1);
    const char *nul = old ? memchr(old, '\0', len) : NULL;
    if (nul != NULL && len >= sizeof magic - 1 && memcmp(old, magic, sizeof magic - 1) == 0) {
        for (const char *p = old + sizeof magic - 1; p < nul;) {    /* the other lines, as they are */
            const char *eol = memchr(p, '\n', (size_t)(nul - p));
            if (eol == NULL) {
                break;
            }
            size_t l = (size_t)(eol - p);
            if (l == 3 && memcmp(p, "end", 3) == 0) {
                break;
            }
            const char *eq = memchr(p, '=', l);
            int idx;
            int net_line = eq != NULL && (net_key(p, (size_t)(eq - p), &idx) >= 0 ||
                                          ((size_t)(eq - p) == 9 && memcmp(p, "setup_psk", 9) == 0));
            if (!net_line) {
                PUT(p, l + 1);
            }
            p = eol + 1;
        }
    }
    for (int i = 0; i < nets->n; i++) {
        static const char *const names[] = {"ssid", "psk", "user", "anon"};
        const struct hft_net *w = &nets->net[i];
        const char *vals[] = {w->ssid, w->psk, w->user, w->anon};
        for (int f = 0; f < 4; f++) {
            if (f > 1 && vals[f][0] == '\0') {
                continue;
            }
            char k[10];
            size_t kl = strlen(names[f]);
            memcpy(k, names[f], kl);
            if (i > 0) {
                k[kl++] = (char)('0' + i);
            }
            k[kl++] = '=';
            PUT(k, kl);
            PUT(vals[f], strlen(vals[f]));
            PUT("\n", 1);
        }
        if (w->user[0] && w->nocheck) {
            char k[12] = "nocheck";
            size_t kl = 7;
            if (i > 0) {
                k[kl++] = (char)('0' + i);
            }
            memcpy(k + kl, "=1\n", 3);
            PUT(k, kl + 3);
        }
    }
    if (nets->setup_psk[0] != '\0') {
        PUT("setup_psk=", 10);
        PUT(nets->setup_psk, strlen(nets->setup_psk));
        PUT("\n", 1);
    }
    PUT("end\n", 4);
    PUT("", 1);
#undef PUT
    return n;
}

/* ---- the Alpaca keys -------------------------------------------------------------------------------------------- */

static int key_text_ok(const char *s, size_t lo, size_t hi)
{
    size_t n = strlen(s);
    if (n < lo || n > hi) {
        return 0;
    }
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c <= 0x20 || c >= 0x7F) {
            return 0;
        }
    }
    return 1;
}

int hft_keys_check(const char *key, const char *secret, const char **why)
{
    if (!key_text_ok(key, 1, 64)) {
        *why = "the key ID must be 1 to 64 characters, with no spaces";
        return -1;
    }
    if (!key_text_ok(secret, 1, 96)) {
        *why = "the secret key must be 1 to 96 characters, with no spaces";
        return -1;
    }
    return 0;
}

size_t hft_config_with_keys(const char *old, size_t len, const char *key, const char *secret, char *out, size_t cap)
{
    static const char magic[] = "HFTCFG 1\n";
    size_t n = 0;
#define PUT(s, l) do { if (n + (l) > cap) return 0; memcpy(out + n, (s), (l)); n += (l); } while (0)
    PUT(magic, sizeof magic - 1);
    const char *nul = old ? memchr(old, '\0', len) : NULL;
    if (nul != NULL && len >= sizeof magic - 1 && memcmp(old, magic, sizeof magic - 1) == 0) {
        for (const char *p = old + sizeof magic - 1; p < nul;) {    /* the other lines, as they are */
            const char *eol = memchr(p, '\n', (size_t)(nul - p));
            if (eol == NULL) {
                break;
            }
            size_t l = (size_t)(eol - p);
            if (l == 3 && memcmp(p, "end", 3) == 0) {
                break;
            }
            int key_line = (l >= 9 && memcmp(p, "apca_key=", 9) == 0) || (l >= 12 && memcmp(p, "apca_secret=", 12) == 0);
            if (!key_line) {
                PUT(p, l + 1);
            }
            p = eol + 1;
        }
    }
    PUT("apca_key=", 9);
    PUT(key, strlen(key));
    PUT("\napca_secret=", 13);
    PUT(secret, strlen(secret));
    PUT("\nend\n", 5);
    PUT("", 1);
#undef PUT
    return n;
}

void hft_key_hint(const char *key, char out[16])
{
    size_t k = strlen(key);
    out[0] = '\0';
    if (k > 6) {
        snprintf(out, 16, "%.2s...%s", key, key + k - 4);
    } else if (k > 0) {
        snprintf(out, 16, "%.1s...", key);
    }
}
