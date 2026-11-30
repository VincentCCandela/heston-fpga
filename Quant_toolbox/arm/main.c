/*
 * ARM (bare-metal) bridge: laptop <-> built-in USB-UART <-> quote engine in the FPGA.
 *
 * The board's USB-UART is wired to the ARM's UART, not to the FPGA fabric, so
 * this loop receives packets, writes them into the quote_axi registers, and
 * sends the answer back.
 *
 * Packet from the laptop (7 bytes):
 *     0xA5 | type | value (int32, little-endian) | checksum (XOR of type + value bytes)
 * Reply to every packet (11 bytes):
 *     0x5A | type|0x80 | value (int32 LE) | board_ns (uint32 LE) | checksum (XOR of bytes 1..9)
 *
 * Types:
 *     0x01 PRICE  value = S (Q16.16)      reply value = C_now (Q16.16)
 *     0x02 S_REF  0x03 C_REF  0x04 DELTA  0x05 GAMMA
 *                 value = register value  reply value = register read back
 *     0x06 PING   value ignored           reply value = ID (0x51554F54 = "QUOT")
 *     0x7F bad checksum / unknown type    (sent by the board)
 * board_ns = time on the board from packet received to answer ready.
 */

#include <stddef.h>
#include "xparameters.h"
#include "xuartps.h"
#include "xil_io.h"
#include "xiltimer.h"

/* Address of quote_axi: must match the Address Editor in Vivado */
#define QUOTE_BASE   0x43C00000U
#define BAUD_RATE    921600U

#define REG_ID     0x00
#define REG_S      0x04
#define REG_S_REF  0x08
#define REG_C_REF  0x0C
#define REG_DELTA  0x10
#define REG_GAMMA  0x14
#define REG_C_NOW  0x18
#define REG_SEQ    0x1C

#define SYNC_IN    0xA5
#define SYNC_OUT   0x5A

static XUartPs uart;
static u32 uart_base;

static u8 rx(void)          { return XUartPs_RecvByte(uart_base); }
static void tx(u8 b)        { XUartPs_SendByte(uart_base, b); }
static u32 rd(u32 off)      { return Xil_In32(QUOTE_BASE + off); }
static void wr(u32 off, u32 v) { Xil_Out32(QUOTE_BASE + off, v); }

static void reply(u8 type, u32 value, u32 ns)
{
    u8 p[11];
    p[0] = SYNC_OUT;
    p[1] = type | 0x80;
    for (int i = 0; i < 4; i++) {
        p[2 + i] = (value >> (8 * i)) & 0xFF;
        p[6 + i] = (ns >> (8 * i)) & 0xFF;
    }
    u8 chk = 0;
    for (int i = 1; i < 10; i++) chk ^= p[i];
    p[10] = chk;
    for (int i = 0; i < 11; i++) tx(p[i]);
}

static int init_uart(void)
{
    XUartPs_Config *cfg;
#ifdef SDT
    cfg = XUartPs_LookupConfig(STDOUT_BASEADDRESS);          /* Vitis 2023.2 and later */
#else
    cfg = XUartPs_LookupConfig(XPAR_XUARTPS_0_DEVICE_ID);    /* older Vitis */
#endif
    if (cfg == NULL) return XST_FAILURE;
    if (XUartPs_CfgInitialize(&uart, cfg, cfg->BaseAddress) != XST_SUCCESS) return XST_FAILURE;
    if (XUartPs_SetBaudRate(&uart, BAUD_RATE) != XST_SUCCESS) return XST_FAILURE;
    uart_base = cfg->BaseAddress;
    return XST_SUCCESS;
}

int main(void)
{
    if (init_uart() != XST_SUCCESS)
        while (1) ;                        /* no UART: nothing we can report */

    for (;;) {
        /* 1. wait for the sync byte, then read the rest of the packet */
        if (rx() != SYNC_IN) continue;
        u8 p[6];
        for (int i = 0; i < 6; i++) p[i] = rx();

        XTime t0, t1;
        XTime_GetTime(&t0);

        u8 chk = p[0] ^ p[1] ^ p[2] ^ p[3] ^ p[4];
        u8 type = p[0];
        u32 value = p[1] | (p[2] << 8) | (p[3] << 16) | ((u32)p[4] << 24);
        u32 out;

        if (chk != p[5]) {
            reply(0x7F, 0, 0);
            continue;
        }

        /* 2. do the work */
        switch (type) {
        case 0x01: {                       /* PRICE: start update, wait for SEQ to change */
            u32 seq = rd(REG_SEQ);
            wr(REG_S, value);
            while (rd(REG_SEQ) == seq) ;
            out = rd(REG_C_NOW);
            break;
        }
        case 0x02: wr(REG_S_REF, value); out = rd(REG_S_REF); break;
        case 0x03: wr(REG_C_REF, value); out = rd(REG_C_REF); break;
        case 0x04: wr(REG_DELTA, value); out = rd(REG_DELTA); break;
        case 0x05: wr(REG_GAMMA, value); out = rd(REG_GAMMA); break;
        case 0x06: out = rd(REG_ID); break;
        default:   reply(0x7F, 0, 0); continue;
        }

        /* 3. answer, with the time spent on the board */
        XTime_GetTime(&t1);
        u32 ns = (u32)(((t1 - t0) * 1000000000ULL) / COUNTS_PER_SECOND);
        reply(type, out, ns);
    }
}
