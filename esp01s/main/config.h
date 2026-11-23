/* The module's settings: a 4 KB flash partition ("hftcfg") written by
 * esp01s/scripts/flash.py, so that the Wi-Fi password is in neither the
 * source nor the build.  Plain text, one setting per line:
 *
 *     HFTCFG 1
 *     ssid=<network name, 1 to 32 bytes>
 *     psk=<password: 8 to 63 characters, 64 hex digits, or empty for an open network>
 *     host=<name on the network, 1 to 31 of a-z 0-9 -; default hft-c5g>
 *     port=<TCP port of the link, default 8266>
 *     end
 *
 * then a NUL byte; the rest of the partition is erased flash (0xFF).  The
 * value is everything after the first '=' up to the newline, spaces
 * included.  Unknown keys are ignored, so that older firmware reads newer
 * files.  Nothing here depends on the SDK: esp01s/test/ compiles it on the PC.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>

#define HFT_CONFIG_SIZE 4096

struct hft_config {
    char     ssid[33];
    char     psk[65];
    char     host[32];
    uint16_t port;
};

/* Fills *out from the partition's bytes.  Returns 0, or -1 with *why set
 * to what is wrong (a constant string). */
int hft_config_parse(const char *buf, size_t len, struct hft_config *out, const char **why);
