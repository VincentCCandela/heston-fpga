# FPGA market maker: ITCH parser → order book → option market maker → risk gate

```
ITCH bytes ─► itch_parser ─► order_book ─► market_maker ─► risk_check ─► orders
 (1 B/clk)     filter one     order table    fair value,      kill, qty,
               stock, decode  (BRAM) + top   quotes, skew,    price band,
               fixed offsets  16 levels/side delta hedge      position,
                                                ▲ fills       notional, rate
                                                └── accepted ◄──┘
```

## In your GUI

Put `mm_gui.py`, the updated `finance_gui.py` and this `mm/` folder in your
project folder (next to `option_gui.py`). The launcher gets a fourth button,
**FPGA Market Maker**:

- pick a synthetic market or a NASDAQ ITCH file, the option, the quoting and
  the risk settings
- the Python model always runs (it's the reference and simulates the option
  fills); tick **FPGA board over JTAG** to also run the replay on the board
- Run replay shows the stock mid from the order book, the option's fair value
  with your bid/ask, inventory and hedge, tick-to-order latency (typical and
  worst), rejections by risk check, and whether the board made exactly the
  same decisions as the model (order hash)

The replay files for each run go to `mm_run/` next to `mm_gui.py`. The board's
replay ROM is part of the bitstream, so build it from `mm_run/itch_replay.mem`
and `mm_run/fills.mem`; if you change the replay, rebuild, or the board row
will show "differ".

## Files

| file | what it is |
|---|---|
| `rtl/itch_parser.v` | NASDAQ ITCH 5.0 parser, one byte per clock, filters one stock (locate learned from the `R` message) |
| `rtl/book_side.v` | one side of the book: best N levels in registers, find/insert/remove in 1 clock |
| `rtl/order_book.v` | order-reference table in block RAM + both sides; handles A F E C X D U P |
| `rtl/market_maker.v` | call fair value from your delta-gamma expansion, inventory-skewed quotes, delta hedge |
| `rtl/risk_check.v` | pre-trade risk gate, all checks in parallel, 1 clock |
| `rtl/mm_core.v` | wires the four together; latency counters and an order hash |
| `rtl/mm_replay.v` | streams an ITCH recording from block RAM at 1 byte/clock, applies fills |
| `rtl/board/mm_vio_top.v`, `create_vio.tcl` | board top with a VIO, like your pricer / quote designs |
| `itch_sim.py` | ITCH encoder, synthetic market, reader for NASDAQ's real day files |
| `mm_model.py` | bit-exact Python model, clock-accurate; also generates the fills |
| `mm_backends.py` | runs a replay on the model / the board for `mm_gui.py` |
| `fpga_mm_vio.py` | runs the replay on the board over JTAG (also usable from the command line) |

## Building the board design

1. New Vivado project, same part as the pricer (xc7z020). Add `rtl/*.v` and
   `rtl/board/mm_vio_top.v`, top = `mm_vio_top`.
2. Run a replay in the GUI once (or `python mm/mm_model.py`), then add
   `mm_run/itch_replay.mem` and `mm_run/fills.mem` to the project; they fill
   the ROMs.
3. `source rtl/board/create_vio.tcl`
4. Drive `clk` the same way `quote_vio_top.v` does (same XDC lines).
5. Bitstream + `write_debug_probes mm_vio_top.ltx`. Set `MM_BITFILE` and
   `MM_LTXFILE` to those files, then tick **FPGA board over JTAG** in the GUI.

Rough size: ~32 BRAM36 (16 for the 64 KB replay ROM, ~15 for the order table),
~10 DSP48, a few thousand LUTs/FFs. The single-clock 96-bit `gamma*dS²` multiply
is the likeliest timing path; split step 4 of `market_maker.v` if 100 MHz fails.

## Latency on the FPGA, in clocks (from the clock the message's last byte arrives)

| trigger | to book update | to first order out of risk |
|---|---|---|
| Add (A/F) | 8 | 18 |
| Execute/Cancel/Delete (E C X D) | 7 | 17 |
| Replace (U) | 11 | 21 |
| fill of our quote | – | 11 |

Every run gives exactly these numbers. The GUI converts them to ns with the
clock it measures on the board.

## What's simplified

- The rate limiter counts FPGA clocks; the replay runs at line rate, so set
  the refill for compressed time.
- Hedge orders are priced at the touch and assumed filled; option fills come
  from the simulator (Avellaneda–Stoikov intensity `A·exp(-k·distance)`).
- Orders don't leave the board yet. Next step: Ethernet in the fabric, then
  an order-entry protocol (NASDAQ OUCH) out, and MoldUDP64 framing in.
- Book levels past 16 are dropped (counted). The touch stays exact.
- `S_ref, C_ref, delta, gamma` are fixed for a replay; live, the laptop
  re-centres them every second through the VIO, like `live_quote_gui.py`.
