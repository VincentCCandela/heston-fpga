/* The strategy on the board (lsv/host/lsvfpga/strategy.py, lsv/docs/strategy.md): put spreads, call spreads and
   iron condors sold on cheap stocks, priced by the configured model; the candidates, their filters, the caps and
   sizes, the orders (limit orders for one cycle, a cent less each attempt), the exits, the dry fills on the later
   chains, the records.

   The board has 512 KB, so one underlying's chain and marks are held at a time: each book keeps what the rest of
   the cycle needs (its legs, chances, events), a candidate that fails a filter goes to the computer at once and
   only those that pass stay for the entries, the reasons are bits (the computer writes the Python's words), and
   an open order takes its legs' quotes from its underlying's chain while that is loaded (the dry fills). */
#ifndef SW_LIB_STRATEGY_H
#define SW_LIB_STRATEGY_H
#include <stdint.h>
#include "desk.h"

#define ST_SYMBOLS 6
#define LEG_MAX 128                /* the book being built: the legs priced (beyond, the most out of the money go) */
#define LEG_KEEP 48                /* a book kept for the rest of the cycle: its held legs and the passing candidates' */
#define KEEP_MAX 32                /* one book's passing candidates (each book's are entered before the next) */
#define VERT_MAX 32
#define POS_MAX 32
#define ORD_MAX 24
#define ATT_MAX 128
#define WIN_MAX 8

enum { KIND_PUT = 0, KIND_CALL = 1, KIND_CONDOR = 2 };
enum { M_LSV = 0, M_HESTON = 1, M_BATES = 2, M_RB = 3, M_DESK = 4 };

/* why a candidate is out: one bit each (strategy.py _fill_in's words) */
enum { W_OI = 1, W_SPREAD = 2, W_NORISK = 4, W_CREDIT = 8, W_CREDIT_FRAC = 16, W_EDGE = 32, W_PMAX = 64,
       W_NO_RV = 128, W_VRP = 256, W_EVENT = 512, W_EXDIV = 1024 };
/* what became of a passing one (strategy.py _enter) */
enum { D_NONE = 0, D_ORDER = 1, D_DAY_DONE = 2, D_POS_MAX = 3, D_NAME_MAX = 4, D_HELD = 5, D_BOUND = 6, D_ROOM = 7 };

typedef struct {
    int nsym; char sym[ST_SYMBOLS][8];
    double capital, risk_trade, risk_name, risk_total;
    int max_positions, max_per_name, max_new_per_day;
    double daily_loss, min_days, max_days, short_lo, short_hi;
    int width_steps, kinds;                                  /* kinds: 1 << KIND_* */
    double min_oi, max_spread, max_spread_rel, min_credit, min_credit_frac, edge_min, vrp_min, max_p_max;
    double take_profit, stop_mult;                           /* stop_mult 0: none */
    double near_pct;
    int expiry_close, entry_start, entry_end;                /* New York minutes of the day */
    double event_move, event_ratio, fee;
    int model;
    int dry_fill_trades;                                     /* 1 "trades", 0 "natural" */
    int max_quote_age;                                       /* s: no order on a chain whose newest quote is older
                                                                when it has been read (0: no limit) */
} st_config;

typedef struct { int32_t day, strike_milli; uint8_t call; } opt_id;    /* an option of the underlying's own root */

typedef struct {
    int64_t expiry;
    double T, K;
    double bid, ask;              /* 0: no bid, no ask */
    double fair0, fair1, delta;   /* NaN: none */
    opt_id id;
    uint32_t oi, vol;
    uint8_t call, held, source;   /* source 0 the desk, 1 the model */
} leg_t;

typedef struct { int64_t expiry; double move; int listed; } st_event;

typedef struct {
    char sym[8];
    int ok;                       /* built this cycle */
    int64_t chain_now;
    double spot, S1;
    int nwin; int64_t win[WIN_MAX];
    int nlegs; leg_t legs[LEG_MAX];
    int nab; int64_t ab_e[LEG_MAX]; double ab_K[LEG_MAX], ab_P[LEG_MAX];    /* the chances, window expiries */
    double rv;
    int nev; st_event ev[EVENT_MAX];
    int nex; int64_t exdates[DIV_MAX];
    int board;
    int natm; double atm_T[16], atm_w[16];
    double fit_rms, fit_worst; int fit_inside, fit_n, fit_solves;
    uint32_t seconds_ms;
    int32_t age;                  /* s: the chain's newest quote's age when the chain had been read */
} book_t;

