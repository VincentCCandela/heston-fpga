/* esp01s/test/sim_heap.c: the counted heap, and the connection being made */
#pragma once
#include <stddef.h>

struct sim_heap {
    size_t cur, peak, req_peak;          /* bytes in use, the most ever, the most in this request */
    size_t blocks, refused, refused_len; /* blocks in use; allocations refused, the last one's size */
    size_t allocs;                       /* allocations so far */
    size_t received;                     /* bytes read from the network in this request */
    unsigned stalls, drops;
    char url[1024];                      /* the request's */
};
extern struct sim_heap sim_heap;
