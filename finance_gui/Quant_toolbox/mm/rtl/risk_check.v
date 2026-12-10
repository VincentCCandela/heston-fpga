// risk_check.v
//
// Pre-trade risk gate. Every order passes through here on its way out; all
// checks run in parallel and the decision is registered, so an order costs
// exactly 1 clock. A software gateway does the same checks one after another,
// usually on another thread, and its time varies from order to order.
//
// Checks (reason bits in rej_reason):
//   bit 0  kill switch on
//   bit 1  quantity above the per-order maximum ("fat finger")
//   bit 2  price further than the band from the reference
//          (option: the FPGA's fair value; stock: the mid)
//   bit 3  position after a full fill would exceed the limit
//   bit 4  notional (price x quantity x multiplier) above the maximum
//   bit 5  order rate: token bucket, `burst` orders at once, one more every
//          `refill` clocks
//
// Cancels (quantity 0) always pass and use no token: reducing risk is never
// blocked.
//
// Positions are tracked here independently of the market maker, from the same
// fills, so a bug in the strategy can't talk the risk gate out of a limit.
// Stock orders are treated as filled when accepted (they are priced at the
// touch, see market_maker.v).

module risk_check (
    input  wire        clk,
    input  wire        rst,

    input  wire        in_valid,
    input  wire        in_instr,          // 0 option, 1 stock
    input  wire        in_buy,
    input  wire [31:0] in_px,             // 1/10000 dollar
    input  wire [15:0] in_qty,
    input  wire [31:0] in_ref,

    input  wire        fill_valid,        // option fills
    input  wire        fill_buy,
    input  wire [15:0] fill_qty,

    input  wire        cfg_kill,
    input  wire [15:0] cfg_max_qty_opt,
    input  wire [15:0] cfg_max_qty_stk,
    input  wire [15:0] cfg_max_pos_opt,
    input  wire [31:0] cfg_max_pos_stk,
    input  wire [31:0] cfg_band_opt,      // 1/10000 dollar
    input  wire [31:0] cfg_band_stk,
    input  wire [47:0] cfg_max_notional,  // 1/10000 dollar
    input  wire [7:0]  cfg_burst,
    input  wire [31:0] cfg_refill,        // clocks per token

    output reg         out_valid,         // accepted: goes to the exchange
    output reg         out_instr,
    output reg         out_buy,
    output reg  [31:0] out_px,
    output reg  [15:0] out_qty,
    output reg         rej_valid,
    output reg  [5:0]  rej_reason,

    output reg  signed [31:0] opt_pos,
    output reg  signed [31:0] stk_pos,
    output reg  [31:0] n_acc,
    output reg  [31:0] n_rej,
    output reg  [5:0]  rej_seen           // OR of every reason seen
);
    reg [7:0]  tokens;
    reg [31:0] tick;

    // -------------------------------------------------------- checks
    wire               cancel   = (in_qty == 16'd0);
    wire signed [32:0] diff     = $signed({1'b0, in_px}) - $signed({1'b0, in_ref});
    wire        [32:0] adiff    = diff[32] ? -diff : diff;
    wire        [31:0] band     = in_instr ? cfg_band_stk : cfg_band_opt;
    wire        [15:0] max_qty  = in_instr ? cfg_max_qty_stk : cfg_max_qty_opt;
    wire signed [33:0] pos      = in_instr ? stk_pos : opt_pos;
    wire signed [33:0] lim      = in_instr ? $signed({2'b00, cfg_max_pos_stk})
                                           : $signed({18'd0, cfg_max_pos_opt});
    wire signed [33:0] q34      = $signed({18'd0, in_qty});
    wire signed [33:0] pos_after = in_buy ? pos + q34 : pos - q34;
    wire        [63:0] notional = in_px * in_qty * (in_instr ? 64'd1 : 64'd100);

    wire r_kill  = cfg_kill;
    wire r_qty   = in_qty > max_qty;
    wire r_band  = adiff > {1'b0, band};
    wire r_pos   = (pos_after > lim) || (pos_after < -lim);
    wire r_not   = notional > {16'd0, cfg_max_notional};
    wire r_rate  = (tokens == 8'd0);
    wire [5:0] reasons = cancel ? 6'd0 : {r_rate, r_not, r_pos, r_band, r_qty, r_kill};
    wire accept  = in_valid && (reasons == 6'd0);
    wire use_tok = accept && !cancel;

    // -------------------------------------------------------- token bucket
    wire refill_now = (tick == cfg_refill - 32'd1);
    wire [8:0] tok_up = tokens + (refill_now && tokens < cfg_burst ? 9'd1 : 9'd0);

    always @(posedge clk) begin
        out_valid <= 1'b0;
        rej_valid <= 1'b0;
        if (rst) begin
            tokens   <= cfg_burst;
            tick     <= 32'd0;
            opt_pos  <= 32'sd0;
            stk_pos  <= 32'sd0;
            n_acc    <= 32'd0;
            n_rej    <= 32'd0;
            rej_seen <= 6'd0;
        end else begin
            tick   <= refill_now ? 32'd0 : tick + 32'd1;
            tokens <= tok_up[7:0] - (use_tok ? 8'd1 : 8'd0);

            if (fill_valid)
                opt_pos <= fill_buy ? opt_pos + $signed({16'd0, fill_qty})
                                    : opt_pos - $signed({16'd0, fill_qty});

            if (in_valid) begin
                if (accept) begin
                    out_valid <= 1'b1;
                    out_instr <= in_instr;
                    out_buy   <= in_buy;
                    out_px    <= in_px;
                    out_qty   <= in_qty;
                    n_acc     <= n_acc + 32'd1;
                    if (in_instr)
                        stk_pos <= in_buy ? stk_pos + $signed({16'd0, in_qty})
                                          : stk_pos - $signed({16'd0, in_qty});
                end else begin
                    rej_valid  <= 1'b1;
                    rej_reason <= reasons;
                    n_rej      <= n_rej + 32'd1;
                    rej_seen   <= rej_seen | reasons;
                end
            end
        end
    end
endmodule
