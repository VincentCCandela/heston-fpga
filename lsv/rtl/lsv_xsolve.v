// The LSV engine's implicit x solve, (I - th dt A1^T)^-1 r, in flux form: z = r + phi_(i-1/2) - phi_(i+1/2),
// the interface fluxes phi from their row-dominant system (lsv/model/lsv_fixed.py Datapath.factors, xsolve_T).
//
// lsv_xelim  pass A / C, rows descending.  Per interface m (rows m and m+1; m = 255 is an empty one):
//              a_m = (lam r)_m (x) s_j,  b_m = (lam l)_(m+1) (x) s_j                              LF
//              den = 2^PF + fix(a_m) + b_m (x) (1 - cq_(m+1)),  P = 1 / den,  cq_m = fix(a_m P),  BP = b_m P
//              rhs = rnd(a_m (x) r_m - b_m (x) r_(m+1), 2)
//              f'_m = rnd(P (x) rhs + BP (x) f'_(m+1), 2)
//            f'_m and cq_m come out LAT = 40 clocks after r_(m, j) went in.  The factor recurrence closes
//            through the divider in 29 clocks; the same line of the next row comes 32 clocks later.
// lsv_xsub   pass B / D, rows ascending: phi_m = f'_m + rnd(cq_m phi_(m-1), RF), z_m = r_m + phi_(m-1) - phi_m;
//            z comes out LAT = 6 clocks after (f'_m, cq_m, r_m) went in.
`default_nettype none
module lsv_xelim #(
    parameter DW = 42,          // r
    parameter XW = 46,          // rhs, f'
    parameter PW = 50,
    parameter PF = 26,
    parameter RF = 26
) (
    input  wire                 clk,
    input  wire                 bwd,             // the node system (the backward march): the datum is the right-hand
                                                 // side; a and b are the row's own lam l and lam r (the engine's)
    input  wire                 in_valid,
    input  wire                 in_top,          // interface 255: no row above
    input  wire signed [DW-1:0] r,
    input  wire [36:0]          lr,              // (lam r) of the sample's row
    input  wire [36:0]          ll_up,           // (lam l) of the row above (anything in the top row)
    input  wire [36:0]          s,               // the column's th dt v_j
    output wire                 out_valid,
    output wire signed [XW-1:0] fo,              // f'
    output wire [RF+1:0]        cqo,             // cq, RF fraction bits (0 <= cq < 1)
    output wire                 sat
);
    localparam LAT = 40;
    // ---- t + 6: the coefficients -------------------------------------------------------------------------
    wire [36:0] llu = in_top ? {27'sd0, 10'h200} : ll_up;          // b of the empty top interface is zero
    wire signed [26:0] am, bm;
    wire signed [9:0]  ae, be;
    wire ao, bo;
    lf_mul u_a (.clk(clk), .am(lr[36:10]), .ae(lr[9:0]), .bm(s[36:10]), .be(s[9:0]), .mo(am), .eo(ae), .ovf(ao));
    lf_mul u_b (.clk(clk), .am(llu[36:10]), .ae(llu[9:0]), .bm(s[36:10]), .be(s[9:0]), .mo(bm), .eo(be), .ovf(bo));
    // ---- t + 12: the right-hand side ------------------------------------------------------------------------
    wire signed [DW-1:0] r_up;                        // r of the row above came 32 clocks earlier
    delay_line #(.W(DW), .N(32)) d_ru (.clk(clk), .d(r), .q(r_up));
    wire signed [DW-1:0] r6, ru6;
    delay_line #(.W(2 * DW), .N(6)) d_r6 (.clk(clk), .d({r, in_top ? {DW{1'b0}} : r_up}), .q({r6, ru6}));
    wire signed [62:0] t1, t2;
    wire s1, s2;
    lf_prod #(.DW(DW)) u_t1 (.clk(clk), .cm(am), .ce(ae), .d(r6), .sb(-10'sd2), .y(t1), .sat(s1));
    lf_prod #(.DW(DW)) u_t2 (.clk(clk), .cm(bm), .ce(be), .d(ru6), .sb(-10'sd2), .y(t2), .sat(s2));
    wire signed [64:0] dr = ($signed({t1[62], t1[62], t1}) - $signed({t2[62], t2[62], t2}) + 65'sd2) >>> 2;
    wire r_hi = (dr > $signed({{(65-XW){1'b0}}, {(XW-1){1'b1}}}));
    wire r_lo = (dr < -$signed({{(65-XW){1'b0}}, 1'b1, {(XW-1){1'b0}}}));
    wire signed [DW-1:0] r11;
    delay_line #(.W(DW), .N(5)) d_r11 (.clk(clk), .d(r6), .q(r11));
    reg signed [XW-1:0] rhs12 = 0;
    reg rsat12 = 1'b0;
    always @(posedge clk) begin
        rhs12  <= bwd ? {{(XW-DW){r11[DW-1]}}, r11}
                      : (r_hi ? {1'b0, {(XW-1){1'b1}}} : r_lo ? {1'b1, {(XW-1){1'b0}}} : dr[XW-1:0]);
        rsat12 <= ~bwd & (r_hi | r_lo | s1 | s2);
    end
    // ---- the factor recurrence ---------------------------------------------------------------------------
    // t + 8: fix(a) to PF fraction bits; t + 11: b (1 - cq_(m+1)); cq_(m+1) was made at t - 32 + 35 = t + 3
    wire signed [PW-1:0] af;
    wire afs;
    lf_to_fix #(.W(PW)) u_af (.clk(clk), .am(am), .ae(ae), .F(PF[9:0]), .y(af), .sat(afs));
    wire signed [RF+1:0] cq;                          // made at t + 35 (below)
    wire signed [RF+1:0] cq_fb;                       // ... used by the row below at its t + 6 = t + 38
    delay_line #(.W(RF + 2), .N(3)) d_cq (.clk(clk), .d(cq), .q(cq_fb));
    wire top_b;                                       // the top interface has no cq above: use 0
    delay_line #(.W(1), .N(6)) d_tb (.clk(clk), .d(in_top), .q(top_b));
    wire signed [RF+1:0] omc = top_b ? $signed({2'b01, {RF{1'b0}}}) : ($signed({2'b01, {RF{1'b0}}}) - cq_fb);
    wire signed [62:0] bc;
    wire bcs;
    lf_prod #(.DW(RF + 2)) u_bc (.clk(clk), .cm(bm), .ce(be), .d(omc), .sb(10'sd0), .y(bc), .sat(bcs));
    wire signed [PW-1:0] af11;
    delay_line #(.W(PW), .N(3)) d_af (.clk(clk), .d(af), .q(af11));
    wire afs11;
    delay_line #(.W(1), .N(3)) d_afs (.clk(clk), .d(afs), .q(afs11));
    // t + 12: den = 2^PF + fix(a) + b (1 - cq), saturated to PW bits
    wire signed [64:0] dsum = ($signed(65'sd1) <<< PF) + $signed({{(65-PW){af11[PW-1]}}, af11}) +
                              $signed({bc[62], bc[62], bc});
    wire d_hi = (dsum > $signed({{(65-PW){1'b0}}, {(PW-1){1'b1}}}));
    wire d_lo = (dsum < -$signed({{(65-PW){1'b0}}, 1'b1, {(PW-1){1'b0}}}));
    reg signed [PW-1:0] den = 0;
    reg dsat = 1'b0;
    always @(posedge clk) begin
        den  <= d_hi ? {1'b0, {(PW-1){1'b1}}} : d_lo ? {1'b1, {(PW-1){1'b0}}} : dsum[PW-1:0];
        dsat <= d_hi | d_lo | afs11 | bcs;
    end
    // t + 15: LF of den;  t + 27: P = 1 / den
    wire signed [26:0] dm, pm;
    wire signed [9:0]  de, pe;
    wire dno, dz;
    lf_norm #(.XW(PW), .EW(12)) u_dn (.clk(clk), .x(den), .e(-12'sd26), .mo(dm), .eo(de), .ovf(dno));
    lf_div #(.K(4)) u_p (.clk(clk), .am(27'sd33554432), .ae(-10'sd25), .bm(dm), .be(de), .mo(pm), .eo(pe), .dz(dz));
    // t + 33: a P and b P;  t + 35: cq = fix(a P)
    wire [73:0] abd;
    delay_line #(.W(74), .N(21)) d_abd (.clk(clk), .d({am, ae, bm, be}), .q(abd));
    wire signed [26:0] apm, bpm;
    wire signed [9:0]  ape, bpe;
    wire apo, bpo;
    lf_mul u_ap (.clk(clk), .am(abd[73:47]), .ae(abd[46:37]), .bm(pm), .be(pe), .mo(apm), .eo(ape), .ovf(apo));
    lf_mul u_bp (.clk(clk), .am(abd[36:10]), .ae(abd[9:0]), .bm(pm), .be(pe), .mo(bpm), .eo(bpe), .ovf(bpo));
    wire cqs;
    lf_to_fix #(.W(RF + 2)) u_cq (.clk(clk), .am(apm), .ae(ape), .F(RF[9:0]), .y(cq), .sat(cqs));
    // ---- the data recurrence: f'_m = rnd(P (x) rhs + BP (x) f'_(m+1), 2) --------------------------------
    // u1 from P (t + 27) and rhs (t + 12, delayed 15): t + 32;  u2 from BP (t + 33) and f'_(m+1): t + 38
    wire signed [XW-1:0] rhs27;
    delay_line #(.W(XW), .N(15)) d_rhs (.clk(clk), .d(rhs12), .q(rhs27));
    wire signed [62:0] u1, u2;
    wire su1, su2;
    lf_prod #(.DW(XW)) u_u1 (.clk(clk), .cm(pm), .ce(pe), .d(rhs27), .sb(-10'sd2), .y(u1), .sat(su1));
    wire signed [XW-1:0] f_fb;                        // f'_(m+1): made at t - 32 + 39 = t + 7, used at t + 33
    reg  signed [XW-1:0] f39 = 0;
    delay_line #(.W(XW), .N(26)) d_ff (.clk(clk), .d(f39), .q(f_fb));
    wire top_f;
    delay_line #(.W(1), .N(33)) d_tf (.clk(clk), .d(in_top), .q(top_f));
    wire signed [XW-1:0] fup = top_f ? {XW{1'b0}} : f_fb;
    lf_prod #(.DW(XW)) u_u2 (.clk(clk), .cm(bpm), .ce(bpe), .d(fup), .sb(-10'sd2), .y(u2), .sat(su2));
    wire signed [62:0] u1d;
    delay_line #(.W(63), .N(6)) d_u1 (.clk(clk), .d(u1), .q(u1d));
    wire su1d;
    delay_line #(.W(1), .N(6)) d_su1 (.clk(clk), .d(su1), .q(su1d));
    wire signed [64:0] fs = ($signed({u1d[62], u1d[62], u1d}) + $signed({u2[62], u2[62], u2}) + 65'sd2) >>> 2;
    wire f_hi = (fs > $signed({{(65-XW){1'b0}}, {(XW-1){1'b1}}}));
    wire f_lo = (fs < -$signed({{(65-XW){1'b0}}, 1'b1, {(XW-1){1'b0}}}));
    reg fsat39 = 1'b0;
    always @(posedge clk) begin
        f39    <= f_hi ? {1'b0, {(XW-1){1'b1}}} : f_lo ? {1'b1, {(XW-1){1'b0}}} : fs[XW-1:0];
        fsat39 <= f_hi | f_lo | su1d | su2;
    end
    // ---- out: f'_m at t + 39 (registered: t + 40), cq_m at t + 35 (delayed 5) ------------------------------
    wire signed [RF+1:0] cq40;
    delay_line #(.W(RF + 2), .N(5)) d_cqo (.clk(clk), .d(cq), .q(cq40));
    wire v40;
    delay_line #(.W(1), .N(40)) d_v (.clk(clk), .d(in_valid), .q(v40));
    // saturation flags gathered along the way (each aligned to t + 39)
    wire rsat39, dsat39;
    delay_line #(.W(1), .N(27)) d_rs (.clk(clk), .d(rsat12), .q(rsat39));
    delay_line #(.W(1), .N(27)) d_ds (.clk(clk), .d(dsat), .q(dsat39));
    reg sat_r = 1'b0;
    reg signed [XW-1:0] fo_r = 0;
    always @(posedge clk) begin
        fo_r  <= f39;
        sat_r <= fsat39 | rsat39 | dsat39;
    end
    assign out_valid = v40;
    assign fo = fo_r;
    assign cqo = cq40;
    assign sat = sat_r & v40;
endmodule

module lsv_xsub #(
    parameter DW = 42,
    parameter XW = 46,
    parameter RF = 26
) (
    input  wire                 clk,
    input  wire                 bwd,             // the node system: z = phi (no flux difference)
    input  wire                 in_valid,
    input  wire                 in_bottom,       // row 0: no interface below
    input  wire signed [XW-1:0] f,               // f'_m
    input  wire [RF+1:0]        cq,              // cq_m
    input  wire signed [DW-1:0] r,               // r_m
    output wire                 out_valid,
    output wire signed [DW-1:0] z,
    output wire                 sat
);
    // phi_(m-1) of the same line: made at t - 32 + 5, used at t (the product starts with the sample)
    reg  signed [XW-1:0] phi5 = 0;
    wire signed [XW-1:0] phi_fb;
    delay_line #(.W(XW), .N(27)) d_pf (.clk(clk), .d(phi5), .q(phi_fb));
    wire signed [XW-1:0] phi_dn = in_bottom ? {XW{1'b0}} : phi_fb;
    wire signed [XW+RF+1:0] pr;
    mul_pipe #(.AW(RF + 2), .BW(XW)) u_m (.clk(clk), .a(cq), .b(phi_dn), .p(pr));
    // t + 3: round by RF; t + 4: add f'
    reg signed [XW+2:0] cqp4 = 0;
    always @(posedge clk) cqp4 <= ($signed({pr[XW+RF+1], pr}) + ($signed({{(XW+RF+2){1'b0}}, 1'b1}) <<< (RF - 1))) >>> RF;
    wire signed [XW-1:0] f4;
    delay_line #(.W(XW), .N(4)) d_f4 (.clk(clk), .d(f), .q(f4));
    wire signed [XW+3:0] ps = $signed({{4{f4[XW-1]}}, f4}) + $signed({cqp4[XW+2], cqp4});
    wire p_hi = (ps > $signed({4'd0, {(XW-1){1'b1}}}));
    wire p_lo = (ps < -$signed({4'd0, 1'b1, {(XW-1){1'b0}}}));
    reg psat5 = 1'b0;
    always @(posedge clk) begin
        phi5  <= p_hi ? {1'b0, {(XW-1){1'b1}}} : p_lo ? {1'b1, {(XW-1){1'b0}}} : ps[XW-1:0];
        psat5 <= p_hi | p_lo;
    end
    // t + 5: z = r + phi_(m-1) - phi_m  (phi_(m-1): the feedback, 5 clocks later)
    wire signed [DW-1:0] r5;
    delay_line #(.W(DW), .N(5)) d_r5 (.clk(clk), .d(r), .q(r5));
    wire signed [XW-1:0] pdn5;
    delay_line #(.W(XW), .N(5)) d_pd (.clk(clk), .d(phi_dn), .q(pdn5));
    wire signed [XW+2:0] zs = $signed({{(XW+3-DW){r5[DW-1]}}, r5}) + $signed({{3{pdn5[XW-1]}}, pdn5}) -
                              $signed({{3{phi5[XW-1]}}, phi5});
    wire z_hi = (zs > $signed({{(XW+3-DW){1'b0}}, {(DW-1){1'b1}}}));
    wire z_lo = (zs < -$signed({{(XW+3-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    reg signed [DW-1:0] z6 = 0;
    reg zsat6 = 1'b0;
    wire b_hi = (phi5 > $signed({{(XW-DW+1){1'b0}}, {(DW-1){1'b1}}}));
    wire b_lo = (phi5 < -$signed({{(XW-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    always @(posedge clk) begin
        if (bwd) begin
            z6    <= b_hi ? {1'b0, {(DW-1){1'b1}}} : b_lo ? {1'b1, {(DW-1){1'b0}}} : phi5[DW-1:0];
            zsat6 <= b_hi | b_lo | psat5;
        end else begin
            z6    <= z_hi ? {1'b0, {(DW-1){1'b1}}} : z_lo ? {1'b1, {(DW-1){1'b0}}} : zs[DW-1:0];
            zsat6 <= z_hi | z_lo | psat5;
        end
    end
    wire v6;
    delay_line #(.W(1), .N(6)) d_v (.clk(clk), .d(in_valid), .q(v6));
    assign out_valid = v6;
    assign z = z6;
    assign sat = zsat6;
endmodule
`default_nettype wire
