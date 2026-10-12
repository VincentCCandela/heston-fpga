// One path lane of the rough Bergomi engine: M = 2^LNM paths in flight, one
// path-step per clock, every path's state in a RAM of M words.  Bit-exact
// reference: rbergomi/model/rb_fixed.py (RbEngine.run, one step).
//
// The sequencer issues the M slots of a step back to back, then the next
// step; a slot comes round again M clocks later, after its state has been
// written back (LANE_LAT = 10 clocks, so M >= 16).  Per path-step, log2 units:
//
//   c0  three taus88 words -> table addresses; state read
//   c1  state (or zero on the first step of a batch); L = B + Yh, clamped; table reads
//   c2  xi1, xi2, xi3 (odd slots with antithetic pairs: the previous slot's, negated) and
//       xi1^2 - 1; 2^x addresses of e = 2^(L/2) and q = 2^(L - CQ_s); all multiplies start:
//         g = r1 xi1 + r3 xi3 + m (xi1^2 - 1),  c1 xi1, c2 xi2,  d_l G_l,  a_l xi1
//   c3  q in X units (shifted mantissa)
//   c5  products: g, near field, H_l = d_l G_l, injections
//   c6  e * g starts; G_l <- H_l + a_l xi1; first half of Yh = c1 xi1 + c2 xi2 + sum H_l
//   c7  Yh
//   c9  X <- X + e g - q; the path statistics' RAM read (slot m)
//   c10 state written; path statistics: a window starts (Mx, Mn, Xw <- X before the step, S <- 0)
//       or carries on; Mx <- max(Mx, X), Mn <- min(Mn, X), D = X - Xw; 2^D address
//   c11 f = 2^D (the Asian fixing), S <- S + f; Mx - Xw, Mn - Xw
//   c12 path statistics written; the segment's key (D, Mx - Xw, Mn - Xw or 2^-ms S) and its
//       knock-out (Mx - Xw >= bu, Mn - Xw <= bd)
//   c13 on the last step of a segment {knocked, key} goes to the expiry buffer
//
// The segment's coefficients (c1, c2, mb, cqs, d, a) must hold still while
// its path-steps pass c2: the sequencer changes them two clocks after the
// last issue of a segment and issues again one clock later.  Its path words
// (pw_*) arrive delayed by the engine, with every path-step at c12.
//
// Path statistics are in their own RAM (read at c9, written at c12, so a
// slot's next read comes M - 3 > 12 clocks after its write), next to the
// state RAM (read at c0, written at c10).  rbergomi/docs/design.md 3.8.
`include "rb_defs.vh"
`default_nettype none
module rb_lane #(
    parameter NF   = 8,
    parameter LNM  = 5,
    parameter LANE = 0
) (
    input  wire                         clk,
    // random numbers
    input  wire                         seed_load,
    input  wire [31:0]                  seed,
    // issue (all lanes in lockstep)
    input  wire                         iss_v,
    input  wire [LNM-1:0]               iss_m,
    input  wire                         iss_first,      // first step of a batch: start from zero
    input  wire                         iss_last,       // last step of a segment: the key to the expiry buffer
    input  wire                         iss_odd,        // antithetic odd slot: no draw, previous xi negated
    input  wire                         iss_win,        // first step of a segment that starts a new window
    input  wire signed [`RB_BW-1:0]     b1,             // B of the step, valid at c1
    // coefficients
    input  wire signed [`RB_RW-1:0]     r1,
    input  wire signed [`RB_RW-1:0]     r3,
    input  wire signed [`RB_CW-1:0]     c1,
    input  wire signed [`RB_CW-1:0]     c2,
    input  wire signed [`RB_MBW-1:0]    mb,
    input  wire signed [`RB_CQSW-1:0]   cqs,
    input  wire [NF*`RB_CW-1:0]         d_flat,
    input  wire [NF*`RB_CW-1:0]         a_flat,
    // path words of the segment, valid at c12
    input  wire [1:0]                   pw_key,         // 0 D, 1 Mx - Xw, 2 Mn - Xw, 3 2^-ms S
    input  wire                         pw_up,
    input  wire                         pw_dn,
    input  wire [3:0]                   pw_ms,
    input  wire signed [31:0]           pw_bu,          // Q6.26, relative to the window's start
    input  wire signed [31:0]           pw_bd,
    // expiry buffer, read by the histogram unit: {knocked, key}
    input  wire [LNM-1:0]               buf_raddr,
    output wire [`RB_XW:0]              buf_rdata,
    // saturation (pulses)
    output reg                          sat_y,
    output reg                          sat_x,
    output reg                          sat_p           // an emitted key saturated
);
    localparam XW  = `RB_XW;
    localparam YW  = `RB_YW;
    localparam GW  = `RB_GW;
    localparam CW  = `RB_CW;
    localparam LW  = `RB_LW;
    localparam TM  = `RB_TM;
    localparam PB  = `RB_PB;
    localparam YF  = `RB_YF;
    localparam SW  = XW + YW + NF * GW;             // state word {G[NF-1..0], Yh, X}
    localparam NT  = NF + 2;                        // terms of Yh
    localparam NGRP = (NT + 3) / 4;                 // partial sums of four
    localparam SSW = `RB_SSW;
    localparam PSW = 3 * XW + SSW + 1;              // path statistics {St, S, Xw, Mn, Mx}

    // ------------------------------------------------------------------
    // c0: random numbers, table addresses, state read
    // ------------------------------------------------------------------
    localparam [31:0] K1 = 32'h9E3779B9, K2 = 32'h85EBCA6B, K3 = 32'hC2B2AE35;
    wire [31:0] u [0:2];
    wire [`RB_GAW-1:0] ga [0:2];
    wire        gs [0:2];
    wire        adv = iss_v & ~iss_odd;
    genvar gi;
    generate
        for (gi = 0; gi < 3; gi = gi + 1) begin : rng
            localparam [31:0] KK = 3 * LANE + gi + 1;
            rb_taus88 u_t (
                .clk(clk), .load(seed_load),
                .seed1((seed ^ (K1 * KK)) | 32'h00000100), .seed2((seed ^ (K2 * KK)) | 32'h00001000),
                .seed3((seed ^ (K3 * KK)) | 32'h00010000),
                .advance(adv), .next_out(u[gi]));
            rb_gauss_addr u_a (.u(u[gi]), .addr(ga[gi]), .sign(gs[gi]));
        end
    endgenerate

    reg              v1 = 1'b0, first1 = 1'b0, last1 = 1'b0, odd1 = 1'b0, win1 = 1'b0;
    reg  [LNM-1:0]   m1 = 0;
    reg  [`RB_GAW-1:0] ga0_1 = 0, ga1_1 = 0, ga2_1 = 0;
    reg              gs0_1 = 1'b0, gs1_1 = 1'b0, gs2_1 = 1'b0;
    always @(posedge clk) begin
        v1 <= iss_v; m1 <= iss_m; first1 <= iss_first; last1 <= iss_last; odd1 <= iss_odd; win1 <= iss_win;
        ga0_1 <= ga[0]; ga1_1 <= ga[1]; ga2_1 <= ga[2];
        gs0_1 <= gs[0]; gs1_1 <= gs[1]; gs2_1 <= gs[2];
    end

    wire          wr_v;
    wire [LNM-1:0] wr_m;
    wire [SW-1:0] wr_data;
    wire [SW-1:0] st_q;
    ram_sdp #(.DW(SW), .AW(LNM)) u_state (
        .clk(clk), .we(wr_v), .waddr(wr_m), .wdata(wr_data), .raddr(iss_m), .rdata(st_q));

    // ------------------------------------------------------------------
    // c1: state, L = B + Yh, table reads
    // ------------------------------------------------------------------
    wire [14:0] mag0, mag1, mag2, mag_unused;
    wire signed [`RB_SQW-1:0] sqv;
    rb_icdf_rom u_t12 (.clk(clk), .addr_a(ga0_1), .addr_b(ga1_1), .q_a(mag0), .q_b(mag1));
    rb_icdf_rom u_t3  (.clk(clk), .addr_a(ga2_1), .addr_b(ga2_1), .q_a(mag2), .q_b(mag_unused));
    rb_sq_rom   u_sq  (.clk(clk), .addr(ga0_1), .q(sqv));

    wire signed [XW-1:0] st_x = st_q[XW-1:0];
    wire signed [YW-1:0] st_y = st_q[XW+YW-1:XW];
    wire signed [LW:0]   lsum = $signed(b1) + (first1 ? $signed({YW{1'b0}}) : st_y);
    wire                 l_hi = (lsum > `RB_L_MAX);
    wire                 l_lo = (lsum < `RB_L_MIN);
    wire signed [LW-1:0] lc   = l_hi ? `RB_L_MAX : l_lo ? `RB_L_MIN : lsum[LW-1:0];

    reg  signed [LW-1:0] L2 = 0;
    reg  signed [XW-1:0] X2 = 0;
    reg  [NF*GW-1:0]     G2 = 0;
    reg                  v2 = 1'b0, last2 = 1'b0, odd2 = 1'b0, lhi2 = 1'b0, wf2 = 1'b0;
    reg  [LNM-1:0]       m2 = 0;
    reg                  gs0_2 = 1'b0, gs1_2 = 1'b0, gs2_2 = 1'b0;
    always @(posedge clk) begin
        L2    <= lc;
        lhi2  <= v1 & l_hi;
        X2    <= first1 ? {XW{1'b0}} : st_x;
        G2    <= first1 ? {(NF*GW){1'b0}} : st_q[SW-1:XW+YW];
        wf2   <= first1 | win1;                     // a window starts at this step (the batch's first step too)
        v2    <= v1; m2 <= m1; last2 <= last1; odd2 <= odd1;
        gs0_2 <= gs0_1; gs1_2 <= gs1_1; gs2_2 <= gs2_1;
    end

    // ------------------------------------------------------------------
    // c2: Gaussians, 2^x addresses, multiplies
    // ------------------------------------------------------------------
    wire signed [15:0] xr0 = gs0_2 ? -$signed({1'b0, mag0}) : $signed({1'b0, mag0});
    wire signed [15:0] xr1 = gs1_2 ? -$signed({1'b0, mag1}) : $signed({1'b0, mag1});
    wire signed [15:0] xr2 = gs2_2 ? -$signed({1'b0, mag2}) : $signed({1'b0, mag2});
    reg  signed [15:0] xp0 = 0, xp1 = 0, xp2 = 0;
    reg  signed [`RB_SQW-1:0] sqp = 0;
    wire signed [15:0] xi1 = odd2 ? -xp0 : xr0;
    wire signed [15:0] xi2 = odd2 ? -xp1 : xr1;
    wire signed [15:0] xi3 = odd2 ? -xp2 : xr2;
    wire signed [`RB_SQW-1:0] sq = odd2 ? sqp : sqv;
    always @(posedge clk) begin
        xp0 <= xi1; xp1 <= xi2; xp2 <= xi3; sqp <= sq;
    end

    wire signed [LW:0]   xq    = L2 - cqs;                       // q = 2^(L - CQ_s)
    wire [PB-1:0]        idx_e = L2[YF:YF+1-PB];                 // e = 2^(L/2): L has YF+1 fraction bits
    wire [PB-1:0]        idx_q = xq[YF-1:YF-PB];
    wire [TM:0]          me3, mq3;
    rb_pow2_rom u_pow2 (.clk(clk), .addr_a(idx_e), .addr_b(idx_q), .q_a(me3), .q_b(mq3));
    reg  signed [LW-YF-2:0] ne3 = 0;                             // floor(L / 2)
    reg  signed [LW-YF:0]   nq3 = 0;                             // floor(L - CQ_s)
    always @(posedge clk) begin
        ne3 <= L2[LW-1:YF+1];
        nq3 <= xq[LW:YF];
    end

    wire signed [`RB_RW+15:0]       pg1, pg3;
    wire signed [`RB_MBW+`RB_SQW-1:0] pgm;
    wire signed [CW+15:0]           pn1, pn2;
    mul_pipe #(.AW(`RB_RW),  .BW(16))       u_m_g1 (.clk(clk), .a(r1), .b(xi1), .p(pg1));
    mul_pipe #(.AW(`RB_RW),  .BW(16))       u_m_g3 (.clk(clk), .a(r3), .b(xi3), .p(pg3));
    mul_pipe #(.AW(`RB_MBW), .BW(`RB_SQW))  u_m_gm (.clk(clk), .a(mb), .b(sq),  .p(pgm));
    mul_pipe #(.AW(CW),      .BW(16))       u_m_n1 (.clk(clk), .a(c1), .b(xi1), .p(pn1));
    mul_pipe #(.AW(CW),      .BW(16))       u_m_n2 (.clk(clk), .a(c2), .b(xi2), .p(pn2));
    wire signed [2*GW-1:0] ph [0:NF-1];
    wire signed [CW+15:0]  pa [0:NF-1];
    generate
        for (gi = 0; gi < NF; gi = gi + 1) begin : fac
            mul_pipe #(.AW(CW), .BW(GW)) u_m_h (.clk(clk), .a($signed(d_flat[gi*CW +: CW])),
                                                .b($signed(G2[gi*GW +: GW])), .p(ph[gi]));
            mul_pipe #(.AW(CW), .BW(16)) u_m_a (.clk(clk), .a($signed(a_flat[gi*CW +: CW])), .b(xi1), .p(pa[gi]));
        end
    endgenerate

    // ------------------------------------------------------------------
    // c3: q in X units: mq 2^(nq + XF - TM), shifted left (at most QS_MAX) or right with rounding
    // ------------------------------------------------------------------
    wire signed [LW-YF+1:0] qs  = nq3 + (`RB_XF - TM);
    wire signed [LW-YF+1:0] nqs = -qs;
    wire [5:0]              qsl = (qs > `RB_QS_MAX) ? `RB_QS_MAX : qs[5:0];
    wire [5:0]              qsr = (nqs > 31) ? 6'd31 : nqs[5:0];
    wire [TM+`RB_QS_MAX:0]  q_l = {{`RB_QS_MAX{1'b0}}, mq3} << qsl;
    wire [TM+32:0]          q_rr = ({{32{1'b0}}, mq3} + ({{(TM+32){1'b0}}, 1'b1} << (qsr - 1'b1))) >> qsr;
    reg  signed [TM+`RB_QS_MAX+1:0] qx4 = 0;
    reg  [TM:0]               me4 = 0;
    reg  signed [LW-YF-2:0]   ne4 = 0;
    always @(posedge clk) begin
        qx4 <= (qs >= 0) ? $signed({1'b0, q_l}) : $signed({1'b0, q_rr[TM+`RB_QS_MAX:0]});
        me4 <= me3;
        ne4 <= ne3;
    end

    // ------------------------------------------------------------------
    // c5: products -> g, near field, H_l, injections
    // ------------------------------------------------------------------
    localparam signed [63:0] GMAX  = (64'sd1 <<< (GW - 1)) - 1,         GMIN  = -(64'sd1 <<< (GW - 1));
    localparam signed [63:0] YMAX  = (64'sd1 <<< (YW - 1)) - 1,         YMIN  = -(64'sd1 <<< (YW - 1));
    localparam signed [63:0] XMAX  = (64'sd1 <<< (XW - 1)) - 1,         XMIN  = -(64'sd1 <<< (XW - 1));
    localparam signed [63:0] GGMAX = (64'sd1 <<< (`RB_GGW - 1)) - 1,    GGMIN = -(64'sd1 <<< (`RB_GGW - 1));
    localparam GSH = `RB_RF + `RB_GZF - `RB_GGF;                     // 9
    localparam NSH = `RB_CF + `RB_GZF - YF;                          // 14
    // g: r1 xi1, r3 xi3 have RF+GZF = 28 fraction bits, m (xi1^2 - 1) has MBF+SQF = 27
    wire signed [`RB_RW+17:0] gsum = pg1 + pg3 + ($signed(pgm) <<< (`RB_RF + `RB_GZF - `RB_MBF - `RB_SQF));
    wire signed [`RB_RW+17:0] gr   = (gsum + (64'sd1 <<< (GSH - 1))) >>> GSH;
    wire                      g_ovf = (gr > GGMAX) | (gr < GGMIN);
    wire signed [`RB_GGW-1:0] gsat = (gr > GGMAX) ? {1'b0, {(`RB_GGW-1){1'b1}}}
                                   : (gr < GGMIN) ? {1'b1, {(`RB_GGW-1){1'b0}}} : gr[`RB_GGW-1:0];
    wire signed [CW+15:0] n1r = (pn1 + (64'sd1 <<< (NSH - 1))) >>> NSH;     // |c xi| < 2^27: fits YW
    wire signed [CW+15:0] n2r = (pn2 + (64'sd1 <<< (NSH - 1))) >>> NSH;
    wire [NF*GW-1:0] h5;
    wire [NF*YW-1:0] inj5;
    wire [NF-1:0]    hov5;
    generate
        for (gi = 0; gi < NF; gi = gi + 1) begin : c5f
            wire signed [2*GW-1:0] hr = (ph[gi] + (64'sd1 <<< (`RB_DF - 1))) >>> `RB_DF;
            wire signed [CW+15:0]  ar = (pa[gi] + (64'sd1 <<< (NSH - 1))) >>> NSH;
            assign hov5[gi] = (hr > GMAX) | (hr < GMIN);
            assign h5[gi*GW +: GW] = (hr > GMAX) ? {1'b0, {(GW-1){1'b1}}}
                                   : (hr < GMIN) ? {1'b1, {(GW-1){1'b0}}} : hr[GW-1:0];
            assign inj5[gi*YW +: YW] = ar[YW-1:0];                     // |a xi| < 2^27: fits YW
        end
    endgenerate
    reg  signed [`RB_GGW-1:0] g6 = 0;
    reg  signed [YW-1:0]      n1_6 = 0, n2_6 = 0;
    reg  [NF*GW-1:0]          h6 = 0;
    reg  [NF*YW-1:0]          inj6 = 0;
    reg                       gov6 = 1'b0, hov6 = 1'b0;
    always @(posedge clk) begin
        g6   <= gsat;
        gov6 <= g_ovf;
        n1_6 <= n1r[YW-1:0];
        n2_6 <= n2r[YW-1:0];
        h6   <= h5;
        hov6 <= |hov5;
        inj6 <= inj5;
    end

    // ------------------------------------------------------------------
    // c6: e * g, history, first half of Yh
    // ------------------------------------------------------------------
    wire [TM:0]              me6;
    wire signed [LW-YF-2:0]  ne6;
    delay_line #(.W(TM+1),    .N(2)) u_dme (.clk(clk), .d(me4), .q(me6));
    delay_line #(.W(LW-YF-1), .N(2)) u_dne (.clk(clk), .d(ne4), .q(ne6));
    wire signed [TM+1+`RB_GGW:0] peg;
    mul_pipe #(.AW(TM+2), .BW(`RB_GGW)) u_m_eg (.clk(clk), .a($signed({1'b0, me6})), .b(g6), .p(peg));

    wire [NF*GW-1:0] g7n;
    wire [NF-1:0]    gnov6;
    generate
        for (gi = 0; gi < NF; gi = gi + 1) begin : c6f
            wire signed [YW+1:0] gn = $signed(h6[gi*GW +: GW]) + $signed(inj6[gi*YW +: YW]);
            assign gnov6[gi] = (gn > GMAX) | (gn < GMIN);
            assign g7n[gi*GW +: GW] = (gn > GMAX) ? {1'b0, {(GW-1){1'b1}}}
                                    : (gn < GMIN) ? {1'b1, {(GW-1){1'b0}}} : gn[GW-1:0];
        end
    endgenerate
    // terms of Yh: n1, n2, H_0 .. H_{NF-1}, in groups of four
    wire signed [YW+2:0] tm [0:4*NGRP-1];
    assign tm[0] = n1_6;
    assign tm[1] = n2_6;
    generate
        for (gi = 2; gi < 4 * NGRP; gi = gi + 1) begin : terms
            if (gi < NT) begin : g_h
                assign tm[gi] = $signed(h6[(gi-2)*GW +: GW]);
            end else begin : g_z
                assign tm[gi] = 0;
            end
        end
    endgenerate
    reg  [NF*GW-1:0]     G7 = 0;
    reg                  gnov7 = 1'b0;
    reg  signed [YW+2:0] ps7 [0:NGRP-1];
    always @(posedge clk) begin
        G7    <= g7n;
        gnov7 <= |gnov6;
    end
    generate
        for (gi = 0; gi < NGRP; gi = gi + 1) begin : grp
            always @(posedge clk) ps7[gi] <= tm[4*gi] + tm[4*gi+1] + tm[4*gi+2] + tm[4*gi+3];
        end
    endgenerate

    // ------------------------------------------------------------------
    // c7: Yh
    // ------------------------------------------------------------------
    reg  signed [YW+6:0] ysum;
    integer k;
    always @(*) begin
        ysum = 0;
        for (k = 0; k < NGRP; k = k + 1) ysum = ysum + ps7[k];
    end
    reg  signed [YW-1:0] Y8 = 0;
    reg                  yov8 = 1'b0;
    always @(posedge clk) begin
        yov8 <= (ysum > YMAX) | (ysum < YMIN);
        Y8   <= (ysum > YMAX) ? {1'b0, {(YW-1){1'b1}}}
              : (ysum < YMIN) ? {1'b1, {(YW-1){1'b0}}} : ysum[YW-1:0];
    end

    // ------------------------------------------------------------------
    // c9: X <- X + e g - q
    // ------------------------------------------------------------------
    wire signed [XW-1:0]              X9;
    wire signed [TM+`RB_QS_MAX+1:0]   qx9;
    wire signed [LW-YF-2:0]           ne9;
    delay_line #(.W(XW),              .N(7)) u_dx  (.clk(clk), .d(X2),  .q(X9));
    delay_line #(.W(TM+`RB_QS_MAX+2), .N(5)) u_dq  (.clk(clk), .d(qx4), .q(qx9));
    delay_line #(.W(LW-YF-1),         .N(3)) u_dn9 (.clk(clk), .d(ne6), .q(ne9));
    // e g in X units: (me g) 2^(ne - TM - GGF + XF), a right shift by 6 - ne in 4 .. 38, rounded
    wire [6:0]           esh = (`RB_TM + `RB_GGF - `RB_XF) - ne9;
    wire signed [63:0]   egr = ($signed(peg) + (64'sd1 <<< (esh - 1'b1))) >>> esh;
    wire signed [XW+8:0] xs  = X9 + egr - qx9;
    reg  signed [XW-1:0] X10 = 0;
    reg                  xov10 = 1'b0;
    always @(posedge clk) begin
        xov10 <= (xs > XMAX) | (xs < XMIN);
        X10   <= (xs > XMAX) ? {1'b0, {(XW-1){1'b1}}}
               : (xs < XMIN) ? {1'b1, {(XW-1){1'b0}}} : xs[XW-1:0];
    end

    // ------------------------------------------------------------------
    // c10: write back
    // ------------------------------------------------------------------
    wire              v10, last10;
    wire [LNM-1:0]    m9, m10;
    wire signed [YW-1:0] Y10;
    wire [NF*GW-1:0]  G10;
    delay_line #(.W(1),     .N(8)) u_dv  (.clk(clk), .d(v2),    .q(v10));
    delay_line #(.W(1),     .N(8)) u_dl  (.clk(clk), .d(last2), .q(last10));
    delay_line #(.W(LNM),   .N(7)) u_dm9 (.clk(clk), .d(m2),    .q(m9));
    delay_line #(.W(LNM),   .N(8)) u_dm  (.clk(clk), .d(m2),    .q(m10));
    delay_line #(.W(YW),    .N(2)) u_dy  (.clk(clk), .d(Y8),    .q(Y10));
    delay_line #(.W(NF*GW), .N(3)) u_dg  (.clk(clk), .d(G7),    .q(G10));
    assign wr_v    = v10;
    assign wr_m    = m10;
    assign wr_data = {G10, Y10, X10};

    // ------------------------------------------------------------------
    // c10: path statistics over the window: its start, running max and min, Asian fixing
    // ------------------------------------------------------------------
    wire              wf10;                         // a window starts at this step
    wire              v12, last12, v13, last13;
    wire [LNM-1:0]    m12, m13;
    wire [PSW-1:0]    pst_q;
    reg  signed [XW-1:0] Xo10 = 0;                  // X before the step
    always @(posedge clk) Xo10 <= X9;
    delay_line #(.W(1),   .N(8)) u_dwf (.clk(clk), .d(wf2),    .q(wf10));
    delay_line #(.W(1),   .N(2)) u_dv12 (.clk(clk), .d(v10),    .q(v12));
    delay_line #(.W(1),   .N(2)) u_dl12 (.clk(clk), .d(last10), .q(last12));
    delay_line #(.W(LNM), .N(2)) u_dm12 (.clk(clk), .d(m10),    .q(m12));
    delay_line #(.W(1),   .N(1)) u_dv13 (.clk(clk), .d(v12),    .q(v13));
    delay_line #(.W(1),   .N(1)) u_dl13 (.clk(clk), .d(last12), .q(last13));
    delay_line #(.W(LNM), .N(1)) u_dm13 (.clk(clk), .d(m12),    .q(m13));

    wire signed [XW-1:0] mx_q = pst_q[XW-1:0];
    wire signed [XW-1:0] mn_q = pst_q[2*XW-1:XW];
    wire signed [XW-1:0] xw_q = pst_q[3*XW-1:2*XW];
    wire [SSW-1:0]       s_q  = pst_q[3*XW+SSW-1:3*XW];
    wire                 st_q1 = pst_q[PSW-1];
    wire signed [XW-1:0] mxb = wf10 ? Xo10 : mx_q;
    wire signed [XW-1:0] mnb = wf10 ? Xo10 : mn_q;
    wire signed [XW-1:0] xwb = wf10 ? Xo10 : xw_q;
    wire [SSW-1:0]       sb  = wf10 ? {SSW{1'b0}} : s_q;
    wire                 stb = wf10 ? 1'b0 : st_q1;
    wire signed [XW:0]   dx  = X10 - xwb;
    wire                 dsat = (dx > XMAX) | (dx < XMIN);
    wire signed [XW-1:0] dd  = (dx > XMAX) ? {1'b0, {(XW-1){1'b1}}}
                             : (dx < XMIN) ? {1'b1, {(XW-1){1'b0}}} : dx[XW-1:0];
    wire [TM:0]          mf11, mf_unused;
    rb_pow2_rom u_pow2f (.clk(clk), .addr_a(dd[`RB_XF-1:`RB_XF-PB]), .addr_b({PB{1'b0}}), .q_a(mf11), .q_b(mf_unused));
    reg  signed [XW-1:0] Mx11 = 0, Mn11 = 0, Xw11 = 0, D11 = 0;
    reg  [SSW-1:0]       S11 = 0;
    reg                  St11 = 1'b0, ds11 = 1'b0, z11 = 1'b0;
    always @(posedge clk) begin
        Mx11 <= (X10 > mxb) ? X10 : mxb;
        Mn11 <= (X10 < mnb) ? X10 : mnb;
        Xw11 <= xwb;
        D11  <= dd;
        S11  <= sb;
        St11 <= stb | dsat;
        ds11 <= dsat;
        z11  <= (dd == 0);
    end

    // ------------------------------------------------------------------
    // c11: the Asian fixing f = 2^D added to S; the extremes relative to the window's start
    // ------------------------------------------------------------------
    wire [`RB_FW-1:0]    f11;
    wire                 fbig11;
    rb_pow2f u_f (.mf(mf11), .n(D11[XW-1:`RB_XF]), .zero(z11), .f(f11), .big(fbig11));
    wire signed [XW:0]   dmx = Mx11 - Xw11;
    wire signed [XW:0]   dmn = Mn11 - Xw11;
    reg  signed [XW-1:0] Mx12 = 0, Mn12 = 0, Xw12 = 0, kX12 = 0, kMx12 = 0, kMn12 = 0;
    reg  [SSW-1:0]       S12 = 0;
    reg                  St12 = 1'b0, kXs12 = 1'b0, kMxs12 = 1'b0, kMns12 = 1'b0;
    always @(posedge clk) begin
        S12    <= S11 + {{(SSW-`RB_FW){1'b0}}, f11};
        St12   <= St11 | fbig11;
        kX12   <= D11;
        kXs12  <= ds11;
        kMx12  <= (dmx > XMAX) ? {1'b0, {(XW-1){1'b1}}} : (dmx < XMIN) ? {1'b1, {(XW-1){1'b0}}} : dmx[XW-1:0];
        kMxs12 <= (dmx > XMAX) | (dmx < XMIN);
        kMn12  <= (dmn > XMAX) ? {1'b0, {(XW-1){1'b1}}} : (dmn < XMIN) ? {1'b1, {(XW-1){1'b0}}} : dmn[XW-1:0];
        kMns12 <= (dmn > XMAX) | (dmn < XMIN);
        Mx12   <= Mx11;
        Mn12   <= Mn11;
        Xw12   <= Xw11;
    end

    // ------------------------------------------------------------------
    // c12: path statistics written back; the segment's key and knock-out
    // ------------------------------------------------------------------
    ram_sdp #(.DW(PSW), .AW(LNM)) u_pst (
        .clk(clk), .we(v12), .waddr(m12), .wdata({St12, S12, Xw12, Mn12, Mx12}), .raddr(m9), .rdata(pst_q));
    wire [SSW+`RB_XF-`RB_FF-1:0] sa = {S12, {(`RB_XF-`RB_FF){1'b0}}} >> pw_ms;    // 2^-ms S in Q6.30
    wire                 kas = |sa[SSW+`RB_XF-`RB_FF-1:XW-1];
    wire signed [XW-1:0] ka  = kas ? {1'b0, {(XW-1){1'b1}}} : sa[XW-1:0];
    wire signed [XW-1:0] bu  = {pw_bu, {(`RB_XF-`RB_X0F){1'b0}}};
    wire signed [XW-1:0] bd  = {pw_bd, {(`RB_XF-`RB_X0F){1'b0}}};
    reg  signed [XW-1:0] key13 = 0;
    reg                  kn13 = 1'b0, ps13 = 1'b0;
    always @(posedge clk) begin
        case (pw_key)
            2'd0:    begin key13 <= kX12;  ps13 <= v12 & last12 & kXs12;         end
            2'd1:    begin key13 <= kMx12; ps13 <= v12 & last12 & kMxs12;        end
            2'd2:    begin key13 <= kMn12; ps13 <= v12 & last12 & kMns12;        end
            default: begin key13 <= ka;    ps13 <= v12 & last12 & (kas | St12);  end
        endcase
        kn13 <= (pw_up & (kMx12 >= bu)) | (pw_dn & (kMn12 <= bd));
    end

    // ------------------------------------------------------------------
    // c13: on the last step of a segment, {knocked, key} to the expiry buffer
    // ------------------------------------------------------------------
    ram_sdp #(.DW(XW+1), .AW(LNM)) u_buf (
        .clk(clk), .we(v13 & last13), .waddr(m13), .wdata({kn13, key13}), .raddr(buf_raddr), .rdata(buf_rdata));

    // ------------------------------------------------------------------
    // saturation flags (valid path-steps only)
    // ------------------------------------------------------------------
    wire v5, v6, v7, v8, v9;
    delay_line #(.W(1), .N(3)) u_dv5 (.clk(clk), .d(v2), .q(v5));
    delay_line #(.W(1), .N(1)) u_dv6 (.clk(clk), .d(v5), .q(v6));
    delay_line #(.W(1), .N(1)) u_dv7 (.clk(clk), .d(v6), .q(v7));
    delay_line #(.W(1), .N(1)) u_dv8 (.clk(clk), .d(v7), .q(v8));
    delay_line #(.W(1), .N(1)) u_dv9 (.clk(clk), .d(v8), .q(v9));
    initial begin sat_y = 1'b0; sat_x = 1'b0; sat_p = 1'b0; end
    always @(posedge clk) begin
        sat_y <= (v6 & hov6) | (v7 & gnov7) | (v8 & yov8);
        sat_x <= lhi2 | (v6 & gov6) | (v10 & xov10);
        sat_p <= ps13;
    end
endmodule
`default_nettype wire
