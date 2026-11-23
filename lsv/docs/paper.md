# Paper trading

Two paper accounts, no money in either:

- **Crypto options on Deribit**, simulated by this repository on Deribit's live market. It needs no account and
  no keys. It trades Deribit's USDC-settled options: `BTC_USDC-…` (0.01 BTC the minimum) and `ETH_USDC-…`
  (0.1 ETH).
- **US stock options on Alpaca**, in Alpaca's own paper account. Alpaca keeps the account and fills the orders;
  this repository sends them and records the account. It needs a free Alpaca account and its paper API keys.

The service (`lsv_service.py`) looks at both accounts every cycle (5 minutes) and records them in
`~/lsv_runs/paper/`. Every command below runs from the repository and takes `--dir` (default `~/lsv_runs`).

## Deribit

### Start

    python3 -s lsv/host/paper.py deribit init --cash 1000        # 1,000 USDC to start with

To start over, move the account away (`mv ~/lsv_runs/paper ~/lsv_runs/paper-old`) and run `init` again.

### Look at the market

    python3 -s lsv/host/paper.py deribit chain BTC 23OCT26            # calls; --puts; --width 10 (% of the forward)
    python3 -s lsv/host/paper.py deribit quote BTC_USDC-23OCT26-86000-C

`chain` lists an expiry's strikes with Deribit's bid, ask, mark and implied vol, next to the service's own marks
(the desk surface's and the LSV model's). Prices are in USDC per 1 BTC, as Deribit quotes them: 0.01 BTC costs a
hundredth of that. `quote` adds the sizes, the greeks, the fee and the margin that selling the minimum would need.

The service's marks use its vol at each strike from its latest snapshot, priced at Deribit's forward now. The
snapshot is up to one cycle old, and a move of the forward in those minutes would otherwise show up as a
difference between the marks.

### Trade

    python3 -s lsv/host/paper.py deribit sell BTC_USDC-23OCT26-86000-C 0.01             # at market
    python3 -s lsv/host/paper.py deribit sell BTC_USDC-23OCT26-86000-C 0.01 --limit 850 # a limit order
    python3 -s lsv/host/paper.py deribit buy  BTC_USDC-23OCT26-87000-C 0.01 --limit 600 --days 2
    python3 -s lsv/host/paper.py deribit spread BTC_USDC-23OCT26-86000-C BTC_USDC-23OCT26-87000-C 0.01
    python3 -s lsv/host/paper.py deribit close BTC_USDC-23OCT26-86000-C                 # all of it, at market
    python3 -s lsv/host/paper.py deribit cancel 3                                        # an open limit order

`spread SELL BUY AMOUNT` sells the first option and buys the second at market, both or neither. A call spread
caps the loss: at worst the gap between the strikes times the amount, minus what it collected (on 0.01 BTC with
strikes $1,000 apart, $10 at most).

### Follow it

    python3 -s lsv/host/paper.py deribit status      # cash, positions, P&L, margin, open orders
    python3 -s lsv/host/paper.py deribit history     # every fill and settlement
    python3 -s lsv/host/paper.py deribit mark        # what the service does every cycle, now

`lsv/host/lsvctl.sh status` and `lsvctl.sh summary` show the account too. Fills of limit orders and settlements
are written to `~/lsv_runs/notifications.txt`. So is an alert when the account falls below its maintenance
margin.

### How it is simulated

- **Market orders** take Deribit's live order book from the best price on, for the whole amount or not at all.
- **Limit orders** that the market can fill now trade at once, at the market's prices (at the limit or better),
  as on Deribit. Others wait, and fill at their limit once the market's best bid (to sell) or best ask (to buy)
  reaches it. That is checked every cycle and at every command. It is cautious: on Deribit, an order resting
  inside the spread may also fill when someone trades against it.
- **Amounts** are whole multiples of Deribit's minimum; **prices** are on its ticks (for BTC_USDC, 5 USDC below
  1,000 and 20 above).
- **Fees** are Deribit's. A trade pays 0.03 % of the underlying per leg, at most 12.5 % of the option's price.
  An option that pays at expiry pays a delivery fee of 0.015 % of the underlying, at most 12.5 % of what it pays,
  except daily options. Deribit's discount on combinations is left out, so a spread pays two full fees.
- **Margin** is an estimate of Deribit's standard margin, each short option on its own (the legs of a spread are
  not offset): initial max(0.15 S - OTM, 0.10 S) + mark, maintenance 0.075 S + mark, per unit, where S is the
  expiry's forward. An order is refused when the cash after it would not cover the initial margin. Below the
  maintenance margin, Deribit would start closing positions; the simulation raises an alert and closes nothing.
