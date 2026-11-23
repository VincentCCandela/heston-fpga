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

#define ST_SYMBOLS 8
#define LEG_MAX 128
#define KEEP_MAX 64
#define POS_MAX 32
#define ORD_MAX 48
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
    double event_move, event_ratio, fee, every;              /* every: minutes */
    int model;
    int dry_fill_trades;                                     /* 1 "trades", 0 "natural" */
} st_config;

typedef struct { int32_t day, strike_milli; uint8_t call; } opt_id;    /* an option of the underlying's own root */

typedef struct {
    opt_id id;
    int64_t expiry;
    double T, K;
    int call;
    double bid, ask, oi, vol;     /* 0: no bid, no ask */
    int held;
    double fair0, fair1, delta;   /* NaN: none */
    int source;                   /* 0 the desk, 1 the model */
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
} book_t;

typedef struct {
    int book;
    int64_t expiry;
    int kind;
    int nl; int side[4]; int leg[4];
    double mid0, nat0, fair0, fair1, width, p_max, p_loss, p_full, vrp;
    uint32_t why;
    int qty, decision;
    double limit, room;
} cand_t;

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
    int64_t placed, life, seen; int status;                  /* 0 open, 1 filled, 2 cancelled */
    double fill_price; int64_t filled; int fill_how;         /* 1 the quotes, 2 trades or quotes at the targets */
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

/* the records the strategy sends the computer (the board's orders ring) */
enum { OUT_SAY = 1, OUT_ORDER = 2, OUT_CANCEL = 3, OUT_OPENED = 5, OUT_CLOSED = 6, OUT_CANDIDATE = 7,
       OUT_EQUITY = 8, OUT_BOOK = 9 };
typedef void (*st_emit_fn)(int type, const void *data, int len);

void st_default_config(st_config *c);
#endif
