/*
 * signals_bridge.h - the trading window's commands, as an add-on to fw/main.c.
 *
 * In fw/main.c, where the main loop reads the first byte of a packet:
 *
 *     #include "signals_bridge.h"
 *     ...
 *     u8 b = <read one byte>;
 *     if (signals_handle(b)) continue;     // 0xB5/0xB6/0xB7: a trading-window frame, fully handled
 *     if (b != 0xA5) continue;             // your existing quote packets, unchanged
 *     ...
 *
 * Call signals_set_uart(base) once at start-up if your UART isn't the
 * stdin/stdout one (it normally is).
 */
#ifndef SIGNALS_BRIDGE_H
#define SIGNALS_BRIDGE_H
#include "xil_types.h"

void signals_set_uart(u32 base);
int  signals_handle(u8 first_byte);   /* 1 = this byte started a signals frame and it's been answered */

#endif
