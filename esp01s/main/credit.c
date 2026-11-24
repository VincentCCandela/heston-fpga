/* The processor's counts (credit.h). */
#include "credit.h"

#include <string.h>

void credit_init(struct credit *k)
{
    memset(k, 0, sizeof *k);
}

static void count(struct credit *k, int start, uint16_t c, uint16_t w)
{
    if (start) {                                    /* a new program: what was sent before is not its */
        k->starts++;
        k->synced = false;
        k->idle_seen = false;
        k->abort = true;
    }
    if (!k->synced) {
        if (k->idle_seen && c == k->idle_c) {       /* idle a second: nothing on its way */
            k->synced = true;
            k->sent = c;
            k->c = c;
            k->w = w;
        } else {
            k->idle_seen = true;
            k->idle_c = c;
        }
        return;
    }
    uint16_t out = (uint16_t)(k->sent - c);         /* sent and not yet read */
    if (out > w) {                                  /* more read than sent: not the module's bytes */
        k->foreign++;
        k->synced = false;
        k->idle_seen = true;
        k->idle_c = c;
        k->abort = true;
        return;
    }
    k->c = c;
    k->w = w;
}

void credit_feed(struct credit *k, const uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        uint8_t b = p[i];
        if (k->ncmd == 0) {
            if (b == 'Y') {
                k->yes++;
            } else if (b == 'K' || b == 'S') {
                k->cmd[k->ncmd++] = b;
            }                                       /* anything else: in step again at the next command */
            continue;
        }
        k->cmd[k->ncmd++] = b;
        if (k->ncmd == 5) {
            k->ncmd = 0;
            count(k, k->cmd[0] == 'S', (uint16_t)(k->cmd[1] | k->cmd[2] << 8), (uint16_t)(k->cmd[3] | k->cmd[4] << 8));
        }
    }
}

uint32_t credit_room(const struct credit *k)
{
    if (!k->synced) {
        return 0;
    }
    uint16_t out = (uint16_t)(k->sent - k->c);
    return out < k->w ? (uint32_t)(k->w - out) : 0;
}

void credit_sent(struct credit *k, uint32_t n)
{
    k->sent += n;
}
