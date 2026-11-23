/* The strategy's program on this computer: sw/main.c with the engines over USB or the simulator (BUS: a device,
   default /dev/ttyUSB0), the records from IO_IN to IO_OUT (sw/host/io_host.c). */
#include <stdlib.h>
#include "host/bus_host.h"
int strategy_main(void);
int main(void) {
    const char *dev = getenv("BUS");
    bus_open(dev ? dev : "/dev/ttyUSB0");
    int r = strategy_main();
    bus_close();
    return r;
}
