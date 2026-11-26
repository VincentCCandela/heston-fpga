/* The strategy's candidates in C (sw/lib/strategy.c st_candidates) on books the Python built (tools/
   check_strategy_c.py writes them): the legs with their prices and deltas, the chances, the at-the-money vols,
   the realized vol, the events and ex-dates.  Prints every candidate: its book, expiry, kind, legs, numbers and
   the bits of what keeps it out; with a moment, the orders too, each book's entered once it is built (st_book_done).
       test_strategy_logic BOOKS [NOW] */
#include <stdio.h>
#include <string.h>
#include "lib/strategy.h"

static strategy_t S;
static chain_t chs[ST_SYMBOLS];
static desk_t desks[ST_SYMBOLS];

static void emit(int type, const void *data, int len) {
    if (type == OUT_ORDER) {
        const order_t *o = data;
        printf("O %s %lld %d %d %d %.17g %.17g", o->sym, (long long)o->expiry, o->kind, o->qty, o->nl, o->limit, o->width);
        for (int i = 0; i < o->nl; i++)
            printf(" %d:%d:%d:%.17g", o->legs[i].side, o->legs[i].call, o->legs[i].id.strike_milli, o->targets[i]);
        printf("\n");
        return;
    }
    if (type != OUT_CANDIDATE) return;
    const cand_t *c = data;
    const char *sym = c->kept ? S.books[c->book].sym : S.work.sym;
    const leg_t *legs = c->kept ? S.books[c->book].legs : S.work.legs;
    printf("C %s %lld %d %d", sym, (long long)c->expiry, c->kind, c->nl);
    for (int i = 0; i < c->nl; i++) {
        const leg_t *l = &legs[c->leg[i]];
        printf(" %d:%d:%d", c->side[i], l->call, l->id.strike_milli);
    }
    printf(" %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %u\n", c->mid0, c->nat0, c->fair0, c->fair1,
           c->width, c->p_max, c->p_loss, c->p_full, c->vrp, c->why);
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    FILE *f = fopen(argv[1], "r");
    if (!f) { perror(argv[1]); return 2; }
    st_config cfg;
    st_default_config(&cfg);
    st_init(&S, &cfg, emit, 0, 1);
    int entries = argc > 2;                             /* the entries at this moment (New York, trading) */
    if (entries) {
        long long now = 0;
        sscanf(argv[2], "%lld", &now);
        st_cycle_begin(&S, now, 1, 0);                  /* trading, the session's close 16:00 */
    }
    char tag[16];
    while (fscanf(f, " %15s", tag) == 1) {
        if (!strcmp(tag, "BOOK")) {
            book_t *b = &S.work;
            memset(b, 0, sizeof *b);
            long long now;
            if (fscanf(f, " %7s %lld %lf %lf %lf", b->sym, &now, &b->spot, &b->S1, &b->rv) != 5) return 3;
            b->chain_now = now;
            chs[S.nbooks].now = now;
            desks[S.nbooks].ch = &chs[S.nbooks];
            b->ok = 1;
        } else if (!strcmp(tag, "WIN")) {
            book_t *b = &S.work;
            long long e;
            if (fscanf(f, " %lld", &e) != 1) return 3;
            b->win[b->nwin++] = e;
        } else if (!strcmp(tag, "LEG")) {
            book_t *b = &S.work;
            leg_t *l = &b->legs[b->nlegs++];
            memset(l, 0, sizeof *l);
            long long e;
            int day, sm, call, held, src;
            double oi, vol;
            if (fscanf(f, " %d %d %d %lld %lf %lf %lf %lf %lf %lf %d %lf %lf %lf %d", &day, &sm, &call, &e, &l->T, &l->K,
                       &l->bid, &l->ask, &oi, &vol, &held, &l->fair0, &l->fair1, &l->delta, &src) != 15) return 3;
            l->id = (opt_id){day, sm, (uint8_t)call};
            l->expiry = e; l->call = (uint8_t)call; l->held = (uint8_t)held; l->source = (uint8_t)src;
            l->oi = (uint32_t)oi; l->vol = (uint32_t)vol;
        } else if (!strcmp(tag, "ABOVE")) {
            book_t *b = &S.work;
            long long e;
            if (fscanf(f, " %lld %lf %lf", &e, &b->ab_K[b->nab], &b->ab_P[b->nab]) != 3) return 3;
            b->ab_e[b->nab++] = e;
        } else if (!strcmp(tag, "ATM")) {
            book_t *b = &S.work;
            if (fscanf(f, " %lf %lf", &b->atm_T[b->natm], &b->atm_w[b->natm]) != 2) return 3;
            b->natm++;
        } else if (!strcmp(tag, "EVENT")) {
            book_t *b = &S.work;
            long long e;
            if (fscanf(f, " %lld", &e) != 1) return 3;
            b->ev[b->nev++] = (st_event){e, 0.0, 0};
        } else if (!strcmp(tag, "EXDATE")) {
            book_t *b = &S.work;
            long long e;
            if (fscanf(f, " %lld", &e) != 1) return 3;
            b->exdates[b->nex++] = e;
        } else if (!strcmp(tag, "END")) {
            st_candidates(&S, &desks[S.nbooks]);
            st_keep_book(&S);
            if (entries) st_book_done(&S);              /* no orders yet to poll, nothing held: its entries */
        }
    }
    if (entries) {
        st_cycle_end(&S, 0, 0);
        return 0;
    }
    for (int i = 0; i < S.nkeep; i++) emit(OUT_CANDIDATE, &S.keep[i], sizeof S.keep[i]);
    return 0;
}
