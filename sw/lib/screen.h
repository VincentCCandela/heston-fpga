/* The board's status screen (rtl/top/hdmi_monitor.v): the strategy's pages, written as a cycle goes (sw/lib/screen.c).
   Nothing here changes what the strategy computes. */
#ifndef SW_LIB_SCREEN_H
#define SW_LIB_SCREEN_H
#include <stdint.h>

/* the step a book is in (screen_step) */
enum { SCREEN_READING = 0, SCREEN_CARRY, SCREEN_EUROPEAN, SCREEN_SURFACE, SCREEN_MODEL, SCREEN_TRADES };

void screen_cycle(int64_t now, int session);       /* a cycle begins: its time (UTC seconds), the session (REC_SESSION_*) */
void screen_step(const char *sym, int step);       /* a stock's book enters a step */
void screen_record(int type, const void *data);    /* an output record (sw/lib/cycle.c's cycle_emit) */
#endif
