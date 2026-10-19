// The LSV engine's implicit v solve, (I - th dt A2^T)^-1 r, in flux form, as a stream (lsv/model/lsv_fixed.py
// Datapath.vsolve_T):
//
//   rhs_m = rnd(al_m (x) r_m - be_m (x) r_(m+1), 2)                 the interface system's right-hand side
//   psi   = cyclic reduction of the interface system:  de = rnd(N0 rhs, NF), then five levels s = 1, 2, 4, 8, 16:
//           de'_m = rnd(KC_m de_m + K1_m de_(m-s) + K2_m de_(m+s), KF)
//   y_m   = r_m + psi_(m-1) - psi_m                                  (psi_31, the empty top interface, is zero)
//
// The 32 lines of a row come one per clock; rows follow back to back, in any order.  Neighbours outside the row
// meet coefficients that are exactly zero (the builder's tables), so no mask is needed in the reduction.
// y comes out LAT = 63 clocks after r.
//
// Tables (written by the builder, read here): tsel 0: {al, be} (two LF words), 1: N0, 2 .. 6: {KC, K1, K2} of
// level 0 .. 4.
`default_nettype none
module lsv_vsolve #(
    parameter DW = 42,
    parameter XW = 46,
    parameter KW = 27,
    parameter NF = 25,
    parameter KF = 24
) (
    input  wire                 clk,
    input  wire                 bwd,            // the node system I - th dt A2 (the backward march): the datum is the
                                                // right-hand side and the reduction's result the solution
    // tables
    input  wire                 tw,
    input  wire [2:0]           tsel,
    input  wire [4:0]           tj,
    input  wire [80:0]          tdata,
    // the stream
    input  wire                 in_valid,
    input  wire [4:0]           in_j,
    input  wire signed [DW-1:0] r,
    output wire                 out_valid,
    output wire [4:0]           out_j,
    output wire signed [DW-1:0] y,
    output wire                 sat
);
    localparam L_RHS = 7;                     // rhs_m, from r_m
    localparam L_N0  = L_RHS + 4;
    localparam L_PSI = L_N0 + (1 + 4) + (2 + 4) + (4 + 4) + (8 + 4) + (16 + 4);
    localparam LAT   = L_PSI + 1;

    // the tables are RAMs read a clock ahead of their use (registered reads); each level has its own
    reg [73:0]       ALBE [0:31];
    reg [KW-1:0]     N0T  [0:31];
`ifndef SYNTHESIS
    integer q;
    initial for (q = 0; q < 32; q = q + 1) begin ALBE[q] = 74'd0; N0T[q] = {KW{1'b0}}; end
