/*
 * signals_bridge.c - UART frames from the trading window <-> signals_axi registers.
 *
 * Frames (multi-byte values little-endian). The first bytes differ from the
 * live-quote packets (0xA5), so both share one UART and one ARM program:
 *   B5 op a0[4] a1[4] a2[4] a3[4]   run a command   -> 5B op cycles[2] n words[4*n]
 *   B6 addr value[4]                config write    (no reply)
 *   B7                              ping            -> B7 status[4] reg40[4]
 */
#include "xparameters.h"
#include "xil_io.h"
#include "xuartps_hw.h"
#include "signals_bridge.h"
#define SIGNALS_BASE 0x40000000      /* SIGNALS_BASE, written by build_signals.tcl */

#define SIG_CMD    0xB5
#define SIG_CFG    0xB6
#define SIG_PING   0xB7
#define SIG_REPLY  0x5B
#define REG(off)   (SIGNALS_BASE + (off))

static u32 uart = STDIN_BASEADDRESS;

void signals_set_uart(u32 base) { uart = base; }

static u8   rx(void)     { return XUartPs_RecvByte(uart); }
static void tx(u8 b)     { XUartPs_SendByte(uart, b); }
static u32  rx32(void)
{
    u32 v = rx();
    v |= (u32)rx() << 8;
    v |= (u32)rx() << 16;
    v |= (u32)rx() << 24;
    return v;
}
static void tx32(u32 v)  { tx(v); tx(v >> 8); tx(v >> 16); tx(v >> 24); }

/* Result registers sent back for each opcode (see signals_axi.v). */
static const u8 R_QUOTE[] = {0x80, 0x84, 0x88, 0x8C, 0x90, 0x94, 0x98};
static const u8 R_FLOW[]  = {0x9C, 0xA0, 0xA4};
static const u8 R_PAIR[]  = {0xA8, 0xAC, 0xB0, 0xB4, 0xB8, 0xBC};
static const u8 R_ETF[]   = {0xC0, 0xC4, 0xC8};
static const u8 R_CHAIN[] = {0xCC, 0xD0, 0xD4};

static const u8 *result_regs(u8 op, int *n)
{
    switch (op) {
    case 1:          *n = sizeof R_QUOTE; return R_QUOTE;
    case 2: case 3:  *n = sizeof R_FLOW;  return R_FLOW;
    case 5:          *n = sizeof R_PAIR;  return R_PAIR;
    case 7:          *n = sizeof R_ETF;   return R_ETF;
    case 10:         *n = sizeof R_CHAIN; return R_CHAIN;
    default:         *n = 0;              return 0;
    }
}

int signals_handle(u8 h)
{
    if (h == SIG_CFG) {
        u8 addr = rx();
        u32 v = rx32();
        Xil_Out32(REG(addr), v);
        return 1;
    }
    if (h == SIG_PING) {
        tx(SIG_PING);
        tx32(Xil_In32(REG(0x00)));
        tx32(Xil_In32(REG(0x40)));
        return 1;
    }
    if (h != SIG_CMD)
        return 0;

    u8 op = rx();
    u32 a0 = rx32(), a1 = rx32(), a2 = rx32(), a3 = rx32();
    Xil_Out32(REG(0x04), a0);
    Xil_Out32(REG(0x08), a1);
    Xil_Out32(REG(0x0C), a2);
    Xil_Out32(REG(0x10), a3);

    u32 seq0 = Xil_In32(REG(0x00)) >> 16;
    Xil_Out32(REG(0x00), op);                      /* start */
    u32 st;
    do {
        st = Xil_In32(REG(0x00));
    } while ((st & 1) || (st >> 16) == seq0);      /* busy, or not finished yet */

    u32 cycles = Xil_In32(REG(0x14));
    int n;
    const u8 *regs = result_regs(op, &n);
    tx(SIG_REPLY);
    tx(op);
    tx(cycles);
    tx(cycles >> 8);
    tx((u8)n);
    for (int i = 0; i < n; i++)
        tx32(Xil_In32(REG(regs[i])));
    return 1;
}
