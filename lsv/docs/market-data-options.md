# Market data for US options: what we have, what it costs to do better

Notes from 19 October 2026. Prices come mostly from third-party pages and vendor marketing; check each
vendor's own page before paying.

## Where we are

- **Marks:** fitted to Cboe's free delayed chain, which is 15 minutes old. Fitted live, the desk's
  marks are 93–99 % inside the market's spread (SPY, QQQ, IWM).
- **Alpaca's free option quotes** come from an "indicative" feed: prices Alpaca computes itself, not the
  market's. Measured against Cboe's chain at the same moment, their mids were inside the market's spread
  only 43–50 % of the time. Marks fitted to them were inside 23–56 %. Not usable for marks.
  Report: `~/lsv_runs/quotes/2026-10-19/report.txt` (`lsv/host/validate_quotes.py`).
- **Fidelity:** no API for retail customers; scraping its website was set aside.

## Can the 15-minute delay be closed for free?

`lsv/host/validate_delay.py`: fit on Cboe's chain at one moment, move the marks forward with the stock's
new price and the time that has passed, and score them against Cboe's chain at the later moment.
Data: the last hour of 19 October, 6–12 pairs per underlying per lag. Full results:
`~/lsv_runs/quotes/2026-10-19/delay.txt`.

After 15 minutes, near the money (|delta| 0.35–0.65): share of marks inside the spread, and the
median error.

