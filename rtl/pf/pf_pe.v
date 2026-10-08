// One processing element of the particle filter: NPE = 2^LNP particles, a
// local systematic resampler and the weight / propagate pipelines.
// Bit-exact reference: model/pf_fixed.py.
//
// State per particle: l = -(1/2) log2 v (Q5.31).  Three passes per
// observation, started by the engine in lockstep on all elements:
//
//   W1  for every particle   lw = l - 2^(LY + 2l)                 -> lw RAM, local max
//   W2  for every particle   w  = G * 2^(lw - lwmax)              -> cumulative sums,
//                            S = sum w, M1 = sum w*l, M2 = sum w*l^2
//   R   for m = 0..NPE-1     ancestor j by the systematic walk over the
//                            cumulative sums, then
//                            l' = l_j + C0 + B*2^(2 l_j) + C3*2^(l_j)*zeta
//                            -> other buffer (or the right neighbour for m < M)
//
// 2^x is a 2048-entry mantissa table plus a barrel shift.  zeta comes from
// a Tausworthe generator through a half-normal inverse-CDF table.
//
// Particles live in two buffers (current / next).  Slots [0, M) of a
// buffer are fed by the left neighbour (ring exchange): they are kept in a
// small separate RAM so the neighbour can write while this element writes
// its own slots.
//
// Jumps (Bates).  The engine may add one common weight j0 to every particle
// (the jump component of the likelihood).  jg_own / jg_imp is the part of a
// particle's scaled weight that j0 accounts for; the walk compares each
// offspring's threshold against the cumulative sum less that part, and an
// offspring that lands in the jump share is propagated with (BJ, C3J)
// instead of (B, C3).  With j0 = jg = 0 the element is the Heston element.
`include "pf_defs.vh"
`default_nettype none
module pf_pe #(
    parameter LNP   = 10,                 // log2(particles)
    parameter LNM   = 7,                  // log2(exchanged particles), < LNP
    parameter PE_ID = 0
) (
    input  wire                     clk,
    input  wire                     rst,
    // commands (pulses, element idle)
    input  wire                     go_w1,
    input  wire                     go_w2,
    input  wire                     go_r,
    input  wire                     mode_init,     // with go_r: draw the prior instead of resampling
    input  wire                     seed_load,
    input  wire [31:0]              seed,
    output wire                     idle,
    // observation / configuration (stable during a pass)
    input  wire signed [31:0]       ob_ly,
    input  wire signed [31:0]       ob_b,
    input  wire signed [31:0]       ob_c0,
    input  wire [31:0]              ob_c3,
    input  wire signed [31:0]       ob_bj,         // jump branch: B without leverage
    input  wire [31:0]              ob_c3j,        //              C3 with the full noise
    input  wire [`PF_W0F+1:0]       j0,            // common jump weight (0: no jumps)
    input  wire [`PF_W0F+1:0]       jg_own,        // (j0 * g_own) >> GF
    input  wire [`PF_W0F+1:0]       jg_imp,        // (j0 * g_imp) >> GF
    input  wire signed [`PF_LW-1:0] l0,
    input  wire signed [32:0]       lwmax_g,       // block maximum over all elements
    input  wire [`PF_GF:0]          g_own,
    input  wire [`PF_GF:0]          g_imp,
    input  wire                     cur,           // which buffer is current
    // results
    output reg  signed [32:0]       lwmax_l,
    output wire [25+LNP:0]          s_sum,
    output reg  signed [50+LNP:0]   m1_sum,
    output reg  [52+LNP:0]          m2_sum,
    // ring exchange
    input  wire                     imp_we,
    input  wire [LNM-1:0]           imp_addr,
    input  wire [`PF_LW-1:0]        imp_data,
    output reg                      exp_we,
    output reg  [LNM-1:0]           exp_addr,
    output reg  [`PF_LW-1:0]        exp_data
);
    localparam LW  = `PF_LW;
    localparam LF  = `PF_LF;
    localparam EF  = `PF_EF;
    localparam PB  = `PF_PB;
    localparam TM  = `PF_TM;
    localparam QW  = `PF_QW;
    localparam GF  = `PF_GF;
    localparam UW  = `PF_UW;
    localparam LEW = LW - (LF - EF);          // l in the exponent domain: 29 bits
    localparam WW  = `PF_W0F + 2;             // weight word: 26 bits
    localparam CW  = WW + LNP;                // cumulative sum
    localparam L24 = LW - `PF_ML;             // 24
    localparam SQW = 27;                      // l24^2 >> SQS
    localparam THW = CW + LNP + UW;           // walk threshold
    localparam [LNP-1:0] NLAST = {LNP{1'b1}};

    // ------------------------------------------------------------------
    // control
    // ------------------------------------------------------------------
    localparam [3:0] S_IDLE = 4'd0, S_W1 = 4'd1, S_W1F = 4'd2, S_W2 = 4'd3, S_W2F = 4'd4,
                     S_RU0 = 4'd5, S_RU1 = 4'd6, S_RU2 = 4'd7, S_RU3 = 4'd8, S_RU4 = 4'd9,
                     S_RW = 4'd10, S_RF = 4'd11;
    reg [3:0]      state;
    reg [LNP-1:0]  ri;                        // read index of the W passes
    reg [4:0]      fl;                        // flush counter
    reg            init_r;
    assign idle = (state == S_IDLE);

    wire in_w1 = (state == S_W1);
    wire in_w2 = (state == S_W2);
    wire in_rw = (state == S_RW);

    // ------------------------------------------------------------------
    // particle buffers
    // ------------------------------------------------------------------
    reg  [LNP-1:0]  j;                        // walk position = ancestor candidate
    wire [LNP-1:0]  pa = (in_w1 | in_w2) ? ri : j;
    reg             new_we;                   // write into the next buffer (own slots)
    reg  [LNP-1:0]  new_addr;
    reg  [LW-1:0]   new_data;

    wire [LW-1:0] main_q0, main_q1, imp_q0, imp_q1;
    ram_sdp #(.DW(LW), .AW(LNP)) u_main0 (
        .clk(clk), .we(new_we &  cur), .waddr(new_addr), .wdata(new_data), .raddr(pa), .rdata(main_q0));
    ram_sdp #(.DW(LW), .AW(LNP)) u_main1 (
        .clk(clk), .we(new_we & ~cur), .waddr(new_addr), .wdata(new_data), .raddr(pa), .rdata(main_q1));
    ram_sdp #(.DW(LW), .AW(LNM)) u_imp0 (
        .clk(clk), .we(imp_we &  cur), .waddr(imp_addr), .wdata(imp_data), .raddr(pa[LNM-1:0]), .rdata(imp_q0));
    ram_sdp #(.DW(LW), .AW(LNM)) u_imp1 (
        .clk(clk), .we(imp_we & ~cur), .waddr(imp_addr), .wdata(imp_data), .raddr(pa[LNM-1:0]), .rdata(imp_q1));

    reg pa_imp;                               // registered: the address was an exchange slot
    always @(posedge clk) pa_imp <= ~(|pa[LNP-1:LNM]);
    wire signed [LW-1:0] l_rd = pa_imp ? (cur ? imp_q1 : imp_q0) : (cur ? main_q1 : main_q0);

    // ------------------------------------------------------------------
    // 2^x table, two ports
    // ------------------------------------------------------------------
    reg  [PB-1:0]  pw_addr_a, pw_addr_b;
    wire [TM:0]    pw_a, pw_b;
    pf_pow2_rom u_pow2 (.clk(clk), .addr_a(pw_addr_a), .addr_b(pw_addr_b), .q_a(pw_a), .q_b(pw_b));

    // m * 2^sh as an unsigned OW-bit word: floor for sh < 0, saturating
    function [QW-1:0] shift_q;
        input [TM:0]      m;
        input signed [9:0] sh;
        begin
            if (sh >= 10'sd14)       shift_q = {QW{1'b1}};
            else if (sh >= 10'sd0)   shift_q = {{(QW-TM-1){1'b0}}, m} << sh[3:0];
            else if (sh <= -10'sd18) shift_q = {QW{1'b0}};
            else                     shift_q = {{(QW-TM-1){1'b0}}, m} >> (-sh);
        end
    endfunction
    function [WW-1:0] shift_w;
        input [TM:0]       m;
        input signed [10:0] sh;                 // <= 7 here
        begin
            if (sh >= 11'sd0)        shift_w = {{(WW-TM-1){1'b0}}, m} << sh[2:0];
            else if (sh <= -11'sd18) shift_w = {WW{1'b0}};
            else                     shift_w = {{(WW-TM-1){1'b0}}, m} >> (-sh);
        end
    endfunction

    // ------------------------------------------------------------------
    // pass W1: lw = l - 2^(LY + 2l)
    // ------------------------------------------------------------------
    wire signed [LEW-1:0] le_rd  = l_rd[LW-1:LF-EF];               // l >>> 7
    wire signed [32:0]    xq     = ob_ly + $signed({le_rd, 1'b0});     // LY + 2l
    reg  signed [LEW-1:0] w1_le, w1_le2;
    reg  signed [8:0]     w1_n, w1_n2;
    reg  [TM:0]           w1_m;
    reg                   w1_v1, w1_v2, w1_v3, w1_v4;
    reg  [LNP-1:0]        w1_i1, w1_i2, w1_i3, w1_i4;
    wire signed [9:0]     w1_sh  = w1_n2 + 10'sd7;                  // EF - TM
    wire [QW-1:0]         w1_q   = shift_q(w1_m, w1_sh);
    wire signed [32:0]    w1_lw  = w1_le2 - $signed({2'b00, w1_q});
    reg  signed [32:0]    w1_lw_r;

    wire [32:0] lw_q;
    ram_sdp #(.DW(33), .AW(LNP)) u_lw (
        .clk(clk), .we(w1_v4), .waddr(w1_i4), .wdata(w1_lw_r), .raddr(ri), .rdata(lw_q));

    // ------------------------------------------------------------------
    // pass W2: w = G * 2^(lw - lwmax), cumulative sums, moments
    // ------------------------------------------------------------------
    wire signed [33:0]    xw     = $signed(lw_q) - lwmax_g;         // <= 0
    reg  signed [9:0]     w2_n;
    reg  signed [L24-1:0] w2_l24;
    reg                   w2_imp;
    wire signed [10:0]    w2_sh  = w2_n + 11'sd7;                   // W0F - TM
    wire [WW-1:0]         w2_w0  = shift_w(pw_a, w2_sh) + j0;       // <= 2 * 2^W0F: fits
    wire [GF:0]           w2_g   = w2_imp ? g_imp : g_own;

    wire signed [WW+GF+2:0] p_w;
    mul_pipe #(.AW(WW+1), .BW(GF+2)) u_mw (.clk(clk), .a({1'b0, w2_w0}), .b({1'b0, w2_g}), .p(p_w));
    wire signed [2*L24-1:0] p_sq;
    mul_pipe #(.AW(L24), .BW(L24)) u_msq (.clk(clk), .a(w2_l24), .b(w2_l24), .p(p_sq));

    wire [WW-1:0]         w2_w   = p_w[WW+GF-1:GF];                 // (w0 * G) >> GF
    wire [SQW-1:0]        w2_lsq = p_sq[`PF_SQS+SQW-1:`PF_SQS];     // l24^2 >> SQS
    wire signed [L24-1:0] w2_l24_d;
    delay_line #(.W(L24), .N(3)) u_dl24 (.clk(clk), .d(w2_l24), .q(w2_l24_d));

    wire signed [WW+L24:0]   p_m1;
    wire signed [WW+SQW+1:0] p_m2;
    mul_pipe #(.AW(WW+1), .BW(L24))   u_m1 (.clk(clk), .a({1'b0, w2_w}), .b(w2_l24_d),      .p(p_m1));
    mul_pipe #(.AW(WW+1), .BW(SQW+1)) u_m2 (.clk(clk), .a({1'b0, w2_w}), .b({1'b0, w2_lsq}), .p(p_m2));

    wire w2_v5, w2_v8;
    reg  w2_v1, w2_v2;
    delay_line #(.W(1), .N(3)) u_v5 (.clk(clk), .d(w2_v2), .q(w2_v5));
    delay_line #(.W(1), .N(3)) u_v8 (.clk(clk), .d(w2_v5), .q(w2_v8));

    reg  [CW-1:0]   csum;
    reg             cs_we;
    reg  [LNP-1:0]  cs_waddr;
    reg  [LNP-1:0]  cs_raddr;
    wire [CW-1:0]   cs_q;
    ram_sdp #(.DW(CW), .AW(LNP)) u_cs (
        .clk(clk), .we(cs_we), .waddr(cs_waddr), .wdata(csum), .raddr(cs_raddr), .rdata(cs_q));
    assign s_sum = csum;

    // ------------------------------------------------------------------
    // random numbers
    // ------------------------------------------------------------------
    wire [31:0] k1 = 32'h9E3779B9 * (PE_ID + 1);
    wire [31:0] k2 = 32'h85EBCA6B * (PE_ID + 1);
    wire [31:0] k3 = 32'hC2B2AE35 * (PE_ID + 1);
    wire        rng_adv;
    wire [31:0] rng_next;
    pf_taus88 u_rng (
        .clk(clk), .load(seed_load),
        .seed1((seed ^ k1) | 32'h00000100), .seed2((seed ^ k2) | 32'h00001000), .seed3((seed ^ k3) | 32'h00010000),
        .advance(rng_adv), .next_out(rng_next));

    // ------------------------------------------------------------------
    // pass R: systematic resampling walk
    // ------------------------------------------------------------------
    reg  [LNP:0]    m;                        // particles emitted so far
    reg  [THW-1:0]  thr;
    reg  [CW-1:0]   cj_cur, cj_next;
    reg  [CW-1:0]   cjm_cur;                  // cj_cur less the jump share of particle j
    reg  [UW-1:0]   u_off;
    wire [THW-1:0]  inc     = {{(LNP){1'b0}}, csum, {UW{1'b0}}};
    wire            ge      = ({cj_cur, {(LNP+UW){1'b0}}} >= thr);
    wire            jb      = (thr > {cjm_cur, {(LNP+UW){1'b0}}});   // the threshold is in the jump share
    wire            emit    = in_rw & (init_r | ge);
    wire            advance = in_rw & ~init_r & ~ge;
    // jump share of the particle the walk moves to (slot j + 1): imported slots are [0, M)
    wire [LNP-1:0]  j_nxt   = j + 1'b1;
    wire [WW-1:0]   jg_nxt  = (|j_nxt[LNP-1:LNM]) ? jg_own : jg_imp;
    assign rng_adv = (state == S_RU0) | emit;

    wire signed [UW+CW+1:0] p_thr;
    mul_pipe #(.AW(UW+1), .BW(CW+1)) u_mt (.clk(clk), .a({1'b0, u_off}), .b({1'b0, csum}), .p(p_thr));

    always @(*) begin
        case (state)
            S_RU0:   cs_raddr = {LNP{1'b0}};
            S_RU1:   cs_raddr = {{(LNP-1){1'b0}}, 1'b1};
            default: cs_raddr = advance ? (j + 2'd3) : (j + 2'd2);
        endcase
    end

    // ------------------------------------------------------------------
    // pass R: propagation pipeline (stages e1..e10 after an emit)
    // ------------------------------------------------------------------
    reg  [31:0]    z_u;                       // uniform word for the emitted particle
    reg            e1_v;
    reg            e1_jb, e2_jb;              // the particle takes the jump branch
    reg  [LNP-1:0] e1_m;
    wire [9:0]     ic_addr;
    wire           ic_sign;
    pf_gauss_addr u_ga (.u(z_u), .addr(ic_addr), .sign(ic_sign));
    wire [14:0]    ic_q;
    pf_icdf_rom u_icdf (.clk(clk), .addr(ic_addr), .q(ic_q));

    wire signed [LW-1:0]  e1_l  = init_r ? l0 : l_rd;
    wire signed [LEW-1:0] e1_le = e1_l[LW-1:LF-EF];

    always @(*) begin
        // selected by what the particle word on the read port belongs to
        if (w1_v1)      begin pw_addr_a = xq[EF-1:EF-PB];    pw_addr_b = {PB{1'b0}}; end
        else if (w2_v1) begin pw_addr_a = xw[EF-1:EF-PB];    pw_addr_b = {PB{1'b0}}; end
        else            begin pw_addr_a = e1_le[EF-1:EF-PB]; pw_addr_b = e1_le[EF-2:EF-PB-1]; end
    end

    reg  signed [LW-1:0] e2_l;
    reg  signed [4:0]    e2_n1;               // floor(l)
    reg  signed [5:0]    e2_n2;               // floor(2l)
    reg                  e2_sign;
    wire signed [15:0]   e2_zeta = e2_sign ? -$signed({1'b0, ic_q}) : $signed({1'b0, ic_q});

    wire signed [48:0] p_g;                   // C3 * zeta
    wire signed [50:0] p_d;                   // B * 2^(2l) mantissa
    wire [31:0]        e2_c3 = e2_jb ? ob_c3j : ob_c3;
    wire signed [31:0] e2_b  = e2_jb ? ob_bj  : ob_b;
    mul_pipe #(.AW(33), .BW(16))   u_mg (.clk(clk), .a({1'b0, e2_c3}), .b(e2_zeta),      .p(p_g));
    mul_pipe #(.AW(32), .BW(TM+2)) u_md (.clk(clk), .a(e2_b),          .b({1'b0, pw_b}), .p(p_d));

    wire signed [35:0]   e5_g = p_g[48:13];                          // >> (32 + ZF - LF)
    wire signed [5:0]    e5_n2;
    wire signed [4:0]    e5_n1;
    wire [TM:0]          e5_m1;
    delay_line #(.W(6),    .N(3)) u_dn2 (.clk(clk), .d(e2_n2), .q(e5_n2));
    delay_line #(.W(5),    .N(3)) u_dn1 (.clk(clk), .d(e2_n1), .q(e5_n1));
    delay_line #(.W(TM+1), .N(3)) u_dm1 (.clk(clk), .d(pw_a),  .q(e5_m1));
    wire [5:0]           e5_s1 = 6'd17 - {e5_n2[5], e5_n2[4:0]};     // TM - n2, in 1..21
    wire signed [50:0]   e5_d1 = p_d >>> e5_s1;

    wire signed [54:0] p_gm;                  // g * 2^l mantissa
    mul_pipe #(.AW(36), .BW(TM+2)) u_mgm (.clk(clk), .a(e5_g), .b({1'b0, e5_m1}), .p(p_gm));

    wire signed [35:0]   e8_g;
    wire signed [50:0]   e8_d1;
    wire signed [4:0]    e8_n1;
    wire signed [LW-1:0] e8_l;
    delay_line #(.W(36), .N(3)) u_dg  (.clk(clk), .d(e5_g),  .q(e8_g));
    delay_line #(.W(51), .N(3)) u_dd1 (.clk(clk), .d(e5_d1), .q(e8_d1));
    delay_line #(.W(5),  .N(3)) u_dn8 (.clk(clk), .d(e5_n1), .q(e8_n1));
    delay_line #(.W(LW), .N(6)) u_dl  (.clk(clk), .d(e2_l),  .q(e8_l));
    wire [5:0]           e8_s2 = 6'd17 - {e8_n1[4], e8_n1};          // TM - n1, in 9..19
    wire signed [54:0]   e8_d2s = p_gm >>> e8_s2;
    wire signed [54:0]   e8_d2  = init_r ? e8_g : e8_d2s;
    wire signed [56:0]   e8_s   = e8_l + ob_c0 + (init_r ? 57'sd0 : e8_d1);
    reg  signed [56:0]   e9_s;
    reg  signed [54:0]   e9_d2;
    always @(posedge clk) begin
        e9_s  <= e8_s;
        e9_d2 <= e8_d2;
    end
    wire signed [57:0]   e9_sum = e9_s + e9_d2;
    wire signed [LW-1:0] e9_cl  = (e9_sum < `PF_LMIN) ? `PF_LMIN : (e9_sum > `PF_LMAX) ? `PF_LMAX : e9_sum[LW-1:0];

    wire           e9_v;
    wire [LNP-1:0] e9_m;
    delay_line #(.W(1),   .N(8)) u_ev (.clk(clk), .d(e1_v), .q(e9_v));
    delay_line #(.W(LNP), .N(8)) u_em (.clk(clk), .d(e1_m), .q(e9_m));

    // ------------------------------------------------------------------
    // sequencing
    // ------------------------------------------------------------------
    initial begin
        state = S_IDLE; ri = 0; fl = 0; init_r = 1'b0; j = 0; m = 0; thr = 0; cj_cur = 0; cj_next = 0;
        cjm_cur = 0; e1_jb = 1'b0; e2_jb = 1'b0;
        u_off = 0; csum = 0; cs_we = 1'b0; cs_waddr = 0; m1_sum = 0; m2_sum = 0; lwmax_l = 0;
        w1_le = 0; w1_n = 0; w1_v1 = 1'b0; w1_v2 = 1'b0; w1_v3 = 1'b0; w1_i1 = 0; w1_i2 = 0; w1_i3 = 0;
        w1_le2 = 0; w1_n2 = 0; w1_m = 0; w1_v4 = 1'b0; w1_i4 = 0; e9_s = 0; e9_d2 = 0;
        w1_lw_r = 0; w2_n = 0; w2_l24 = 0; w2_imp = 1'b0; w2_v1 = 1'b0; w2_v2 = 1'b0;
        z_u = 32'd0; e1_v = 1'b0; e1_m = 0; e2_l = 0; e2_n1 = 0; e2_n2 = 0; e2_sign = 1'b0;
        new_we = 1'b0; new_addr = 0; new_data = 0; exp_we = 1'b0; exp_addr = 0; exp_data = 0; pa_imp = 1'b0;
    end

    always @(posedge clk) begin
        // ---- W1 pipeline ------------------------------------------------
        w1_v1   <= in_w1;
        w1_i1   <= ri;
        w1_le   <= le_rd;
        w1_n    <= xq[32:EF];
        w1_v2   <= w1_v1;
        w1_i2   <= w1_i1;
        w1_m    <= pw_a;
        w1_le2  <= w1_le;
        w1_n2   <= w1_n;
        w1_v3   <= w1_v2;
        w1_i3   <= w1_i2;
        w1_lw_r <= w1_lw;
        w1_v4   <= w1_v3;
        w1_i4   <= w1_i3;
        if (w1_v4 && (w1_i4 == {LNP{1'b0}} || w1_lw_r > lwmax_l)) lwmax_l <= w1_lw_r;

        // ---- W2 pipeline ------------------------------------------------
        w2_v1  <= in_w2;
        w2_v2  <= w2_v1;
        w2_n   <= xw[33:EF];
        w2_l24 <= l_rd[LW-1:`PF_ML];
        w2_imp <= pa_imp;
        cs_we  <= 1'b0;
        if (w2_v5) begin
            csum     <= csum + {{LNP{1'b0}}, w2_w};
            cs_we    <= 1'b1;
            cs_waddr <= cs_we ? cs_waddr + 1'b1 : cs_waddr;
        end
        if (w2_v8) begin
            m1_sum <= m1_sum + p_m1;
            m2_sum <= m2_sum + p_m2[WW+SQW:0];
        end

        // ---- propagation pipeline ---------------------------------------
        e1_v    <= emit;
        e1_jb   <= emit & ~init_r & jb;
        e2_jb   <= e1_jb;
        e1_m    <= m[LNP-1:0];
        if (rng_adv) z_u <= rng_next;
        e2_l    <= e1_l;
        e2_n1   <= e1_le[LEW-1:EF];
        e2_n2   <= e1_le[LEW-1:EF-1];
        e2_sign <= ic_sign;
        new_we  <= 1'b0;
        exp_we  <= 1'b0;
        if (e9_v) begin
            if (|e9_m[LNP-1:LNM]) begin
                new_we   <= 1'b1;
                new_addr <= e9_m;
                new_data <= e9_cl;
            end else begin
                exp_we   <= 1'b1;
                exp_addr <= e9_m[LNM-1:0];
                exp_data <= e9_cl;
            end
        end

        // ---- pass control -----------------------------------------------
        if (rst) begin
            state <= S_IDLE;
        end else begin
            case (state)
                S_IDLE: begin
                    ri <= {LNP{1'b0}};
                    fl <= 5'd0;
                    if (go_w1) begin
                        state <= S_W1;
                    end else if (go_w2) begin
                        state    <= S_W2;
                        csum     <= {CW{1'b0}};
                        cs_waddr <= {LNP{1'b0}};
                        m1_sum   <= 0;
                        m2_sum   <= 0;
                    end else if (go_r) begin
                        state  <= S_RU0;
                        init_r <= mode_init;
                    end
                end
                S_W1: begin
                    ri <= ri + 1'b1;
                    if (ri == NLAST) state <= S_W1F;
                end
                S_W1F: begin                              // let the last lw land
                    fl <= fl + 5'd1;
                    if (fl == 5'd5) state <= S_IDLE;
                end
                S_W2: begin
                    ri <= ri + 1'b1;
                    if (ri == NLAST) state <= S_W2F;
                end
                S_W2F: begin                              // last cumulative sum and moments
                    fl <= fl + 5'd1;
                    if (fl == 5'd11) state <= S_IDLE;
                end
                S_RU0: begin                              // rng_adv is high: offset draw
                    u_off <= rng_next[31:32-UW];
                    j     <= {LNP{1'b0}};
                    m     <= {(LNP+1){1'b0}};
                    state <= S_RU1;
                end
                S_RU1: begin
                    cj_cur  <= cs_q;                      // c[0]
                    cjm_cur <= cs_q - {{LNP{1'b0}}, jg_imp};   // slot 0 is an imported particle
                    state   <= S_RU2;
                end
                S_RU2: begin
                    cj_next <= cs_q;                      // c[1]; the read port now sits on c[2]
                    state   <= S_RU3;
                end
                S_RU3: state <= S_RU4;
                S_RU4: begin
                    thr   <= {{(LNP-2){1'b0}}, p_thr};    // U * S (non-negative)
                    state <= S_RW;
                end
                S_RW: begin
                    if (emit) begin
                        m   <= m + 1'b1;
                        thr <= thr + inc;
                        if (m[LNP-1:0] == NLAST) state <= S_RF;
                    end else begin
                        j       <= j + 1'b1;
                        cj_cur  <= cj_next;
                        cjm_cur <= cj_next - {{LNP{1'b0}}, jg_nxt};
                        cj_next <= cs_q;
                    end
                end
                S_RF: begin                               // drain the propagation pipeline
                    fl <= fl + 5'd1;
                    if (fl == 5'd13) state <= S_IDLE;
                end
                default: state <= S_IDLE;
            endcase
        end
    end
endmodule
`default_nettype wire
