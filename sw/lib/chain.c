/* The chain's expiries (sw/lib/chain.h). */
#include "chain.h"

void chain_index(chain_t *ch) {
    ch->nexp = 0;
    for (int i = 0; i < ch->nq; i++) {
        int64_t e = ch->q[i].expiry;
        int j = 0;
        while (j < ch->nexp && ch->exp[j] != e) j++;
        if (j == ch->nexp && ch->nexp < CHAIN_EXP_MAX) ch->exp[ch->nexp++] = e;
    }
    for (int i = 1; i < ch->nexp; i++) {
        int64_t v = ch->exp[i];
        int j = i - 1;
        while (j >= 0 && ch->exp[j] > v) { ch->exp[j + 1] = ch->exp[j]; j--; }
        ch->exp[j + 1] = v;
    }
}
