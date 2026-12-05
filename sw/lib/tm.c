/* Times for the pipeline (sw/lib/tm.h).  The civil-date conversions are Howard Hinnant's algorithms. */
#include "tm.h"
#include "market.h"

int64_t tm_days(int y, int m, int d) {
    y -= m <= 2;
    int64_t era = (y >= 0 ? y : y - 399) / 400;
    int64_t yoe = y - era * 400;
    int64_t doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + doe - 719468;
}

void tm_civil(int64_t z, int *y, int *m, int *d) {
    z += 719468;
    int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    int64_t doe = z - era * 146097;
    int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t yy = yoe + era * 400;
    int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    int64_t mp = (5 * doy + 2) / 153;
    int64_t dd = doy - (153 * mp + 2) / 5 + 1;
    int64_t mm = mp < 10 ? mp + 3 : mp - 9;
    *y = (int)(yy + (mm <= 2));
    *m = (int)mm;
    *d = (int)dd;
}

int tm_weekday(int64_t days) {               /* 1970-01-01 was a Thursday (3) */
    int64_t w = (days + 3) % 7;
    return (int)(w < 0 ? w + 7 : w);
}

/* the n-th Sunday of a month (n >= 1), as days */
static int64_t nth_sunday(int y, int m, int n) {
    int64_t first = tm_days(y, m, 1);
    int w = tm_weekday(first);                  /* Sunday is 6 */
    return first + (6 - w + 7) % 7 + 7 * (n - 1);
}

/* daylight saving in New York at a UTC instant: from 07:00 UTC on the second Sunday of March (02:00 EST) to 06:00
   UTC on the first Sunday of November (02:00 EDT) */
static int dst_utc(int64_t utc) {
    int y, m, d;
    tm_civil(utc >= 0 ? utc / 86400 : (utc - 86399) / 86400, &y, &m, &d);
    int64_t start = nth_sunday(y, 3, 2) * 86400 + 7 * 3600;
    int64_t end = nth_sunday(y, 11, 1) * 86400 + 6 * 3600;
    return utc >= start && utc < end;
}

int tm_ny_offset(int64_t utc) { return dst_utc(utc) ? -4 * 3600 : -5 * 3600; }

int64_t tm_ny(int y, int m, int d, int hh, int mm, int ss) {
    int64_t local = tm_days(y, m, d) * 86400 + hh * 3600 + mm * 60 + ss;
    /* zoneinfo's fold 0: a local time in the spring gap counts as standard time, one in the autumn's repeated hour
       as daylight time; the strategy's times (09:30, 16:00, ...) are never in either */
    int64_t start = nth_sunday(y, 3, 2) * 86400 + 2 * 3600;           /* local 02:00 on those days */
    int64_t end = nth_sunday(y, 11, 1) * 86400 + 1 * 3600;            /* local 01:00 EST = 02:00 EDT */
    int dst = local >= start + 3600 && local < end + 3600;
    if (local >= start && local < start + 3600) dst = 0;
    return local + (dst ? 4 * 3600 : 5 * 3600);
}

int64_t tm_ny_days(int64_t utc) {
    int64_t local = utc + tm_ny_offset(utc);
    return local >= 0 ? local / 86400 : (local - 86399) / 86400;
}

int tm_ny_minute(int64_t utc) {
    int64_t local = utc + tm_ny_offset(utc);
    int64_t s = local % 86400;
    if (s < 0) s += 86400;
    return (int)(s / 60);
}

int64_t tm_expiry(int64_t day) {
#ifdef EXPIRY_UTC_HOUR                                  /* the bitcoin program: Deribit's options expire at 08:00 UTC */
    return day * 86400 + EXPIRY_UTC_HOUR * 3600;
#endif
    int y, m, d;
    tm_civil(day, &y, &m, &d);
    return tm_ny(y, m, d, 16, 0, 0);
}

int64_t tm_ex_time(int64_t day) {
    int y, m, d;
    tm_civil(day, &y, &m, &d);
    return tm_ny(y, m, d, 9, 30, 0);
}
