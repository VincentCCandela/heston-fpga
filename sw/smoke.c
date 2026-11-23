/* The board's processor, first light: every part of its address map once.  The results go into the orders ring
   (the host reads them): "SOC!", the build's ID from the system registers and through the engines' bus, the
   clock, sqrt(2) * 1e9, the cycles of an empty loop, the failures (a bit each), then what came back on the
   module's line after "OK" or "BAD" went out on it (how many bytes, the bytes, the UART's status). */
#include <math.h>
#include "soc.h"

static volatile uint32_t scratch[64];

int main(void) {
    uint32_t bad = 0;
    SOC_PROGRESS = 0x11;
    uint32_t id_sys = SOC_ID;
    uint32_t id_bus = SOC_ENG(0xC000);          /* the top level's ID register, through the engines' bus */
    uint32_t clk = SOC_ENG(0xC001);
    if (id_sys != id_bus) bad |= 1;
    for (uint32_t i = 0; i < 64; i++) scratch[i] = i * 0x9E3779B9u;
    for (uint32_t i = 0; i < 64; i++) if (scratch[i] != i * 0x9E3779B9u) bad |= 2;
    volatile uint32_t a = 123456789u, b = 9876u;
    if (a * b != 3783503396u || a / b != 12500u || a % b != 6789u) bad |= 4;      /* the M extension */
    volatile double x = 2.0;
    double r = sqrt(x) * 1e9;                   /* soft float, libm */
    if ((uint32_t)r != 1414213562u) bad |= 8;
    uint64_t t0 = soc_cycles();
    for (volatile int i = 0; i < 100; i++) { }
    uint32_t dt = (uint32_t)(soc_cycles() - t0);
    soc_put(0x534F4321u);                       /* "SOC!" */
    soc_put(id_sys);
    soc_put(id_bus);
    soc_put(clk);
    soc_put((uint32_t)r);
    soc_put(dt);
    soc_put(bad);
    soc_uart_puts(bad ? "BAD\n" : "OK\n");
    /* what comes back on the module's line within 0.4 ms: with the testbench's loopback the bytes just sent; on
       the board whatever the ESP-01S sends (nothing, from the relay firmware with no client) */
    uint32_t n_echo = 0, echo = 0;
    uint64_t t1 = soc_cycles();
    while (n_echo < 4 && soc_cycles() - t1 < 20000u) {
        uint32_t c = SOC_UART_RX;
        if (c & 0x100u) { echo = (echo << 8) | (c & 0xFFu); n_echo++; }
    }
    soc_put(n_echo);
    soc_put(echo);
    soc_put(SOC_UART_STATUS);
    SOC_PROGRESS = 0x600D;
    return (int)bad;
}
