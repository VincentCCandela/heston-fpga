/* The module's receive buffer fed by the host (rtl/soc/soc.v's 0xB000 window, host/hestonfpga/cpu.py feed): the
   processor reads 256 bytes from it, as it reads the ESP-01S's, and puts into the orders ring "INJ!", how many came,
   their FNV-1a hash and the first eight. */
#include "soc.h"

int main(void) {
    uint8_t got[256];
    uint32_t n = 0;
    uint64_t t0 = soc_cycles();
    while (n < 256 && soc_cycles() - t0 < 50000000u) {
        uint32_t c = SOC_UART_RX;
        if (c & 0x100u) got[n++] = (uint8_t)c;
    }
    uint32_t h = 2166136261u;
    for (uint32_t i = 0; i < n; i++) { h ^= got[i]; h *= 16777619u; }
    soc_put(0x214A4E49u);                       /* "INJ!" */
    soc_put(n);
    soc_put(h);
    soc_put(got[0] | got[1] << 8 | got[2] << 16 | (uint32_t)got[3] << 24);
    soc_put(got[4] | got[5] << 8 | got[6] << 16 | (uint32_t)got[7] << 24);
    return 0;
}
