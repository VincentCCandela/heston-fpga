// mm_replay.v
//
// Feeds an ITCH recording from block RAM into mm_core at one byte per clock
// (at 100 MHz that's 800 Mbit/s, about a 1 Gbit Ethernet line), so the whole
// pipeline can be run and timed on the board with nothing but JTAG.
//
//   itch_replay.mem   the ITCH bytes, one hex byte per line (itch_sim.py writes it)
//   fills.mem         simulated fills of our option quotes, one per line:
//                     {14'b0, buy, qty[15:0], end_addr[32:0]} as 16 hex digits, where
//                     end_addr is the address of the last byte of the message after
//                     which the fill happens. A line of all F's ends the list.
//
// A fill is applied with GAP idle clocks on either side so the pipeline is
// quiet around it; the Python model inserts the same gaps, which keeps the run
// on the board identical to the model, clock for clock.
//
// start (0 -> 1) resets mm_core and runs the replay once. done stays high
// until the next start.

module mm_replay #(
    parameter ROM_BYTES  = 65536,
    parameter FILL_DEPTH = 256,
    parameter GAP        = 64,
    parameter ROM_FILE   = "itch_replay.mem",
    parameter FILL_FILE  = "fills.mem",
    parameter ORDER_BITS = 12,
    parameter LEVELS     = 16
) (
    input  wire        clk,
    input  wire        start,
    input  wire [31:0] cfg_nbytes,
    output reg         done,
    output reg  [31:0] st_stream_cycles,  // first byte to last byte
    output reg  [31:0] st_fills,

    input  wire [63:0] cfg_symbol,
    input  wire [15:0] cfg_locate,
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

    output wire        out_valid,
    output wire        out_instr,
    output wire        out_buy,
    output wire [31:0] out_px,
    output wire [15:0] out_qty,
    output wire        rej_valid,
    output wire [5:0]  rej_reason,
    output wire        chk_valid,
    output wire        chk_instr,
    output wire        chk_buy,
    output wire [31:0] chk_px,
    output wire [15:0] chk_qty,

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
    output wire [31:0] st_hash,
    output wire [31:0] st_lat_min,
    output wire [31:0] st_lat_max,
    output wire [47:0] st_lat_sum,
    output wire [31:0] st_lat_count,
    output wire [31:0] st_trades
);
    // ---------------------------------------------------------------- memories
    reg [7:0]  rom   [0:ROM_BYTES-1];
    reg [63:0] fills [0:FILL_DEPTH-1];
    initial begin
        $readmemh(ROM_FILE, rom);
        $readmemh(FILL_FILE, fills);
    end

    reg  [31:0] addr;
    reg  [2:0]  st;
    reg  [7:0]  rom_q;
    reg         rom_v;
    wire        rd_en = (st == 3'd3) && (addr < cfg_nbytes);     // S_STREAM, bytes left
    always @(posedge clk) begin
        rom_q <= rom[addr[$clog2(ROM_BYTES)-1:0]];
        rom_v <= rd_en;
    end

    reg  [7:0]  fidx;
    reg  [63:0] fcur;
    always @(posedge clk) fcur <= fills[fidx];
    wire [32:0] f_end = fcur[32:0];
    wire [15:0] f_qty = fcur[48:33];
    wire        f_buy = fcur[49];

    // ---------------------------------------------------------------- control
    localparam S_IDLE = 3'd0, S_RST = 3'd1, S_CLEAR = 3'd2, S_STREAM = 3'd3,
               S_GAP1 = 3'd4, S_FILL = 3'd5, S_GAP2 = 3'd6, S_DRAIN = 3'd7;
    reg [7:0]  cnt;
    reg        start_d, core_rst;
    reg        fill_v;
    wire       ready;

    always @(posedge clk) begin
        start_d  <= start;
        fill_v   <= 1'b0;
        core_rst <= 1'b0;
        if (start && !start_d) begin
            st       <= S_RST;
            cnt      <= 8'd0;
            done     <= 1'b0;
            core_rst <= 1'b1;
        end else case (st)
        S_RST: begin
            core_rst <= 1'b1;
            addr     <= 32'd0;
            fidx     <= 8'd0;
            st_fills <= 32'd0;
            st_stream_cycles <= 32'd0;
            cnt      <= cnt + 8'd1;
            if (cnt == 8'd3) st <= S_CLEAR;
        end
        S_CLEAR: if (ready) st <= S_STREAM;
        S_STREAM: begin
            st_stream_cycles <= st_stream_cycles + 32'd1;
            if (addr >= cfg_nbytes) begin
                st  <= S_DRAIN;
                cnt <= 8'd0;
            end else begin
                addr  <= addr + 32'd1;
                if ({1'b0, addr} == f_end) begin        // last byte of a message with a fill after it
                    st  <= S_GAP1;
                    cnt <= 8'd0;
                end
            end
        end
        S_GAP1: begin
            cnt <= cnt + 8'd1;
            if (cnt == GAP - 1) st <= S_FILL;
        end
        S_FILL: begin
            fill_v   <= 1'b1;
            st_fills <= st_fills + 32'd1;
            fidx     <= fidx + 8'd1;
            cnt      <= 8'd0;
            st       <= S_GAP2;
        end
        S_GAP2: begin                                     // fcur catches up with fidx here
            cnt <= cnt + 8'd1;
            if (cnt == GAP - 1) begin
                cnt <= 8'd0;
                st  <= ({1'b0, addr} == f_end + 33'd1) ? S_GAP1 : S_STREAM;   // another fill, same message
            end
        end
        S_DRAIN: begin
            cnt <= cnt + 8'd1;
            if (cnt == 8'd200) begin
                done <= 1'b1;
                st   <= S_IDLE;
            end
        end
        default: ;
        endcase
    end

    // ---------------------------------------------------------------- core
    mm_core #(.ORDER_BITS(ORDER_BITS), .LEVELS(LEVELS)) core (
        .clk(clk), .rst(core_rst), .ready(ready),
        .in_valid(rom_v), .in_data(rom_q),
        .fill_valid(fill_v), .fill_buy(f_buy), .fill_qty(f_qty),
        .cfg_symbol(cfg_symbol), .cfg_locate(cfg_locate),
        .cfg_s_ref(cfg_s_ref), .cfg_c_ref(cfg_c_ref), .cfg_delta(cfg_delta), .cfg_gamma(cfg_gamma),
        .cfg_enable(cfg_enable), .cfg_half_spread(cfg_half_spread), .cfg_skew(cfg_skew),
        .cfg_quote_size(cfg_quote_size), .cfg_max_inv(cfg_max_inv), .cfg_hedge_thresh(cfg_hedge_thresh),
        .cfg_kill(cfg_kill), .cfg_max_qty_opt(cfg_max_qty_opt), .cfg_max_qty_stk(cfg_max_qty_stk),
        .cfg_max_pos_opt(cfg_max_pos_opt), .cfg_max_pos_stk(cfg_max_pos_stk),
        .cfg_band_opt(cfg_band_opt), .cfg_band_stk(cfg_band_stk),
        .cfg_max_notional(cfg_max_notional), .cfg_burst(cfg_burst), .cfg_refill(cfg_refill),
        .out_valid(out_valid), .out_instr(out_instr), .out_buy(out_buy), .out_px(out_px),
        .out_qty(out_qty), .rej_valid(rej_valid), .rej_reason(rej_reason),
        .chk_valid(chk_valid), .chk_instr(chk_instr), .chk_buy(chk_buy), .chk_px(chk_px),
        .chk_qty(chk_qty),
        .st_msgs(st_msgs), .st_matched(st_matched), .st_bid_px(st_bid_px), .st_ask_px(st_ask_px),
        .st_fair(st_fair), .st_delta_now(st_delta_now), .st_inv(st_inv),
        .st_stock_pos(st_stock_pos), .st_opt_pos_risk(st_opt_pos_risk),
        .st_stk_pos_risk(st_stk_pos_risk), .st_n_acc(st_n_acc), .st_n_rej(st_n_rej),
        .st_rej_seen(st_rej_seen), .st_n_miss(st_n_miss), .st_n_collide(st_n_collide),
        .st_n_dropped(st_n_dropped), .st_n_pend(st_n_pend), .st_hash(st_hash),
        .st_lat_min(st_lat_min), .st_lat_max(st_lat_max), .st_lat_sum(st_lat_sum),
        .st_lat_count(st_lat_count), .st_trades(st_trades));
endmodule