typedef struct {
    int book;                     /* the kept book's index (s->books) */
    int kept;                     /* 0: leg[] indexes the book being built (s->work); 1: the kept book's legs */
    int64_t expiry;
    int kind;
    int nl; int side[4]; int leg[4];
    double mid0, nat0, fair0, fair1, width, p_max, p_loss, p_full, vrp;
    uint32_t why;
    int qty, decision;
    double limit, room;
} cand_t;

/* a book kept for the rest of the cycle (_manage, _enter, _settle, the records) */
typedef struct {
    char sym[8];
    int ok;
    int64_t chain_now;
    double spot, S1;
    int nlegs; leg_t legs[LEG_KEEP];
    double rv;
    int nev; st_event ev[EVENT_MAX];
    int nex; int64_t exdates[DIV_MAX];
    int board;
    int32_t age;
} kbook_t;

typedef struct { int side; opt_id id; double K; int call; } pleg_t;

typedef struct {
    int id; char sym[8]; int64_t expiry; int kind; int nl; pleg_t legs[4];
    int qty; double credit, width, fees, mark, debit;
    int64_t opened, closed; int open;
} position_t;

typedef struct {
    int id; int opening;          /* 1 open, 0 close */
    int position;                 /* close: the position's id */
    char sym[8]; int64_t expiry; int kind; int nl; pleg_t legs[4]; double targets[4];
    int qty; double limit, width;
    int64_t placed, life, seen;   /* sent; the session's close; the first look at its prices after that (0: not yet) */
    int status;                   /* 0 open, 1 filled, 2 cancelled */
    double fill_price; int64_t filled; int fill_how;         /* 1 the quotes, 2 trades or quotes at the targets */
    int reason_code; double reason_a;                        /* closing: CLOSE_*; opening: the edge */
    /* its legs in the latest chain of its underlying (taken while that is loaded) */
    int cur_ok; int64_t cur_now; double cur_bid[4], cur_ask[4], cur_last[4]; int64_t cur_last_t[4]; int cur_have[4];
} order_t;

typedef struct {
    int64_t day;                  /* the New York date of the state's day */
    int new_today;
    double realized, fees, unrealized, day_start, day_start_unrealized; int has_dsu;
    int next_id;
    int npos; position_t pos[POS_MAX];
    int nord; order_t ord[ORD_MAX];
    int natt; uint64_t att_key[ATT_MAX]; int att_n[ATT_MAX];  /* attempts per structure (a hash of its key) */
    int stopped;
} st_state;

/* the records the strategy sends the computer (the board's orders ring); the computer writes the Python's words */
enum { OUT_SAY = 1, OUT_ORDER = 2, OUT_CANCEL = 3, OUT_OPENED = 5, OUT_CLOSED = 6, OUT_CANDIDATE = 7,
       OUT_EQUITY = 8, OUT_BOOK = 9 };
enum { SAY_STALE = 1, SAY_DESK_PRICES = 2, SAY_WAIT_CLOSE = 3, SAY_STOP = 4, SAY_DAY_LOSS = 5, SAY_NO_BOOK = 6,
       SAY_RESYNC = 7 /* the board's input was malformed: a = the times so far, b = the bytes dropped */,
       SAY_CHAIN_FULL = 8 /* the chain had more quotes than the board holds: a = those dropped, b = QUOTE_MAX */,
       SAY_OLD_QUOTES = 9 /* no order on this chain: its newest quote was a seconds old when it had been read */ };
enum { CLOSE_ORDER = 1, CLOSE_EXPIRED = 2, CLOSE_EXPIRY_NEAR = 3, CLOSE_EVENT = 4, CLOSE_EXDIV = 5, CLOSE_PROFIT = 6,
       CLOSE_STOP = 7 };