- **Settlement**: at expiry (08:00 UTC) an option is settled in cash at Deribit's delivery price for its index
  that day, which Deribit publishes shortly after.

### Files (`~/lsv_runs/paper/`)

- `account.json`: cash, positions, open orders.
- `trades.csv`: every fill and settlement, with its price, fee and the cash after it.
- `marks.csv`: every position at every look: Deribit's bid, ask and mark, the service's marks, the P&L at the
  mark and if closed now, the margin.
- `equity.csv`: the account at every look: cash, equity, P&L, realized P&L, fees, margin.

## Alpaca

### Set up (once)

1. Open a free account at <https://alpaca.markets>. Its dashboard comes with a paper account.
2. In the paper account, generate API keys. They differ from a live account's keys.
3. Write the key file and put the keys in it yourself (not in a chat):

        python3 -s lsv/host/paper.py alpaca init       # ~/.config/lsv/alpaca.env, owner-only, keys left empty

   Edit `ALPACA_KEY_ID=` and `ALPACA_SECRET_KEY=` in that file.
4. Check them:

        python3 -s lsv/host/paper.py alpaca account

The tool talks only to Alpaca's paper endpoint (`paper-api.alpaca.markets`) and refuses any other, so it cannot
place a live order.

### Look at the market

    python3 -s lsv/host/paper.py alpaca chain AAPL 2026-10-23                  # calls; --puts; --width 10
    python3 -s lsv/host/paper.py alpaca chain SPY 2026-11-20 --puts --marks lsv   # and the LSV engine's marks

`chain` lists an expiry's strikes with Alpaca's bid, ask, last trade, implied vol and delta, and next to them our
own marks (`--marks`, below): `desk` (the default) or `lsv`, which also needs the board.

### The marks of stock options

Stock and ETF options are American: they can be exercised at any time, and their stocks pay dividends. The marks
come from the underlying's chain now (`lsv/host/lsvfpga/equity_marks.py`, `lsv/docs/design.md` section 13), from
Alpaca's quotes (`--quotes alpaca`, the default) or Cboe's (`--quotes cboe`):

- **Alpaca's** are current. Without a market-data subscription they are its free "indicative" feed: derived from
  the market's quotes, not the quotes themselves. On AAPL's options at the close of 16 October their mids were
  within 1.5 cents of the real ones (the median; 9.5 cents at most). With Alpaca's Algo Trader Plus plan they are
  the market's own (OPRA's), through the same calls.
- **Cboe's** delayed chain has the real quotes, but 15 minutes old during the session. For an option that expires
  the same day, that is a large part of its time left: a typical 15-minute move of SPY (0.13 %, about a dollar)
  moves one at the money by about 50 cents.

`lsv/host/validate_quotes.py` measures what Alpaca's quotes cost. Every 5 minutes of a session it takes Alpaca's
quotes, and 15 minutes later Cboe's chain, which then shows the same moment. It compares the two option by option
(expiries within 14 days), and every 30 minutes the desk's marks fitted to each:

    python3 tools/spread.py -- python3 -s lsv/host/validate_quotes.py record [--symbols SPY,QQQ,IWM]
    python3 -s lsv/host/validate_quotes.py report [--day 2026-10-19] [--marks]   # the results so far

`record` waits for the open and stops at the close. Its report, `~/lsv_runs/quotes/<day>/report.txt`, follows
about 45 minutes later with the marks (`kill $(cat ~/lsv_runs/quotes/<day>/record.pid)` stops it). With Algo
Trader Plus, the same check shows whether Alpaca's quotes are then the market's.

From the chain:

- the carry: the Treasury's curve, the dividends (Alpaca's corporate actions, projected), the forward of each
  expiry as the options' put-call parity gives it, and the stock's price that the first expiry implies;
- each quote's European equivalent (its early-exercise premium taken off) and the desk surface fitted to them,
  on the computer (about 10 s);
- **desk**: Black-Scholes American at the surface's vol of the option. On 16 October it is inside the market's
  spread for 693 of SPY's 720 two-sided quotes and 613 of AAPL's 615;
