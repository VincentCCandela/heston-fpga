/* The pipeline's bus on this computer (sw/host/bus_host.c). */
#ifndef SW_HOST_BUS_HOST_H
#define SW_HOST_BUS_HOST_H
#include <stdint.h>

typedef struct { uint64_t bytes_tx, bytes_rx, transfers; } bus_stats_t;
extern bus_stats_t bus_stats;

void bus_open(const char *spec);                /* "/dev/ttyUSB0[@baud]" or "sim:heston|bates|lsv|rb" */
void bus_close(void);
#endif