typedef struct { int code; char sym[8]; double a, b; int64_t now; } out_say;
typedef struct { int position, qty; double debit, fees, pnl; int reason; double a; int64_t now; } out_closed;
typedef struct { int position, order, qty; double credit, fees; int how; int64_t now; } out_opened;
typedef struct { int order; int64_t now; } out_cancel;
typedef struct {
    int64_t now; double realized, fees, unrealized, open_risk; int positions, orders, new_today; double capital;
    uint32_t board_mask;
} out_equity;
typedef void (*st_emit_fn)(int type, const void *data, int len);

/* the daily closes of an underlying (its realized vol, the settlement of an expired position) */
#define CLOSE_MAX 64
typedef struct { char sym[8]; int n; int64_t day[CLOSE_MAX]; double close[CLOSE_MAX]; } st_closes;

typedef struct strategy strategy_t;
/* the model's prices of a book's legs (fair0, fair1, delta, source 1), its chances (ab_*) and the expiries' ATM
   variances (natm, atm_*): 0, or non-zero when the engine fails (the desk's prices then) */
typedef int (*st_price_fn)(void *ctx, strategy_t *s, book_t *b, const desk_t *d, const desk_t *d1);

struct strategy {
    st_config cfg;
    st_state st;
    st_emit_fn emit;
    uint64_t (*clock)(void); uint64_t clock_per_ms;
    int64_t now; int trading;     /* the cycle's moment; the market open then (REC_SESSION_*: open, early or late) */
    uint64_t t0; int64_t close;   /* the clock then; the regular session's close */
    int64_t sym_open, sym_until, sym_close;   /* the underlying's options' hours (st_hours), and the minutes they */
    int sym_early, sym_late;                  /* begin before 09:30 and end after the regular close */
    book_t work;                  /* the book being built */
    int nbooks; kbook_t books[ST_SYMBOLS];
    int nkeep; cand_t keep[KEEP_MAX];       /* the passing candidates of the book just built, until st_book_done */
    uint32_t said;                          /* the notes said this cycle, 1 << SAY_* (those said once a cycle) */
};

void st_default_config(st_config *c);
void st_init(strategy_t *s, const st_config *cfg, st_emit_fn emit, uint64_t (*clock)(void), uint64_t per_ms);
void st_cycle_begin(strategy_t *s, int64_t now, int trading, int64_t close);      /* close: the session's (0: 16:00) */
/* the underlying's options' hours that day (REC_HOURS), before its st_book: its first session's start, the end of its
   trading under way, its last session's end; 0: 09:30, and the session's close (as before the early and late sessions;
   st_cycle_begin sets these) */
void st_hours(strategy_t *s, int64_t open, int64_t until, int64_t close);
int  st_held(const st_state *st, const char *sym, opt_id *out, int max);
/* one underlying's book and candidates: the chain and its desk (built with the held options kept), the stock now
   (0: none), its daily closes, the dates listed as events (events.csv) */
int  st_book(strategy_t *s, const chain_t *ch, desk_t *d, double S1, int session_open, const opt_id *keep, int nkeep,
             const double *closes, int nclose, const int64_t *listed_day, int nlisted, st_price_fn price, void *pctx);
void st_candidates(strategy_t *s, const desk_t *d);     /* on the book being built (s->work) */
void st_keep_book(strategy_t *s);                         /* it into s->books, its kept candidates remapped */
/* the underlying just kept, at once: its open orders polled on its chain, its positions marked and closed where a rule
   says so, its passing candidates entered, and those candidates' records */
void st_book_done(strategy_t *s);
/* the rest of the cycle: expired positions settled, the day's unrealized, the cycle's record */
void st_cycle_end(strategy_t *s, const st_closes *closes, int ncl);
void st_say(strategy_t *s, int code, const char *sym, double a, double b);
double st_risk(const st_state *st, const char *sym);
double book_p_above(const book_t *b, int64_t e, double x);
double cand_credit(const cand_t *c);
double cand_natural(const cand_t *c);
double cand_max_loss(const cand_t *c);
double cand_score(const cand_t *c);
#endif
