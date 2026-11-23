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
            if (klen == 4 && memcmp(p, "ssid", 4) == 0) {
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
