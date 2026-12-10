`timescale 1ns / 1ps
// mm_vio_top.v -- board top for the market maker, driven over JTAG through a
// VIO, the same way as pricer_top.v and quote_vio_top.v: internal oscillator
// clock, no ARM, no board pins.
//
// The VIO core "vio_mm" is created by create_vio.tcl. Every ctl_* net is a VIO
// output (written by fpga_mm_vio.py), every st_* net a VIO input (read back).
// The laptop finds the probes by these wire names, so keep them as they are.
// st_ticks is a free-running counter so the laptop can measure the real clock rate.

module mm_vio_top ();

    // ---- Clock: internal oscillator (~65 MHz), same as the pricer and quote designs ----
    wire cfgmclk, clk;
    STARTUPE2 #(.PROG_USR("FALSE"), .SIM_CCLK_FREQ(0.0)) startup_i (
        .CFGCLK(), .CFGMCLK(cfgmclk), .EOS(), .PREQ(),
        .CLK(1'b0), .GSR(1'b0), .GTS(1'b0), .KEYCLEARB(1'b1), .PACK(1'b0),
        .USRCCLKO(1'b0), .USRCCLKTS(1'b1), .USRDONEO(1'b1), .USRDONETS(1'b1)
    );
    BUFG clk_buf (.I(cfgmclk), .O(clk));

    // ------------------------------------------------------------ VIO outputs
    wire        ctl_start, ctl_enable, ctl_kill;
    wire [31:0] ctl_nbytes, ctl_s_ref, ctl_c_ref, ctl_delta, ctl_gamma, ctl_half_spread, ctl_skew;
    wire [31:0] ctl_hedge_thresh, ctl_max_pos_stk, ctl_band_opt, ctl_band_stk, ctl_refill;
    wire [63:0] ctl_symbol;
    wire [15:0] ctl_locate, ctl_quote_size, ctl_max_inv, ctl_max_qty_opt, ctl_max_qty_stk, ctl_max_pos_opt;
    wire [47:0] ctl_max_notional;
    wire [7:0]  ctl_burst;

    // ------------------------------------------------------------ VIO inputs
    wire        st_done;
    wire [31:0] st_stream_cycles, st_fills, st_msgs, st_matched, st_bid_px, st_ask_px, st_fair;
    wire [31:0] st_delta_now, st_stock_pos, st_opt_pos_risk, st_stk_pos_risk, st_n_acc, st_n_rej;
    wire [31:0] st_n_miss, st_n_collide, st_n_dropped, st_n_pend, st_hash, st_lat_min, st_lat_max;
    wire [31:0] st_lat_count, st_trades;
    wire [47:0] st_lat_sum;
    wire [15:0] st_inv;
    wire [5:0]  st_rej_seen;
    reg  [31:0] st_ticks = 32'd0;
    always @(posedge clk) st_ticks <= st_ticks + 32'd1;

    // orders: on the board they go nowhere yet (next step: an order-entry
    // protocol such as NASDAQ OUCH over Ethernet). Kept so they aren't optimised out.
    wire        out_valid, out_instr, out_buy, rej_valid;
    wire [31:0] out_px;
    wire [15:0] out_qty;
    wire [5:0]  rej_reason;

    (* DONT_TOUCH = "yes" *)
    mm_replay #(
        .ROM_BYTES(65536), .GAP(64),
        .ROM_FILE("itch_replay.mem"), .FILL_FILE("fills.mem"),
        .ORDER_BITS(12), .LEVELS(16)
    ) replay (
        .clk(clk), .start(ctl_start), .cfg_nbytes(ctl_nbytes), .done(st_done),
        .st_stream_cycles(st_stream_cycles), .st_fills(st_fills),
        .cfg_symbol(ctl_symbol), .cfg_locate(ctl_locate),
        .cfg_s_ref(ctl_s_ref), .cfg_c_ref(ctl_c_ref), .cfg_delta(ctl_delta), .cfg_gamma(ctl_gamma),
        .cfg_enable(ctl_enable), .cfg_half_spread(ctl_half_spread), .cfg_skew(ctl_skew),
        .cfg_quote_size(ctl_quote_size), .cfg_max_inv(ctl_max_inv), .cfg_hedge_thresh(ctl_hedge_thresh),
        .cfg_kill(ctl_kill), .cfg_max_qty_opt(ctl_max_qty_opt), .cfg_max_qty_stk(ctl_max_qty_stk),
        .cfg_max_pos_opt(ctl_max_pos_opt), .cfg_max_pos_stk(ctl_max_pos_stk),
        .cfg_band_opt(ctl_band_opt), .cfg_band_stk(ctl_band_stk),
        .cfg_max_notional(ctl_max_notional), .cfg_burst(ctl_burst), .cfg_refill(ctl_refill),
        .out_valid(out_valid), .out_instr(out_instr), .out_buy(out_buy), .out_px(out_px),
        .out_qty(out_qty), .rej_valid(rej_valid), .rej_reason(rej_reason),
        .chk_valid(), .chk_instr(), .chk_buy(), .chk_px(), .chk_qty(),
        .st_msgs(st_msgs), .st_matched(st_matched), .st_bid_px(st_bid_px), .st_ask_px(st_ask_px),
        .st_fair(st_fair), .st_delta_now(st_delta_now), .st_inv(st_inv),
        .st_stock_pos(st_stock_pos), .st_opt_pos_risk(st_opt_pos_risk),
        .st_stk_pos_risk(st_stk_pos_risk), .st_n_acc(st_n_acc), .st_n_rej(st_n_rej),
        .st_rej_seen(st_rej_seen), .st_n_miss(st_n_miss), .st_n_collide(st_n_collide),
        .st_n_dropped(st_n_dropped), .st_n_pend(st_n_pend), .st_hash(st_hash),
        .st_lat_min(st_lat_min), .st_lat_max(st_lat_max), .st_lat_sum(st_lat_sum),
        .st_lat_count(st_lat_count), .st_trades(st_trades));

    // Probe order must match create_vio.tcl
    vio_mm vio (
        .clk(clk),
        .probe_in0(st_done),          .probe_in1(st_stream_cycles), .probe_in2(st_fills),
        .probe_in3(st_msgs),          .probe_in4(st_matched),       .probe_in5(st_bid_px),
        .probe_in6(st_ask_px),        .probe_in7(st_fair),          .probe_in8(st_delta_now),
        .probe_in9(st_inv),           .probe_in10(st_stock_pos),    .probe_in11(st_opt_pos_risk),
        .probe_in12(st_stk_pos_risk), .probe_in13(st_n_acc),        .probe_in14(st_n_rej),
        .probe_in15(st_rej_seen),     .probe_in16(st_n_miss),       .probe_in17(st_n_collide),
        .probe_in18(st_n_dropped),    .probe_in19(st_n_pend),       .probe_in20(st_hash),
        .probe_in21(st_lat_min),      .probe_in22(st_lat_max),      .probe_in23(st_lat_sum),
        .probe_in24(st_lat_count),    .probe_in25(st_trades),       .probe_in26(st_ticks),

        .probe_out0(ctl_start),         .probe_out1(ctl_nbytes),       .probe_out2(ctl_symbol),
        .probe_out3(ctl_locate),        .probe_out4(ctl_s_ref),        .probe_out5(ctl_c_ref),
        .probe_out6(ctl_delta),         .probe_out7(ctl_gamma),        .probe_out8(ctl_enable),
        .probe_out9(ctl_half_spread),   .probe_out10(ctl_skew),        .probe_out11(ctl_quote_size),
        .probe_out12(ctl_max_inv),      .probe_out13(ctl_hedge_thresh), .probe_out14(ctl_kill),
        .probe_out15(ctl_max_qty_opt),  .probe_out16(ctl_max_qty_stk), .probe_out17(ctl_max_pos_opt),
        .probe_out18(ctl_max_pos_stk),  .probe_out19(ctl_band_opt),    .probe_out20(ctl_band_stk),
        .probe_out21(ctl_max_notional), .probe_out22(ctl_burst),       .probe_out23(ctl_refill)
    );
endmodule