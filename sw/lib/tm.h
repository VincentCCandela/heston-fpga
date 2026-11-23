/* Times for the pipeline: seconds since 1970 in UTC (int64), dates as days since 1970, New York's local time with
   its daylight-saving rules (since 2007: from the second Sunday of March, 02:00, to the first Sunday of November,
   02:00), and years of 365 days (host/hestonfpga/market.py YEAR_SECONDS), as the Python's datetime and zoneinfo
   give them. */
#ifndef SW_LIB_TM_H
#define SW_LIB_TM_H
#include <stdint.h>

#define TM_YEAR_SECONDS 31536000.0

int64_t tm_days(int y, int m, int d);                   /* days since 1970-01-01 of a civil date */
void    tm_civil(int64_t days, int *y, int *m, int *d);
int     tm_weekday(int64_t days);                       /* 0 Monday .. 6 Sunday (Python's weekday()) */
int64_t tm_ny(int y, int m, int d, int hh, int mm, int ss);   /* New York local time -> UTC seconds */
int     tm_ny_offset(int64_t utc);                      /* New York's offset from UTC at that instant: -4 or -5 h,
                                                           in seconds */
int64_t tm_ny_days(int64_t utc);                        /* the New York date of an instant, as days */
int     tm_ny_minute(int64_t utc);                      /* New York's time of day of an instant, minutes */
int64_t tm_expiry(int64_t day);                         /* 16:00 New York on that date (equity.expiry_time) */
int64_t tm_ex_time(int64_t day);                        /* 09:30 New York (equity.ex_time) */
static inline double tm_years(int64_t a, int64_t b) { return (double)(b - a) / TM_YEAR_SECONDS; }
#endif
