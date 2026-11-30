// mm_core.v
//
// The whole tick-to-order path:
//
//   ITCH bytes -> itch_parser -> order_book -> market_maker -> risk_check -> orders
//                                                  ^   fills      |
//                                                  +--- accepted -+
//
// plus measurements:
//   - latency of the first order after each trigger, in clocks, counted from
//     the clock the last byte of the ITCH message (or the fill) came in
//   - a running hash of every accepted order, so a run on the board can be
//     checked against the Python model and the C++ benchmark in one number

module mm_core #(
    parameter ORDER_BITS = 12,
    parameter LEVELS     = 16
) (
    input  wire        clk,
    input  wire        rst,
    output wire        ready,

    input  wire        in_valid,
    input  wire [7:0]  in_data,
    input  wire        fill_valid,
    input  wire        fill_buy,
    input  wire [15:0] fill_qty,

    // parser
    input  wire [63:0] cfg_symbol,
    input  wire [15:0] cfg_locate,
    // model + quoting
    input  wire [31:0] cfg_s_ref,
    input  wire [31:0] cfg_c_ref,
    input  wire [31:0] cfg_delta,
    input  wire [31:0] cfg_gamma,
    input  wire        cfg_enable,
    input  wire [31:0] cfg_half_spread,
    input  wire [31:0] cfg_skew,
    input  wire [15:0] cfg_quote_size,
    input  wire [15:0] cfg_max_inv,
    input  wire [31:0] cfg_hedge_thresh,
    // risk
    input  wire        cfg_kill,
    input  wire [15:0] cfg_max_qty_opt,
    input  wire [15:0] cfg_max_qty_stk,
    input  wire [15:0] cfg_max_pos_opt,
    input  wire [31:0] cfg_max_pos_stk,
    input  wire [31:0] cfg_band_opt,
    input  wire [31:0] cfg_band_stk,
    input  wire [47:0] cfg_max_notional,
    input  wire [7:0]  cfg_burst,
    input  wire [31:0] cfg_refill,

    // orders leaving the board
    output wire        out_valid,
    output wire        out_instr,
    output wire        out_buy,
    output wire [31:0] out_px,
    output wire [15:0] out_qty,
    output wire        rej_valid,
    output wire [5:0]  rej_reason,
    // what risk_check saw (for the testbench log)
    output wire        chk_valid,
    output wire        chk_instr,
    output wire        chk_buy,
    output wire [31:0] chk_px,
    output wire [15:0] chk_qty,

    // status
    output wire [31:0] st_msgs,
    output wire [31:0] st_matched,
    output wire [31:0] st_bid_px,
    output wire [31:0] st_ask_px,
    output wire [31:0] st_fair,
    output wire [31:0] st_delta_now,
    output wire [15:0] st_inv,
    output wire [31:0] st_stock_pos,
    output wire [31:0] st_opt_pos_risk,
    output wire [31:0] st_stk_pos_risk,
    output wire [31:0] st_n_acc,
    output wire [31:0] st_n_rej,
    output wire [5:0]  st_rej_seen,
    output wire [31:0] st_n_miss,
    output wire [31:0] st_n_collide,
    output wire [31:0] st_n_dropped,
    output wire [31:0] st_n_pend,
    output reg  [31:0] st_hash,
    output reg  [31:0] st_lat_min,
    output reg  [31:0] st_lat_max,
    output reg  [47:0] st_lat_sum,
    output reg  [31:0] st_lat_count,
    output reg  [31:0] st_trades
);
    // ---------------------------------------------------------------- parser
    wire        msg_end, ev_valid, ev_buy;
    wire [7:0]  ev_type;
    wire [63:0] ev_ref, ev_new_ref;
    wire [31:0] ev_shares, ev_price;
    wire [15:0] locate;

    itch_parser parser (
        .clk(clk), .rst(rst), .in_valid(in_valid), .in_data(in_data),
        .cfg_symbol(cfg_symbol), .cfg_locate(cfg_locate),
        .msg_end(msg_end), .ev_valid(ev_valid), .ev_type(ev_type), .ev_ref(ev_ref),
        .ev_new_ref(ev_new_ref), .ev_buy(ev_buy), .ev_shares(ev_shares), .ev_price(ev_price),
        .locate(locate), .n_msgs(st_msgs), .n_matched(st_matched));

    // ---------------------------------------------------------------- book
    wire [31:0] bid_px, bid_qty, ask_px, ask_qty, trade_px, trade_qty;
    wire        bid_ok, ask_ok, book_upd, trade_valid;

    order_book #(.ORDER_BITS(ORDER_BITS), .LEVELS(LEVELS)) book (
        .clk(clk), .rst(rst), .ready(ready),
        .ev_valid(ev_valid), .ev_type(ev_type), .ev_ref(ev_ref), .ev_new_ref(ev_new_ref),
        .ev_buy(ev_buy), .ev_shares(ev_shares), .ev_price(ev_price),
        .bid_px(bid_px), .bid_qty(bid_qty), .bid_ok(bid_ok),
        .ask_px(ask_px), .ask_qty(ask_qty), .ask_ok(ask_ok), .book_upd(book_upd),
        .trade_valid(trade_valid), .trade_px(trade_px), .trade_qty(trade_qty),
        .n_miss(st_n_miss), .n_collide(st_n_collide), .n_dropped(st_n_dropped));

    assign st_bid_px = bid_px;
    assign st_ask_px = ask_px;

    // ---------------------------------------------------------------- strategy
    wire        acc_valid;
    wire        o_valid, o_instr, o_buy;
    wire [31:0] o_px, o_ref;
    wire [15:0] o_qty;
    wire        mm_busy, wb_on, wa_on;
    wire [31:0] wb_px, wa_px;

    market_maker mm (
        .clk(clk), .rst(rst),
        .book_upd(book_upd), .bid_px(bid_px), .bid_ok(bid_ok), .ask_px(ask_px), .ask_ok(ask_ok),
        .s_ref(cfg_s_ref), .c_ref(cfg_c_ref), .delta(cfg_delta), .gamma(cfg_gamma),
        .enable(cfg_enable), .half_spread(cfg_half_spread), .skew(cfg_skew),
        .quote_size(cfg_quote_size), .max_inv(cfg_max_inv), .hedge_thresh(cfg_hedge_thresh),
        .fill_valid(fill_valid), .fill_buy(fill_buy), .fill_qty(fill_qty),
        .acc_valid(out_valid), .acc_instr(out_instr), .acc_buy(out_buy),
        .acc_px(out_px), .acc_qty(out_qty),
        .ord_valid(o_valid), .ord_instr(o_instr), .ord_buy(o_buy), .ord_px(o_px),
        .ord_qty(o_qty), .ord_ref(o_ref),
        .inv(st_inv), .stock_pos(st_stock_pos), .fair(st_fair), .delta_now(st_delta_now),
        .wb_on(wb_on), .wb_px(wb_px), .wa_on(wa_on), .wa_px(wa_px),
        .busy(mm_busy), .n_pend(st_n_pend));

    assign chk_valid = o_valid;
    assign chk_instr = o_instr;
    assign chk_buy   = o_buy;
    assign chk_px    = o_px;
    assign chk_qty   = o_qty;

    // ---------------------------------------------------------------- risk
    risk_check risk (
        .clk(clk), .rst(rst),
        .in_valid(o_valid), .in_instr(o_instr), .in_buy(o_buy), .in_px(o_px),
        .in_qty(o_qty), .in_ref(o_ref),
        .fill_valid(fill_valid), .fill_buy(fill_buy), .fill_qty(fill_qty),
        .cfg_kill(cfg_kill), .cfg_max_qty_opt(cfg_max_qty_opt), .cfg_max_qty_stk(cfg_max_qty_stk),
        .cfg_max_pos_opt(cfg_max_pos_opt), .cfg_max_pos_stk(cfg_max_pos_stk),
        .cfg_band_opt(cfg_band_opt), .cfg_band_stk(cfg_band_stk),
        .cfg_max_notional(cfg_max_notional), .cfg_burst(cfg_burst), .cfg_refill(cfg_refill),
        .out_valid(out_valid), .out_instr(out_instr), .out_buy(out_buy), .out_px(out_px),
        .out_qty(out_qty), .rej_valid(rej_valid), .rej_reason(rej_reason),
        .opt_pos(st_opt_pos_risk), .stk_pos(st_stk_pos_risk),
        .n_acc(st_n_acc), .n_rej(st_n_rej), .rej_seen(st_rej_seen));

    // ---------------------------------------------------------------- measurements
    reg [31:0] now, t_msg, t_trig;
    reg        armed;
    wire [31:0] lat  = now - t_trig;
    wire [31:0] mix  = out_px ^ {out_qty, 16'd0} ^ {30'd0, out_buy, out_instr};

    always @(posedge clk) begin
        if (rst) begin
            now          <= 32'd0;
            armed        <= 1'b0;
            st_hash      <= 32'd0;
            st_lat_min   <= 32'hFFFFFFFF;
            st_lat_max   <= 32'd0;
            st_lat_sum   <= 48'd0;
            st_lat_count <= 32'd0;
            st_trades    <= 32'd0;
        end else begin
            now <= now + 32'd1;
            if (msg_end)    t_msg <= now - 32'd1;            // clock of the last byte
            if (ev_valid)   begin t_trig <= t_msg;     armed <= 1'b1; end
            if (fill_valid) begin t_trig <= now;       armed <= 1'b1; end
            if (trade_valid) st_trades <= st_trades + 32'd1;

            if ((out_valid || rej_valid) && armed) begin
                armed        <= 1'b0;
                st_lat_count <= st_lat_count + 32'd1;
                st_lat_sum   <= st_lat_sum + lat;
                if (lat < st_lat_min) st_lat_min <= lat;
                if (lat > st_lat_max) st_lat_max <= lat;
            end
            if (out_valid)
                st_hash <= {st_hash[26:0], st_hash[31:27]} ^ mix;
        end
    end
endmodule
