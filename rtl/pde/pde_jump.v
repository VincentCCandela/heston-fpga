// Jump unit: the integral term that turns the Heston PDE into the Bates PIDE.
//
//     J[i][j] = lam dt ( E[U(z_i + Y, v_j)] - U(z_i, v_j) ),   Y ~ N(mu, delta^2)
//             = lam dt sum_m ghat[i][m] kappa_m[j]
//
// kappa_m are the slope changes of U along x at node m (row 0: the first
// slope), ghat the Simpson-averaged kernel of model/bates_float.py.
// Bit-exact specification: model/jump_fixed.py.
//
// Kernel builder (build_start, once per solve)
//     For every pair (i, m): k at the node and k at the midpoint to its
//     right, one evaluation per clock in a 16-stage pipeline
//         a -> s = a + mu -> t = |s| / delta -> R(t) by table and linear
//         interpolation -> k = delta R + (a + mu)^+ - a^+
//     and one coefficient per two clocks
//         C[i][m] = ( k(node) + 2 k(mid) + omega_m (k(mid_{m-1}) - k(mid)) ) << jsh
//     stored in the RAM of lane (i mod M) at address {i div M, m}.
//
// Sweep (sweep_start, once or twice per time step)
//     The field is read column by column, {m, j} with m fast, so kappa_m
//     needs only the two previous samples.  kappa runs down a register chain
//     past M lanes; lane l multiplies it by C[r M + l][m] and accumulates
//     over m.  Because of the chain the lanes finish one clock apart, so
//     their sums share one bus and one output scaler:
//         J = ( sum * lmd ) >> (e + jsh),  rounded and saturated
//     written to array B (sweep_add = 0) or added to it (sweep_add = 1).
//     NX / M rounds r cover all output rows; a sweep is NX*NX*NV / M clocks
//     plus the pipeline latency.
//
// Cost for M = 32: 32 multipliers 27x20 with 54-bit accumulators, 32 RAMs
// 512 x 20, two multipliers 27x36 (kappa), one 27x36 (output), four small
// ones in the kernel builder.
`include "pde_defs.vh"
`default_nettype none
module pde_jump #(
    parameter LNL = 5                             // log2 of the number of lanes, 1 .. LNX-1
) (
    input  wire                        clk,
    input  wire                        rst,
    input  wire [`PDE_LNPROF-1:0]      grid_sel,
    // kernel words, constant during a solve
    input  wire signed [`PDE_CW-1:0]   j_mu,      // mu_J                Q3.24
    input  wire signed [`PDE_CW-1:0]   j_idl,     // 1 / delta           Q9.18 (positive)
    input  wire signed [`PDE_CW-1:0]   j_dl,      // delta               Q1.24 (positive)
    input  wire [3:0]                  j_sh,      // coefficient block shift, 0 .. JSH_MAX
    // control
    input  wire                        build_start,
    input  wire                        sweep_start,
    input  wire                        sweep_add,  // 0: B <- J    1: B <- B + J
    input  wire signed [`PDE_CW-1:0]   lmd,        // lam dt 2^e / 3     Q7.20
    input  wire [3:0]                  e,          // block exponent of the time step
    output reg                         done,       // pulse: build or sweep finished
    output wire                        busy,
    output reg                         err,        // sticky: a kernel coefficient did not fit
    input  wire                        err_clear,
    output reg                         ovf,        // pulse: a sweep result saturated
    // field array A (read)
    output wire [`PDE_AW-1:0]          a_raddr,
    input  wire signed [`PDE_DW-1:0]   a_rdata,
    // array B (read-modify-write)
    output wire [`PDE_AW-1:0]          b_raddr,
    input  wire signed [`PDE_DW-1:0]   b_rdata,
    output reg                         b_we,
    output reg  [`PDE_AW-1:0]          b_waddr,
    output reg  signed [`PDE_DW-1:0]   b_wdata
);
    localparam NX    = `PDE_NX;
    localparam LNX   = `PDE_LNX;
    localparam LNV   = `PDE_LNV;
    localparam AW    = `PDE_AW;
    localparam DW    = `PDE_DW;
    localparam CW    = `PDE_CW;
    localparam LNP   = `PDE_LNPROF;
    localparam M     = 1 << LNL;                  // lanes
    localparam RB    = LNX - LNL;                 // bits of the round counter
    localparam CAW   = RB + LNX;                  // coefficient RAM address {round, m}
    localparam JOW   = `PDE_JOF + 2;              // omega word
    localparam JROMW = 4*CW + JOW + 3;
    localparam KW    = `PDE_JKW_K;                // k word
    localparam JCW   = `PDE_JCW;
    localparam JKW   = `PDE_JKW;
    localparam ACCW  = `PDE_ACCW;
    localparam JSW   = `PDE_JSW;
    localparam JSHM  = `PDE_JSH_MAX;
    localparam RTW   = `PDE_RTF - 1 + `PDE_RDW;   // R table word {R, dR}
    localparam RVW   = `PDE_RTF - 1;              // R value (unsigned)
    localparam FB    = `PDE_JTF - `PDE_RT_STEP;   // interpolation fraction bits
    localparam TSH   = `PDE_JZF + `PDE_JIF - `PDE_JTF;        // t product  -> JTF
    localparam DSH   = `PDE_JDF + `PDE_RTF - `PDE_JKF;        // delta * R  -> JKF
    localparam PSH   = `PDE_JKF - `PDE_JZF;                   // P term     -> JKF (left)
    localparam ESH   = `PDE_JKF - `PDE_JAF;                   // k(mid) difference -> JAF
    localparam WSH   = `PDE_JOF + `PDE_JAF - `PDE_JKF;        // omega * d  -> JKF
    localparam KSH   = `PDE_IF0 + `PDE_DF - `PDE_JAF;         // kappa      -> JAF (after the row shift)
    localparam ASH   = `PDE_JCF + `PDE_JAF - `PDE_JSF;        // lane sum   -> JSF
    localparam OSH   = `PDE_OUT_SH;

    // ------------------------------------------------------------------
    // control: kernel builder
    // ------------------------------------------------------------------
    localparam [2:0] K_IDLE = 3'd0, K_LOAD0 = 3'd1, K_LOAD1 = 3'd2, K_RUN = 3'd3, K_DRAIN = 3'd4;
    reg [2:0]     kst;
    reg [LNX-1:0] bi, bm;
    reg           bph;                            // 0: node, 1: midpoint
    reg signed [CW-1:0] zi_r;

    // control: sweep
    localparam [1:0] W_IDLE = 2'd0, W_RUN = 2'd1, W_DRAIN = 2'd2;
    reg [1:0]     wst;
    reg           add_r;
    reg [RB-1:0]  cr;
    reg [LNV-1:0] cj;
    reg [LNX-1:0] cm;

    assign busy = (kst != K_IDLE) | (wst != W_IDLE);

    wire k_last_w;                                // last coefficient is being written
    wire w_last_w;                                // last result is being written

    initial begin
        kst = K_IDLE; bi = 0; bm = 0; bph = 1'b0; zi_r = 0;
        wst = W_IDLE; add_r = 1'b0; cr = 0; cj = 0; cm = 0;
        done = 1'b0; err = 1'b0; ovf = 1'b0;
    end

    always @(posedge clk) begin
        done <= 1'b0;
        if (rst) begin
            kst <= K_IDLE;
            wst <= W_IDLE;
        end else begin
            case (kst)
                K_IDLE: if (build_start) begin
                    kst <= K_LOAD0;
                    bi  <= {LNX{1'b0}};
                end
                K_LOAD0: kst <= K_LOAD1;          // ROM address = row bi
                K_LOAD1: begin                    // ROM word of row bi is out
                    zi_r <= jrom_z;
                    bm   <= {LNX{1'b0}};
                    bph  <= 1'b0;
                    kst  <= K_RUN;
                end
                K_RUN: begin
                    bph <= ~bph;
                    if (bph) begin
                        bm <= bm + 1'b1;
                        if (bm == NX-1) begin
                            if (bi == NX-1) kst <= K_DRAIN;
                            else begin
                                bi  <= bi + 1'b1;
                                kst <= K_LOAD0;
                            end
                        end
                    end
                end
                K_DRAIN: if (k_last_w) begin
                    kst  <= K_IDLE;
                    done <= 1'b1;
                end
                default: kst <= K_IDLE;
            endcase

            case (wst)
                W_IDLE: if (sweep_start) begin
                    wst   <= W_RUN;
                    add_r <= sweep_add;
                    cr    <= {RB{1'b0}};
                    cj    <= {LNV{1'b0}};
                    cm    <= {LNX{1'b0}};
                end
                W_RUN: begin
                    cm <= cm + 1'b1;
                    if (cm == NX-1) begin
                        cj <= cj + 1'b1;
                        if (cj == {LNV{1'b1}}) begin
                            cr <= cr + 1'b1;
                            if (cr == {RB{1'b1}}) wst <= W_DRAIN;
                        end
                    end
                end
                W_DRAIN: if (w_last_w) begin
                    wst  <= W_IDLE;
                    done <= 1'b1;
                end
                default: wst <= W_IDLE;
            endcase
        end
    end

    // ------------------------------------------------------------------
    // jump ROM {z, zmid, omega, idm, idp, ksh}: shared by builder and sweep
    // ------------------------------------------------------------------
    wire [LNX-1:0] jrom_row = (kst == K_LOAD0) ? bi : (kst != K_IDLE) ? bm : cm;
    wire [JROMW-1:0] jrom_q;
    pde_jump_rom u_jrom (.clk(clk), .addr({grid_sel, jrom_row}), .q(jrom_q));
    wire signed [CW-1:0] jrom_z   = jrom_q[JROMW-1:JROMW-CW];
    wire signed [CW-1:0] jrom_zm  = jrom_q[JROMW-CW-1:JROMW-2*CW];
    wire [JOW-1:0]       jrom_om  = jrom_q[2*CW+3+JOW-1:2*CW+3];
    wire signed [CW-1:0] jrom_idm = jrom_q[2*CW+2:CW+3];
    wire signed [CW-1:0] jrom_idp = jrom_q[CW+2:3];
    wire [2:0]           jrom_ksh = jrom_q[2:0];

    // ==================================================================
    // kernel builder pipeline.  Stage n is n clocks after the ROM address
    // of a sample was presented; tags {valid, phase, i, m} travel along.
    // ==================================================================
    localparam KTW = 2 + 2*LNX;
    wire [KTW-1:0] kt0 = {(kst == K_RUN), bph, bi, bm};
    wire [KTW-1:0] kt1, kt16;
    delay_line #(.W(KTW), .N(1))  u_kt1  (.clk(clk), .d(kt0), .q(kt1));
    delay_line #(.W(KTW), .N(15)) u_kt16 (.clk(clk), .d(kt1), .q(kt16));

    // stage 1: a = z_i - y
    wire signed [CW-1:0] y1 = kt1[KTW-2] ? jrom_zm : jrom_z;
    reg  signed [CW:0]   a_r;
    // stage 2: s = a + mu
    reg  signed [CW+1:0] s_r;
    reg  signed [CW:0]   a2_r;
    initial begin a_r = 0; s_r = 0; a2_r = 0; end
    always @(posedge clk) begin
        a_r  <= {zi_r[CW-1], zi_r} - {y1[CW-1], y1};
        s_r  <= {a_r[CW], a_r} + {{2{j_mu[CW-1]}}, j_mu};
        a2_r <= a_r;
    end

    // stage 3: t = s / delta (|s| >= 4 is far beyond the table: saturate), and the
    // piecewise-linear part P = (a + mu)^+ - a^+
    wire signed [CW-1:0] s27;
    sat #(.IW(CW+2), .OW(CW)) u_ss (.x(s_r), .y(s27), .ovf());
    wire signed [2*CW-1:0] tp;
    mul_pipe #(.AW(CW), .BW(CW)) u_mt (.clk(clk), .a(s27), .b(j_idl), .p(tp));

    wire signed [CW+1:0] s_pos = s_r[CW+1] ? {(CW+2){1'b0}} : s_r;
    wire signed [CW+1:0] a_pos = a2_r[CW]  ? {(CW+2){1'b0}} : {a2_r[CW], a2_r};
    wire signed [CW+1:0] p_w   = s_pos - a_pos;                         // |P| <= |mu| <= 2^(CW-1)
    reg  signed [CW:0]   p_r;
    initial p_r = 0;
    always @(posedge clk) p_r <= p_w[CW:0];
    wire signed [CW:0]   p15;
    delay_line #(.W(CW+1), .N(11)) u_pd (.clk(clk), .d(p_r), .q(p15));

    // stage 6: |t| rounded to the table's resolution
    wire [2*CW-1:0] tabs = tp[2*CW-1] ? (~tp + {{(2*CW-1){1'b0}}, 1'b1}) : tp;
    wire [2*CW-1:0] tarn = tabs + {{(2*CW-TSH){1'b0}}, 1'b1, {(TSH-1){1'b0}}};
    reg  [2*CW-TSH-1:0] ta_r;
    initial ta_r = 0;
    always @(posedge clk) ta_r <= tarn[2*CW-1:TSH];

    // stage 7: table address; stage 8: table word
    wire                  big7 = |ta_r[2*CW-TSH-1:`PDE_RT_LN+FB];      // |t| >= 8: R = 0
    wire [RTW-1:0]        rt_q;
    pde_rtab_rom u_rtab (.clk(clk), .addr(ta_r[`PDE_RT_LN+FB-1:FB]), .q(rt_q));
    reg  [FB-1:0]         f_r;
    reg                   big_r;
    initial begin f_r = 0; big_r = 1'b0; end
    always @(posedge clk) begin
        f_r   <= ta_r[FB-1:0];
        big_r <= big7;
    end
    wire [RVW-1:0]        rt8 = rt_q[RTW-1:`PDE_RDW];
    wire [`PDE_RDW-1:0]   rd8 = rt_q[`PDE_RDW-1:0];
    wire signed [`PDE_RDW+FB+1:0] ip;
    mul_pipe #(.AW(`PDE_RDW+1), .BW(FB+1)) u_mi (.clk(clk), .a({1'b0, rd8}), .b({1'b0, f_r}), .p(ip));
    wire [RVW-1:0]        rt11;
    wire                  big11;
    delay_line #(.W(RVW+1), .N(3)) u_rtd (.clk(clk), .d({big_r, rt8}), .q({big11, rt11}));

    // stage 11: R = R[n] - round(dR[n] * f)
    wire [`PDE_RDW+FB:0]  ipr = ip[`PDE_RDW+FB:0] + {{(`PDE_RDW+1){1'b0}}, 1'b1, {(FB-1){1'b0}}};
    wire [RVW-1:0]        rvw = rt11 - {{(RVW-`PDE_RDW-1){1'b0}}, ipr[`PDE_RDW+FB:FB]};
    reg  [RVW-1:0]        rv_r;
    initial rv_r = 0;
    always @(posedge clk) rv_r <= big11 ? {RVW{1'b0}} : rvw;

    // stage 12: delta * R; stage 15: k = round(delta R) + P
    wire signed [CW+RVW:0] dprod;
    mul_pipe #(.AW(CW), .BW(RVW+1)) u_md (.clk(clk), .a(j_dl), .b({1'b0, rv_r}), .p(dprod));
    wire signed [KW-1:0]   dr15;
    rnd_sat #(.IW(CW+RVW+1), .SH(DSH), .OW(KW)) u_rdr (.x(dprod), .y(dr15), .ovf());
    wire signed [KW-1:0]   pk15 = {p15, {PSH{1'b0}}};                   // KW = CW + 1 + PSH
    reg  signed [KW-1:0]   k_r;
    initial k_r = 0;
    always @(posedge clk) k_r <= dr15 + pk15;

    // stage 16: pair up node and midpoint
    wire             k16_v  = kt16[KTW-1];
    wire             k16_ph = kt16[KTW-2];
    wire [LNX-1:0]   k16_m  = kt16[LNX-1:0];
    reg  signed [KW-1:0] k0_r, kprev;
    wire signed [KW:0]   d16 = {kprev[KW-1], kprev} - {k_r[KW-1], k_r};
    wire signed [CW-1:0] d27;
    wire                 d_ov;
    rnd_sat #(.IW(KW+1), .SH(ESH), .OW(CW)) u_rd (.x(d16), .y(d27), .ovf(d_ov));
    reg  signed [CW-1:0] d_r;
    reg  signed [KW+2:0] base_r;                                        // k0 + 2 kp
    reg                  derr_r;
    initial begin k0_r = 0; kprev = 0; d_r = 0; base_r = 0; derr_r = 1'b0; end
    always @(posedge clk) begin
        if (k16_v & ~k16_ph) k0_r  <= k_r;
        if (k16_v &  k16_ph) kprev <= k_r;
        d_r    <= d27;
        base_r <= {{3{k0_r[KW-1]}}, k0_r} + {{2{k_r[KW-1]}}, k_r, 1'b0};
        derr_r <= k16_v & k16_ph & d_ov & (k16_m != {LNX{1'b0}}) & (k16_m != NX-1) & ~rst;
    end

    // stage 17: omega * d
    localparam KT2 = 1 + 2*LNX;                                         // {valid, i, m}
    wire [KT2-1:0] kt17, kt20;
    delay_line #(.W(KT2), .N(1)) u_kt17 (.clk(clk), .d({k16_v & k16_ph, kt16[2*LNX-1:0]}), .q(kt17));
    delay_line #(.W(KT2), .N(3)) u_kt20 (.clk(clk), .d(kt17), .q(kt20));
    wire [JOW-1:0] om17;
    delay_line #(.W(JOW), .N(16)) u_omd (.clk(clk), .d(jrom_om), .q(om17));
    wire signed [JOW+CW:0] wprod;
    mul_pipe #(.AW(JOW+1), .BW(CW)) u_mw (.clk(clk), .a({1'b0, om17}), .b(d_r), .p(wprod));
    wire signed [KW+2:0] base20;
    delay_line #(.W(KW+3), .N(3)) u_bd (.clk(clk), .d(base_r), .q(base20));

    // stage 20: 3 ghat, with the two special columns
    localparam TGW3 = KW + 4;
    wire signed [TGW3-1:0]   wr20;                                      // round(omega d), sign-extended
    rnd_sat #(.IW(JOW+CW+1), .SH(WSH), .OW(TGW3)) u_rw (.x(wprod), .y(wr20), .ovf());
    wire signed [TGW3-1:0]   tg20 = {base20[KW+2], base20} + wr20;
    wire signed [CW+1:0]     mu_x3 = $signed({j_mu[CW-1], j_mu, 1'b0}) + $signed({{2{j_mu[CW-1]}}, j_mu});
    wire signed [TGW3-1:0]   mu3   = {{(TGW3-CW-2-PSH){mu_x3[CW+1]}}, mu_x3, {PSH{1'b0}}};
    wire [LNX-1:0]           m20   = kt20[LNX-1:0];
    reg  signed [TGW3-1:0]   tg_r;
    reg  [KT2-1:0]           kt21;
    initial begin tg_r = 0; kt21 = 0; end
    always @(posedge clk) begin
        tg_r <= (m20 == {LNX{1'b0}}) ? mu3 : (m20 == NX-1) ? {TGW3{1'b0}} : tg20;
        kt21 <= kt20;
    end

    // stage 21: block shift, round, saturate; stage 22: write
    wire signed [TGW3+JSHM-1:0] tgs = {{JSHM{tg_r[TGW3-1]}}, tg_r} <<< j_sh;
    wire signed [JCW-1:0] c21;
    wire                  c_ov;
    rnd_sat #(.IW(TGW3+JSHM), .SH(JSHM), .OW(JCW)) u_rc (.x(tgs), .y(c21), .ovf(c_ov));
    reg  signed [JCW-1:0] c_r;
    reg                   c_we, c_err;
    reg  [LNX-1:0]        c_i, c_m;
    initial begin c_r = 0; c_we = 1'b0; c_err = 1'b0; c_i = 0; c_m = 0; end
    always @(posedge clk) begin
        c_r   <= c21;
        c_we  <= kt21[KT2-1] & ~rst;
        c_err <= kt21[KT2-1] & c_ov & ~rst;
        c_i   <= kt21[2*LNX-1:LNX];
        c_m   <= kt21[LNX-1:0];
    end
    assign k_last_w = c_we & (c_i == NX-1) & (c_m == NX-1);

    always @(posedge clk) begin
        if (rst | err_clear)       err <= 1'b0;
        else if (derr_r | c_err)   err <= 1'b1;
    end

    // ==================================================================
    // sweep.  Stage n is n clocks after a sample's read address; the tag
    // {valid, round, m} of every sample runs down a shift register.
    // ==================================================================
    localparam TGW = 1 + RB + LNX;
    localparam TGN = 13 + M;
    assign a_raddr = {cm, cj};

    // tgv[TGW*(k-1) +: TGW] is the tag k clocks after the address
    reg [TGW*TGN-1:0] tgv;
    initial tgv = {(TGW*TGN){1'b0}};
    always @(posedge clk) tgv <= {tgv[TGW*(TGN-1)-1:0], (wst == W_RUN) & ~rst, cr, cm};

    // stages 1, 2: three consecutive samples of a column, and the ROM row of the middle one
    reg  signed [DW-1:0]  u1, u2;
    reg  [2*CW+2:0]       rq1;
    initial begin u1 = 0; u2 = 0; rq1 = 0; end
    always @(posedge clk) begin
        u1  <= a_rdata;
        u2  <= u1;
        rq1 <= {jrom_idm, jrom_idp, jrom_ksh};
    end
    wire signed [DW:0]   dm_w = {u2[DW-1], u2}           - {u1[DW-1], u1};
    wire signed [DW:0]   dp_w = {a_rdata[DW-1], a_rdata} - {u1[DW-1], u1};
    wire signed [DW-1:0] dm_s, dp_s;
    sat #(.IW(DW+1), .OW(DW)) u_sdm (.x(dm_w), .y(dm_s), .ovf());
    sat #(.IW(DW+1), .OW(DW)) u_sdp (.x(dp_w), .y(dp_s), .ovf());
    reg  signed [DW-1:0] dm_r, dp_r;
    reg  signed [CW-1:0] idm_r, idp_r;
    reg  [2:0]           ksh_r;
    initial begin dm_r = 0; dp_r = 0; idm_r = 0; idp_r = 0; ksh_r = 0; end
    always @(posedge clk) begin
        dm_r  <= dm_s;
        dp_r  <= dp_s;
        idm_r <= rq1[2*CW+2:CW+3];
        idp_r <= rq1[CW+2:3];
        ksh_r <= rq1[2:0];
    end

    // stage 3: slopes; stage 6: their difference; stage 7: row shift, round, saturate
    wire signed [CW+DW-1:0] kpm, kpp;
    mul_pipe #(.AW(CW), .BW(DW)) u_km (.clk(clk), .a(idm_r), .b(dm_r), .p(kpm));
    mul_pipe #(.AW(CW), .BW(DW)) u_kp (.clk(clk), .a(idp_r), .b(dp_r), .p(kpp));
    wire [2:0] ksh6;
    delay_line #(.W(3), .N(3)) u_kshd (.clk(clk), .d(ksh_r), .q(ksh6));
    reg  signed [CW+DW:0] ksum_r;
    reg  [2:0]            ksh7;
    initial begin ksum_r = 0; ksh7 = 0; end
    always @(posedge clk) begin
        ksum_r <= {kpm[CW+DW-1], kpm} + {kpp[CW+DW-1], kpp};
        ksh7   <= ksh6;
    end
    wire signed [CW+DW:0] kss = ksum_r >>> ksh7;
    wire signed [JKW-1:0] kap7;
    wire                  kap_ov;
    rnd_sat #(.IW(CW+DW+1), .SH(KSH), .OW(JKW)) u_rk (.x(kss), .y(kap7), .ovf(kap_ov));
    reg                   kov_r;
    initial kov_r = 1'b0;
    always @(posedge clk) kov_r <= tgv[TGW*7-1] & kap_ov & ~rst;

    // lanes.  kappa enters lane 0 at stage 8 and moves one lane per clock.
    reg [JKW*M-1:0] kapv;                         // kapv[JKW*l +: JKW]: kappa at lane l
    initial kapv = {(JKW*M){1'b0}};
    always @(posedge clk) kapv <= {kapv[JKW*(M-1)-1:0], kap7};

    localparam RESW = ACCW - (ASH - 1);           // lane sum above the bit that rounds it
    wire [RESW-1:0] res_l [0:M-1];
    wire [M-1:0]    sel_l;
    genvar l;
    generate
        for (l = 0; l < M; l = l + 1) begin : g_lane
            wire [TGW-1:0] t_adr = tgv[TGW*(6 + l)  +: TGW];    // stage  7 + l: coefficient address
            wire [TGW-1:0] t_prd = tgv[TGW*(10 + l) +: TGW];    // stage 11 + l: product valid
            wire [TGW-1:0] t_sum = tgv[TGW*(11 + l) +: TGW];    // stage 12 + l: accumulator holds the sample
            wire signed [JKW-1:0] kap_l = kapv[JKW*l +: JKW];
            wire signed [JCW-1:0] cq;
            ram_sdp #(.DW(JCW), .AW(CAW)) u_coef (
                .clk(clk), .we(c_we & (c_i[LNL-1:0] == l)), .waddr({c_i[LNX-1:LNL], c_m}), .wdata(c_r),
                .raddr(t_adr[CAW-1:0]), .rdata(cq));
            wire signed [JKW+JCW-1:0] lp;
            mul_pipe #(.AW(JKW), .BW(JCW)) u_mul (.clk(clk), .a(kap_l), .b(cq), .p(lp));
            wire signed [ACCW-1:0] lp_x = {{(ACCW-JKW-JCW){lp[JKW+JCW-1]}}, lp};
            reg  signed [ACCW-1:0] acc;
            initial acc = {ACCW{1'b0}};
            always @(posedge clk) begin
                if (t_prd[TGW-1]) acc <= (t_prd[LNX-1:0] == {LNX{1'b0}}) ? lp_x : acc + lp_x;
            end
            assign sel_l[l] = t_sum[TGW-1] & (t_sum[LNX-1:0] == NX-1);
            assign res_l[l] = sel_l[l] ? acc[ACCW-1:ASH-1] : {RESW{1'b0}};
        end
    endgenerate

    // one lane at a time is selected: OR the gated sums
    wire [RESW*M-1:0] res_v_flat;
    generate
        for (l = 0; l < M; l = l + 1) begin : g_flat
            assign res_v_flat[RESW*l +: RESW] = res_l[l];
        end
    endgenerate
    reg [RESW-1:0] res_bus;
    integer b;
    always @(*) begin
        res_bus = {RESW{1'b0}};
        for (b = 0; b < M; b = b + 1) res_bus = res_bus | res_v_flat[RESW*b +: RESW];
    end
    reg signed [RESW-1:0] res_r;
    reg                   res_v;
    initial begin res_r = 0; res_v = 1'b0; end
    always @(posedge clk) begin
        res_r <= res_bus;
        res_v <= (|sel_l) & ~rst;
    end

    // output address: results arrive in the order round, column, lane
    reg [RB-1:0]  o_r;
    reg [LNV-1:0] o_j;
    reg [LNL-1:0] o_l;
    initial begin o_r = 0; o_j = 0; o_l = 0; end
    always @(posedge clk) begin
        if (wst == W_IDLE) begin
            o_r <= {RB{1'b0}};
            o_j <= {LNV{1'b0}};
            o_l <= {LNL{1'b0}};
        end else if (res_v) begin
            o_l <= o_l + 1'b1;
            if (o_l == {LNL{1'b1}}) begin
                o_j <= o_j + 1'b1;
                if (o_j == {LNV{1'b1}}) o_r <= o_r + 1'b1;
            end
        end
    end
    wire [AW-1:0] o_addr0 = {o_r, o_l, o_j};

    // output stage 0: lane sum to Q3.33
    wire signed [JSW-1:0] as0;
    wire                  as_ov;
    rnd_sat #(.IW(RESW), .SH(1), .OW(JSW)) u_ra (.x(res_r), .y(as0), .ovf(as_ov));
    reg  signed [JSW-1:0] as_r;
    reg                   as_ov_r;
    initial begin as_r = 0; as_ov_r = 1'b0; end
    always @(posedge clk) begin
        as_r    <= as0;
        as_ov_r <= res_v & as_ov & ~rst;
    end
    // stage 1: * lmd ; stage 4: >> (e + jsh) ; stage 5: round, saturate ; stage 6: B update
    wire signed [CW+JSW-1:0] oprod;
    mul_pipe #(.AW(CW), .BW(JSW)) u_mo (.clk(clk), .a(lmd), .b(as_r), .p(oprod));
    wire [4:0] osha = {1'b0, e} + {1'b0, j_sh};
    reg  signed [CW+JSW-1:0] osh_r;
    initial osh_r = 0;
    always @(posedge clk) osh_r <= oprod >>> osha;
    wire signed [DW-1:0] jv5;
    wire                 jv_ov;
    rnd_sat #(.IW(CW+JSW), .SH(OSH), .OW(DW)) u_ro (.x(osh_r), .y(jv5), .ovf(jv_ov));
    reg  signed [DW-1:0] jv_r;
    initial jv_r = 0;
    always @(posedge clk) jv_r <= jv5;

    wire [AW:0] oa5, oa6;                          // {valid, address}
    delay_line #(.W(AW+1), .N(5)) u_oa5 (.clk(clk), .d({res_v, o_addr0}), .q(oa5));
    delay_line #(.W(AW+1), .N(1)) u_oa6 (.clk(clk), .d(oa5), .q(oa6));
    assign b_raddr = oa5[AW-1:0];

    wire signed [DW:0]   bs_w = {b_rdata[DW-1], b_rdata} + {jv_r[DW-1], jv_r};
    wire signed [DW-1:0] bs_s;
    wire                 bs_ov;
    sat #(.IW(DW+1), .OW(DW)) u_sb (.x(bs_w), .y(bs_s), .ovf(bs_ov));
    reg jv_ov_r;
    initial begin b_we = 1'b0; b_waddr = {AW{1'b0}}; b_wdata = 0; jv_ov_r = 1'b0; end
    always @(posedge clk) begin
        b_we    <= oa6[AW] & ~rst;
        b_waddr <= oa6[AW-1:0];
        b_wdata <= add_r ? bs_s : jv_r;
        jv_ov_r <= oa5[AW] & jv_ov & ~rst;
        ovf     <= (kov_r | as_ov_r | jv_ov_r | (oa6[AW] & add_r & bs_ov)) & ~rst;
    end
    assign w_last_w = b_we & (b_waddr == {AW{1'b1}});
endmodule
`default_nettype wire
