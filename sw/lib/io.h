/* The pipeline's input and output streams, the same calls on both targets (docs/all_on_board.md):
     - the board: the input bytes from the module's receive buffer (the ESP-01S, or the computer feeding a recorded
       cycle through rtl/soc/soc.v's 0xB000 window), the output records into the ring buffers the computer reads
       (sw/lib/outq.h, sw/plat_board.c: never waiting for it);
     - this computer: a file each (sw/host/io_host.c): a record there is a word {u16 type, u16 payload words}, then its
       payload.
   A record's payload is packed field by field, little-endian with no padding (sw/lib/cycle.c), so that the computer
   decodes the same bytes from either build (host/hestonfpga/board_records.py, tools/board_listen.c). */
#ifndef SW_LIB_IO_H
#define SW_LIB_IO_H
#include <stdint.h>

#define IO_HEAD 4                        /* the words of room io_record wants before a payload, */
#define IO_TAIL 1                        /* and after it */

int  io_getc(void);                      /* the next input byte; -1 at the end of the input (this computer) */
void io_start(void);                     /* once, before the first record */
/* a record: IO_HEAD words of room, its payload, IO_TAIL words of room; urgent: an order, a cancel, a fill, a close */
void io_record(int type, int urgent, uint32_t *frame, int payload_words);
void io_lend(void *mem, int bytes);      /* memory the records may wait in, until io_return */
void io_return(void);
void io_put_word(uint32_t w);            /* an output word (the timing programs': sw/timing.c) */
uint64_t io_clock(void);                 /* a clock: cycles on the board, nanoseconds here */
uint64_t io_clock_per_ms(void);
void io_progress(uint32_t w);            /* the board's progress word; nothing here */
void io_sync(void);                      /* a REC_SYNC has been read: the board tells the module ('Y'); nothing here */
void io_again(void);                     /* a cycle is over: the board asks the module for the next one; nothing here */
void io_screen(int at, const char *text, int n);   /* n characters into the board's status screen at 256 page +
                                                      32 row + column (sw/lib/screen.c); nothing here */

/* the records that wait go out as the processor passes by (sw/lib/outq.c); nothing in the other programs */
#ifdef OUTQ
void outq_pump(void);
#define IO_IDLE() outq_pump()
#else
#define IO_IDLE() ((void)0)
#endif
#endif
