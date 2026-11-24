/* The pipeline's input and output streams, the same calls on both targets (docs/all_on_board.md):
     - the board: the input bytes from the module's receive buffer (the ESP-01S, or the computer feeding a recorded
       cycle through rtl/soc/soc.v's 0xB000 window), the output records into the orders ring (sw/plat_board.c);
     - this computer: a file each (sw/host/main_host.c).
   An output record: a word {u16 type, u16 payload words}, then the payload, packed field by field little-endian
   with no padding (sw/lib/cycle.c out_*), so that the computer decodes the same bytes from either build
   (host/hestonfpga/board_records.py). */
#ifndef SW_LIB_IO_H
#define SW_LIB_IO_H
#include <stdint.h>

int  io_getc(void);                      /* the next input byte; -1 at the end of the input (this computer) */
void io_put_word(uint32_t w);            /* an output word */
uint64_t io_clock(void);                 /* a clock: cycles on the board, nanoseconds here */
uint64_t io_clock_per_ms(void);
void io_progress(uint32_t w);            /* the board's progress word; nothing here */
void io_sync(void);                      /* a REC_SYNC has been read: the board tells the module ('Y'); nothing here */
#endif
