/* esp01s/main/config.c on the PC: reads a settings partition image from a
 * file and prints what the module would make of it (its first network, and the
 * other networks' names).  Used by run_tests.py. */
#include <stdio.h>
#include <string.h>

#include "config.h"

static void hex(const char *label, const char *s)
{
    printf(" %s=", label);
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        printf("%02x", *p);
    }
}

int main(int argc, char **argv)
{
    static char buf[HFT_CONFIG_SIZE];
    struct hft_config c;
    struct hft_nets nets;
    const char *why;
    FILE *f = argc > 1 ? fopen(argv[1], "rb") : NULL;
    if (f == NULL) {
        fprintf(stderr, "usage: parse_config IMAGE\n");
        return 2;
    }
    size_t n = fread(buf, 1, sizeof buf, f);
    fclose(f);
    if (hft_config_parse(buf, n, &c, &why) != 0 || hft_nets_parse(buf, n, &nets, &why) != 0) {
        printf("ERR %s\n", why);
        return 1;
    }
    printf("OK");
    hex("ssid", nets.net[0].ssid);
    hex("psk", nets.net[0].psk);
    printf(" host=%s port=%u nets=%d", c.host, c.port, nets.n);
    hex("user", nets.net[0].user);
    hex("anon", nets.net[0].anon);
    printf(" nocheck=%d", nets.net[0].nocheck);
    for (int i = 1; i < nets.n; i++) {
        char k[16];
        snprintf(k, sizeof k, "ssid%d", i);
        hex(k, nets.net[i].ssid);
    }
    hex("setup_psk", nets.setup_psk);
    printf("\n");
    return 0;
}
