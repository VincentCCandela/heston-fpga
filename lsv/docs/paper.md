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

### Trade

    python3 -s lsv/host/paper.py alpaca chain AAPL 2026-10-23              # calls; --puts; --width 10
    python3 -s lsv/host/paper.py alpaca buy  AAPL261023C00250000 1 --limit 3.10
    python3 -s lsv/host/paper.py alpaca spread AAPL261023C00260000 AAPL261023C00265000 1 --net -0.80
    python3 -s lsv/host/paper.py alpaca close AAPL261023C00260000 AAPL261023C00265000   # a spread, one order
    python3 -s lsv/host/paper.py alpaca status | orders | cancel ID

Options are named by their OCC symbol: AAPL, 23 Oct 2026, call, strike 260 is `AAPL261023C00260000`. A contract
is 100 shares and prices are per share. `spread` sells the first and buys the second as one order. `--net` is the
net price per share, negative for a credit received and positive for a debit paid. Without it, the order asks for
the bid of the sold leg and the ask of the bought one.

### Alpaca's rules

- **Levels.** Covered calls and cash-secured puts (1), buying calls and puts (2), spreads (3), where every sold
  leg is covered by a bought one in the same order. A call sold on its own, uncovered, is never allowed.
- **Orders** are for whole contracts, market or limit, for the day (`--gtc`: until cancelled), in regular
  hours only.
- **Expiry.** An option in the money by $0.01 or more is exercised. On paper, balances change at once, but the
  exercise and assignment records appear the next day.
- **Paper fills** use the market's best prices, without checking their size; 10 % of fills come in parts.
- **Quotes.** Without a market-data subscription, the option quotes shown are Alpaca's free "indicative" feed:
  delayed trades and modified quotes.

### Files (`~/lsv_runs/paper/`)

- `alpaca_equity.csv`: the account at every look (equity, cash, long and short value, options buying power).
- `alpaca_positions.csv`: every position at every look (quantity, entry, price, value, P&L).

The service's own model does not mark stock options yet: they can be exercised early (American), and pay
dividends, while the LSV model prices European options.
