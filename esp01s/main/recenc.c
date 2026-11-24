/* The board's input records and their text (recenc.h). */
#include <string.h>

#include "recenc.h"

int dec_fixed(const char *t, int len, int scale, int64_t *out)
{
    int i = 0, neg = 0;
    if (i < len && (t[i] == '-' || t[i] == '+')) { neg = t[i] == '-'; i++; }
    char dig[40];                                   /* the significant digits, leading zeros dropped */
    int nd = 0, exp10 = 0, seen = 0, frac = 0, lost = 0;
    for (; i < len; i++) {
        char c = t[i];
        if (c >= '0' && c <= '9') {
            seen = 1;
            if (nd == 0 && c == '0') { if (frac) exp10--; continue; }      /* a leading zero */
            if (nd < (int)sizeof dig) {
                dig[nd++] = c;
                if (frac) exp10--;
            } else {                                /* past 40 digits: only whether they are zero matters */
                lost |= c != '0';
                if (!frac) exp10++;
            }
        } else if (c == '.' && !frac) {
            frac = 1;
        } else if (c == 'e' || c == 'E') {
            break;
        } else {
            return -1;
        }
    }
    if (!seen) return -1;
    if (i < len) {                                  /* the exponent */
        i++;
        int es = 0, ev = 0, ed = 0;
        if (i < len && (t[i] == '-' || t[i] == '+')) { es = t[i] == '-'; i++; }
        for (; i < len; i++) {
            if (t[i] < '0' || t[i] > '9') return -1;
            if (ev < 100000) ev = ev * 10 + (t[i] - '0');
            ed = 1;
        }
        if (!ed) return -1;
        exp10 += es ? -ev : ev;
    }
    /* value = dig x 10^exp10; times 10^scale: keep nd + exp10 + scale digits, round half even on the rest */
    int keep = nd + exp10 + scale;
    if (keep > 18) return -1;
    int64_t v = 0;
    for (int k = 0; k < keep && k < nd; k++) v = v * 10 + (dig[k] - '0');
    for (int k = nd; k < keep; k++) v = v * 10;
    if (keep < nd) {
        int first = keep >= 0 ? dig[keep] - '0' : 0;
        int rest = lost;
        for (int k = (keep >= 0 ? keep + 1 : 0); k < nd; k++) rest |= dig[k] != '0';
        if (keep < 0) { rest |= first != 0; first = 0; }
        int up = first > 5 || (first == 5 && (rest || (v & 1)));
        v += up;
    }
    *out = neg ? -v : v;
    return 0;
}

int64_t days_from_civil(int y, int m, int d)
{
    y -= m <= 2;
    int64_t era = (y >= 0 ? y : y - 399) / 400;
    int64_t yoe = y - era * 400;
    int64_t doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + doe - 719468;
}

static int num(const char *t, int a, int n, int *v)
{
    int x = 0;
    for (int i = a; i < a + n; i++) {
        if (t[i] < '0' || t[i] > '9') return -1;
        x = x * 10 + (t[i] - '0');
    }
    *v = x;
    return 0;
}

int parse_date(const char *t, int len, int32_t *day)
{
    int y, m, d;
    if (len < 10 || t[4] != '-' || t[7] != '-' || num(t, 0, 4, &y) || num(t, 5, 2, &m) || num(t, 8, 2, &d) ||
        m < 1 || m > 12 || d < 1 || d > 31) {
        return -1;
    }
    *day = (int32_t)days_from_civil(y, m, d);
    return 0;
}

int parse_iso(const char *t, int len, int64_t *utc)
{
    int32_t day;
    int hh, mm, ss;
    if (parse_date(t, len, &day) || len < 19 || (t[10] != 'T' && t[10] != ' ') || t[13] != ':' || t[16] != ':' ||
        num(t, 11, 2, &hh) || num(t, 14, 2, &mm) || num(t, 17, 2, &ss)) {
        return -1;
    }
    int64_t s = (int64_t)day * 86400 + hh * 3600 + mm * 60 + ss;
    int i = 19;
    if (i < len && t[i] == '.') {                   /* the fraction: dropped */
        i++;
        while (i < len && t[i] >= '0' && t[i] <= '9') i++;
    }
    if (i < len && (t[i] == '+' || t[i] == '-')) {  /* an offset from UTC */
        int oh, om;
        if (len < i + 6 || num(t, i + 1, 2, &oh) || t[i + 3] != ':' || num(t, i + 4, 2, &om)) return -1;
        int64_t off = oh * 3600 + om * 60;
        s -= t[i] == '+' ? off : -off;
    }
    *utc = s;
    return 0;
}

int parse_occ(const char *t, int len, int *root_len, int32_t *day, int *call, int32_t *strike_milli)
{
    if (len < 16) return -1;
    int r = len - 15, yy, mo, dd, k;
    if (num(t, r, 2, &yy) || num(t, r + 2, 2, &mo) || num(t, r + 4, 2, &dd) || (t[r + 6] != 'C' && t[r + 6] != 'P') ||
        num(t, r + 7, 8, &k) || mo < 1 || mo > 12 || dd < 1 || dd > 31) {
        return -1;
    }
    *root_len = r;
    *day = (int32_t)days_from_civil(2000 + yy, mo, dd);
    *call = t[r + 6] == 'C';
    *strike_milli = k;
    return 0;
}

size_t put_u16(uint8_t *p, uint16_t v) { p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); return 2; }
size_t put_u32(uint8_t *p, uint32_t v) { for (int i = 0; i < 4; i++) p[i] = (uint8_t)(v >> (8 * i)); return 4; }
size_t put_i32(uint8_t *p, int32_t v) { return put_u32(p, (uint32_t)v); }
size_t put_i64(uint8_t *p, int64_t v)
{
    uint64_t u = (uint64_t)v;
    for (int i = 0; i < 8; i++) p[i] = (uint8_t)(u >> (8 * i));
    return 8;
}
size_t put_sym8(uint8_t *p, const char *sym)
{
    size_t n = strlen(sym);
    for (size_t i = 0; i < 8; i++) p[i] = i < n ? (uint8_t)sym[i] : 0;
    return 8;
}

size_t rec_head(uint8_t *buf, size_t cap, int type, size_t payload)
{
    if (payload > 0xFFFF || cap < 4 + payload) return 0;
    buf[0] = (uint8_t)type;
    buf[1] = 0;
    put_u16(buf + 2, (uint16_t)payload);
    return 4 + payload;
}

size_t put_quote(uint8_t *p, const struct rec_quote_in *q)
{
    size_t n = 0;
    n += put_i32(p + n, q->day);
    n += put_i32(p + n, q->strike_milli);
    p[n++] = q->call;
    p[n++] = q->root;
    n += put_i32(p + n, q->bid);
    n += put_i32(p + n, q->ask);
    n += put_u32(p + n, q->bid_size);
    n += put_u32(p + n, q->ask_size);
    n += put_u32(p + n, q->oi);
    n += put_u32(p + n, q->volume);
    n += put_i32(p + n, q->last);
    n += put_i32(p + n, q->last_dt);
    return n;                                       /* REC_QUOTE_SIZE */
}

size_t put_oi(uint8_t *p, int32_t day, int32_t strike_milli, int call, int root, uint32_t oi)
{
    size_t n = 0;
    n += put_i32(p + n, day);
    n += put_i32(p + n, strike_milli);
    p[n++] = (uint8_t)call;
    p[n++] = (uint8_t)root;
    n += put_u32(p + n, oi);
    return n;                                       /* REC_OI_SIZE */
}
