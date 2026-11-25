/* The board's records on their way to the computer (outq.h). */
#include "outq.h"

#ifdef OUTQ_TEST                        /* sw/host/test_outq.c: a window in memory, its clock */
#include "outq_test.h"
#else
#include "soc.h"
#define WIN_PUT(i, w) (SOC_RING(i) = (w))
#define WIN_CLOCK() SOC_CYCLES_LO
#endif

#define PACE_SHIFT 14                   /* 2^14 cycles a word: 3052 words a second */

typedef struct {
    int base, size, pos;                /* the lane's words in the window; where the next one goes */
    uint32_t end, num;                  /* the words written, the next record's number */
    int tokens;                         /* the words that may go out now */
    uint32_t at;                        /* the clock to which tokens counts */
    uint32_t *buf;                      /* the records that wait: words, oldest at head */
    int cap, head, used;
} lane_t;

static lane_t L[OUTQ_LANES];
static uint32_t seq, dropped;
static int waiting;                     /* the words that wait, both lanes */

void outq_start(uint32_t run) {
    static const int base[OUTQ_LANES] = {OUTQ_BASE0, OUTQ_BASE1}, size[OUTQ_LANES] = {OUTQ_SIZE0, OUTQ_SIZE1};
    WIN_PUT(OUTQ_H_MAGIC, 0);
    for (int i = OUTQ_H_RUN; i < OUTQ_HDR; i++) WIN_PUT(i, 0);
    seq = dropped = 0;
    waiting = 0;
    for (int i = 0; i < OUTQ_LANES; i++) {
        lane_t *l = &L[i];
        l->base = base[i]; l->size = size[i]; l->pos = 0;
        l->end = l->num = 0;
        l->tokens = size[i] / 2; l->at = WIN_CLOCK();
        l->buf = 0; l->cap = l->head = l->used = 0;
    }
    WIN_PUT(OUTQ_H_RUN, run);
    WIN_PUT(OUTQ_H_MAGIC, OUTQ_MAGIC);
}

/* a whole record of n words, the first k of them at w, the rest at w2 */
static void publish(int i, const uint32_t *w, int k, const uint32_t *w2, int n) {
    lane_t *l = &L[i];
    WIN_PUT(OUTQ_H_CLAIM0 + i, l->end + (uint32_t)n);
    int pos = l->pos;
    for (int j = 0; j < n; j++) {
        WIN_PUT(l->base + pos, j < k ? w[j] : w2[j - k]);
        if (++pos == l->size) pos = 0;
    }
    l->pos = pos;
    l->end += (uint32_t)n;
    WIN_PUT(OUTQ_H_END0 + i, l->end);
}

static int refill(lane_t *l) {
    uint32_t k = (WIN_CLOCK() - l->at) >> PACE_SHIFT;
    if (k) {
        l->at += k << PACE_SHIFT;
        l->tokens = k >= (uint32_t)(l->size / 2 - l->tokens) ? l->size / 2 : l->tokens + (int)k;
    }
    return l->tokens;
}

static void out_first(int i) {          /* the first record that waits */
    lane_t *l = &L[i];
    int n = (int)(l->buf[l->head] & 0xFFFFu) + OUTQ_HEAD + OUTQ_TAIL, k = l->cap - l->head;
    if (k > n) k = n;
    publish(i, l->buf + l->head, k, l->buf, n);
    l->head += n;
    if (l->head >= l->cap) l->head -= l->cap;
    l->used -= n;
    waiting -= n;
    l->tokens -= n;
}

void outq_pump(void) {
    if (!waiting) return;
    int before = waiting;
    for (int i = 0; i < OUTQ_LANES; i++) {
        lane_t *l = &L[i];
        while (l->used && refill(l) >= (int)(l->buf[l->head] & 0xFFFFu) + OUTQ_HEAD + OUTQ_TAIL) out_first(i);
    }
    if (waiting != before) WIN_PUT(OUTQ_H_WAITING, (uint32_t)waiting);
}

void outq_lend(uint32_t *mem, int words) {
    if (L[0].cap) return;
    int k = words / 4;                  /* orders: a quarter */
    L[0].buf = mem;
    L[0].cap = k;
    L[1].buf = mem + k;
    L[1].cap = words - k;
    for (int i = 0; i < OUTQ_LANES; i++) L[i].head = L[i].used = 0;
}

void outq_return(void) {
    for (int i = 0; i < OUTQ_LANES; i++) {
        while (L[i].used) out_first(i);
        if (L[i].tokens < 0) L[i].tokens = 0;
        L[i].cap = 0;
        L[i].buf = 0;
    }
    WIN_PUT(OUTQ_H_WAITING, 0);
}

void outq_record(int i, int type, uint32_t *f, int payload) {
    lane_t *l = &L[i];
    int n = payload + OUTQ_HEAD + OUTQ_TAIL;
    f[0] = OUTQ_MARK << 24 | (uint32_t)type << 16 | (uint32_t)payload;
    f[1] = l->num++;
    f[2] = seq++;
    f[3] = WIN_CLOCK();
    uint32_t h = OUTQ_HASH0;
    for (int j = 0; j < n - 1; j++) h = (h ^ f[j]) * OUTQ_PRIME;
    f[n - 1] = h;
    if (!l->cap) {                      /* nowhere to wait */
        refill(l);
        publish(i, f, n, f, n);
        l->tokens = l->tokens > n ? l->tokens - n : 0;
        return;
    }
    if (n > l->cap - l->used || n > l->size / 2) {      /* no room: its number will be missing */
        WIN_PUT(OUTQ_H_DROPPED, ++dropped);
        return;
    }
    int p = l->head + l->used;
    if (p >= l->cap) p -= l->cap;
    for (int j = 0; j < n; j++) {
        l->buf[p] = f[j];
        if (++p == l->cap) p = 0;
    }
    l->used += n;
    waiting += n;
    WIN_PUT(OUTQ_H_WAITING, (uint32_t)waiting);
    outq_pump();
}
