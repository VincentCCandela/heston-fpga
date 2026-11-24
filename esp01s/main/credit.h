/* What the board's processor lets the module send (sw/plat_board.c has the other end): it tells its count of bytes
 * read and the room past them,
 *
 *     'K' c0 c1 w0 w1     read so far c (mod 65536), room w: at most w bytes sent and not yet read
 *     'S' c0 c1 w0 w1     the same, the first after its program starts
 *     'Y'                 a REC_SYNC read: everything before it is done
 *
 * every time it has read half the room and every second while nothing arrives.  The module's count of bytes sent
 * is taken from the processor's only when the processor is idle: two counts in a row the same, a second apart, so
 * that nothing is on its way.  That happens at the module's start, after the processor's ('S'), and after a count
 * the module did not cause - more read than it sent: the computer feeding the processor (host/hestonfpga/cpu.py),
 * or a byte lost - each of which also stops a cycle being sent (abort).  Nothing here depends on the SDK:
 * esp01s/test/test_credit.c runs it against sw/plat_board.c on the PC.
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

struct credit {
    bool synced;                 /* sent and the processor's count are the same count */
    bool idle_seen;              /* a count arrived while unsynced: idle_c */
    uint16_t idle_c;
    uint16_t c, w;               /* the newest count and room */
    uint32_t sent;               /* bytes sent (compared mod 65536) */
    bool abort;                  /* the cycle being sent is lost: the processor restarted, or another feeds it */
    uint32_t yes;                /* REC_SYNCs answered ('Y') */
    uint32_t starts, foreign;    /* 'S' seen; counts that were not the module's */
    int ncmd;
    uint8_t cmd[5];
};

void     credit_init(struct credit *k);
void     credit_feed(struct credit *k, const uint8_t *p, size_t n);   /* the processor's bytes */
uint32_t credit_room(const struct credit *k);                         /* bytes that may be sent now */
void     credit_sent(struct credit *k, uint32_t n);
