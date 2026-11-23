/* esp01s/main/config.c on the PC: reads a settings partition image from a
 * file and prints what the module would make of it.  Used by run_tests.py. */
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
    const char *why;
    FILE *f = argc > 1 ? fopen(argv[1], "rb") : NULL;
    if (f == NULL) {
        fprintf(stderr, "usage: parse_config IMAGE\n");
        return 2;
    }
    size_t n = fread(buf, 1, sizeof buf, f);
    fclose(f);
    if (hft_config_parse(buf, n, &c, &why) != 0) {
        printf("ERR %s\n", why);
        return 1;
    }
    printf("OK");
    hex("ssid", c.ssid);
    hex("psk", c.psk);
    printf(" host=%s port=%u\n", c.host, c.port);
    return 0;
}
