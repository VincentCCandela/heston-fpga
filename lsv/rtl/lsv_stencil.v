// The explicit operator of the LSV engine, half of dt A^T a, as a stream: one
// node per clock, rows descending (255 .. 0, then one flush row), the 32
// lines of a row in order.  lsv/model/lsv_fixed.py Datapath.explicit_T, bit
// for bit.
//
// Every part is a flux across an interface, rounded once and added to one
// node and taken off the other, so the operator conserves the mass exactly:
//
//   x      J_(i+1/2) = rnd(T1_i - T2_(i+1), 2)     T1 = (lam r)_i vdt_j  (x) a_ij, T2 = (lam l)_i vdt_j (x) a_ij
//   v      Jv_(j+1/2) = rnd(Ec_j a_j - Ea_(j+1) a_(j+1), EF + e + 1)
//   mixed  K_(j+1/2) = rnd(Kp_j a_j + Km_(j+1) a_(j+1), KPF + e + 1),  f_j = K_(j-1/2) - K_(j+1/2)
//          G_(i+1/2) = rnd(U1_i - U2_(i+1), 2)     U1 = gpL_i (x) f_ij, U2 = gmL_i (x) f_ij
//   node   out_ij = J_(i-1/2) - J_(i+1/2) + Jv_(j-1/2) - Jv_(j+1/2) + G_(i-1/2) - G_(i+1/2)
//
// (x) is lf_prod: the exact product rounded to DF + 2 - e - 1 fraction bits
// (x part) or DF + 2 (mixed part, f being in true units already).
//
// Rows arrive downward, so the interface between rows i and i+1 is complete
// when row i arrives (row i+1 came 32 clocks earlier) and node i+1's value is
// complete then: the output stream is the input stream one row later, plus
// the pipeline (LAT clocks).  The flush row's data is ignored.
`default_nettype none
module lsv_stencil #(
    parameter DW  = 42,
    parameter DF  = 40,
    parameter FW  = 47,
    parameter EF  = 12,
    parameter KPF = 22
) (
    input  wire                 clk,
    // the stream
    input  wire                 in_valid,
    input  wire [4:0]           in_j,
    input  wire                 in_top,         // the sample is in row 255: there is no row above
    input  wire                 in_flush,       // the row after row 0: no data, it completes row 0
    input  wire signed [DW-1:0] a,
    // the sample's row coefficients (LF {m, e})
    input  wire [36:0]          lr,             // lam r
    input  wire [36:0]          ll,             // lam l
    input  wire [36:0]          gpl,            // gp L
    input  wire [36:0]          gml,            // gm L
    // the sample's column tables
    input  wire [36:0]          vdt,            // LF  v dt 2^e
    input  wire signed [26:0]   Ec,
    input  wire signed [26:0]   Ea,
    input  wire signed [26:0]   Kp,
    input  wire signed [26:0]   Km,
    input  wire [4:0]           e,              // the segment's block exponent
    // the result: node (i+1, j) while (i, j) goes in, LAT clocks later
    output wire                 out_valid,
    output wire [4:0]           out_j,
    output wire signed [DW-1:0] out,
    output wire                 sat
);
    localparam LAT = 12;
    // ---- x part: T1 = (lam r vdt) (x) a, T2 = (lam l vdt) (x) a ------------------------------------
    wire signed [26:0] R_m, L_m;
    wire signed [9:0]  R_e, L_e;
    wire ro, lo;
    lf_mul u_r (.clk(clk), .am(lr[36:10]), .ae(lr[9:0]), .bm(vdt[36:10]), .be(vdt[9:0]), .mo(R_m), .eo(R_e), .ovf(ro));
    lf_mul u_l (.clk(clk), .am(ll[36:10]), .ae(ll[9:0]), .bm(vdt[36:10]), .be(vdt[9:0]), .mo(L_m), .eo(L_e), .ovf(lo));
    wire signed [DW-1:0] a6;
    delay_line #(.W(DW), .N(6)) d_a6 (.clk(clk), .d(a), .q(a6));
    wire [4:0] e6;
    delay_line #(.W(5), .N(6)) d_e6 (.clk(clk), .d(e), .q(e6));
    // the products' fraction bits DF + 2 - e - 1 from data with DF: sb = DF - oF = e - 1
    wire signed [9:0] sbx = $signed({5'd0, e6}) - 10'sd1;
    wire signed [62:0] T1, T2;
    wire s_t1, s_t2;
    lf_prod #(.DW(DW)) u_t1 (.clk(clk), .cm(R_m), .ce(R_e), .d(a6), .sb(sbx), .y(T1), .sat(s_t1));
    lf_prod #(.DW(DW)) u_t2 (.clk(clk), .cm(L_m), .ce(L_e), .d(a6), .sb(sbx), .y(T2), .sat(s_t2));
    // ---- v part and the mixed part's v differences: exact products of the column weights --------------
    wire signed [DW+26:0] EcA, EaA, KpA, KmA;
    mul_pipe #(.AW(27), .BW(DW)) u_ec (.clk(clk), .a(Ec), .b(a), .p(EcA));
    mul_pipe #(.AW(27), .BW(DW)) u_ea (.clk(clk), .a(Ea), .b(a), .p(EaA));
    mul_pipe #(.AW(27), .BW(DW)) u_kp (.clk(clk), .a(Kp), .b(a), .p(KpA));
    mul_pipe #(.AW(27), .BW(DW)) u_km (.clk(clk), .a(Km), .b(a), .p(KmA));
    wire [4:0] j3, e3;
    delay_line #(.W(5), .N(3)) d_j3 (.clk(clk), .d(in_j), .q(j3));
    delay_line #(.W(5), .N(3)) d_e3 (.clk(clk), .d(e), .q(e3));
    // interface j+1/2 when sample j+1 arrives: the previous sample's Ec a, Kp a meet this one's Ea a, Km a
    reg signed [DW+26:0] EcA_p = 0, KpA_p = 0;
    reg [4:0] j_p = 0;
    always @(posedge clk) begin
        EcA_p <= EcA;
        KpA_p <= KpA;
        j_p   <= j3;
    end
    // (stage 4) differences, exact, then the rounding shifts by EF + e + 1 and KPF + e + 1
    wire signed [DW+27:0] dv = $signed({EcA_p[DW+26], EcA_p}) - $signed({EaA[DW+26], EaA});
    wire signed [DW+27:0] dk = $signed({KpA_p[DW+26], KpA_p}) + $signed({KmA[DW+26], KmA});
    wire [5:0] shv = EF + 1 + e3;
    wire [5:0] shk = KPF + 1 + e3;
    wire signed [DW+28:0] dvr = ($signed({dv[DW+27], dv}) + ($signed({{(DW+28){1'b0}}, 1'b1}) <<< (shv - 1))) >>> shv;
    wire signed [DW+28:0] dkr = ($signed({dk[DW+27], dk}) + ($signed({{(DW+28){1'b0}}, 1'b1}) <<< (shk - 1))) >>> shk;
    // the interface below sample j3 exists for j = 0 .. 30: (j_p, j3) = (j, j+1) within one row
    wire iface = (j3 != 5'd0);
    reg signed [62:0] Jv4 = 0, K4 = 0;       // interface (j3 - 1) + 1/2, i.e. below sample j3
    reg [4:0] jj4 = 0;
    always @(posedge clk) begin
        Jv4 <= iface ? dvr[62:0] : 63'sd0;
        K4  <= iface ? dkr[62:0] : 63'sd0;
        jj4 <= j3;
    end
    // (stage 5) per node j: the interface below it (j - 1/2) is the one just made for sample j; the one above
    // (j + 1/2) comes with sample j + 1, one clock later.  So node j's v increment and f are ready one clock after
    // sample j + 1's interface: keep the previous interface.
    reg signed [62:0] Jv_lo = 0, K_lo = 0;   // interface below the node being finished
    reg [4:0] jn = 0;
    always @(posedge clk) begin
        Jv_lo <= Jv4;
        K_lo  <= K4;
        jn    <= jj4;
    end
    // node jn: below = Jv_lo (zero at j = 0, made so above), above = Jv4 if the next sample is in the same row
    wire above_ok = (jj4 != 5'd0);           // the sample after node jn is jn + 1 in the same row
    wire signed [63:0] vinc = $signed({Jv_lo[62], Jv_lo}) - (above_ok ? $signed({Jv4[62], Jv4}) : 64'sd0);
    wire signed [63:0] fn   = $signed({K_lo[62], K_lo}) - (above_ok ? $signed({K4[62], K4}) : 64'sd0);
    // f saturates to FW bits
    wire f_hi = (fn > $signed({{(64-FW){1'b0}}, {(FW-1){1'b1}}}));
    wire f_lo = (fn < -$signed({{(64-FW){1'b0}}, 1'b1, {(FW-1){1'b0}}}));
    reg signed [FW-1:0] f6 = 0;
    reg signed [63:0] vinc6 = 0;
    reg f_sat6 = 1'b0;
    always @(posedge clk) begin
        f6     <= f_hi ? {1'b0, {(FW-1){1'b1}}} : f_lo ? {1'b1, {(FW-1){1'b0}}} : fn[FW-1:0];
        f_sat6 <= f_hi | f_lo;
        vinc6  <= vinc;
    end
    // f6 / vinc6 belong to the node that entered at time t, now at t + 6 ... (j-pipeline: in_j -> j3 -> jj4 -> jn)
    // ---- mixed part: U1 = gpL (x) f, U2 = gmL (x) f, products to DF + 2 fraction bits (sb = FF - oF = -2) -----
    wire [36:0] gpl6, gml6;
    delay_line #(.W(74), .N(6)) d_g6 (.clk(clk), .d({gpl, gml}), .q({gpl6, gml6}));
    wire signed [62:0] U1, U2;
    wire s_u1, s_u2;
    lf_prod #(.DW(FW)) u_u1 (.clk(clk), .cm(gpl6[36:10]), .ce(gpl6[9:0]), .d(f6), .sb(-10'sd2), .y(U1), .sat(s_u1));
    lf_prod #(.DW(FW)) u_u2 (.clk(clk), .cm(gml6[36:10]), .ce(gml6[9:0]), .d(f6), .sb(-10'sd2), .y(U2), .sat(s_u2));
    // ---- at t + 11: T1, T2, U1, U2 of the node that entered at t ---------------------------------------
    wire top11, flush11, valid11;
    wire [4:0] j11;
    delay_line #(.W(8), .N(11)) d_f11 (.clk(clk), .d({in_valid, in_top, in_flush, in_j}), .q({valid11, top11, flush11, j11}));
    // the row above (i + 1) entered 32 clocks earlier
    wire signed [62:0] T2u, U2u;
    delay_line #(.W(126), .N(32)) d_up (.clk(clk), .d({T2, U2}), .q({T2u, U2u}));
    // interface i + 1/2 (rows i and i+1): none in the top row, none in the flush row
    wire has_up = ~top11 & ~flush11;
    wire signed [64:0] jx = $signed({T1[62], T1[62], T1}) - $signed({T2u[62], T2u[62], T2u});
    wire signed [64:0] gx = $signed({U1[62], U1[62], U1}) - $signed({U2u[62], U2u[62], U2u});
    wire signed [63:0] Jr = has_up ? (($signed(jx) + 65'sd2) >>> 2) : 64'sd0;
    wire signed [63:0] Gr = has_up ? (($signed(gx) + 65'sd2) >>> 2) : 64'sd0;
    // node i + 1 = J_(i+1/2) - J_(i+3/2) + G_(i+1/2) - G_(i+3/2) + its v increment (made a row earlier)
    wire signed [63:0] Ju, Gu;
    delay_line #(.W(128), .N(32)) d_jg (.clk(clk), .d({Jr, Gr}), .q({Ju, Gu}));
    wire signed [63:0] vinc_u;                // the node above's v increment: made at t' + 6 for t' = t - 32
    delay_line #(.W(64), .N(32 + 11 - 6)) d_vu (.clk(clk), .d(vinc6), .q(vinc_u));
    // the node above exists unless this is the top row (no row 256)
    wire signed [65:0] node = $signed({Jr[63], Jr[63], Jr}) - $signed({Ju[63], Ju[63], Ju}) +
                              $signed({Gr[63], Gr[63], Gr}) - $signed({Gu[63], Gu[63], Gu}) +
                              $signed({vinc_u[63], vinc_u[63], vinc_u});
    wire n_hi = (node > $signed({{(66-DW){1'b0}}, {(DW-1){1'b1}}}));
    wire n_lo = (node < -$signed({{(66-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    reg signed [DW-1:0] out_r = 0;
    reg ov_r = 1'b0, sat_r = 1'b0;
    reg [4:0] oj_r = 0;
    always @(posedge clk) begin
        out_r <= n_hi ? {1'b0, {(DW-1){1'b1}}} : n_lo ? {1'b1, {(DW-1){1'b0}}} : node[DW-1:0];
        ov_r  <= valid11 & ~top11;           // the top row has no node above it to finish
        oj_r  <= j11;
        sat_r <= valid11 & ~top11 & (n_hi | n_lo);
    end
    assign out_valid = ov_r;
    assign out_j = oj_r;
    assign out = out_r;
    assign sat = sat_r;
endmodule
`default_nettype wire
