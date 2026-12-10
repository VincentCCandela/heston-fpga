`timescale 1ns/1ps
// signals_core.v - the six hft_signals blocks behind one command interface.
//
// The host (ARM, or JTAG-to-AXI) writes up to four arguments, then an opcode.
// The core runs that one command, latches the results, pulses `done`, and
// reports how many clocks it took. One command at a time keeps the host
// side simple; every block underneath can still take a new input every clock.
//
//  op  name       a0            a1            a2          a3      runs            clocks
//  1   QUOTE      bid (cents)   bid size      ask (cents) ask size obi -> as_quote  9
//  2   TRADE      qty           resting_sell  -           -       trade_flow      3
//  3   TICK       -             -             -           -       trade_flow      3
//  4   FLOW_CLR   -             -             -           -       clear flow      1
//  5   PAIR       px_a (cents)  px_b (cents)  -           -       pairs_z         6
//  6   ETF_W      holding idx   weight        -           -       load weight     1
//  7   ETF        is_etf        holding idx   px (cents)  -       etf_arb         4
//  8   OPT        strike k      call mid      put mid     -       store option    1
//  9   KD         strike k      K*e^(-r tau)  -           -       store kd        1
//  10  CHK        S (cents)     -             -           -       chain_check     4
//  15  CLEAR      -             -             -           -       reset all state 1
//
// QUOTE feeds the microprice from obi straight into as_quote, the same way
// the GUI calls as_quote(micro, ...). Inventory q and tau come from config.
module signals_core (
    input  wire               clk,
    input  wire               rst,

    // ---- command ----
    input  wire               cmd_valid,
    input  wire        [3:0]  cmd_op,
    input  wire        [31:0] a0, a1, a2, a3,
    output reg                busy,
    output reg                done,          // 1-clock pulse when results are ready
    output reg         [15:0] cycles,        // latency of the last command, clocks
    output reg         [15:0] seq,           // commands completed (wraps)

    // ---- configuration (registers in signals_axi.v) ----
    input  wire signed [31:0] cfg_t_q16,     // obi lean threshold
    input  wire signed [63:0] cfg_flow_th,   // trade_flow threshold
    input  wire signed [31:0] cfg_beta_q16,  // pairs hedge ratio
    input  wire signed [31:0] cfg_zin2,      // pairs z_in^2, Q8
    input  wire signed [31:0] cfg_zout2,     // pairs z_out^2, Q8
    input  wire signed [31:0] cfg_etf_div,
    input  wire signed [63:0] cfg_etf_cash,
    input  wire signed [63:0] cfg_etf_th,
    input  wire signed [31:0] cfg_gs2,       // as_params() output
    input  wire signed [31:0] cfg_clog,      // as_params() output
    input  wire signed [31:0] cfg_qmax,
    input  wire signed [31:0] cfg_as_q,      // market maker inventory
    input  wire        [31:0] cfg_as_tau,
    input  wire signed [31:0] cfg_tol,       // options parity tolerance

    // ---- results, held until the next command of the same kind ----
    output reg  signed [31:0] r_imb,         // QUOTE
    output reg  signed [47:0] r_micro,
    output reg  signed [1:0]  r_lean,
    output reg  signed [31:0] r_bid, r_ask,
    output reg                r_bid_v, r_ask_v, r_changed,
    output reg  signed [63:0] r_flow,        // TRADE / TICK
    output reg                r_up, r_down,
    output reg  signed [63:0] r_d,           // PAIR
    output reg  signed [95:0] r_var,
    output reg                r_short, r_long, r_flat,
    output reg  signed [63:0] r_basis,       // ETF
    output reg                r_etf_buy, r_etf_sell,
    output reg         [7:0]  r_par, r_mono, r_fly,   // CHK
    output reg                r_any,
    output reg         [2:0]  r_first
);
    localparam OP_QUOTE = 4'd1, OP_TRADE = 4'd2, OP_TICK = 4'd3, OP_FLOW_CLR = 4'd4,
               OP_PAIR  = 4'd5, OP_ETF_W = 4'd6, OP_ETF  = 4'd7, OP_OPT      = 4'd8,
               OP_KD    = 4'd9, OP_CHK   = 4'd10, OP_CLEAR = 4'd15;

    wire go = cmd_valid && !busy;
    // one strobe per opcode, high for the single clock the command is accepted
    wire go_quote = go && (cmd_op == OP_QUOTE);
    wire go_trade = go && (cmd_op == OP_TRADE);
    wire go_tick  = go && (cmd_op == OP_TICK);
    wire go_pair  = go && (cmd_op == OP_PAIR);
    wire go_etf_w = go && (cmd_op == OP_ETF_W);
    wire go_etf   = go && (cmd_op == OP_ETF);
    wire go_opt   = go && (cmd_op == OP_OPT);
    wire go_kd    = go && (cmd_op == OP_KD);
    wire go_chk   = go && (cmd_op == OP_CHK);

    wire clr_all  = rst | (go && cmd_op == OP_CLEAR);
    wire clr_flow = clr_all | (go && cmd_op == OP_FLOW_CLR);

    // ---------------- the six blocks ----------------
    wire               obi_ov;
    wire signed [31:0] obi_imb;
    wire signed [47:0] obi_micro;
    wire signed [1:0]  obi_lean;
    obi u_obi (
        .clk(clk), .rst(clr_all), .t_q16(cfg_t_q16),
        .in_valid(go_quote),
        .bid_px(a0), .bid_qty(a1), .ask_px(a2), .ask_qty(a3),
        .out_valid(obi_ov), .imb_q16(obi_imb), .micro_q8(obi_micro), .lean(obi_lean));

    wire               as_ov, as_bv, as_av, as_ch;
    wire signed [31:0] as_bid, as_ask;
    as_quote u_as (
        .clk(clk), .rst(clr_all), .gs2_q24(cfg_gs2), .clog_q8(cfg_clog), .qmax(cfg_qmax),
        .in_valid(obi_ov), .mid_q8(obi_micro), .q(cfg_as_q), .tau(cfg_as_tau),
        .out_valid(as_ov), .bid(as_bid), .ask(as_ask),
        .bid_v(as_bv), .ask_v(as_av), .changed(as_ch));

    wire               fl_ov, fl_up, fl_down;
    wire signed [63:0] fl_flow;
    trade_flow u_flow (
        .clk(clk), .rst(clr_flow), .th(cfg_flow_th),
        .in_valid(go_trade | go_tick),
        .tick(cmd_op == OP_TICK), .ex_valid(cmd_op == OP_TRADE),
        .qty(a0), .resting_sell(a1[0]),
        .out_valid(fl_ov), .up(fl_up), .down(fl_down), .flow_o(fl_flow));

    wire               pz_ov, pz_short, pz_long, pz_flat;
    wire signed [63:0] pz_d;
    wire signed [95:0] pz_var;
    pairs_z u_pairs (
        .clk(clk), .rst(clr_all),
        .beta_q16(cfg_beta_q16), .zin2_q8(cfg_zin2), .zout2_q8(cfg_zout2),
        .in_valid(go_pair), .px_a(a0), .px_b(a1),
        .out_valid(pz_ov), .go_short(pz_short), .go_long(pz_long), .go_flat(pz_flat),
        .d_q4(pz_d), .var_q8(pz_var));

    wire               etf_ov, etf_buy, etf_sell;
    wire signed [63:0] etf_basis;
    etf_arb u_etf (
        .clk(clk), .rst(clr_all),
        .div(cfg_etf_div), .cash(cfg_etf_cash), .th(cfg_etf_th),
        .w_we(go_etf_w), .w_idx(a0[3:0]), .w_data(a1),
        .in_valid(go_etf), .is_etf(a0[0]), .idx(a1[3:0]), .px(a2),
        .out_valid(etf_ov), .basis(etf_basis), .buy(etf_buy), .sell(etf_sell));

    wire               ch_ov, ch_any;
    wire [7:0]         ch_par, ch_mono, ch_fly;
    wire [2:0]         ch_first;
    options_chain u_chain (
        .clk(clk), .rst(clr_all), .tol(cfg_tol),
        .opt_we(go_opt), .opt_k(a0[2:0]), .opt_c(a1), .opt_p(a2),
        .kd_we(go_kd),   .kd_k(a0[2:0]),  .kd_data(a1),
        .chk(go_chk),    .s(a0),
        .out_valid(ch_ov), .par_mask(ch_par), .mono_mask(ch_mono), .fly_mask(ch_fly),
        .any(ch_any), .first(ch_first));

    // ---------------- latch results ----------------
    always @(posedge clk) begin
        if (obi_ov) begin r_imb <= obi_imb; r_micro <= obi_micro; r_lean <= obi_lean; end
        if (as_ov)  begin r_bid <= as_bid; r_ask <= as_ask;
                          r_bid_v <= as_bv; r_ask_v <= as_av; r_changed <= as_ch; end
        if (fl_ov)  begin r_flow <= fl_flow; r_up <= fl_up; r_down <= fl_down; end
        if (pz_ov)  begin r_d <= pz_d; r_var <= pz_var;
                          r_short <= pz_short; r_long <= pz_long; r_flat <= pz_flat; end
        if (etf_ov) begin r_basis <= etf_basis; r_etf_buy <= etf_buy; r_etf_sell <= etf_sell; end
        if (ch_ov)  begin r_par <= ch_par; r_mono <= ch_mono; r_fly <= ch_fly;
                          r_any <= ch_any; r_first <= ch_first; end
    end

    // ---------------- control: busy, done, latency ----------------
    reg  [3:0]  op;
    reg  [15:0] count;
    wire finish = (op == OP_QUOTE && as_ov) ||
                  ((op == OP_TRADE || op == OP_TICK) && fl_ov) ||
                  (op == OP_PAIR && pz_ov) ||
                  (op == OP_ETF  && etf_ov) ||
                  (op == OP_CHK  && ch_ov);
    wire immediate = (cmd_op == OP_FLOW_CLR) || (cmd_op == OP_ETF_W) ||
                     (cmd_op == OP_OPT) || (cmd_op == OP_KD) || (cmd_op == OP_CLEAR) ||
                     (cmd_op == 4'd0) || (cmd_op == 4'd11) || (cmd_op == 4'd12) ||
                     (cmd_op == 4'd13) || (cmd_op == 4'd14);       // unused codes finish at once

    always @(posedge clk) begin
        done <= 1'b0;
        if (rst) begin
            busy <= 1'b0;
            seq  <= 16'd0;
        end else if (go) begin
            op    <= cmd_op;
            count <= 16'd1;
            if (immediate) begin
                done   <= 1'b1;
                cycles <= 16'd1;
                seq    <= seq + 1'b1;
            end else
                busy <= 1'b1;
        end else if (busy) begin
            count <= count + 1'b1;
            if (finish) begin
                busy   <= 1'b0;
                done   <= 1'b1;
                cycles <= count;
                seq    <= seq + 1'b1;
            end
        end
    end
endmodule
