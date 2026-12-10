`timescale 1ns/1ps
// signals_axi.v - AXI4-Lite register block around signals_core.
//
// Add it to the block design like quote_axi.v (right-click > Add Module),
// connect S_AXI to the PS's M_AXI_GP0 through the AXI interconnect, clock it
// from FCLK_CLK0 (100 MHz). The same registers can also be driven with no
// ARM software at all, from Vivado Tcl, through a "JTAG to AXI Master" IP.
//
// Register map (byte offsets, all 32-bit):
//   0x00 W  CMD        opcode in [3:0]; writing it starts the command
//   0x00 R  STATUS     [31:16] seq (commands done)  [1] dropped (CMD written while busy)  [0] busy
//   0x04    A0         0x08 A1     0x0C A2     0x10 A3     command arguments
//   0x14 R  CYCLES     clocks the last command took
//
//   config (read/write, reset values = the GUI's defaults)
//   0x40 T_Q16      19661   0x44 FLOW_TH     2000    0x48 BETA_Q16   65536
//   0x4C ZIN2_Q8    1024    0x50 ZOUT2_Q8    64      0x54 ETF_DIV    1000
//   0x58 ETF_CASH_LO 0      0x5C ETF_CASH_HI 0       0x60 ETF_TH_LO  0      0x64 ETF_TH_HI 0
//   0x68 GS2        671089  0x6C CLOG        340     0x70 QMAX       5
//   0x74 AS_Q       0       0x78 AS_TAU      60      0x7C TOL        25
//
//   results (read only; 64/96-bit values low word first, signed)
//   0x80 IMB      0x84 MICRO_LO 0x88 MICRO_HI 0x8C LEAN
//   0x90 BID      0x94 ASK      0x98 AS_FLAGS  [2] changed [1] ask_ok [0] bid_ok
//   0x9C FLOW_LO  0xA0 FLOW_HI  0xA4 FLOW_FLAGS [1] down [0] up
//   0xA8 D_LO     0xAC D_HI     0xB0 VAR_0  0xB4 VAR_1  0xB8 VAR_2
//   0xBC PAIR_FLAGS [2] flat [1] long [0] short
//   0xC0 BASIS_LO 0xC4 BASIS_HI 0xC8 ETF_FLAGS  [1] sell [0] buy
//   0xCC CHAIN_MASKS [15:8] strike-order mask  [7:0] parity mask
//   0xD0 CHAIN_FLY   [7:0] butterfly mask
//   0xD4 CHAIN_SUM   [3] any  [2:0] first flagged strike
//
// Handshake: ready goes high one clock after valid, and the response
// (BVALID / RVALID) one clock after the handshake, as AXI requires.
module signals_axi (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 s_axi_aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF s_axi, ASSOCIATED_RESET s_axi_aresetn" *)
    input  wire        s_axi_aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 s_axi_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "POLARITY ACTIVE_LOW" *)
    input  wire        s_axi_aresetn,
    input  wire [7:0]  s_axi_awaddr,
    input  wire [2:0]  s_axi_awprot,
    input  wire        s_axi_awvalid,
    output reg         s_axi_awready,
    input  wire [31:0] s_axi_wdata,
    input  wire [3:0]  s_axi_wstrb,
    input  wire        s_axi_wvalid,
    output reg         s_axi_wready,
    output wire [1:0]  s_axi_bresp,
    output reg         s_axi_bvalid,
    input  wire        s_axi_bready,
    input  wire [7:0]  s_axi_araddr,
    input  wire [2:0]  s_axi_arprot,
    input  wire        s_axi_arvalid,
    output reg         s_axi_arready,
    output reg  [31:0] s_axi_rdata,
    output wire [1:0]  s_axi_rresp,
    output reg         s_axi_rvalid,
    input  wire        s_axi_rready
);
    wire clk = s_axi_aclk;
    wire rst = ~s_axi_aresetn;
    assign s_axi_bresp = 2'b00;
    assign s_axi_rresp = 2'b00;

    // ---------------- registers ----------------
    reg [31:0] a0, a1, a2, a3;
    reg [31:0] t_q16, flow_th, beta_q16, zin2, zout2, etf_div;
    reg [31:0] cash_lo, cash_hi, th_lo, th_hi;
    reg [31:0] gs2, clog, qmax, as_q, as_tau, tol;
    reg        cmd_valid, dropped;
    reg [3:0]  cmd_op;

    wire        busy, done;
    wire [15:0] cycles, seq;

    // ---------------- write channel ----------------
    always @(posedge clk) begin
        cmd_valid <= 1'b0;
        if (rst) begin
            s_axi_awready <= 1'b0;
            s_axi_wready  <= 1'b0;
            s_axi_bvalid  <= 1'b0;
            dropped  <= 1'b0;
            t_q16    <= 32'd19661;  flow_th  <= 32'd2000;  beta_q16 <= 32'd65536;
            zin2     <= 32'd1024;   zout2    <= 32'd64;    etf_div  <= 32'd1000;
            cash_lo  <= 32'd0;      cash_hi  <= 32'd0;     th_lo    <= 32'd0;   th_hi <= 32'd0;
            gs2      <= 32'd671089; clog     <= 32'd340;   qmax     <= 32'd5;
            as_q     <= 32'd0;      as_tau   <= 32'd60;    tol      <= 32'd25;
        end else begin
            if (s_axi_awready) begin             // handshake completes at this edge
                s_axi_awready <= 1'b0;
                s_axi_wready  <= 1'b0;
                s_axi_bvalid  <= 1'b1;
                case (s_axi_awaddr[7:2])
                    6'h00: begin                         // CMD
                        if (busy) dropped <= 1'b1;
                        else begin cmd_valid <= 1'b1; cmd_op <= s_axi_wdata[3:0]; end
                    end
                    6'h01: a0 <= s_axi_wdata;
                    6'h02: a1 <= s_axi_wdata;
                    6'h03: a2 <= s_axi_wdata;
                    6'h04: a3 <= s_axi_wdata;
                    6'h10: t_q16    <= s_axi_wdata;      // 0x40
                    6'h11: flow_th  <= s_axi_wdata;
                    6'h12: beta_q16 <= s_axi_wdata;
                    6'h13: zin2     <= s_axi_wdata;
                    6'h14: zout2    <= s_axi_wdata;
                    6'h15: etf_div  <= s_axi_wdata;
                    6'h16: cash_lo  <= s_axi_wdata;
                    6'h17: cash_hi  <= s_axi_wdata;
                    6'h18: th_lo    <= s_axi_wdata;
                    6'h19: th_hi    <= s_axi_wdata;
                    6'h1A: gs2      <= s_axi_wdata;
                    6'h1B: clog     <= s_axi_wdata;
                    6'h1C: qmax     <= s_axi_wdata;
                    6'h1D: as_q     <= s_axi_wdata;
                    6'h1E: as_tau   <= s_axi_wdata;
                    6'h1F: tol      <= s_axi_wdata;
                    default: ;
                endcase
            end else if (s_axi_awvalid && s_axi_wvalid && !s_axi_bvalid) begin
                s_axi_awready <= 1'b1;           // take address and data together
                s_axi_wready  <= 1'b1;
            end
            if (s_axi_bvalid && s_axi_bready)
                s_axi_bvalid <= 1'b0;
        end
    end

    // ---------------- the engine ----------------
    wire signed [31:0] r_imb, r_bid, r_ask;
    wire signed [47:0] r_micro;
    wire signed [1:0]  r_lean;
    wire               r_bid_v, r_ask_v, r_changed, r_up, r_down;
    wire               r_short, r_long, r_flat, r_etf_buy, r_etf_sell, r_any;
    wire signed [63:0] r_flow, r_d, r_basis;
    wire signed [95:0] r_var;
    wire        [7:0]  r_par, r_mono, r_fly;
    wire        [2:0]  r_first;

    // the flow threshold is 64-bit inside; the register is 32-bit, sign-extended
    signals_core core (
        .clk(clk), .rst(rst),
        .cmd_valid(cmd_valid), .cmd_op(cmd_op), .a0(a0), .a1(a1), .a2(a2), .a3(a3),
        .busy(busy), .done(done), .cycles(cycles), .seq(seq),
        .cfg_t_q16(t_q16), .cfg_flow_th({{32{flow_th[31]}}, flow_th}),
        .cfg_beta_q16(beta_q16), .cfg_zin2(zin2), .cfg_zout2(zout2),
        .cfg_etf_div(etf_div), .cfg_etf_cash({cash_hi, cash_lo}), .cfg_etf_th({th_hi, th_lo}),
        .cfg_gs2(gs2), .cfg_clog(clog), .cfg_qmax(qmax), .cfg_as_q(as_q), .cfg_as_tau(as_tau),
        .cfg_tol(tol),
        .r_imb(r_imb), .r_micro(r_micro), .r_lean(r_lean),
        .r_bid(r_bid), .r_ask(r_ask), .r_bid_v(r_bid_v), .r_ask_v(r_ask_v), .r_changed(r_changed),
        .r_flow(r_flow), .r_up(r_up), .r_down(r_down),
        .r_d(r_d), .r_var(r_var), .r_short(r_short), .r_long(r_long), .r_flat(r_flat),
        .r_basis(r_basis), .r_etf_buy(r_etf_buy), .r_etf_sell(r_etf_sell),
        .r_par(r_par), .r_mono(r_mono), .r_fly(r_fly), .r_any(r_any), .r_first(r_first));

    // ---------------- read channel ----------------
    reg [31:0] rmux;
    always @(*) begin
        case (s_axi_araddr[7:2])
            6'h00: rmux = {seq, 14'd0, dropped, busy};
            6'h01: rmux = a0;      6'h02: rmux = a1;     6'h03: rmux = a2;   6'h04: rmux = a3;
            6'h05: rmux = {16'd0, cycles};
            6'h10: rmux = t_q16;   6'h11: rmux = flow_th; 6'h12: rmux = beta_q16;
            6'h13: rmux = zin2;    6'h14: rmux = zout2;   6'h15: rmux = etf_div;
            6'h16: rmux = cash_lo; 6'h17: rmux = cash_hi; 6'h18: rmux = th_lo;  6'h19: rmux = th_hi;
            6'h1A: rmux = gs2;     6'h1B: rmux = clog;    6'h1C: rmux = qmax;
            6'h1D: rmux = as_q;    6'h1E: rmux = as_tau;  6'h1F: rmux = tol;
            6'h20: rmux = r_imb;                                   // 0x80
            6'h21: rmux = r_micro[31:0];
            6'h22: rmux = {{16{r_micro[47]}}, r_micro[47:32]};
            6'h23: rmux = {{30{r_lean[1]}}, r_lean};
            6'h24: rmux = r_bid;
            6'h25: rmux = r_ask;
            6'h26: rmux = {29'd0, r_changed, r_ask_v, r_bid_v};
            6'h27: rmux = r_flow[31:0];
            6'h28: rmux = r_flow[63:32];
            6'h29: rmux = {30'd0, r_down, r_up};
            6'h2A: rmux = r_d[31:0];
            6'h2B: rmux = r_d[63:32];
            6'h2C: rmux = r_var[31:0];
            6'h2D: rmux = r_var[63:32];
            6'h2E: rmux = r_var[95:64];
            6'h2F: rmux = {29'd0, r_flat, r_long, r_short};
            6'h30: rmux = r_basis[31:0];                           // 0xC0
            6'h31: rmux = r_basis[63:32];
            6'h32: rmux = {30'd0, r_etf_sell, r_etf_buy};
            6'h33: rmux = {16'd0, r_mono, r_par};                  // 0xCC
            6'h34: rmux = {24'd0, r_fly};                          // 0xD0
            6'h35: rmux = {28'd0, r_any, r_first};                 // 0xD4
            default: rmux = 32'hDEAD_BEEF;
        endcase
    end

    always @(posedge clk) begin
        if (rst) begin
            s_axi_arready <= 1'b0;
            s_axi_rvalid  <= 1'b0;
        end else begin
            if (s_axi_arready) begin             // handshake completes at this edge
                s_axi_arready <= 1'b0;
                s_axi_rvalid  <= 1'b1;
                s_axi_rdata   <= rmux;
            end else if (s_axi_arvalid && !s_axi_rvalid)
                s_axi_arready <= 1'b1;
            if (s_axi_rvalid && s_axi_rready)
                s_axi_rvalid <= 1'b0;
        end
    end
endmodule
