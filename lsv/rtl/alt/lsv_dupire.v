// The LSV engine's Dupire unit (lsv/model/lsv_fixed.py dupire), bit for bit: the local variance at every x row
// at one point of time, from the desk surface's slices.
//
//   a  = a0 + n da                                       the point in the interval (step n of the segment)
//   w  = W_lo + a (W_hi - W_lo),  w' and w'' the same,   wT = (W_hi - W_lo) invdT
//   q  = w' / w,  u = 1 - (x/2) q
//   g  = max(u^2 - w' q / 4 - w'^2 / 16 + w'' / 2,  G_FLOOR)
//   sigma^2 = min(max(wT, 0) / g,  LV_CAP)
//
// The slices are the host's 32-bit float words ({mantissa[31:8], exponent[7:0]}), widened to LF as they are
// read; slice k's interval runs from expiry k-1 (t = 0 for k = 0: W_lo = 0) to expiry k.  Three RAMs (w, w',
// w''), each with two read ports, give both ends of the interval in the same clock: one row a clock.
// sigma^2 of row i is written LAT clocks after its read.
`include "lsv_defs.vh"
`default_nettype none
module lsv_dupire (
    input  wire          clk,
    input  wire          rst,
    // the slices: the host writes them, address {q[1:0], k[3:0], i[7:0]}, q: 0 w, 1 w', 2 w''
    input  wire          sl_we,
    input  wire [13:0]   sl_addr,
    input  wire [31:0]   sl_data,
    // a run: the local variance of every row at the given point
    input  wire          start,
    input  wire [3:0]    k,              // the interval
    input  wire [36:0]   a0,             // LF
    input  wire [36:0]   da,             // LF
    input  wire [10:0]   n,              // the step within the segment
    input  wire [36:0]   invdT,          // LF
    // the grid ROM's row (x/2 is used): {r, l, gp, gm, x/2, de}
    output wire [7:0]    rom_addr,
    input  wire [221:0]  rom,
    // the result
    output reg           sg_we,
    output reg  [7:0]    sg_addr,
    output reg  [36:0]   sg_data,
    output reg           busy
);
    localparam [36:0] ONE     = `LSV_ONE;
    localparam [36:0] ZERO    = `LSV_ZERO;
    localparam [36:0] G_FLOOR = `LSV_G_FLOOR;
    localparam [36:0] LV_CAP  = `LSV_LV_CAP;
    initial begin sg_we = 1'b0; sg_addr = 8'd0; sg_data = 37'd0; busy = 1'b0; end

    // ---- the slice RAMs -------------------------------------------------------------------------------
    reg [31:0] RW  [0:4095];
    reg [31:0] RW1 [0:4095];
    reg [31:0] RW2 [0:4095];
    integer z;
    initial for (z = 0; z < 4096; z = z + 1) begin RW[z] = 32'd0; RW1[z] = 32'd0; RW2[z] = 32'd0; end
    always @(posedge clk) if (sl_we) begin
        case (sl_addr[13:12])
            2'd0: RW[sl_addr[11:0]]  <= sl_data;
            2'd1: RW1[sl_addr[11:0]] <= sl_data;
            2'd2: RW2[sl_addr[11:0]] <= sl_data;
            default: ;
        endcase
    end
    // host float word -> LF: the mantissa gains three zero bits, the exponent loses three; zero stays zero
    function [36:0] widen;
        input [31:0] w;
        reg signed [23:0] m;
        reg signed [7:0]  e;
        begin
            m = w[31:8];
            e = w[7:0];
            widen = (m == 24'sd0) ? ZERO : {m, 3'b000, $signed({{2{e[7]}}, e}) - 10'sd3};
        end
    endfunction

    // ---- control: a = a0 + n da (14 clocks), then the rows -------------------------------------------------
    localparam LAT = 75;
    reg [2:0] ph = 3'd0;
    reg [7:0] cnt = 8'd0;
    reg [8:0] row = 9'd0;
    reg [3:0] kk = 4'd0;
    reg [7:0] rd_addr = 8'd0;
    reg       rd_v = 1'b0;
    reg       a_go = 1'b0;
    always @(posedge clk) begin
        rd_v <= 1'b0;
        a_go <= 1'b0;
        if (rst) begin
            ph <= 3'd0; busy <= 1'b0;
        end else case (ph)
            3'd0: if (start) begin
                ph <= 3'd1; cnt <= 8'd0; busy <= 1'b1; kk <= k; a_go <= 1'b1;
            end
            3'd1: begin                       // a: norm(n) 3, mul 6, add 5
                cnt <= cnt + 8'd1;
                if (cnt == 8'd16) begin ph <= 3'd2; row <= 9'd0; end
            end
            3'd2: begin
                rd_addr <= row[7:0];
                rd_v    <= 1'b1;
                row     <= row + 9'd1;
                if (row == 9'd255) begin ph <= 3'd3; cnt <= 8'd0; end
            end
            3'd3: begin
                cnt <= cnt + 8'd1;
                if (cnt == LAT + 4) begin ph <= 3'd0; busy <= 1'b0; end
            end
            default: ph <= 3'd0;
        endcase
    end
    // a = a0 + n da
    wire signed [26:0] nm_, ndm, am_;
    wire signed [9:0]  ne_, nde, ae_;
    wire o_n, o_nd, o_a;
    lf_norm #(.XW(12), .EW(12)) u_n (.clk(clk), .x({1'b0, n}), .e(12'sd0), .mo(nm_), .eo(ne_), .ovf(o_n));
    lf_mul u_nd (.clk(clk), .am(nm_), .ae(ne_), .bm(da[36:10]), .be(da[9:0]), .mo(ndm), .eo(nde), .ovf(o_nd));
    lf_add u_a (.clk(clk), .am(a0[36:10]), .ae(a0[9:0]), .bm(ndm), .be(nde), .mo(am_), .eo(ae_), .ovf(o_a));
    reg [13:0] ag = 14'd0;
    always @(posedge clk) ag <= {ag[12:0], a_go};
    reg [36:0] a_r = 37'd0;
    always @(posedge clk) if (ag[13]) a_r <= {am_, ae_};
    // ---- the rows ---------------------------------------------------------------------------------------
    // the RAMs answer one clock after the address (t + 1)
    reg [31:0] wlo_q = 0, whi_q = 0, w1lo_q = 0, w1hi_q = 0, w2lo_q = 0, w2hi_q = 0;
    wire [11:0] alo = {kk - 4'd1, rd_addr};
    wire [11:0] ahi = {kk, rd_addr};
    reg lo0 = 1'b0, v1 = 1'b0;
    reg [7:0] r1 = 8'd0;
    always @(posedge clk) begin
        wlo_q <= RW[alo];  whi_q <= RW[ahi];
        w1lo_q <= RW1[alo]; w1hi_q <= RW1[ahi];
        w2lo_q <= RW2[alo]; w2hi_q <= RW2[ahi];
        lo0 <= (kk == 4'd0);
        v1 <= rd_v;
        r1 <= rd_addr;
    end
    assign rom_addr = rd_addr;
    wire [36:0] Wlo  = lo0 ? ZERO : widen(wlo_q);
    wire [36:0] W1lo = lo0 ? ZERO : widen(w1lo_q);
    wire [36:0] W2lo = lo0 ? ZERO : widen(w2lo_q);
    wire [36:0] Whi  = widen(whi_q);
    wire [36:0] W1hi = widen(w1hi_q);
    wire [36:0] W2hi = widen(w2hi_q);
    wire [36:0] xh   = rom[73:37];
    // t + 1 -> t + 6: the differences
    wire signed [26:0] dWm, d1m, d2m;
    wire signed [9:0]  dWe, d1e, d2e;
    wire q1, q2, q3;
    lf_add u_dW (.clk(clk), .am(Whi[36:10]), .ae(Whi[9:0]), .bm(-Wlo[36:10]), .be(Wlo[9:0]), .mo(dWm), .eo(dWe), .ovf(q1));
    lf_add u_d1 (.clk(clk), .am(W1hi[36:10]), .ae(W1hi[9:0]), .bm(-W1lo[36:10]), .be(W1lo[9:0]), .mo(d1m), .eo(d1e), .ovf(q2));
    lf_add u_d2 (.clk(clk), .am(W2hi[36:10]), .ae(W2hi[9:0]), .bm(-W2lo[36:10]), .be(W2lo[9:0]), .mo(d2m), .eo(d2e), .ovf(q3));
    // t + 6 -> t + 12: a (x) the differences, wT = dW invdT
    wire signed [26:0] aWm, a1m, a2m, wTm;
    wire signed [9:0]  aWe, a1e, a2e, wTe;
    wire q4, q5, q6, q7;
    lf_mul u_aW (.clk(clk), .am(a_r[36:10]), .ae(a_r[9:0]), .bm(dWm), .be(dWe), .mo(aWm), .eo(aWe), .ovf(q4));
    lf_mul u_a1 (.clk(clk), .am(a_r[36:10]), .ae(a_r[9:0]), .bm(d1m), .be(d1e), .mo(a1m), .eo(a1e), .ovf(q5));
    lf_mul u_a2 (.clk(clk), .am(a_r[36:10]), .ae(a_r[9:0]), .bm(d2m), .be(d2e), .mo(a2m), .eo(a2e), .ovf(q6));
    lf_mul u_wT (.clk(clk), .am(dWm), .ae(dWe), .bm(invdT[36:10]), .be(invdT[9:0]), .mo(wTm), .eo(wTe), .ovf(q7));
    // t + 12 -> t + 17: w, w', w''
    wire [110:0] lo12;
    delay_line #(.W(111), .N(11)) d_lo (.clk(clk), .d({Wlo, W1lo, W2lo}), .q(lo12));
    wire signed [26:0] wm, w1m, w2m;
    wire signed [9:0]  we, w1e, w2e;
    wire q8, q9, q10;
    lf_add u_w  (.clk(clk), .am(lo12[110:84]), .ae(lo12[83:74]), .bm(aWm), .be(aWe), .mo(wm), .eo(we), .ovf(q8));
    lf_add u_w1 (.clk(clk), .am(lo12[73:47]), .ae(lo12[46:37]), .bm(a1m), .be(a1e), .mo(w1m), .eo(w1e), .ovf(q9));
    lf_add u_w2 (.clk(clk), .am(lo12[36:10]), .ae(lo12[9:0]), .bm(a2m), .be(a2e), .mo(w2m), .eo(w2e), .ovf(q10));
    // t + 17 -> t + 29: q = w' / w;  t + 17 -> t + 23: w'^2
    wire signed [26:0] qm, wsm;
    wire signed [9:0]  qe, wse;
    wire dz1, q11;
    lf_div #(.K(4)) u_q (.clk(clk), .am(w1m), .ae(w1e), .bm(wm), .be(we), .mo(qm), .eo(qe), .dz(dz1));
    lf_mul u_ws (.clk(clk), .am(w1m), .ae(w1e), .bm(w1m), .be(w1e), .mo(wsm), .eo(wse), .ovf(q11));
    // t + 29 -> t + 35: (x/2) q and w' q
    wire [36:0] xh29;
    delay_line #(.W(37), .N(28)) d_xh (.clk(clk), .d(xh), .q(xh29));
    wire [36:0] w1_29;
    delay_line #(.W(37), .N(12)) d_w1 (.clk(clk), .d({w1m, w1e}), .q(w1_29));
    wire signed [26:0] xqm, wqm;
    wire signed [9:0]  xqe, wqe;
    wire q12, q13;
    lf_mul u_xq (.clk(clk), .am(xh29[36:10]), .ae(xh29[9:0]), .bm(qm), .be(qe), .mo(xqm), .eo(xqe), .ovf(q12));
    lf_mul u_wq (.clk(clk), .am(w1_29[36:10]), .ae(w1_29[9:0]), .bm(qm), .be(qe), .mo(wqm), .eo(wqe), .ovf(q13));
    // t + 35 -> t + 40: u = 1 - (x/2) q;  t + 40 -> t + 46: u^2
    wire signed [26:0] um, uum;
    wire signed [9:0]  ue, uue;
    wire q14, q15;
    lf_add u_u (.clk(clk), .am(ONE[36:10]), .ae(ONE[9:0]), .bm(-xqm), .be(xqe), .mo(um), .eo(ue), .ovf(q14));
    lf_mul u_uu (.clk(clk), .am(um), .ae(ue), .bm(um), .be(ue), .mo(uum), .eo(uue), .ovf(q15));
    // scale2: the exponent plus k, zero stays zero
    function [36:0] sc2;
        input [36:0] v;
        input signed [9:0] kx;
        begin
            sc2 = ($signed(v[36:10]) == 27'sd0) ? ZERO : {v[36:10], $signed(v[9:0]) + kx};
        end
    endfunction
    // t + 46 -> t + 51: g1 = u^2 - (w' q) / 4   (w' q made at t + 35)
    wire [36:0] wq46;
    delay_line #(.W(37), .N(11)) d_wq (.clk(clk), .d({wqm, wqe}), .q(wq46));
    wire [36:0] wq4 = sc2(wq46, -10'sd2);
    wire signed [26:0] g1m, g2m, g3m;
    wire signed [9:0]  g1e, g2e, g3e;
    wire q16, q17, q18;
    lf_add u_g1 (.clk(clk), .am(uum), .ae(uue), .bm(-wq4[36:10]), .be(wq4[9:0]), .mo(g1m), .eo(g1e), .ovf(q16));
    // t + 51 -> t + 56: g2 = g1 - w'^2 / 16   (w'^2 made at t + 23)
    wire [36:0] ws51;
    delay_line #(.W(37), .N(28)) d_ws (.clk(clk), .d({wsm, wse}), .q(ws51));
    wire [36:0] ws16 = sc2(ws51, -10'sd4);
    lf_add u_g2 (.clk(clk), .am(g1m), .ae(g1e), .bm(-ws16[36:10]), .be(ws16[9:0]), .mo(g2m), .eo(g2e), .ovf(q17));
    // t + 56 -> t + 61: g3 = g2 + w'' / 2   (w'' made at t + 17)
    wire [36:0] w2_56;
    delay_line #(.W(37), .N(39)) d_w2 (.clk(clk), .d({w2m, w2e}), .q(w2_56));
    wire [36:0] w2h = sc2(w2_56, -10'sd1);
    lf_add u_g3 (.clk(clk), .am(g2m), .ae(g2e), .bm(w2h[36:10]), .be(w2h[9:0]), .mo(g3m), .eo(g3e), .ovf(q18));
    // t + 61: g = max(g3, G_FLOOR), wT' = max(wT, 0) (wT made at t + 12) -> t + 62
    wire lt_g, lt_w;
    lf_lt u_cg (.am(g3m), .ae(g3e), .bm(G_FLOOR[36:10]), .be(G_FLOOR[9:0]), .lt(lt_g));
    wire [36:0] wT61;
    delay_line #(.W(37), .N(49)) d_wT (.clk(clk), .d({wTm, wTe}), .q(wT61));
    lf_lt u_cw (.am(wT61[36:10]), .ae(wT61[9:0]), .bm(ZERO[36:10]), .be(ZERO[9:0]), .lt(lt_w));
    reg [36:0] g62 = 37'd0, wT62 = 37'd0;
    always @(posedge clk) begin
        g62  <= lt_g ? G_FLOOR : {g3m, g3e};
        wT62 <= lt_w ? ZERO : wT61;
    end
    // t + 62 -> t + 74: s2 = wT' / g;  t + 74: min(s2, LV_CAP) -> t + 75
    wire signed [26:0] s2m;
    wire signed [9:0]  s2e;
    wire dz2;
    lf_div #(.K(4)) u_s2 (.clk(clk), .am(wT62[36:10]), .ae(wT62[9:0]), .bm(g62[36:10]), .be(g62[9:0]), .mo(s2m), .eo(s2e), .dz(dz2));
    wire lt_c;
    lf_lt u_cc (.am(LV_CAP[36:10]), .ae(LV_CAP[9:0]), .bm(s2m), .be(s2e), .lt(lt_c));
    wire v74;
    wire [7:0] r74;
    delay_line #(.W(9), .N(73)) d_v (.clk(clk), .d({v1, r1}), .q({v74, r74}));
    always @(posedge clk) begin
        sg_we   <= v74;
        sg_addr <= r74;
        sg_data <= lt_c ? LV_CAP : {s2m, s2e};
    end
endmodule
`default_nettype wire
