// market_maker.v
//
// Quotes a call option around the FPGA's own fair value, and delta-hedges in
// the stock.
//
// Every time the stock's best bid/ask changes (or one of our option quotes is
// filled):
//
//   1. S      = mid of the stock's best bid/ask          (from the order book)
//   2. fair   = C_ref + delta*dS + 0.5*gamma*dS^2        (same expansion as your
//      delta_now = delta + gamma*dS                       quote_core; the laptop
//                                                         re-centres S_ref, C_ref,
//                                                         delta, gamma every second)
//   3. reservation price = fair - inventory * skew       (lean against inventory,
//                                                         Avellaneda-Stoikov style)
//   4. bid = floor(res - half_spread) to the cent,  ask = ceil(res + half_spread)
//      no bid once long  max_inv contracts, no ask once short max_inv
//   5. net delta (shares) = inventory * 100 * delta_now + stock position
//      if |net delta| > hedge_thresh: send a stock order the other way, priced
//      at the touch (sell at the bid / buy at the ask), assumed filled
//
// Only changes are sent: a new bid price, a new ask price, a cancel (qty 0) or
// a hedge. Orders go to risk_check.v; the "working" quotes and the stock
// position only change when risk accepts an order (acc_* inputs).
//
// Fixed point (same as fpga_quote.py): S_ref, C_ref, half_spread, skew are
// Q16.16 dollars; delta, gamma are Q8.24. Order prices are in ITCH units
// (1/10000 dollar). Option quantities are contracts (100 shares).
//
// This is a sequential state machine (~12 clocks per quote decision). It could
// be pipelined to take a new input every clock; it doesn't need to, because a
// new book update can't arrive sooner than ~21 clocks.

