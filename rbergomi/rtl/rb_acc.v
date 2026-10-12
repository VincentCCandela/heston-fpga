// Histogram unit of the rough Bergomi engine.  Bit-exact reference:
// rbergomi/model/rb_fixed.py (the "histogram of segment s" part and the
// running sums at the end of RbEngine.run).
//
// One RAM of NSEG_MAX x 2^LNB entries {cnt[31:0], s1[55:0]}, entry
// {histogram, bin}, and three passes over it:
//
//   clear       nslot * NB entries set to zero, one per clock
//   accumulate  started once per emission (the last step of a segment): reads
//               the P lane buffers one after the other, M words {knocked, key}
//               each, and for every path adds 1 and f = 2^key (a linear key:
//               f = key) to bin floor((key - x0) 2^sh), clamped to [0, NB-1],
//               of histogram s - or, for a knocked path, of histogram nseg + s
//               (ki) or none
//   prefix      every entry replaced by the sum of the entries of its histogram
//               up to and including it, one per clock
//
// Accumulation pipeline, one path per clock:
//
//   a0  lane buffer read                a2  2^x table read, histogram RAM read
//   a1  bin, histogram, table index     a3  f; entry + {1, f} written back
//
// The RAM reads in a2 what was written before the clock edge ending a2, so
// the only conflict is the entry the previous path writes in the same
// clock: when the two bins are equal the sum is taken from the previous
// path's result instead of the RAM (distance-one forwarding).  Paths of one
// lane arrive in a run, often into the same bin, so this is the common case.
//
// An emission that starts while the previous one is still being read is an
// overrun: it is ignored and flagged (the host keeps every segment at least
// P steps long, so it does not happen; rb_fixed.overrun).
`include "rb_defs.vh"
`default_nettype none
module rb_acc #(
    parameter P   = 6,
    parameter LNM = 5
) (
    input  wire                         clk,
    input  wire                         rst,
    // commands (pulses; the sequencer issues one at a time)
    input  wire                         clr_go,
    input  wire                         pfx_go,
    input  wire [`RB_LNSEG:0]           nslot,          // histograms the clear and prefix passes cover
    input  wire [`RB_LNSEG:0]           nseg,           // knocked paths of segment s: histogram nseg + s
    input  wire                         ki,             // keep the knocked paths (else they are left out)
    input  wire                         acc_go,
    input  wire [`RB_LNSEG-1:0]         acc_seg,
    input  wire [3:0]                   acc_sh,
    input  wire signed [31:0]           acc_x0,         // Q6.26
    input  wire                         acc_lin,        // a linear key (the Asian average): f = key
    output wire                         busy,
    output reg                          overrun,        // pulse
    output reg                          fsat,           // pulse: f = 2^key saturated
    // lane expiry buffers: {knocked, key} per path
    output wire [LNM-1:0]               buf_raddr,
    input  wire [P*(`RB_XW+1)-1:0]      buf_rdata,
    // bus read: entry {segment, bin}, word 0 cnt, 1 s1[31:0], 2 s1[55:32]
    input  wire [`RB_LNSEG+`RB_LNB-1:0] rd_entry,
    output wire [`RB_CNTW+`RB_S1W-1:0]  rd_q
);
    localparam LNB = `RB_LNB;
    localparam EW  = `RB_LNSEG + LNB;               // entry address
    localparam HW  = `RB_CNTW + `RB_S1W;            // entry word
    localparam XW  = `RB_XW;
    localparam XF  = `RB_XF;
    localparam TM  = `RB_TM;
    localparam PB  = `RB_PB;
    localparam NPM = P << LNM;                      // paths per emission
    localparam JW  = $clog2(NPM + 1);
    localparam PW  = (P > 1) ? $clog2(P) : 1;

    // ------------------------------------------------------------------
    // the RAM
    // ------------------------------------------------------------------
    reg            h_we;
    reg  [EW-1:0]  h_waddr;
    reg  [HW-1:0]  h_wdata;
    reg  [EW-1:0]  h_raddr;
    wire [HW-1:0]  h_q;
    ram_sdp #(.DW(HW), .AW(EW)) u_hist (
        .clk(clk), .we(h_we), .waddr(h_waddr), .wdata(h_wdata), .raddr(h_raddr), .rdata(h_q));
    assign rd_q = h_q;

    // ------------------------------------------------------------------
    // clear and prefix passes
    // ------------------------------------------------------------------
    reg            clr_on = 1'b0, pfx_on = 1'b0, pfx_v1 = 1'b0;
    reg  [EW:0]    e = 0;                           // entry counter of the two passes
    reg  [EW:0]    e_end = 0;
    reg  [EW-1:0]  e1 = 0;                          // prefix: the entry whose word arrives now
    reg  [HW-1:0]  run = 0;                         // prefix: running sum {cnt, s1}
    wire [`RB_CNTW-1:0] run_c = (e1[LNB-1:0] == 0) ? h_q[HW-1:`RB_S1W] : run[HW-1:`RB_S1W] + h_q[HW-1:`RB_S1W];
    wire [`RB_S1W-1:0]  run_s = (e1[LNB-1:0] == 0) ? h_q[`RB_S1W-1:0]  : run[`RB_S1W-1:0]  + h_q[`RB_S1W-1:0];

    // ------------------------------------------------------------------
    // accumulation
    // ------------------------------------------------------------------
    reg            acc_on = 1'b0;
    reg  [JW-1:0]  j = 0;
    reg  [`RB_LNSEG-1:0] seg = 0;
    reg  [3:0]     sh = 0;
    reg            lin = 1'b0;
    reg  signed [XW-1:0] x0x = 0;
    assign buf_raddr = j[LNM-1:0];

    // a0 -> a1
    reg            v1 = 1'b0;
    reg  [PW-1:0]  p1 = 0;
    always @(posedge clk) begin
        v1 <= acc_on;
        p1 <= (P > 1) ? j[JW-1:LNM] : 0;
    end
    // a1: the path's key, its bin, its histogram and its table index.  The lane's word through a
    // P-way mux (written as an indexed part-select, p1 * 37 became a DSP block)
    wire [XW:0]          lane_w [0:P-1];
    genvar gp;
    generate
        for (gp = 0; gp < P; gp = gp + 1) begin : lw
            assign lane_w[gp] = buf_rdata[gp*(XW+1) +: XW+1];
        end
    endgenerate
    wire [XW:0]          B1   = lane_w[p1];
    wire signed [XW-1:0] X1   = B1[XW-1:0];
    wire                 kn1  = B1[XW];
    wire signed [XW:0]   dif  = X1 - x0x;
    wire signed [XW:0]   rel  = dif >>> (XF - sh);
    wire [LNB-1:0]       bin1 = (rel < 0) ? {LNB{1'b0}} : (rel > (1 << LNB) - 1) ? {LNB{1'b1}} : rel[LNB-1:0];
    reg            v2 = 1'b0, we2 = 1'b0, lin2 = 1'b0, z2 = 1'b0;
    reg  [LNB-1:0] bin2 = 0;
    reg  [`RB_LNSEG-1:0] slot2 = 0;
    reg  [PB-1:0]  idx2 = 0;
    reg  signed [XW-XF-1:0] nf2 = 0;
    reg  [`RB_FW-1:0] fl2 = 0;
    always @(posedge clk) begin
        v2    <= v1;
        lin2  <= lin;
        z2    <= (X1 == 0);
        we2   <= ~kn1 | ki;                         // a knocked path without ki is left out
        slot2 <= kn1 ? seg + nseg[`RB_LNSEG-1:0] : seg;
        bin2  <= bin1;
        idx2  <= X1[XF-1:XF-PB];
        nf2   <= X1[XW-1:XF];
        fl2   <= X1[XW-1] ? {`RB_FW{1'b0}} : {{(`RB_FW-XW+XF-`RB_FF){1'b0}}, X1[XW-1:XF-`RB_FF]};   // key, Q8.24
    end
    // a2: table and RAM reads
    wire [TM:0] mf3, mf_unused;
    rb_pow2_rom u_pow2 (.clk(clk), .addr_a(idx2), .addr_b({PB{1'b0}}), .q_a(mf3), .q_b(mf_unused));
    reg            v3 = 1'b0, we3 = 1'b0, lin3 = 1'b0, z3 = 1'b0;
    reg  [EW-1:0]  a3 = 0;
    reg  signed [XW-XF-1:0] nf3 = 0;
    reg  [`RB_FW-1:0] fl3 = 0;
    always @(posedge clk) begin
        v3   <= v2;
        we3  <= we2;
        lin3 <= lin2;
        z3   <= z2;
        a3   <= {slot2, bin2};
        nf3  <= nf2;
        fl3  <= fl2;
    end
    // a3: f = mf 2^(nf + FF - TM) in Q8.24, saturated at key >= 8 (or the key itself); forwarding; write
    wire [`RB_FW-1:0]      fp3;
    wire                   fbig;
    rb_pow2f u_f (.mf(mf3), .n(nf3), .zero(z3), .f(fp3), .big(fbig));
    wire [`RB_FW-1:0]      f3   = lin3 ? fl3 : fp3;
    reg            v4 = 1'b0;
    reg  [EW-1:0]  a4 = 0;
    reg  [HW-1:0]  w4 = 0;
    wire [HW-1:0]  base = (v4 && a4 == a3) ? w4 : h_q;
    wire [HW-1:0]  sum3 = {base[HW-1:`RB_S1W] + 1'b1, base[`RB_S1W-1:0] + {{(`RB_S1W-`RB_FW){1'b0}}, f3}};
    always @(posedge clk) begin
        v4 <= v3 & we3;
        a4 <= a3;
        w4 <= sum3;
    end

    // ------------------------------------------------------------------
    // control and the RAM ports
    // ------------------------------------------------------------------
    assign busy = clr_on | pfx_on | pfx_v1 | acc_on | v1 | v2 | v3;
    always @(*) begin
        h_we = 1'b0; h_waddr = a3; h_wdata = sum3;
        if (clr_on) begin
            h_we = 1'b1; h_waddr = e[EW-1:0]; h_wdata = {HW{1'b0}};
        end else if (pfx_v1) begin
            h_we = 1'b1; h_waddr = e1; h_wdata = {run_c, run_s};
        end else if (v3 & we3) begin
            h_we = 1'b1;
        end
        if (pfx_on)       h_raddr = e[EW-1:0];
        else if (v2)      h_raddr = {slot2, bin2};
        else              h_raddr = rd_entry;
    end

    always @(posedge clk) begin
        overrun <= 1'b0;
        fsat    <= v3 & we3 & ~lin3 & fbig;
        pfx_v1  <= pfx_on;
        e1      <= e[EW-1:0];
        if (pfx_v1) run <= {run_c, run_s};
        if (rst) begin
            clr_on <= 1'b0; pfx_on <= 1'b0; acc_on <= 1'b0;
        end else begin
            if (clr_go) begin
                clr_on <= 1'b1; e <= 0; e_end <= {nslot, {LNB{1'b0}}};
            end else if (clr_on) begin
                if (e + 1'b1 == e_end) clr_on <= 1'b0;
                e <= e + 1'b1;
            end
            if (pfx_go) begin
                pfx_on <= 1'b1; e <= 0; e_end <= {nslot, {LNB{1'b0}}};
            end else if (pfx_on) begin
                if (e + 1'b1 == e_end) pfx_on <= 1'b0;
                e <= e + 1'b1;
            end
            if (acc_go) begin
                if (acc_on) begin
                    overrun <= 1'b1;                    // still reading the previous emission
                end else begin
                    acc_on <= 1'b1; j <= 0;
                    seg <= acc_seg; sh <= acc_sh; lin <= acc_lin; x0x <= {acc_x0, {(XF-`RB_X0F){1'b0}}};
                end
            end else if (acc_on) begin
                if (j == NPM - 1) acc_on <= 1'b0;
                j <= j + 1'b1;
            end
        end
    end
endmodule
`default_nettype wire
