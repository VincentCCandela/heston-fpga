# Options strategies

A catalogue of options strategies, grouped by family. It runs from single-leg trades and listed spreads to volatility, hedging, event, exotic, structured and market-specific trades. Alternative names are given in brackets. Where sources disagree on a name, see [Name clashes](#name-clashes).

**Notation:** strikes **A < B < C < D**, evenly spaced unless noted. All legs share one expiry unless *near* / *far* is given. A *debit* means you pay; a *credit* means you collect. ATM / ITM / OTM = at / in / out of the money; Δ = delta.

## Contents
1. [Single options](#single-options)
2. [Stock and options](#stock-and-options)
3. [Synthetics](#synthetics)
4. [Vertical spreads](#vertical-spreads)
5. [Ratios, backspreads and ladders](#ratios-backspreads-and-ladders)
6. [Straddles and strangles](#straddles-and-strangles)
7. [Butterflies](#butterflies)
8. [Condors and albatrosses](#condors-and-albatrosses)
9. [Lizards, seagulls and other hybrids](#lizards-seagulls-and-other-hybrids)
10. [Calendars and diagonals](#calendars-and-diagonals)
11. [Arbitrage, financing and market making](#arbitrage-financing-and-market-making)
12. [Volatility trading](#volatility-trading)
13. [Hedging](#hedging)
14. [Systematic income and overlays](#systematic-income-and-overlays)
15. [Event-driven](#event-driven)
16. [Exotic options](#exotic-options)
17. [Structured products](#structured-products)
18. [FX](#fx)
19. [Rates, credit and inflation](#rates-credit-and-inflation)
20. [Commodities and weather](#commodities-and-weather)
21. [Crypto](#crypto)
22. [Position management](#position-management)
23. [Name clashes](#name-clashes)
24. [On European, cash-settled venues](#on-european-cash-settled-venues)
25. [Sources checked](#sources-checked)

## Single options
- **Long call**: buy a call. Bullish. You can lose only the premium, and the upside is unlimited.
- **Long put**: buy a put. Bearish, or used as insurance. You can lose only the premium.
- **Short call** (naked call, uncovered call): sell a call you don't cover. Neutral to bearish. You keep the premium, but the risk is unlimited.
- **Short put** (naked put, uncovered put): sell a put. Neutral to bullish. Below the strike you lose like a stockholder.
- **Cash-secured put** (put underwriting): a short put with the cash to buy the shares set aside. It's like being paid to leave a limit buy order below the market.
- **LEAPS**: calls or puts with more than a year to expiry, used as stock substitutes or long-term hedges.

## Stock and options
- **Covered call** (buy-write; **overwriting** when you already own the shares): long stock + short call. Earns income, but caps the upside at the strike. OTM strikes keep more upside; ITM strikes give more downside cushion. Writing calls against only part of the holding is a **partial overwrite**.
- **Protective put** (married put when bought together with the shares): long stock + long put. Puts a floor at the strike and keeps the upside, minus the premium.
- **Collar** (protective collar, **fence**): long stock + long OTM put + short OTM call. It's a **zero-cost (costless) collar** when the call pays for the put. Adding the put to an existing covered call is a **hedge wrapper**. Run on a basket that tracks an index, it's a **split-strike conversion**.
- **Covered put**: short stock + short put. Income on a short position, with unlimited risk if the price rises.
- **Protective call** (married call): short stock + long call. Caps the loss on a short.
- **Reverse collar**: short stock + long OTM call + short OTM put.
- **Ratio write** (**short call synthetic straddle**): long stock + 2 short calls per 100 shares, which is economically a short straddle. More premium, but one call is naked.
- **Variable ratio write** (**short call synthetic strangle**): the same with the two calls at different strikes.
- **Covered strangle / covered straddle** (covered short strangle / covered short straddle): long stock + short call + short put (OTM or ATM). More income, but if the put is assigned you hold twice the shares.
- **The wheel**: sell cash-secured puts until assigned, then sell covered calls until the shares are called away, and repeat.
- **Stock repair**: on a stock that has fallen, buy 1 ATM call and sell 2 OTM calls for about zero cost. You break even at the short strike instead of at your purchase price, but make nothing above it.
- **Stock replacement**: buy a deep-ITM call (Δ ≈ 0.8) instead of the shares. Less capital, and the loss is capped at the premium.
- **Poor man's covered call** (**fig leaf**, LEAPS diagonal): long deep-ITM far-dated call + short near-dated OTM call. A covered call for a fraction of the capital. The mirror image is the **poor man's covered put**.
- **ZEBRA** (zero-extrinsic back ratio): buy 2 ITM calls (~70Δ each) and sell 1 ATM call. About 100 deltas with almost no time value, so the upside is like stock and the loss is capped at the debit. A put ZEBRA does the same for a short.
- **Fiduciary call / 90-10** (a barbell): T-bills plus calls, e.g. 90% bills and 10% calls. Participation with the capital protected; by put–call parity it's the same payoff as a protective put.
- **Covered-call dividend capture**: buy before the ex-date and sell an ITM call against the shares. The danger is early assignment the day before the ex-date.

## Synthetics
Put–call parity, *call − put = PV(forward − strike)*, means any one of call, put and stock can be built from the other two.
- **Synthetic long stock** (synthetic long, synthetic future, long combination): long call + short put, same strike and expiry.
- **Synthetic short stock** (synthetic short, short combination): short call + long put. The usual route when shares are hard to borrow; the borrow fee shows up in the option prices.
- **Synthetic long call** (synthetic call): long stock + long put, i.e. the protective put.
- **Synthetic long put** (synthetic put): short stock + long call, i.e. the protective call.
- **Synthetic short call**: short stock + short put, i.e. the covered put.
- **Synthetic short put**: long stock + short call, i.e. the covered call.
- **Synthetic covered call**: a short put, which has the covered call's payoff. **Synthetic covered put**: a short call. **Synthetic covered strangle**: two short puts at different strikes.
- **Long put synthetic straddle** (**reverse hedge**, simulated straddle): long stock + 2 ATM puts.
- **Long call synthetic straddle**: short stock + 2 ATM calls.
- **Short put synthetic straddle**: short stock + 2 short ATM puts. The short call version is the ratio write above.
- **Synthetic strangles**: the same four with two strikes. For example, the **long call synthetic strangle** is short stock + long calls at A and B; the short stock and the ITM call at A together stand in for the put.
- **Risk reversal** (long combo / short combo, split-strike synthetic): buy an OTM call and sell an OTM put (bullish), or the reverse (bearish). Often near zero cost, and the standard way to trade skew.

## Vertical spreads
Also called money spreads: one expiry, two strikes.

| Spread | Also called | Legs | Net | Best case |
|---|---|---|---|---|
| Bull call | long call spread, call debit spread | buy call A, sell call B | debit | above B |
| Bear put | long put spread, put debit spread | buy put B, sell put A | debit | below A |
| Bull put | short put spread, put credit spread | sell put B, buy put A | credit | above B |
| Bear call | short call spread, call credit spread | sell call A, buy call B | credit | below A |

For all four, max gain + max loss = the strike width. Debit spreads need the move; credit spreads earn the time decay.

## Ratios, backspreads and ladders
- **Call ratio spread** (call front spread, ratio call spread, bull ratio spread): buy 1 call A, sell 2 calls B, or 1×3 / 2×3. Peak profit at B; unlimited risk above.
- **Put ratio spread** (put front spread, ratio put spread, bear ratio spread): buy 1 put B, sell 2 puts A. Peak profit at A; risk below.
- **Call ratio backspread** (call backspread, reverse ratio spread): sell 1 call A, buy 2 calls B, usually for a credit. Needs a big rally; the worst case is at B.
- **Put ratio backspread** (put backspread): sell 1 put B, buy 2 puts A. Needs a crash; works as a cheap tail hedge.
- **Bull call ladder** (long call ladder): buy call A, sell calls B and C. A call spread financed by an extra short call; risk above C.
- **Bear put ladder** (long put ladder): buy put C, sell puts B and A. Risk below A.
- **Bear call ladder** (short call ladder): sell call A, buy calls B and C. Profits from a big rally, and keeps any credit if the price falls.
- **Bull put ladder** (short put ladder): sell put C, buy puts B and A. Profits from a crash, and keeps any credit if the price rises.
- **Christmas tree** (Christmas tree butterfly): buy 1 call A, skip B, sell 3 calls C, buy 2 calls D. A cheap, lopsided butterfly; the put version is the mirror image.

## Straddles and strangles
- **Long straddle**: buy an ATM call and an ATM put. Pays on a big move in either direction, but loses value to time decay (theta).
- **Short straddle**: sell both. Maximum profit if the price pins at the strike; unlimited risk.
- **Long strangle**: buy OTM put A and OTM call B. Cheaper than a straddle, but needs a bigger move.
- **Short strangle**: sell them, often at ~16Δ (about 1σ out). Wider profit zone; unlimited risk.
- **Long guts**: buy ITM call A and ITM put B. The strangle's payoff built from ITM options; it costs at least B − A more.
- **Short guts**: sell ITM call A and ITM put B.
- **Strip**: 1 call + 2 puts at one strike. Long volatility with a bearish tilt.
- **Strap**: 2 calls + 1 put. Long volatility with a bullish tilt.

## Butterflies
- **Long butterfly** (long call butterfly, long put butterfly): buy A, sell 2 B, buy C. A low-cost bet on finishing at B. Centred above or below the price, it becomes a directional bet (**bull / bear butterfly**).
- **Short butterfly** (short call / put butterfly, reverse butterfly): sell A, buy 2 B, sell C. Small credit; wins if the price leaves the A–C range.
- **Iron butterfly** (iron fly): sell a put and a call at B, buy put A and call C. A short straddle with wings, so the risk is bounded. A **broken-wing iron fly** moves one wing farther out.
- **Reverse iron butterfly** (long or inverse iron butterfly): buy the straddle and sell the wings. Long volatility with capped gains.
- **Broken-wing butterfly** (skip-strike or modified butterfly): one wing placed farther out. Often done for a credit, leaving no risk on one side.
- **Inverse broken-wing butterfly** (inverse skip-strike butterfly): the short version. Profits from a breakout, more on one side than the other.
- **Unbalanced (ratio) butterfly**, e.g. 1×3×2: uneven leg sizes that tilt the risk to one side.
- **Double butterfly**: two butterflies at different strikes. Two profit peaks and a wider zone.
- **Batman** (double ratio spread): a call ratio spread plus a put ratio spread, long legs near the money and short legs further out. Two profit peaks at the short strikes; risk beyond both. A defined-risk version is built from two butterflies.
- **Diagonal butterfly**: the body sold in a near expiry and the wings bought in a later one.

## Condors and albatrosses
- **Long condor** (long call condor, long put condor): buy A, sell B, sell C, buy D. Profits between B and C; the risk is the debit. Placed off-centre, it's a **bull / bear condor**.
- **Short condor** (short call / put condor, reverse condor): the reverse. A bet on a breakout.
- **Iron condor** (short iron condor in some books): a bull put spread (A/B) plus a bear call spread (C/D). The classic credit trade for a range-bound market.
- **Reverse iron condor** (long or inverse iron condor): buy put B and call C, sell put A and call D. A breakout bet with capped gains.
- **Albatross / iron albatross**: a condor or iron condor with a very wide body. The **reverse iron albatross** is the breakout version.
- **Broken-wing / unbalanced condor** (unbalanced iron condor): lopsided wings that remove the risk on one side.
- **Double condor / double iron condor**: two condors at different strikes.

## Lizards, seagulls and other hybrids
- **Jade lizard**: short OTM put + short OTM call spread. If the credit ≥ the call spread's width, there is no upside risk.
- **Twisted sister** (reverse jade lizard): short OTM call + short OTM put spread. If the credit ≥ the put spread's width, there is no downside risk.
- **Big lizard**: short ATM straddle + long OTM call. If the credit ≥ the distance to that call, there is no upside risk.
- **Seagull**: three legs. A bullish seagull (tastylive's **super bull**) is a call spread financed by a short put. A bearish seagull (**super bear**) is a put spread financed by a short call. Added to a stock holding, it becomes a **put-spread collar**; commodity producers call it a **three-way**.

## Calendars and diagonals
- **Long calendar** (call calendar, put calendar, time spread, horizontal spread): sell near, buy far, same strike. Wins if the price stays near the strike; long vega (gains when IV rises).
- **Short calendar** (reverse calendar): buy near, sell far. Wins on a big move or falling IV.
- **Long diagonal** (call diagonal, put diagonal): buy far and sell near at a different strike, e.g. buy far call A and sell near call B. The poor man's covered call is the deep-ITM case.
- **Short diagonal** (reverse diagonal): buy near and sell far at different strikes.
- **Double calendar** (calendar combination): a put calendar at A plus a call calendar at B. Done at a single strike, it's a **calendar straddle**.
- **Double diagonal**: sell near put B and call C, buy far put A and call D. An iron condor whose wings expire later.
- **Ratio calendar / ratio diagonal**: sell more near-dated options than the far-dated ones you buy.
- **Earnings calendar**: sell the expiry that contains the event and buy the next one. Collects the drop in the front month's IV after the event (the "IV crush").

## Arbitrage, financing and market making
- **Conversion**: long stock + long put + short call, same strike. Locks in the strike at expiry. Profitable when the synthetic is mispriced relative to rates, dividends or borrow costs.
- **Reversal** (reverse conversion): short stock + short put + long call.
- **Synthetic vs. real future**: the same parity trade on futures options.
- **Box spread** (long / short box): a bull call spread plus a bear put spread on strikes A/B. Pays B − A whatever happens. A long box is lending; a short box is borrowing. Use European-style options (SPX) to avoid early assignment.
- **Jelly roll**: a long call calendar plus a short put calendar at one strike. That's long the far synthetic and short the near one, so it trades the carry between two expiries.
- **Static surface arbitrage**: buy a butterfly priced below zero, buy a vertical priced below zero (or sell one priced above its discounted width), or buy a calendar priced below zero at the same forward moneyness. These are exactly the conditions an arbitrage-free mark has to satisfy.
- **Look-alike arbitrage**: one index traded through different contracts, e.g. SPX vs. SPY vs. ES options, or Deribit vs. CME bitcoin options. They differ in exercise style, settlement and dividend treatment.
- **Dividend play**: buy and sell the same deep-ITM calls in size before an ex-date, then exercise the long ones. Some holders forget to exercise, so part of your short calls are never assigned, and you hold covered stock through the dividend.
- **Early-exercise edge**: exercise deep-ITM American puts early to earn interest on the strike, and calls just before an ex-date. The profit comes from holders who don't.
- **Convertible arbitrage**: buy a convertible bond (a bond with an embedded call) and short stock to stay delta-neutral. Earns the coupon plus gamma on the embedded option. **Warrant arbitrage** works the same way.
- **Capital-structure arbitrage**: deep-OTM equity puts against the company's CDS, since both price the risk of default.
- **Market making**: quote around a theoretical value, earn the bid–ask spread, and hedge the book's delta (and vega) continuously.

## Volatility trading
Delta-hedged positions that profit from volatility rather than direction.
- **Vol arbitrage**: buy options when implied vol is below your forecast of realized vol (or your model's value), sell when it's above, and hedge delta. P&L per step ≈ `½·Γ·S²·(σ_realized² − σ_implied²)·Δt`.
- **Gamma scalping**: own gamma (e.g. a straddle) and re-hedge as the price swings, buying low and selling high to pay for the theta.
- **Short gamma / theta harvesting**: sell options and delta-hedge to collect the variance risk premium (implied vol usually exceeds realized). Jumps are the risk.
- **Variance-swap replication**: a 1/K²-weighted strip of OTM puts and calls, delta-hedged, pays realized minus implied variance. The VIX is this strip computed on SPX.
- **Vega trades**: long or short far-dated options (high vega, little gamma) to trade the level of IV.
- **Skew trades**: risk reversals, put spreads and ratio spreads against ATM options to bet on the slope of the smile (vanna).
- **Wings / curvature trades**: butterflies (e.g. the FX 25Δ fly) to trade the smile's curvature, i.e. vol of vol and tails (volga).
- **Term-structure trades**: calendars that trade the slope of IV across expiries.
- **Forward-vol trades**: calendars or forward-start options that trade the vol between two future dates.
- **Event-vol trades**: compare the implied move (the straddle price) with the expected move for earnings, CPI or FOMC, and buy or sell accordingly.
- **Dispersion**: sell index vol and buy single-stock vol (or the reverse). A bet that realized correlation comes in below implied. **Correlation swaps** trade it directly.
- **Cross-asset vol relative value**: buy the cheaper of two related vols and sell the richer, e.g. two stocks in one sector, an ETF vs. its largest holding, or BTC vs. ETH.
- **Model relative value**: trade strikes that are rich or cheap against a calibrated surface (Heston, LSV, …), hedging delta and vega with liquid strikes.
- **VIX options**: calls and call spreads as crash hedges, put spreads to bet on vol falling. They are priced off VIX futures, not spot VIX.

Swap-based volatility trades (variance, gamma, corridor and correlation swaps) are under [Exotic options](#exotic-options).

## Hedging
- **Index put hedge**: index puts sized by the portfolio's beta.
- **Put-spread hedge**: buy put B, sell put A. Cheaper insurance that covers a defined slice of the drawdown.
- **Put-spread collar**: holding + put spread + short call, at zero cost. JPMorgan's Hedged Equity fund rolls one every quarter.
- **Tail-risk hedging**: keep far-OTM puts, put backspreads or VIX calls on at all times. They lose money slowly in calm markets and pay off in crashes.
- **Dynamic portfolio insurance**: replicate a put by selling futures as the market falls (CPPI is a rules-based cousin). Its feedback loop is blamed for part of the 1987 crash.
- **Greek hedging**: neutralise a book's delta with the underlying, and its gamma and vega with other options.
- **Cross / proxy hedge**: options on a correlated index or ETF when the position's own options are illiquid.
- **Prepaid variable forward**: someone with a concentrated stock holding takes cash now and delivers a variable number of shares later. Economically, a collar plus a loan.

## Systematic income and overlays
- **Put-write** (CBOE PUT index): sell one-month ATM index puts, fully collateralised with T-bills.
- **Buy-write** (CBOE BXM index): hold the index and sell a one-month ATM call each month. The model behind covered-call funds.
- **Collar overlay**: hold the index, buy puts and sell calls on a fixed schedule (Cboe publishes a collar index).
- **0DTE premium selling**: same-day SPX iron condors, iron flies and short strangles. The time decay arrives within hours, and gamma is huge.
- **Buffer (defined-outcome) ETFs and buffered notes**: index + long ATM put + short put 10–15% OTM + short OTM call, usually built from FLEX options. The first slice of losses is absorbed and gains are capped, usually over a one-year period.

## Event-driven
- **Earnings straddle / strangle**: buy volatility when the implied move looks too small.
- **Earnings iron condor / iron fly**: sell the inflated IV and collect the crush.
- **IV run-up**: buy straddles a week or two before earnings and sell before the announcement.
- **Merger-arb options**: sell target puts below the deal price, buy target calls, or buy puts as insurance against the deal breaking. OTM calls on rumoured targets are the speculative version.
- **Pin plays**: butterflies centred on strikes with large open interest, where dealer hedging tends to pin the price into expiry.
- **Binary events** (FDA decisions, court rulings, elections): straddles, or backspreads tilted toward the expected direction.
- **Gamma-squeeze plays**: short-dated OTM calls in crowded names, where dealer hedging can amplify a rally.

## Exotic options
Traded OTC, or embedded in the structured products below.
- **Barriers**: knock-in and knock-out options (up-and-out call, down-and-in put, …). Cheaper than vanillas because they can vanish, or only come into existence, when a level trades. Variants: **double barriers**, **reverse barriers** (the barrier sits in the money), **window barriers** (watched only part of the time), **Parisian barriers** (the price must stay beyond the level for a while), and **rebates** paid on knock-out.
- **Digitals / binaries**: a fixed payout if the price ends above (or below) a strike, in cash (cash-or-nothing) or in the asset (asset-or-nothing). Hedged with a tight vertical. **Range binaries** pay if the price ends inside a band.
- **Touch options**: one-touch, no-touch, double one-touch and double no-touch. They pay if a level is touched (or never touched) before expiry.
- **Asians**: the payoff uses the average price (average-rate) or the average as the strike (average-strike). Cheap hedges for commodity buyers and sellers.
- **Lookbacks**: the payoff uses the best price over the option's life (fixed- or floating-strike). **Range options** pay the high minus the low; **Russian options** are perpetual lookbacks.
- **Ladder options**: lock in gains each time the price reaches a preset level.
- **Shout options**: the holder can "shout" once to lock in the current intrinsic value.
- **Forward-starts**: the strike is fixed at a future date, e.g. ATM in 3 months.
- **Cliquets / ratchets**: chains of forward-starts with capped and floored local returns; **Napoleons** and **reverse cliquets** are coupon-paying variants. Their value hinges on forward skew, where local-vol and stochastic-vol models disagree.
- **Compounds**: options on options (call on a call, put on a call, …). Used as contingent hedges, e.g. for a pending bid. **Installment options** let you pay the premium in stages and walk away by stopping.
- **Choosers**: you decide later whether it's a call or a put.
- **Contingent-premium (pay-later) options**: the premium is due only if the option ends in the money.
- **Extendibles**: the expiry can be extended on preset terms.
- **Bermudans**: exercisable only on set dates.
- **Power options**: the payoff is a power of the price, e.g. max(S² − K, 0).
- **Gap options**: triggered at one strike, paid from another.
- **Timer options**: expire when a realized-variance budget is used up, rather than on a date.
- **Passport options**: an option on your own trading account. You switch between long and short during its life and keep any final profit.
- **Quantos and compos**: a foreign asset's payoff paid in your currency, at a fixed FX rate (quanto) or at the spot rate against a strike set in your currency (compo).
- **Multi-asset options**: basket, rainbow (best-of, worst-of), spread, exchange (Margrabe) and outperformance options, all priced on correlation.
- **Mountain ranges** (Everest, Himalaya, Atlas, Altiplano, Annapurna): basket payoffs that drop, lock in or count the best and worst names over time.
- **Variance, volatility and gamma swaps**: realized variance (or vol) against a fixed strike. A gamma swap weights each day's variance by the price level.
- **Corridor and conditional variance swaps**: count variance only while the price is inside a range, or above or below a level.
- **Correlation and covariance swaps**: realized correlation (or covariance) against a fixed strike.

## Structured products
- **Autocallables** (Phoenix, snowball, express certificates): coupons while the price stays above a barrier, early redemption above the call level, and an embedded short down-and-in put. The most common retail structured product. **Worst-of** versions reference several stocks.
- **Reverse convertibles** (barrier reverse convertibles): a bond + a short put, often knock-in. You get a high coupon, or the stock if it falls.
- **Principal-protected notes**: a zero-coupon bond + a call or call spread.
- **Shark fins**: a protected note whose call is up-and-out. Participation up to a barrier, then a fixed rebate.
- **Twin-wins**: profit from moves in either direction unless a down barrier is hit.
- **Range accruals**: a coupon accrues for each day the underlying stays inside a range.
- **Discount certificates**: the stock bought at a discount with the upside capped, i.e. a covered call.
- **Bonus certificates**: stock + down-and-out put. You get at least the bonus level unless a barrier below it is hit.
- **Outperformance / booster notes**: leveraged upside from extra calls, sometimes capped.
- **Turbos, knock-out warrants, mini-futures, CBBCs**: listed barrier products (a down-and-out call for longs, an up-and-out put for shorts), used as leveraged bets in Europe and Hong Kong.
- **Accumulators / decumulators**: buy (or sell) daily at a discount until a knock-out, at double size when the price moves against you ("I kill you later").
- **Dual-currency deposits**: a deposit plus a short FX option. You earn a higher rate, but are repaid in the other currency at the strike if the rate moves past it.

## FX
- **25Δ risk reversals and butterflies**: the market's standard skew and smile quotes, traded as packages.
- **Range forward** (cylinder, zero-cost collar): protection beyond one rate, paid for by giving up gains beyond another.
- **Participating forward**: full protection, with the opposite option sold on only part of the amount.
- **Forward extra** (forward plus): a guaranteed worst-case rate plus participation in favourable moves, until a barrier locks you into the forward.
- **Seagull**: a collar with an extra short option to cheapen it.
- **Knock-out forwards and KIKO forwards**: forwards that disappear (or switch on) at barriers. KIKOs (knock-in, knock-out) caused large corporate losses in Korea in 2008.
- **TARFs** (target redemption forwards): a strip of forwards that knocks out once accumulated gains hit a target. Losses are often leveraged.
- **Faders**: fade-in options build their notional for each day the rate fixes inside a range; fade-outs lose notional for each day outside it.
- **Accumulators, dual-currency deposits, touch options and range binaries**: see [Structured products](#structured-products) and [Exotic options](#exotic-options).

## Rates, credit and inflation
- **Caps, floors and collars**: strips of caplets and floorlets that protect floating-rate borrowers and lenders. A rates collar is a bought cap plus a sold floor.
- **Cap and floor spreads** (corridors): protection between two rate levels.
- **Payer / receiver swaptions**: the right to pay or receive fixed, hedging rates rising or falling. **Swaption straddles and strangles** trade rate volatility; **swaption collars** hedge within a range.
- **Mid-curve options**: short-dated options on rates that start further out, e.g. on SOFR futures a year or more ahead.
- **Bond and bond-futures options**: directional or volatility trades on government bonds.
- **CMS spread options**: pay on the difference between two swap rates (steepener and flattener bets).
- **Callable bonds**: a bond with a Bermudan swaption embedded for the issuer.
- **CDS index options** (credit swaptions): payer and receiver options on CDX and iTraxx spreads.
- **Inflation caps and floors**: options on inflation-linked rates.

## Commodities and weather
- **Producer / consumer collars and three-ways**: fences, and seagulls (a collar plus an extra short option).
- **Average-price options** (APOs): Asians settling on a month's average, common in oil and metals.
- **Spread options**: on crack (refining margin), spark (power vs. gas), crush (soybean processing) and calendar spreads (CSOs).
- **Swing options**: energy contracts with a flexible delivery volume on each date.
- **Weather options**: on heating and cooling degree-day indices (HDD / CDD).

## Crypto
- **Dual-currency investments and option vaults**: weekly covered calls (you deposit coin) or cash-secured puts (you deposit stablecoins), packaged as a yield.
- **Shark fins and snowballs**: versions of the structured products above, sold by crypto exchanges.
- **Cross-venue arbitrage**: the same expiry on Deribit, OKX, Bybit and CME.
- **Power perpetuals** (e.g. Squeeth, which tracks ETH²) and **everlasting options**: perpetual, funding-based convex payoffs.

## Position management
Techniques that are often listed alongside strategies.
- **Rolling**: close and reopen at another strike or expiry (roll out, up, down, or up-and-out; often "for a credit").
- **Legging in / out**: build or unwind a spread one leg at a time for better fills, at the cost of being unhedged in between.
- **Converting**: sell a higher call against a winning long call to lock in a vertical, or add a wing to make it a butterfly.
- **Inverting a strangle**: roll the short leg the price is moving away from past the strike it is moving toward, so the position becomes short guts.
- **Laddering**: stagger strikes and expiries, e.g. rolling protective puts down, or selling covered calls across several months.
- **Mechanical rules**: e.g. open short premium ~45 days out, take profit at 50% of the credit, and close or roll at 21 days (tastylive-style).
- **Closing before expiry**: avoids pin risk (not knowing whether a short option near the strike will be assigned), and early assignment on American options, especially before dividends.

## Name clashes
The same trade goes by several names, and some names mean different trades:
- **Long / short, reverse / inverse:** "iron butterfly" and "iron condor" usually mean the credit versions. Some sources call those *short* and the debit versions *long*; others call the debit versions *reverse* or *inverse*.
- **Ladders:** bull call ladder = long call ladder; bear put ladder = long put ladder; bear call ladder = short call ladder; bull put ladder = short put ladder.
- **Christmas tree:** the 1 / skip / 3 / 2 butterfly (The Options Playbook), or a ladder (other books).
- **Combo / combination:** a risk reversal with split strikes (Macroption's long / short combo), or synthetic stock at one strike (The Options Playbook's long / short combination).
- **Synthetic straddle:** usually the long call synthetic straddle (short stock + 2 calls). McMillan calls long stock + 2 puts a *reverse hedge*.
- **Fence:** a collar; in commodities, sometimes a three-way.
- **Seagull / three-way / super bull / super bear / put-spread collar:** variations on a three-leg collar.
- **Batman:** a double ratio spread, or (defined-risk) two butterflies.
- **One trade, several names:**
  - fig leaf = poor man's covered call = LEAPS diagonal
  - skip-strike = broken-wing = modified butterfly
  - front spread = ratio spread = ratio vertical
  - backspread = ratio backspread = reverse ratio spread
  - cylinder = range forward = zero-cost collar
  - calendar = time spread = horizontal spread
  - vertical = money spread
  - married put = protective put; married call = protective call
  - naked = uncovered

## On European, cash-settled venues
Deribit, SPX and XSP options are European and cash-settled.
- The wheel, dividend plays, the early-exercise edge and assignment risk only apply to physically settled American options (single stocks, ETFs).
- Every listed structure above can be built from those chains. The stock-plus-option trades need the coin, a future or an ETF as the "stock" leg.
- Exotic options and structured products trade OTC; neither venue lists them.
- Deribit's BTC and ETH options settle in the coin: a call pays max(S − K, 0)/S coins. Premiums and P&L therefore carry coin exposure, and the hedge has to include it.

## Sources checked
Names were cross-checked against:
- [Macroption: all option strategies](https://www.macroption.com/all-option-strategies/) (A–Z list with aliases)
- [The Options Playbook](https://www.optionsplaybook.com/option-strategies/)
- [Option Alpha strategies](https://optionalpha.com/strategies)
- [Wikipedia: Options strategy](https://en.wikipedia.org/wiki/Options_strategy)
- tastylive on the [super bull](https://www.tastylive.com/shows/from-theory-to-practice/episodes/strategy-session-super-bull-04-26-2016), [super bear](https://tastylive.com/shows/from-theory-to-practice/episodes/the-super-bear-04-17-2017) and [Batman](https://www.tastylive.com/shows/options-jive/episodes/introducing-the-batman-05-24-2017)
- Unofficed on the [iron albatross](https://unofficed.com/courses/multimodal-spreads/lessons/iron-albatross-spread/) and [double iron condor](https://unofficed.com/courses/multimodal-spreads/lessons/double-iron-condor/)
