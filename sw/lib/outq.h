/* The board's records on their way to the computer: the orders ring's memory (rtl/soc/soc.v: 512 words, written by
   the processor, read by the computer over USB at any time) as two ring buffers the processor writes without ever
   waiting for a reader.  The oldest words are overwritten, read or not; the computer (tools/board_listen.c) keeps its
   own place, and knows from the counts and the records' numbers what it missed, if anything.

       lane 0: orders, cancels, fills, closes          lane 1: the rest (candidates, books, notes, the cycle's end)

   The window's first words, then the lanes:

       0  OUTQ_MAGIC once a program that writes this way runs       4, 5  the words claimed, lane 0 and 1 (about to be
       1  the program's run (another at every start)                      written: those OUTQ_SIZE before are going)
       2, 3  the words written, lane 0 and 1, since the start       6  the records dropped here (no room to wait in)
             (always a whole record)                                7  the words waiting here

   Word n of a lane (n from 0, since the start) is at base + n mod size.  The processor counts a record's words as
   claimed, writes them, then counts them as written.  A reader takes the words up to the written count, then reads
   the claimed count: word n was whole if claimed - n <= size.

   A record:  OUTQ_MARK << 24 | type << 16 | payload words;  its number in its lane;  its number among all;  the
   processor's clock (cycles, low 32 bits) when it was made;  the payload;  a hash of all the words before.

   So that a reader who looks every few milliseconds misses nothing, the records come at a pace: a lane's size in
   about 80 ms, half of it at once.  Those that come faster wait in memory lent for it (outq_lend: the surface's rows,
   free from the first candidate to the next surface) and go out as the processor passes by (outq_pump: while it waits
   for the module's bytes or an engine); without that memory they go out at once.  The processor never waits. */
#ifndef SW_LIB_OUTQ_H
#define SW_LIB_OUTQ_H
#include <stdint.h>

#define OUTQ_MAGIC 0x31515242u          /* "BRQ1" */
#define OUTQ_MARK 0xB5u
#define OUTQ_WINDOW 512
enum { OUTQ_H_MAGIC, OUTQ_H_RUN, OUTQ_H_END0, OUTQ_H_END1, OUTQ_H_CLAIM0, OUTQ_H_CLAIM1, OUTQ_H_DROPPED, OUTQ_H_WAITING,
       OUTQ_HDR };
#define OUTQ_LANES 2
#define OUTQ_BASE0 8
#define OUTQ_SIZE0 248
#define OUTQ_BASE1 256
#define OUTQ_SIZE1 256
#define OUTQ_HEAD 4                     /* a record's words before its payload, */
#define OUTQ_TAIL 1                     /* and after it */
#define OUTQ_HASH0 2166136261u          /* h = (h ^ word) * OUTQ_PRIME, over the words before the hash */
#define OUTQ_PRIME 16777619u

void outq_start(uint32_t run);
/* a record: OUTQ_HEAD words of room, its payload, OUTQ_TAIL words of room */
void outq_record(int lane, int type, uint32_t *frame, int payload_words);
void outq_lend(uint32_t *mem, int words);   /* room to wait in, until outq_return (lent already: nothing) */
void outq_return(void);                     /* what waits goes out at once, the memory is the caller's again */
void outq_pump(void);                       /* what waits goes out, as the pace allows */
#endif
