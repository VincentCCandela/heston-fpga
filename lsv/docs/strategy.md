# The strategy: capped-risk option selling on cheap stocks

`lsv/host/strategy.py` (the library: `lsv/host/lsvfpga/strategy.py`) sells short-dated, defined-risk option
structures on cheap stocks whose options have high open interest, priced on the FPGA:

- **put spreads**: a put sold and the next listed put down bought;
- **call spreads**: a call sold and the next listed call up bought;
- **iron condors**: both on one expiry.

Every structure caps its loss at the gap between its strikes less the credit it collected, so no move of the
stock can lose more. The caps on top of that are shares of a configured capital. By default that is 2,000 USD:
2.5 % per trade, 5 % per underlying, 20 % in all. Nothing is naked, nothing is bought on margin.

It is not a proven way to make money. The structures are fair bets at the market's mids, by the market's own
odds. Over many trades they earn something only if two things hold:

- the options' implied vol keeps exceeding the moves that follow (the variance risk premium);
- the orders are filled at the model's fair price or better, instead of at the market's worse side.

The strategy is built to test both on paper first.

## What runs where

| | where | why |
|---|---|---|
| the chains (Cboe's delayed quotes), the stock now (Alpaca's IEX feed), daily closes, the Treasury's curve, dividends | computer | the internet |
| the desk surface fitted to each chain's European equivalents | computer | a nonlinear least-squares fit; the LSV build is full (99 % of the memory blocks) |
| each quote's early-exercise premium, to make the surface's European equivalents | computer | the market's convention is Black-Scholes's premium; on the engine it would be two backward marches per quote, minutes per chain |
| **LSV**: the stochastic part fitted on the engine; every out-of-the-money option's delta, from two forward marches with the stock 0.5 % either side (these choose the legs); the forward march (European prices, the chances, the at-the-money variances of every expiry for the events and the vrp); two backward marches per leg (American prices, deltas), at the chain's moment and with the stock moved to now | **FPGA** (LSV build) | |
| **Heston and Bates**: fitted on the engine (business-time clock; Bates from Heston's optimum, jump laws per interval); every out-of-the-money option, the chances and the at-the-money variances priced by its PDE solves, and the deltas from its grid | **FPGA** (Bates build) | |
| the candidates, the filters, the caps, the orders and their fills, the records | computer | logic, comparisons and the network |

## A cycle

Every 15 minutes of a session (`every` in `config.json`), from 16 minutes after the open, when Cboe's delayed
chain first shows the session, to 20 minutes after the close, when it shows the close. Per underlying:

1. **The chain.** Cboe's delayed chain: the market's own quotes, 15 minutes old. In the session's first minutes it
   can still show the last session: at 09:46 on 22 Oct, AMC's chain was from 15:59:59 the day before. An
   underlying whose chain is from before today's open has no book that cycle, and `log.txt` says so in a line.
2. **The desk surface.** `EquityMarks.build`: the carry (rates, dividends, the forwards the options imply), the
   European equivalents, and the desk surface fitted to them.
3. **The model's prices**, on the board:
   - every out-of-the-money option's delta, and from these the legs: |delta| from 0.01 to 0.08 past the sold
     band;
   - every expiry's at-the-money variance, for the events and the vrp;
   - every leg's price at the chain's moment;
   - every leg's price with the stock moved to its price now. For the LSV this holds each strike's vol
     (`EquityMarks.moved`); Heston's and Bates' prices scale with the forward;
   - every leg's delta;
   - the chance of the stock ending above each strike, from the slope of European calls 1 % either side of it.

   An LSV price that fails `EquityMarks.check` takes the desk's, and so does a chance more than 3 points from the
   desk surface's.
4. **The candidates and their filters** (below).
5. **The orders.** Last cycle's orders are filled or cancelled, expired positions settled, positions closed where
   a rule says so, and new positions opened for the best candidates within the caps.

## A candidate's numbers

All of these are per share; a contract is 100 shares.

| | |
|---|---|
| **credit** | the market's mid now: the chain's mid credit moved by the model's change since the chain's moment |
| **fair** | the model's credit with the stock now |
| **edge** | the chain's mid credit less the model's credit at the same moment: how rich the market's quotes are next to the model |
| **natural** | the credit at the market's worse side: sold at the bids, bought at the asks |
| **most loss** | the widest gap between a sold and a bought strike, less the credit |
| **P most / P loss / P all** | the chances of losing the most it can, of losing anything, and of keeping all of the credit, from the model's distribution of the stock at expiry |
| **vrp** | the expiry's at-the-money implied vol over the stock's realized vol (20 trading days) |
| **score** | edge over most loss: the ranking |

## The filters (config.json)

| setting | default | |
|---|---|---|
| `min_days`, `max_days` | 4, 21 | the expiries traded |
| `short_delta` | 0.15-0.30 | the sold strikes' \|delta\|, the stock now |
| `width_steps` | 1 | the bought strike this many listed strikes further out |
| `min_oi` | 200 | each leg's open interest |
| `max_spread`, `max_spread_rel` | 0.05, 25 % | each leg's bid-ask: within 5 cents or a quarter of its mid |
| `min_credit`, `min_credit_frac` | 0.05, 20 % | the credit at least 5 cents and a fifth of the width (the most loss at most four times the credit) |
| `edge_min` | 0 | never sell below the model's fair credit |
| `vrp_min` | 1.0 | implied vol at least the realized |
| `max_p_max` | 35 % | the chance of the most loss |

**Events.** An earnings report shows in the options before the company announces it. The at-the-money total
variance jumps between the two expiries around the report. The strategy looks at each interval between
expiries, 3 to 120 days out, against its neighbours (the one before and the two after). It counts an event where
both hold:

- the variance rises by at least a 3 % move more than the neighbours' forward variance would give;
- the interval's forward variance is at least 1.5 times theirs.

A neighbour with no forward variance is left out of the median. That happens on a flat stretch, where the
surface's fit pins an expiry to the one before. With fewer than two neighbours left, the median of every interval
that has some forward variance is used instead. Without this, a flat stretch made each interval beside it an
event.

Every expiry from that interval's end on is kept out, and so is every expiry from a date listed in `events.csv`
(`symbol,date,note`). On 21 October the options showed these, matching the announced dates where there are
any:

| | the move the options price in | before |
|---|---|---|
| SOFI | 9.4 % | 30 Oct (it reports on 27 Oct) |
| F | 6.2 % | 30 Oct (28 Oct) |
| AMC | 9.2 % | 6 Nov |
| NIO | 5.4 % | 27 Nov |

**Ex-dividend dates.** A structure with a sold call is kept out when an ex-date comes before its expiry.

## The caps and the size

- **Per trade:** the most a new position can lose, at the order's limit, is at most `risk_trade` of the
  capital. The quantity is the whole number of contracts within it.
- **Per underlying and in all:** the most all open positions and open orders can lose is at most
  `risk_name` per underlying and `risk_total` in all.
- **Counts:** at most `max_positions` positions, `max_per_name` per underlying, and `max_new_per_day` new
  ones a day.
- **Daily loss:** no new positions once the day's loss reaches `daily_loss` of the capital.
- **STOP:** `strategy.py stop` writes the file `STOP`, and no new positions are opened while it is there.
  The open ones are still managed.

## The exits

In order:

1. **The expiry day, from 15:30 New York:** a position with a sold strike within 3 % of the stock, or in the
   money, is closed at the natural price. Holders can exercise until 5:30 pm, so after the close a short option
   near the money can be assigned on news. A position far out of the money is left to expire worthless.
2. **An event before the expiry**, found since the position was opened.
3. **An ex-dividend date** within a day and a half, with a sold call near the money (early assignment).
4. **Profit:** half the credit made (`take_profit`).
5. **Loss:** `stop_mult` times the credit lost, if set. By default it is not set: the structure's cap is the
   stop.

## The orders

Every order is a limit order for one cycle. Not filled by the next cycle, it is cancelled, and the next attempt
at the same structure asks a cent less: less credit when opening, a cent more debit when closing. An opening
order never asks less than the model's fair credit or the natural one, whichever is higher. A closing order goes
up to a cent past the natural.

- **dry** (the default): the orders are simulated on the market's later chains. Each order lives for one cycle
  of the market's time (15 minutes) and fills at its limit, never better, never in part, by the first chain
  shown within that time where either holds (`dry_fill`, default `trades`):
  - the natural price reaches the limit;
  - every leg traded at its share of the limit or better, or is quoted so.

  A leg's share of the limit is its mid now, less the same concession on every leg (sold legs lower, bought legs
  higher), so that the shares add up to the limit. The trades are Cboe's last trade price and time for each
  option, after the order went in.

  With `dry_fill: natural`, only the first rule counts. That is the cautious side; `trades` is the hopeful one,
  since a trade at our price is not necessarily our fill.