- **lsv**: the LSV engine's American price on the board. The stochastic part is fitted there, then each option
  takes two backward marches with and without the exercise, about 0.4 s. A mark that fails the engine's
  checks (its flags, its bounds, its European against the surface's) is shown with a note instead.

The two differ where the LSV model's early-exercise premium differs from Black-Scholes's: smaller for SPY's puts,
larger for calls with a dividend before their expiry. The market's prices follow Black-Scholes's premium
(`design.md` 13), so `desk` is the one to mark to.

On the day an option expires, the LSV engine's grid stops resolving it some hours before the close: its moves
then span fewer than four of the grid's cells. That is an expiry's last (34 % / its vol)² hours: all of SPY's
expiry day at its 11 % of 16 October, a stock at 34 % its last hour. Its LSV mark is then shown as "not a mark",
and the desk's is the one; over those hours the LSV model's dynamics and premium are next to nothing anyway.

### Trade

    python3 -s lsv/host/paper.py alpaca buy  AAPL261023C00250000 1 --limit 3.10
    python3 -s lsv/host/paper.py alpaca spread AAPL261023C00260000 AAPL261023C00265000 1 --net -0.80
    python3 -s lsv/host/paper.py alpaca combo buy SPY261019P00750000 sell SPY261019P00755000 \
        sell SPY261019C00770000 buy SPY261019C00775000 --net -1.20         # an iron condor, one order
    python3 -s lsv/host/paper.py alpaca combo buy SPY261019C00760000 sell 2 SPY261019C00765000 \
        buy SPY261019C00770000 --qty 2                                    # two butterflies
    python3 -s lsv/host/paper.py alpaca combo sell SPY261019C00765000 buy 2 SPY261019C00770000   # a backspread
    python3 -s lsv/host/paper.py alpaca close AAPL261023C00260000 AAPL261023C00265000   # a spread, one order
    python3 -s lsv/host/paper.py alpaca close SPY261019P00750000 SPY261019P00755000 \
        SPY261019C00770000 SPY261019C00775000                             # the iron condor, one order
    python3 -s lsv/host/paper.py alpaca status [--marks desk|lsv] | orders | cancel ID

Options are named by their OCC symbol: AAPL, 23 Oct 2026, call, strike 260 is `AAPL261023C00260000`. A contract
is 100 shares and prices are per share. `spread` sells the first and buys the second as one order. `combo` sends
two to four legs as one order, each `buy` or `sell`, with a ratio before the symbol when it is not 1; `--qty` is
how many of the whole. A leg that sells an option held long, or buys one held short, closes it; the others open.
`--net` is the net price per share of the whole (each leg's price times its ratio), negative for a credit received
and positive for a debit paid. Without it, the order asks for the bid of each sold leg and the ask of each bought
one. `close` with two to four options held closes them in one order, in the proportions held.

### Alpaca's rules

- **Levels.** Covered calls and cash-secured puts (1), buying calls and puts (2), and orders of two to four legs
  (3), where every sold leg is covered by a bought one in the same order: verticals, butterflies, condors, iron
  condors and iron flies, backspreads. A ladder or a front ratio spread (more sold than bought) is refused, and so
  is a seagull or a jade lizard as one order; their short put can go on its own, as a cash-secured put. A call sold
  on its own, uncovered, is never allowed, and an order of legs takes no stock.
- **Ratios** are whole and in lowest terms: 1:2, not 2:4 (`--qty 2` for twice as many).
- **Orders** are for whole contracts, market or limit, for the day (`--gtc`: until cancelled), in regular
  hours only.
- **Expiry.** An option in the money by $0.01 or more is exercised. On paper, balances change at once, but the
  exercise and assignment records appear the next day.
- **Paper fills** use the market's best prices, without checking their size; 10 % of fills come in parts.
- **Quotes.** Without a market-data subscription, the option quotes are Alpaca's free "indicative" feed: current
  but modified, and its trades 15 minutes late. Alpaca means it for testing code. Its Algo Trader Plus plan ($99 a
  month) gives the market's own (OPRA's) through the same calls.

### Files (`~/lsv_runs/paper/`)

- `alpaca_equity.csv`: the account at every look (equity, cash, long and short value, options buying power).
- `alpaca_positions.csv`: every position at every look (quantity, entry, price, value, P&L).
- `alpaca_marks.csv`: the service's marks of the stock options held, every third cycle (`--equity-marks`,
  `--equity-every`): Alpaca's price, the desk's mark and vol, the LSV engine's mark, premium, delta and gamma,
  and why an LSV mark was left out. The latest are in `~/lsv_runs/latest_ALPACA.json` (with `--http`:
  `/latest/ALPACA`).
