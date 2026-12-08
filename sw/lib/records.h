/* The pipeline's inputs as records: what the ESP-01S streams to the board's processor, and what the computer
   records for a replay (tools/record_inputs.py writes the same bytes from the sources the Python reads).
   Little-endian.  A record: u8 type, u8 0, u16 payload length, the payload.

   Prices are integers in ten-thousandths of a dollar (dividends in millionths), strikes in thousandths (the OCC
   symbol's), yields in ten-thousandths of a per cent: decimal text becomes an exact integer on the module, and the
   board's double n / 10000.0 (a correctly rounded division) is the double Python's float() makes of the text. */
#ifndef SW_LIB_RECORDS_H
#define SW_LIB_RECORDS_H
#include <stdint.h>

enum {
    REC_CYCLE = 1,      /* i64 now (UTC seconds) */
    REC_CHAIN = 2,      /* char sym[8], i64 chain_now, i64 spot, i64 stock_bid, i64 stock_ask (0: none), u32 nquotes */
    REC_QUOTES = 3,     /* rec_quote[] of the chain begun */
    REC_CHAIN_END = 4,  /* char sym[8], i64 chain_now, i64 spot, i64 stock_bid, i64 stock_ask (0: none): a chain sent
                           with nquotes REC_STREAMED ends here, with its moment and stock as they turned out (the
                           ESP-01S streams the quotes as they arrive: esp01s/main/fetch.c), read after the chain:
                           the stock now too, if REC_STOCK had one (a tight quote's middle, else the spot); spot 0:
                           the module could not finish the chain, and the symbol has no book this cycle */
    REC_STOCK = 5,      /* char sym[8], i64 price (0: none), i64 time */
    REC_CLOSES = 6,     /* char sym[8], u16 n, then n x (i32 day, i64 close) */
    REC_DIVS = 7,       /* char sym[8], u16 n, then n x (i32 ex_day, i64 amount in millionths) */
    REC_CURVE = 8,      /* i32 day, u16 n, then n x (u16 tenor: an index into REC_TENORS, i32 yield, or
                           INT32_MIN: none) */
    REC_CLOCK = 9,      /* u8 session, i64 next_open, i64 next_close: Alpaca's clock and the session under way, REC_*
                           below; in a session, next_close is the regular session's close that day */
    REC_EVENT = 10,     /* char sym[8], i32 day, char note[24] */
    REC_SYNC = 11,      /* no payload: the processor answers it on the module's line ('Y', sw/plat_board.c io_sync)
                           as it reads it, so after it has done everything the records before it asked for; the
                           ESP-01S sends one before each chain's download and waits for the answer, so that no
                           download sits open while the processor computes (esp01s/main/fetch.c) */
    REC_OI = 12,        /* n x (i32 day, i32 strike_milli, u8 call, u8 root, u32 open interest): the open interest of
                           the chain begun, after its quotes, each setting its option's quote (Alpaca's snapshots have
                           none: the ESP-01S reads its contracts list, esp01s/main/fetch.c) */
    REC_HOURS = 13,     /* char sym[8], i64 open, i64 until, i64 close: the hours of the symbol's options that day, after
                           its REC_STOCK, in a session (none: 09:30 and the regular close): its first session's start,
                           the end of its trading under way, its last session's end (UTC seconds) */
    REC_END = 15        /* the cycle's inputs are complete */
};
/* REC_CLOCK's session.  Since 19 October 2026 (Alpaca's since 7 December) the options of some names, Alpaca's assets
   "has_options_extended_hours", trade early, 07:30-09:25 New York, and late, from the regular close for 15 minutes
   (16:00-16:15, or 13:00-13:15 on a day that closes early); the module reads only those names then. */
enum { REC_SESSION_CLOSED = 0, REC_SESSION_OPEN = 1, REC_SESSION_EARLY = 2, REC_SESSION_LATE = 3 };

#define REC_NONE INT32_MIN
#define REC_OI_SIZE 14              /* REC_OI's entry */
#define REC_STREAMED 0xFFFFFFFFu    /* REC_CHAIN's nquotes: the quotes follow until REC_CHAIN_END */
/* the Treasury's tenors (host/hestonfpga/equity.py TENORS: 1 Mo, 1.5 Month, 2 Mo, 3 Mo, 4 Mo, 6 Mo, 1 Yr ... 30 Yr) */
#define REC_TENORS {1 / 12.0, 1.5 / 12.0, 2 / 12.0, 0.25, 4 / 12.0, 0.5, 1.0, 2.0, 3.0, 5.0, 7.0, 10.0, 20.0, 30.0}
#define REC_NTENOR 14

typedef struct __attribute__((packed)) {
    int32_t day;                /* the expiry date, days since 1970 */
    int32_t strike_milli;
    uint8_t call, root;         /* root 0: the underlying's own; else an adjusted option's */
    int32_t bid, ask;           /* ten-thousandths of a dollar; 0: none */
    uint32_t bid_size, ask_size, oi, volume;
    int32_t last;               /* REC_NONE: none */
    int32_t last_dt;            /* the last trade's time less chain_now, seconds; REC_NONE: none */
} rec_quote;

typedef struct __attribute__((packed)) { uint8_t type, zero; uint16_t len; } rec_head;
#endif
