#include "config.h"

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
    int have_ssid = 0, have_end = 0;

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
            } else if (klen == 4 && memcmp(p, "ssid", 4) == 0) {
                if (vlen < 1 || vlen > 32) {
                    *why = "ssid must be 1 to 32 bytes";
                    return -1;
                }
                memcpy(out->ssid, v, vlen);
                out->ssid[vlen] = '\0';
                have_ssid = 1;
            } else if (klen == 3 && memcmp(p, "psk", 3) == 0) {
                if (vlen != 0 && (vlen < 8 || vlen > 64)) {
                    *why = "psk must be 8 to 63 characters, 64 hex digits, or empty";
                    return -1;
                }
                if (vlen == 64) {
                    for (size_t i = 0; i < 64; i++) {
                        if (!is_hex(v[i])) {
                            *why = "a 64-character psk must be hex digits (it is the key itself)";
                            return -1;
                        }
                    }
                }
                memcpy(out->psk, v, vlen);
                out->psk[vlen] = '\0';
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
    if (!have_ssid) {
        *why = "no ssid in the settings";
        return -1;
    }
    *why = "";
    return 0;
}
