/* mbedTLS's memory on the module.  With the SDK's dynamic buffers (sdkconfig.defaults:
 * CONFIG_MBEDTLS_DYNAMIC_BUFFER) a connection asks for each record's buffer as the record arrives and gives it back
 * once it has been read: up to 16.7 KB for every record of a large response, from a heap of some 40 KB.  Handed back
 * each time, that space would be cut up by the packets arriving meanwhile, and the next record's buffer refused; so
 * once the connection is open (tls_mem_keep: its handshake done) the largest is kept here and handed out again until
 * the connection has ended (tls_mem_release).  Not before: mbedtls_ssl_setup asks for a 16.7 KB buffer and gives it
 * straight back, and kept through the handshake that buffer leaves too little for checking the server's certificates
 * (two 4096-bit RSA signatures: ISRG Root YR's, and ISRG Root X1's over it).  Everything else goes to the heap as
 * before.  The record buffers are taken from the RAM that byte reads work in (DRAM) when it has room: in IRAM each
 * byte read traps.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_system.h"
#include "mbedtls/platform.h"

#include "hft.h"

#define BIG 2048                 /* a record buffer: this big or bigger */

struct tls_mem_stats g_tls;
static bool keep;                /* the connection is open: the largest record buffer kept */
static void *big;                /* the kept block (only the fetch task asks for one this big) */
static size_t big_size;
static bool big_used;

static void note(void *p, size_t len)
{
    if (p == NULL) {
        g_tls.fails++;
        g_tls.fail_len = (uint32_t)len;
        return;
    }
    uint32_t f = esp_get_free_heap_size();
    if (g_tls.free_min == 0 || f < g_tls.free_min) {
        g_tls.free_min = f;
    }
}

static void *tls_calloc(size_t n, size_t size)
{
    if (size != 0 && n > SIZE_MAX / size) {
        return NULL;
    }
    size_t len = n * size;
    void *p;
    if (len < BIG) {
        p = calloc(n, size);
        note(p, len);
        return p;
    }
    if (len > g_tls.big_max) {
        g_tls.big_max = (uint32_t)len;
    }
    if (keep && big != NULL && !big_used && len <= big_size) {
        big_used = true;
        memset(big, 0, len);
        return big;
    }
    if (keep && big != NULL && !big_used) {     /* too small: its room for a bigger one */
        heap_caps_free(big);
        big = NULL;
        big_size = 0;
    }
    p = heap_caps_calloc(1, len, MALLOC_CAP_8BIT);
    if (p == NULL) {
        p = calloc(1, len);
    }
    note(p, len);
    if (keep && p != NULL && big == NULL) {
        big = p;
        big_size = len;
        big_used = true;
    }
    return p;
}

static void tls_free(void *p)
{
    if (p == NULL) {
        return;
    }
    if (p == big) {
        big_used = false;
        if (keep) {
            return;
        }
        big = NULL;
        big_size = 0;
    }
    heap_caps_free(p);
}

void tls_mem_keep(void)
{
    keep = true;
}

void tls_mem_release(void)
{
    keep = false;
    if (big != NULL && !big_used) {
        heap_caps_free(big);
        big = NULL;
        big_size = 0;
    }
}

void tls_mem_init(void)
{
    mbedtls_platform_set_calloc_free(tls_calloc, tls_free);
}