- **paper**: Alpaca's paper account. Each order is one order of legs (Alpaca's `mleg`, a credit as a negative
  limit), for the day, and Alpaca reports the fills. **Not yet tried against Alpaca:** the first paper session
  checks the order words and the fill reports on one contract.

Expired positions are settled at the stock's close on the expiry day (IEX's daily bar, or Cboe's chain after the
close), each leg at its value then.

## The models

`config.json`'s `model` sets which of these prices the legs and the chances:

- **lsv** (the default), the LSV engine;
- **heston** and **bates**, the PDE engine on the Bates bitstream;
- **desk**, the computer alone.

`strategy.py compare` scans with each model on the same chains, fetched once. With `--program` it switches the
board's bitstream between them and leaves the LSV build on it. The report goes to `models_<time>.txt`.

**On the closing chains of 21 October** (`~/lsv_runs/strategy/models_2026-10-22_0048.txt`): SOFI, F, MARA, AMC,
NIO and GRAB, the 107 legs of their expiries 4 to 21 days out. Each model's prices are set against the market's
bid-ask at the chain's moment.

| | legs inside the bid-ask | \|mark - mid\|, median | its fit to the chain (rms) | candidates passing | the board's time, 6 names |
|---|---|---|---|---|---|
| desk | 105 (98 %) | 0.13 c | inside for 763 of 782 quotes | 4 of 36 | none (the computer: 31 s) |
| LSV | 105 (98 %) | 0.13 c | 0.01-0.08 vol points from the desk (inside for 767 of 782) | 3 of 36 | 103 s |
| Heston | 64 (60 %) | 0.60 c | 2.6-8.7 vol points from the mids | 6 of 36 | 68 s |
| Bates, a jump law per interval | 84 (79 %) | 0.31 c | 1.9-8.4 vol points from the mids | 8 of 31 | 1,499 s |