`endif
    always @(posedge clk) if (tw && tsel == 3'd0) ALBE[tj] <= tdata[73:0];
    always @(posedge clk) if (tw && tsel == 3'd1) N0T[tj] <= tdata[KW-1:0];

    // ---- the right-hand side: the pair (m, m+1) forms when sample m+1 arrives -------------------------------
    reg signed [DW-1:0] r_p = 0;
    reg [4:0] j_p = 0;
    reg v_p = 1'b0;
    always @(posedge clk) begin
        r_p <= r;
        j_p <= in_j;
        v_p <= in_valid;
    end
    // at time T(m+1): r_p = r_m, j_p = m, r = r_(m+1) (zero when it is the next row's first line)
    reg  [73:0] ab = 74'd0;                    // ALBE[j_p]
    always @(posedge clk) ab <= ALBE[in_j];
    wire signed [DW-1:0] rn = (in_j == 5'd0) ? {DW{1'b0}} : r;
    wire signed [62:0] t1, t2;
    wire s1, s2;
    lf_prod #(.DW(DW)) u_t1 (.clk(clk), .cm(ab[73:47]), .ce(ab[46:37]), .d(r_p), .sb(-10'sd2), .y(t1), .sat(s1));
    lf_prod #(.DW(DW)) u_t2 (.clk(clk), .cm(ab[36:10]), .ce(ab[9:0]), .d(rn), .sb(-10'sd2), .y(t2), .sat(s2));
    wire [4:0] j6;
    delay_line #(.W(5), .N(5)) d_j6 (.clk(clk), .d(j_p), .q(j6));
    wire signed [64:0] dr = ($signed({t1[62], t1[62], t1}) - $signed({t2[62], t2[62], t2}) + 65'sd2) >>> 2;
    wire r_hi = (dr > $signed({{(65-XW){1'b0}}, {(XW-1){1'b1}}}));
    wire r_lo = (dr < -$signed({{(65-XW){1'b0}}, 1'b1, {(XW-1){1'b0}}}));
    wire signed [DW-1:0] r6;                  // backward: sample m itself, at the same stage
    delay_line #(.W(DW), .N(5)) d_r6 (.clk(clk), .d(r_p), .q(r6));
    reg signed [XW-1:0] rhs = 0;
    reg [4:0] jr = 0;
    reg sr = 1'b0;
    always @(posedge clk) begin
        rhs <= bwd ? {{(XW-DW){r6[DW-1]}}, r6}
                   : (r_hi ? {1'b0, {(XW-1){1'b1}}} : r_lo ? {1'b1, {(XW-1){1'b0}}} : dr[XW-1:0]);
        jr  <= j6;
        sr  <= ~bwd & (r_hi | r_lo | s1 | s2);
    end

    // ---- prescale: de = rnd(N0 rhs, NF) -------------------------------------------------------------------
    reg  [KW-1:0] n0q = {KW{1'b0}};           // N0T[jr]
    always @(posedge clk) n0q <= N0T[j6];
    wire signed [KW+XW-1:0] pn;
    mul_pipe #(.AW(KW), .BW(XW)) u_n0 (.clk(clk), .a(n0q), .b(rhs), .p(pn));
    wire [4:0] jn3;
    delay_line #(.W(5), .N(3)) d_jn (.clk(clk), .d(jr), .q(jn3));
    wire signed [KW+XW:0] pnr = ($signed({pn[KW+XW-1], pn}) + ($signed({{(KW+XW){1'b0}}, 1'b1}) <<< (NF - 1))) >>> NF;
    wire n_hi = (pnr > $signed({{(KW+XW+1-XW){1'b0}}, {(XW-1){1'b1}}}));
    wire n_lo = (pnr < -$signed({{(KW+XW+1-XW){1'b0}}, 1'b1, {(XW-1){1'b0}}}));
    reg signed [XW-1:0] de0 = 0;
    reg [4:0] jd0 = 0;
    reg sn = 1'b0;
    always @(posedge clk) begin
        de0 <= n_hi ? {1'b0, {(XW-1){1'b1}}} : n_lo ? {1'b1, {(XW-1){1'b0}}} : pnr[XW-1:0];
        jd0 <= jn3;
        sn  <= n_hi | n_lo;
    end

    // ---- five levels ------------------------------------------------------------------------------------
    wire signed [XW-1:0] de [0:5];
    wire [4:0]           jd [0:5];
    wire                 sl [0:5];
    assign de[0] = de0;
    assign jd[0] = jd0;
    assign sl[0] = sn;
    genvar lv;
    generate
        for (lv = 0; lv < 5; lv = lv + 1) begin : lev
            localparam S = 1 << lv;
            // the level's input stream: right = current, centre = S back, left = 2S back
            wire signed [XW-1:0] c, l;
            wire [4:0] jc, jc1;
            delay_line #(.W(XW), .N(S)) d_c (.clk(clk), .d(de[lv]), .q(c));
            delay_line #(.W(XW), .N(S)) d_l (.clk(clk), .d(c), .q(l));
            delay_line #(.W(5), .N(S - 1)) d_jc1 (.clk(clk), .d(jd[lv]), .q(jc1));
            reg [4:0] jc_r = 5'd0;
            always @(posedge clk) jc_r <= jc1;
            assign jc = jc_r;
            // the level's table KC, K1, K2, read with jc a clock early
            reg [3*KW-1:0] LT [0:31];
`ifndef SYNTHESIS
            integer qq;
            initial for (qq = 0; qq < 32; qq = qq + 1) LT[qq] = {(3*KW){1'b0}};
`endif
            always @(posedge clk) if (tw && tsel == 3'd2 + lv) LT[tj] <= tdata[3*KW-1:0];
            reg [3*KW-1:0] k = {(3*KW){1'b0}};
            always @(posedge clk) k <= LT[jc1];
            wire signed [KW+XW-1:0] pc, p1, p2;
            mul_pipe #(.AW(KW), .BW(XW)) u_c (.clk(clk), .a(k[3*KW-1:2*KW]), .b(c), .p(pc));
            mul_pipe #(.AW(KW), .BW(XW)) u_1 (.clk(clk), .a(k[2*KW-1:KW]), .b(l), .p(p1));
            mul_pipe #(.AW(KW), .BW(XW)) u_2 (.clk(clk), .a(k[KW-1:0]), .b(de[lv]), .p(p2));
            wire [4:0] j3;
            delay_line #(.W(5), .N(3)) d_j3 (.clk(clk), .d(jc), .q(j3));
            wire signed [KW+XW+1:0] sum = $signed({{2{pc[KW+XW-1]}}, pc}) + $signed({{2{p1[KW+XW-1]}}, p1}) +
                                          $signed({{2{p2[KW+XW-1]}}, p2});
            wire signed [KW+XW+1:0] sr_ = ($signed(sum) + ($signed({{(KW+XW+1){1'b0}}, 1'b1}) <<< (KF - 1))) >>> KF;
            wire o_hi = (sr_ > $signed({{(KW+2){1'b0}}, {(XW-1){1'b1}}}));
            wire o_lo = (sr_ < -$signed({{(KW+2){1'b0}}, 1'b1, {(XW-1){1'b0}}}));
            reg signed [XW-1:0] o = 0;
            reg [4:0] jo = 0;
            reg so = 1'b0;
            always @(posedge clk) begin
                o  <= o_hi ? {1'b0, {(XW-1){1'b1}}} : o_lo ? {1'b1, {(XW-1){1'b0}}} : sr_[XW-1:0];
                jo <= j3;
                so <= o_hi | o_lo;
            end
            assign de[lv+1] = o;
            assign jd[lv+1] = jo;
            assign sl[lv+1] = so;
        end
    endgenerate

    // ---- y_m = r_m + psi_(m-1) - psi_m --------------------------------------------------------------------
    wire signed [XW-1:0] psi = (jd[5] == 5'd31) ? {XW{1'b0}} : de[5];
    reg  signed [XW-1:0] psi_p = 0;
    always @(posedge clk) psi_p <= psi;
    wire signed [XW-1:0] psi_dn = (jd[5] == 5'd0) ? {XW{1'b0}} : psi_p;
    wire signed [DW-1:0] rL;
    delay_line #(.W(DW), .N(L_PSI)) d_r (.clk(clk), .d(r), .q(rL));
    wire signed [XW+1:0] ys = $signed({{(XW+2-DW){rL[DW-1]}}, rL}) + $signed({{2{psi_dn[XW-1]}}, psi_dn}) -
                              $signed({{2{psi[XW-1]}}, psi});
    wire y_hi = (ys > $signed({{(XW+2-DW){1'b0}}, {(DW-1){1'b1}}}));
    wire y_lo = (ys < -$signed({{(XW+2-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    reg signed [DW-1:0] y_r = 0;
    reg [4:0] jy = 0;
    reg sy = 1'b0;
    // flags of the stages, gathered at the end (each is a sticky saturation in the engine's status)
    wire srL, s0L, s1L, s2L, s3L, s4L;
    delay_line #(.W(1), .N(L_PSI - L_RHS)) d_f0 (.clk(clk), .d(sr), .q(srL));
    wire signed [XW-1:0] d5 = de[5];
    wire b_hi = (d5 > $signed({{(XW-DW+1){1'b0}}, {(DW-1){1'b1}}}));
    wire b_lo = (d5 < -$signed({{(XW-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    always @(posedge clk) begin
        if (bwd)
            y_r <= b_hi ? {1'b0, {(DW-1){1'b1}}} : b_lo ? {1'b1, {(DW-1){1'b0}}} : d5[DW-1:0];
        else
            y_r <= y_hi ? {1'b0, {(DW-1){1'b1}}} : y_lo ? {1'b1, {(DW-1){1'b0}}} : ys[DW-1:0];
        jy  <= jd[5];
        sy  <= (bwd ? (b_hi | b_lo) : (y_hi | y_lo)) | srL | sl[1] | sl[2] | sl[3] | sl[4] | sl[5] | sn;
    end
    wire vL;
    delay_line #(.W(1), .N(LAT)) d_v (.clk(clk), .d(in_valid), .q(vL));
    assign out_valid = vL;
    assign out_j = jy;
    assign y = y_r;
    assign sat = sy & vL;
endmodule
`default_nettype wire
