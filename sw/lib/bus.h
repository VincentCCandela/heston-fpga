/* The engines' register bus (16-bit addresses, 32-bit words, busy flags: rtl/top/bus_bridge.v), the same calls on
   both targets of the pipeline (docs/all_on_board.md):
     - the board's processor: its window onto the bus (rtl/soc/soc.v; sw/plat_board.c);
     - this computer: the USB link's protocol to the board, or to the bit-accurate simulator through a pipe
       (sw/host/bus_host.c, tools/bus_sim.py).
   Writes may be held back until the next read or wait (this computer sends them in one transfer); a read or a
   wait sees every write before it. */
#ifndef SW_LIB_BUS_H
#define SW_LIB_BUS_H
#include <stdint.h>

void     bus_write(uint16_t addr, uint32_t v);
void     bus_write_n(uint16_t addr, const uint32_t *v, int n);       /* v[k] to addr + k */
uint32_t bus_read(uint16_t addr);
void     bus_read_n(uint16_t addr, uint32_t *v, int n);
void     bus_wait(uint32_t mask);                                    /* until (busy & mask) == 0 */
/* a read whose words land in dst by the next bus_sync, bus_read or bus_wait (this computer sends the reads queued
   so in one transfer; the board reads at once) */
void     bus_read_q(uint16_t addr, uint32_t *dst, int n);
void     bus_sync(void);

#define BUS_BUSY_ENGINE 0x01u
#define BUS_BUSY_FILTER 0x02u
#define BUS_ID      0xC000u                                          /* the build's identification */
#define BUS_CLK_HZ  0xC001u
#define BUS_CONFIG  0xC002u
#endif
