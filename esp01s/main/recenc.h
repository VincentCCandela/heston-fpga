/* The board's input records (sw/lib/records.h) as the module writes them, and the text they are made of: prices as
 * exact integers from their decimal text, OCC option symbols, dates and ISO times.  Byte for byte what
 * host/hestonfpga/board_records.py encodes from the same data.  Nothing here depends on the SDK: esp01s/test/
 * compiles it on the PC.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>

enum {
    REC_CYCLE = 1, REC_CHAIN = 2, REC_QUOTES = 3, REC_CHAIN_END = 4, REC_STOCK = 5, REC_CLOSES = 6, REC_DIVS = 7,
    REC_CURVE = 8, REC_CLOCK = 9, REC_EVENT = 10, REC_SYNC = 11, REC_OI = 12, REC_HOURS = 13, REC_END = 15
};
/* REC_CLOCK's session (sw/lib/records.h) */
enum { REC_SESSION_CLOSED = 0, REC_SESSION_OPEN = 1, REC_SESSION_EARLY = 2, REC_SESSION_LATE = 3 };
#define REC_NONE INT32_MIN
#define REC_STREAMED 0xFFFFFFFFu
#define REC_QUOTE_SIZE 42
#define REC_OI_SIZE 14            /* REC_OI's entry: day, strike, call, root, open interest */
#define REC_NTENOR 14            /* the Treasury's tenors, in records.h REC_TENORS' order */

/* the decimal text t (a JSON number, optionally signed, with a fraction and an exponent) times 10^scale, rounded
 * half to even: 0, or -1 if t is not a number or the result does not fit 63 bits */
int     dec_fixed(const char *t, int len, int scale, int64_t *out);
/* days since 1970-01-01 of a civil date (Howard Hinnant's algorithm, as sw/lib/tm.c) */
int64_t days_from_civil(int y, int m, int d);
/* "YYYY-MM-DD..." -> days since 1970; -1 if malformed */
int     parse_date(const char *t, int len, int32_t *day);
/* "YYYY-MM-DDTHH:MM:SS[.fff...][Z|+hh:mm]" -> UTC seconds (the fraction dropped); -1 if malformed */
int     parse_iso(const char *t, int len, int64_t *utc);
/* an OCC symbol "SOFI261023C00012500" -> its root's length, expiry day, call (1) or put (0), strike in thousandths */
int     parse_occ(const char *t, int len, int *root_len, int32_t *day, int *call, int32_t *strike_milli);

/* a record into buf (header and payload): its size, or 0 if it does not fit `cap` */
size_t  rec_head(uint8_t *buf, size_t cap, int type, size_t payload);
size_t  put_i32(uint8_t *p, int32_t v);
size_t  put_u32(uint8_t *p, uint32_t v);
size_t  put_i64(uint8_t *p, int64_t v);
size_t  put_u16(uint8_t *p, uint16_t v);
size_t  put_sym8(uint8_t *p, const char *sym);

struct rec_quote_in {            /* one option's quote as the feed gave it */
    int32_t day, strike_milli;
    uint8_t call, root;          /* root 0: the underlying's own symbol */
    int32_t bid, ask;            /* ten-thousandths; 0: none */
    uint32_t bid_size, ask_size, oi, volume;
    int32_t last;                /* REC_NONE: none */
    int32_t last_dt;             /* REC_NONE: none */
};
size_t  put_quote(uint8_t *p, const struct rec_quote_in *q);        /* REC_QUOTE_SIZE bytes */
size_t  put_oi(uint8_t *p, int32_t day, int32_t strike_milli, int call, int root, uint32_t oi);  /* REC_OI_SIZE */
