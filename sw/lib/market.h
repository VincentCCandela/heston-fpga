/* The market a program trades, a build-time option: US stock options (American; the default), or with MARKET_BTC
   Deribit's bitcoin options, for the module's bitcoin build (esp01s: HFT_FEED=btc scripts/build.sh).
   sw/build_strategies.py builds both: build/soc/strategy_<model>.words and strategy_<model>_btc.words. */
#ifndef SW_LIB_MARKET_H
#define SW_LIB_MARKET_H
#ifdef MARKET_BTC
#define EUROPEAN_EXERCISE              /* exercised at expiry only: no early-exercise premium, no tree, american.c left
                                          out (carry.c, marks.c, desk.c, model_*.c, screen.c) */
#define EXPIRY_UTC_HOUR 8              /* the options expire at 08:00 UTC (tm.c) */
#define SCREEN_BOOKS 1                 /* one book a cycle, BTC's (screen.c) */
#define CONTRACT_UNITS 1.0             /* a contract is on 1 BTC, not 100 shares (strategy.c) */
#define ACCOUNT_CAPITAL 100000.0       /* the account, $ (strategy.c) */
#define ALL_HOURS                      /* a market never closed: new trades at any hour, no 09:30 open, 365 days a
                                          year (strategy.c, desk.c) */
#endif
#endif
