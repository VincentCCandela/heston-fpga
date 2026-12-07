/* The module's settings: a 4 KB flash partition ("hftcfg") written by
 * esp01s/scripts/flash.py, so that the Wi-Fi password is in neither the
 * source nor the build.  Plain text, one setting per line:
 *
 *     HFTCFG 1
 *     ssid=<network name, 1 to 32 bytes>
 *     psk=<password: 8 to 63 characters, 64 hex digits, or empty for an open network;
 *          with user=, the login's password, 1 to 96 characters>
 *     user=<a WPA2-Enterprise network's login (eduroam: login@bu.edu); absent for a home or phone network>
 *     anon=<WPA2-Enterprise: the outer identity; default the login>
 *     nocheck=<WPA2-Enterprise: 1 = do not check the server's certificate; default 0, checked against the
 *              USERTrust RSA root (Boston University's eduroam)>
 *     ssid1=, psk1=, user1=, anon1=, nocheck1=   up to ssid3=...: more networks; the strongest one in range is
 *                                                 joined (main/wifi.c)
 *     setup_psk=<the password of the module's own setup network, HFT-C5G-SETUP (main/wifi.c), 8 to 63
 *                characters; default c5g- and the last six hex digits of the module's address>
 *     host=<name on the network, 1 to 31 of a-z 0-9 -; default hft-c5g>
 *     port=<TCP port of the link, default 8266>
 *     fetch=<1: fetch the strategy's inputs for the board's processor (esp01s/main/fetch.c); default 0>
 *     every=<minutes between the fetcher's cycles, 1 to 240; default 15>
 *     symbols=<the underlyings, comma-separated: 1 to 6 of 1 to 7 letters (ST_SYMBOLS, the records' 8 bytes)>
 *     apca_key=<Alpaca's key ID>          (the fetcher's market data and clock; never logged)
 *     apca_secret=<Alpaca's secret key>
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

#define HFT_SYMBOLS 6

struct hft_config {
    char     host[32];
    uint16_t port;
    uint8_t  fetch;
    uint16_t every;                     /* minutes */
    int      nsym;
    char     sym[HFT_SYMBOLS][8];
    char     apca_key[65];
    char     apca_secret[97];
};

/* Fills *out from the partition's bytes (all but the networks).  Returns 0, or -1 with *why set
 * to what is wrong (a constant string). */
int hft_config_parse(const char *buf, size_t len, struct hft_config *out, const char **why);

/* ---- the Wi-Fi networks: read only when joining one or saving one, so the passwords stay out of RAM ---------- */
#define HFT_NETS 4

struct hft_net {
    char    ssid[33];
    char    psk[97];
    char    user[65];                   /* empty: WPA/WPA2 personal or open */
    char    anon[65];
    uint8_t nocheck;
};

struct hft_nets {
    int            n;                   /* networks in net[0 .. n-1], in the settings' order */
    struct hft_net net[HFT_NETS];
    char           setup_psk[64];       /* empty: the default (main/wifi.c) */
};

/* The networks of the partition's bytes (hft_config_parse must accept them first).  Returns 0, or -1 with *why:
 * "no ssid in the settings" when there is none (the module then opens its setup network). */
int hft_nets_parse(const char *buf, size_t len, struct hft_nets *out, const char **why);

/* 0 if the module can use this network, else -1 and *why. */
int hft_net_check(const struct hft_net *net, const char **why);

/* Puts net first in the list, replacing the one with its name, or the last one if the list is full. */
void hft_nets_put(struct hft_nets *nets, const struct hft_net *net);

/* Takes the network of this name out of the list; 0, or -1 if there is none. */
int hft_nets_forget(struct hft_nets *nets, const char *ssid);

/* The settings text with nets as its networks: every other line of old (len bytes, may be NULL or not a settings
 * text: then a fresh one) kept as it is.  Returns the bytes written, the final NUL included, or 0 if they do not
 * fit in cap. */
size_t hft_config_with_nets(const char *old, size_t len, const struct hft_nets *nets, char *out, size_t cap);

/* ---- the Alpaca keys, saved from the setup page (main/status.c) ------------------------------------------------ */

/* 0 if these can be the keys: the key ID 1 to 64 characters, the secret 1 to 96, neither with a space or a control
 * character; else -1 and *why. */
int hft_keys_check(const char *key, const char *secret, const char **why);

/* The settings text with these keys as apca_key and apca_secret: every other line of old kept as it is (old as in
 * hft_config_with_nets).  Returns the bytes written, the final NUL included, or 0 if they do not fit in cap. */
size_t hft_config_with_keys(const char *old, size_t len, const char *key, const char *secret, char *out, size_t cap);

/* The key ID as the setup page shows it: its first two and last four characters (PK...ABCD), "" if there is none. */
void hft_key_hint(const char *key, char out[16]);
