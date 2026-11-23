/* The board's processor, first light: every part of its address map once.  The results go into the orders ring
   (the host reads them) and "OK" or "BAD" out of the UART to the ESP-01S. */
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
    SOC_PROGRESS = 0x600D;
    return (int)bad;
}