module market_maker (
    input  wire               clk,
    input  wire               rst,

    // stock book
    input  wire               book_upd,
    input  wire [31:0]        bid_px,
    input  wire               bid_ok,
    input  wire [31:0]        ask_px,
    input  wire               ask_ok,

    // model from the laptop
    input  wire signed [31:0] s_ref,
    input  wire signed [31:0] c_ref,
    input  wire signed [31:0] delta,
    input  wire signed [31:0] gamma,

    // quoting parameters
    input  wire               enable,
    input  wire signed [31:0] half_spread,
    input  wire signed [31:0] skew,          // $ per contract of inventory
    input  wire [15:0]        quote_size,
    input  wire [15:0]        max_inv,
    input  wire [31:0]        hedge_thresh,  // shares

    // fills of our option quotes (from the exchange / the simulator)
    input  wire               fill_valid,
    input  wire               fill_buy,      // our bid was hit: we bought
    input  wire [15:0]        fill_qty,

    // orders accepted by risk_check
    input  wire               acc_valid,
    input  wire               acc_instr,     // 0 option, 1 stock
    input  wire               acc_buy,
    input  wire [31:0]        acc_px,
    input  wire [15:0]        acc_qty,

    // orders to risk_check
    output reg                ord_valid,
    output reg                ord_instr,
    output reg                ord_buy,
    output reg  [31:0]        ord_px,
    output reg  [15:0]        ord_qty,       // 0 = cancel that side's quote
    output reg  [31:0]        ord_ref,       // fair value (option) / mid (stock), for the price band

    // state, for monitoring
    output reg  signed [15:0] inv,           // option contracts
    output reg  signed [31:0] stock_pos,     // shares
    output reg  signed [31:0] fair,          // Q16.16
    output reg  signed [31:0] delta_now,     // Q8.24
    output reg                wb_on,         // working bid
    output reg  [31:0]        wb_px,
    output reg                wa_on,         // working ask
    output reg  [31:0]        wa_px,
    output wire               busy,
    output reg  [31:0]        n_pend          // triggers that arrived while busy
);
    reg  [3:0]          step;
    reg                 pend;
    reg  [31:0]         hb, ha, mid;
    reg  signed [31:0]  s_q, ds, fpre, res;
    reg  signed [63:0]  t1, ds2, gds, net, bid_c, ask_c, fair_e4, hn;
    reg  signed [95:0]  t2;
    reg  [2:0]          mask;                // pending orders: hedge, ask, bid
    reg  [31:0]         ob_px, oa_px, oh_px, oref_opt;
    reg  [15:0]         ob_q, oa_q, oh_q;
    reg                 oh_buy;

    assign busy = (step != 4'd0);

    wire trig = (book_upd || fill_valid) && bid_ok && ask_ok;
    wire [51:0] s_prod = mid * 52'd429497;   // ITCH units -> Q16.16: x * 65536/10000

    // decision (step 8)
    wire signed [16:0] maxi      = $signed({1'b0, max_inv});
    wire signed [16:0] inv17     = inv;
    wire               want_bid  = enable && (bid_c >= 64'sd1) && (inv17 <  maxi);
    wire               want_ask  = enable && (ask_c >= 64'sd1) && (inv17 > -maxi);
    wire signed [63:0] ask_adj   = (ask_c <= bid_c) ? bid_c + 64'sd1 : ask_c;
    wire [31:0]        bid_e4    = bid_c[31:0] * 32'd100;
    wire [31:0]        ask_e4    = ask_adj[31:0] * 32'd100;
    wire signed [32:0] thr       = $signed({1'b0, hedge_thresh});
    wire               hedge     = enable && ((net > thr) || (net < -thr));
    wire signed [63:0] net_abs   = (net < 0) ? -net : net;
    wire [15:0]        hedge_q   = (net_abs > 64'sd65535) ? 16'hFFFF : net_abs[15:0];

    always @(posedge clk) begin
        ord_valid <= 1'b0;
        if (rst) begin
            step      <= 4'd0;
            pend      <= 1'b0;
            inv       <= 16'sd0;
            stock_pos <= 32'sd0;
            wb_on     <= 1'b0;
            wa_on     <= 1'b0;
            wb_px     <= 32'd0;
            wa_px     <= 32'd0;
            fair      <= 32'sd0;
            delta_now <= 32'sd0;
            mask      <= 3'd0;
            n_pend    <= 32'd0;
        end else begin
            if (fill_valid)
                inv <= fill_buy ? inv + $signed(fill_qty) : inv - $signed(fill_qty);
            if (acc_valid) begin
                if (acc_instr) begin
                    stock_pos <= acc_buy ? stock_pos + $signed({16'd0, acc_qty})
                                         : stock_pos - $signed({16'd0, acc_qty});
                end else if (acc_buy) begin
                    wb_on <= (acc_qty != 16'd0);
                    wb_px <= acc_px;
                end else begin
                    wa_on <= (acc_qty != 16'd0);
                    wa_px <= acc_px;
                end
            end
            if (trig && step != 4'd0) begin
                pend   <= 1'b1;
                n_pend <= n_pend + 32'd1;
            end

            case (step)
            4'd0: if (trig || pend) begin
                pend <= 1'b0;
                hb   <= bid_px;
                ha   <= ask_px;
                mid  <= ({1'b0, bid_px} + {1'b0, ask_px}) >> 1;
                step <= 4'd1;
            end
            4'd1: begin s_q <= s_prod[47:16];                              step <= 4'd2; end
            4'd2: begin ds  <= s_q - s_ref;                                step <= 4'd3; end
            4'd3: begin
                t1   <= (delta * ds) >>> 24;                               // Q16.16
                ds2  <= (ds * ds) >>> 16;                                  // Q16.16
                gds  <= (gamma * ds) >>> 16;                               // Q8.24
                step <= 4'd4;
            end
            4'd4: begin
                t2        <= (gamma * ds2) >>> 25;                         // 0.5*gamma*dS^2, Q16.16
                delta_now <= delta + gds[31:0];
                fpre      <= c_ref + t1[31:0];
                step      <= 4'd5;
            end
            4'd5: begin fair <= fpre + t2[31:0];                           step <= 4'd6; end
            4'd6: begin
                res  <= fair - inv * skew;
                hn   <= (inv * 64'sd100 * delta_now) >>> 24;               // option delta in shares
                step <= 4'd7;
            end
            4'd7: begin
                bid_c   <= ((res - half_spread) * 64'sd100) >>> 16;          // floor, cents
                ask_c   <= -(((-(res + half_spread)) * 64'sd100) >>> 16);   // ceil, cents
                fair_e4 <= (fair * 64'sd10000) >>> 16;
                net     <= hn + stock_pos;
                step    <= 4'd8;
            end
            4'd8: begin
                ob_px    <= want_bid ? bid_e4 : 32'd0;
                ob_q     <= want_bid ? quote_size : 16'd0;
                oa_px    <= want_ask ? ask_e4 : 32'd0;
                oa_q     <= want_ask ? quote_size : 16'd0;
                oref_opt <= fair_e4[31:0];
                oh_buy   <= (net < 0);
                oh_q     <= hedge_q;
                oh_px    <= (net < 0) ? ha : hb;
                mask <= { hedge,
                          (want_ask != wa_on) || (want_ask && ask_e4 != wa_px),
                          (want_bid != wb_on) || (want_bid && bid_e4 != wb_px) };
                step <= 4'd9;
            end
            default: begin                                          // send, one per clock
                if (mask[0]) begin
                    ord_valid <= 1'b1; ord_instr <= 1'b0; ord_buy <= 1'b1;
                    ord_px <= ob_px; ord_qty <= ob_q; ord_ref <= oref_opt;
                    mask[0] <= 1'b0;
                end else if (mask[1]) begin
                    ord_valid <= 1'b1; ord_instr <= 1'b0; ord_buy <= 1'b0;
                    ord_px <= oa_px; ord_qty <= oa_q; ord_ref <= oref_opt;
                    mask[1] <= 1'b0;
                end else if (mask[2]) begin
                    ord_valid <= 1'b1; ord_instr <= 1'b1; ord_buy <= oh_buy;
                    ord_px <= oh_px; ord_qty <= oh_q; ord_ref <= mid;
                    mask[2] <= 1'b0;
                end else begin
                    step <= 4'd0;
                end
            end
            endcase
        end
    end
endmodule