- **LSV reproduces the desk surface.** That is how it is built: the leverage is solved so that every strike and
  expiry matches.
- **Heston and Bates cannot follow these short-dated smiles.**
  - Heston has five parameters for the whole surface. Bates adds jumps, but even with a jump law for every
    interval between expiries, AMC's chain is 8 vol points rms away.
  - Their errors pass as edges: the worse the fit, the more candidates pass. On MARA, Heston saw a 2.5 cent edge
    in the best condor where LSV saw 0.3.
  - Bates' closest fit takes 2 to 8 minutes per underlying, too long for a 15-minute cycle across six names.
- **So the strategy prices with LSV.** Even then the edges are a few tenths of a cent. The desk and LSV, a few
  hundredths of a vol point apart, rank MARA's condors differently.

## Running it

    python3 -s lsv/host/strategy.py init [--capital 2000] [--symbols SOFI,F,MARA,AMC,NIO,GRAB]
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py screen [--set]      # which names pass
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py scan               # the candidates now
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py compare --program  # the models side by side
    python3 tools/spread.py -- python3 -s lsv/host/strategy.py run [--sessions 5] # dry run, a cycle every 15 min
    python3 -s lsv/host/strategy.py status | report | stop | resume

The board must stay attached and the computer awake through a session. Without the board, or with it busy, a
cycle takes the desk's prices and says so in its records. So does an underlying the engine cannot price.
`log.txt` gets its error and traceback when the error first appears or changes, and a line when the board
prices it again. MARA was priced this way in 18 of 19 cycles on 22 Oct, before the damping fix
(`design.md`).

## Files (`~/lsv_runs/strategy/`)

- `config.json`: the settings above.
- `events.csv`: earnings dates to keep out.
- `state.json`: positions, orders, the day's counts, the models' last fits (their warm starts).
- `log.txt`: every order, fill, close and refusal, with the reasons; a failed underlying's traceback; the engine
  failing an underlying (from when it starts to when it ends); a chain from before today's open.
- `candidates.csv`: every candidate of every cycle, with its numbers and why it was kept out.
- `trades.csv`: every opening, closing and settlement, with its price, fees and P&L.
- `equity.csv`: every cycle's realized and paper P&L, the most the open positions can lose, the counts.
- `models_<time>.txt`: `compare`'s reports.

**Versions.** When the code or the settings change in the middle of a run, `config.json`'s `label` names the new
version (v1, v2, ...). Every row of the three CSV files carries the label it was written under, in its last
column. So does each order and position in `state.json`: a position keeps the label it was opened under until it
is closed. `report` shows each version's positions apart. `VERSIONS.txt` in the directory says what each label
was, from when to when. A copy of the directory from just before a change goes in `archive/`.

## Limits

- **The data is 15 minutes old.** Moving the marks with the stock wins back most of that delay on these names:
  80 to 96 % of the moved marks were inside the spread near the money in the delay tests of 20 and 21 October
  (`lsv/docs/market-data-options.md`, `~/lsv_runs/quotes/2026-10-21/delay.txt`). It does not win it back on the
  ETFs.
- **Same-expiry structures only.** No calendars or diagonals: their value at the first expiry depends on the
  vol curve then, which the models would have to forecast.
- **Fills.** Paper fills are not market fills. A dry fill needs the market's natural price, and a paper fill is
  Alpaca's simulation.

  Where these options really trade was measured from the chains recorded on 20 October (all day) and 21 October
  (13:45-16:00). A trade is any rise in an option's volume between two recorded moments, placed against the bid-ask
  quoted nearer it. The strategy's kind of leg (4 to 21 days, out of the money, |delta| 0.05 to 0.45) gave 2,778
  trades:

  | the leg's bid-ask | trades | at the bid | at the mid | at the ask | elsewhere |
  |---|---|---|---|---|---|
  | 1 cent wide | 1,898 | 53 % | (no cent between) | 47 % | |
  | 2 cents wide | 675 | 29 % | 49 % | 22 % | |
  | 3 to 5 cents wide | 192 | 18 % | 56 % | 11 % | 16 % |

  Where there is a cent between bid and ask, about half the trades are at the mid: 45 to 56 % for SOFI, F,
  MARA and AMC. A one-cent market cannot trade between its bid and ask. A spread of such legs can still fill at its
  net mid, with one leg at its bid and the other at its ask.

  So orders at the mid are realistic. The dry run's default rule (`dry_fill: trades`) counts them; the natural
  rule alone would understate them.
- **Assignment** is handled by the exits above. A position assigned anyway, on paper, shows up as shares in the
  account.