| | Fitted live (best case) | Delayed marks as they are | Moved with the stock (each strike's vol held) |
|---|---|---|---|
| SPY | 93 % · 0.6 ¢ | 16 % · 9.7 ¢ | 51 % · 2.8 ¢ |
| QQQ | 100 % · 0.6 ¢ | 29 % · 20 ¢ | 58 % · 4.8 ¢ |
| IWM | 100 % · 0.3 ¢ | 25 % · 8.7 ¢ | 63 % · 2.7 ¢ |

- Moving the marks with the stock wins back about half of what the delay costs.
- The rest is the options' vols moving, which only a live option chain shows.
- Holding each strike's vol fixed did better than holding moneyness fixed, especially for SPY.
- Far out of the money (1-cent spreads), the delay barely matters: 55–80 % inside by any method.
- Delayed quotes used as they are were no better than stale marks: 19–29 % inside near the money.

**Full day, 20 October** (about 74 pairs per underlying; best of the two ways of moving, 15 minutes,
near the money; `~/lsv_runs/quotes*/2026-10-20/delay.txt`):

| | Fitted live | Delayed as they are | Moved with the stock |
|---|---|---|---|
| SPY | 93 % · 0.7 ¢ | 9 % · 20 ¢ | 40 % · 3.8 ¢ |
| QQQ | 99.6 % · 0.6 ¢ | 23 % · 26 ¢ | 54 % · 5.6 ¢ |
| IWM | 99.7 % · 0.3 ¢ | 25 % · 11 ¢ | 71 % · 2.1 ¢ |
| SOFI | 100 % · 0.2 ¢ | 56 % · 1.1 ¢ | 82 % · 0.7 ¢ |
| MARA | 99.9 % · 0.1 ¢ | 53 % · 1.5 ¢ | 80 % · 0.7 ¢ |
| AMC | 99.9 % · 0.4 ¢ | 94 % · 0.6 ¢ | 96 % · 0.6 ¢ |

On cheap, actively traded stocks the delay costs little once the marks are moved with the stock;
on the ETFs real-time option data is still needed. (GRAB, F, NIO: Cboe's chain times couldn't be
pinned down that day; left out.)

**Conclusion:** the free setup works for marking, research and paper trading. It isn't good enough for
real limit orders near the money, where spreads are 1–5 ¢ and the moved marks are still 3–5 ¢ off.

## Real-time options data

The exchanges' own fee for an individual non-professional user is about $1.25 a month; most of what
data plans charge is the vendor's markup. Brokers often include the data free for their customers.

### Free (or nearly) with a brokerage account, through the broker's API

| Broker | Cost | Notes |
|---|---|---|
| Tradier | Free API; real-time for account holders (their docs) | Simple REST API, whole-chain requests. A free sandbox gives 15-min delayed data without an account. |
| tastytrade | Reportedly free for funded accounts | Streams quotes per contract (dxFeed). The login token lasts 24 hours and can be renewed by the script. |
| Public.com | API advertised as free, real-time quotes and option chains | Personal use only. Options data fees not confirmed. |
| Schwab | Likely free (unconfirmed) | Whole chain in one request. The login token lasts 7 days; signing in again is by hand. |
| Interactive Brokers | $1.50/month for options data, waived once commissions reach $20 in the month | About 100 contracts stream at once by default, so whole chains are slow. Its program (TWS or Gateway) has to stay running. |

### Paid data vendors, no new brokerage account needed

| Vendor | Real-time options | Notes |
|---|---|---|
| **MarketData.app** | **Trader plan: $30/month paid yearly, $75 month to month** | Cheapest real-time vendor found. Whole chain = 1 request credit; 100k credits a day. Starter ($12/month yearly) is 15-min delayed; free plan 24 h delayed. **30-day free trial, no card.** |
| ThetaData | Value $32–40, Standard $64–80, Pro $128–160 per month (two pages disagree) | Streaming on Standard and above; strong historical data. |
| Alpaca Algo Trader Plus | ~$99/month | Real OPRA quotes; no code changes on our side. |
| Databento | $199/month for live data | $125 free credits on signup; historical data is pay-as-you-go. |
| Alpha Vantage | $200–250/month | Real-time options only on its top two plans. |
| Massive (formerly Polygon) | Options prices not found | Stock plans $29 / $79 / $199; real-time tiers have historically been around $199. |
| Intrinio | Unclear | Individual plan $150/month, personal use only; options coverage unclear. |
| EODHD | End-of-day options | Plans $20–100/month; real-time options not confirmed. |

## Recommendation (very low budget)

1. Keep the free Cboe chain for marks and paper trading, with the marks moved forward by the stock price.
2. For real-time data at no cost, open an account with Tradier or tastytrade; both include real-time
   options data through their APIs. Money can stay at Fidelity; the new account needs little funding.
3. Without a new account: MarketData.app's 30-day free trial. Add it as a source in
   `validate_quotes.py` and run a full day side by side against Cboe's chain before paying $30 a month.

## Sources

- [MarketData.app pricing](https://www.marketdata.app/pricing/)
- [ThetaData pricing](https://thetadata.net/pricing) · [beta page](https://beta.thetadata.us/pricing) · [subscriptions](https://docs.thetadata.us/Articles/Getting-Started/Subscriptions.html)
- [ThetaData OPRA fee guide (2026)](https://thetadata.net/articles/2026-05-29-opra-fee-guide-for-options-market-data)
- [Databento pricing](https://databento.com/pricing) · [OPRA catalog](https://databento.com/catalog/opra/OPRA.PILLAR) · [usage-based pricing](https://databento.com/docs/knowledge-base/new-users/usage-based-pricing-and-data-credits) · [QuantVPS on Databento](https://www.quantvps.com/blog/download-historical-options-data)
- [Polygon/Massive pricing guide](https://qveris.ai/guides/polygon-pricing-optimized/) · [Massive knowledge base](https://massive.com/knowledge-base/article/what-are-the-different-polygon-subscriptions-i-can-use)
- [Tradier market data docs](https://docs.tradier.com/docs/market-data) · [Tradier vs IBKR](https://blog.tradier.com/blog/2019/03/stock-brokerage-api-tradier-api-vs-interactive-brokers-tws-api.html) · [Tradier sandbox](https://venturebeat.com/business/tradier-announces-launch-of-new-free-developer-sandbox-api)
- [tastytrade API](https://tastytrade.com/api/) · [tastytrade streaming docs](https://developer.tastytrade.com/docs/guides/stream-market-data/) · [setup guide](https://www.optionsanalysissuite.com/guides/tastytrade-setup) · [QuantWheel](https://quantwheel.com/marketplace/brokers/in/italy-with-free-real-time-data)
- [Public.com API](https://public.com/get/api) · [what is a trading API](https://public.com/learn/what-is-trading-api)
- [IBKR market data fees](https://www.interactivebrokers.ie/en/index.php?f=37645) · [OPRA FAQs](https://www.opraplan.com/faqs) · [OPRA fee filing, 2012](https://www.govinfo.gov/content/pkg/FR-2012-03-16/pdf/2012-6388.pdf)
- [Schwab API overview](https://providers.apievangelist.com/providers/charles-schwab/) · [schwab-py](https://docsearch.algolia.com/mcp/docs/repo/alexgolec/schwab-py) · [thinkorswim/Schwab API](https://blog.traderspost.io/article/thinkorswim-api)
- [Alpha Vantage premium](https://alphavantage.co/premium) · [realtime options tool](https://glama.ai/mcp/servers/berlinbra/alpha-vantage-mcp/tools/get-realtime-options)
- [Intrinio alternatives](https://multiples.vc/compare/intrinio-api-alternatives) · [EODHD plans](https://apis.io/plans/eodhd/eodhd-plans-pricing/)
- [Alpaca plans](https://apis.io/plans/alpaca-markets/alpaca-markets-plans-pricing/) · [Alpaca forum: indicative vs OPRA](https://forum.alpaca.markets/t/how-to-get-the-current-market-price-of-an-option-shown-in-alpaca-ui/14769)
- [Does Fidelity have an API? (TradersPost)](https://blog.traderspost.io/article/does-fidelity-have-an-api)
