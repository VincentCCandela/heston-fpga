/*
 * signals_app.c - stand-alone ARM program that only answers the trading window.
 *
 * Use this only if you don't want to touch fw/main.c. The better option is to
 * add signals_bridge.c to fw/main.c (see signals_bridge.h): then one program
 * answers both the Live Quotes window (0xA5 packets) and the trading window
 * (0xB5-0xB7 frames), and you never have to swap programs.
 */
#include "xparameters.h"
#include "xil_types.h"
#include "xuartps.h"
#include "xuartps_hw.h"
#include "signals_bridge.h"

#define BAUD 921600               /* same as BAUD_RATE in fpga_quote.py and fw/main.c */

int main(void)
{
    static XUartPs uart;
    XUartPs_Config *cfg;
#ifdef SDT
    cfg = XUartPs_LookupConfig(STDIN_BASEADDRESS);               /* Vitis 2024+ (SDT flow) */
#else
    cfg = 0;
    for (u16 id = 0; id < XPAR_XUARTPS_NUM_INSTANCES; id++) {    /* classic flow */
        XUartPs_Config *c = XUartPs_LookupConfig(id);
        if (c && c->BaseAddress == STDIN_BASEADDRESS) cfg = c;
    }
#endif
    if (!cfg || XUartPs_CfgInitialize(&uart, cfg, cfg->BaseAddress) != XST_SUCCESS)
        return 1;
    XUartPs_SetBaudRate(&uart, BAUD);
    signals_set_uart(cfg->BaseAddress);

    for (;;)
        signals_handle(XUartPs_RecvByte(cfg->BaseAddress));   /* other bytes are ignored */
}
