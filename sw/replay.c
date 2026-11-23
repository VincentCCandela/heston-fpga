/* The board's processor drives an engine as the host does: a session recorded on the simulator
   (tb/soc/session_to_c.py, build/soc/session.h) replayed on the register bus - every write, every wait on the
   busy flags, every read compared with the simulator's word.  Into the orders ring: the words read, the words
   that differed, and the cycles the replay took. */
#include "soc.h"
#include "session.h"

int main(void) {
    uint32_t reads = 0, diffs = 0, first = 0xFFFFFFFFu;
    SOC_PROGRESS = 1;
    uint64_t t0 = soc_cycles();
    for (uint32_t k = 0; k < N_OPS; k++) {
        const op_t *op = &OPS[k];
        if (op->kind == 'W') {
            for (uint32_t i = 0; i < op->n; i++) SOC_ENG(op->addr + i) = WORDS[op->at + i];
        } else if (op->kind == 'X') {
            while (SOC_BUSY & op->addr) { }
        } else {
            for (uint32_t i = 0; i < op->n; i++) {
                uint32_t w = SOC_ENG(op->addr + i);
                reads++;
                if (w != WORDS[op->at + i]) { diffs++; if (first == 0xFFFFFFFFu) first = op->at + i; }
            }
        }
        SOC_PROGRESS = 2 + k;
    }
    uint32_t dt = (uint32_t)(soc_cycles() - t0);
    soc_put(0x52504C59u);                       /* "RPLY" */
    soc_put(reads);
    soc_put(diffs);
    soc_put(first);
    soc_put(dt);
    soc_uart_puts(diffs ? "BAD\n" : "OK\n");
    return (int)diffs;
}
