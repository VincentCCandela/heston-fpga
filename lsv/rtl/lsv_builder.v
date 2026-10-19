// The LSV engine's table builder (lsv/model/lsv_builder.py), bit for bit.
//
//   V  (start_v, once per march)  the v operator's rows a2, c2 (central where both weights are >= 0, the drift
//                                 upwind otherwise) and rho xi v hm, rho xi v hp, from xi^2, kappa theta, kappa,
//                                 rho xi and the v-grid ROM
//   E  (start_seg)                per line j: vdt = v dt 2^e and s = th dt v (LF), Ea, Ec = a2, c2 dt 2^e and
//                                 Kp, Km = +-rho xi v h dt 2^e (fixed), al = th dt c2_j, be = th dt a2_(j+1) (LF)
//   N                             the v solve's interface system normalised: N0 = 1/B, alpha = al/B (zero for
//                                 interface 0), gamma = be/B, B = 1 + al + be (the tri-divider)
//   L                             five levels of its cyclic reduction: KC, K1, K2 and the reduced alpha, gamma
//
// A plain sequential machine: one 36 x 27 multiplier (V, E), one 33 x 33 (L), the LF normaliser and a
// three-quotient divider that makes one quotient bit a clock (it runs once per segment: area counts, time
// hardly); phase V takes 480 clocks, a segment's tables about 10 000.  The tables go to the stencil
// (ct: {vdt, Ec, Ea, Kp, Km}), the x solve (st: s) and the v solve (vt: lsv_vsolve's table port).  err is
// sticky like the model's: a table word was clamped.
`include "lsv_defs.vh"
`default_nettype none
module lsv_builder (
    input  wire                 clk,
    input  wire                 rst,
    // per march (Q5.21)
    input  wire signed [26:0]   p_s2,       // xi^2
    input  wire signed [26:0]   p_kth,      // kappa theta
    input  wire signed [26:0]   p_kap,      // kappa
    input  wire signed [26:0]   p_rx,       // rho xi
    // per segment
    input  wire [4:0]           seg_e,
    input  wire signed [26:0]   seg_mdt,    // dt 2^e      Q1.25
    input  wire signed [26:0]   seg_thm,    // th dt 2^e   Q1.25
    input  wire                 seg_bwd,    // the v solve's tables of the node system (the backward march's)
    input  wire                 start_v,
    input  wire                 start_seg,
    output wire                 busy,
    output reg                  done,
    output reg                  err,
    input  wire                 err_clear,
    // the v-grid ROM (1-clock read)
    output wire [4:0]           vrom_addr,
    input  wire [242:0]         vrom,
    // table writes
    output reg                  ct_we,
    output reg  [4:0]           ct_addr,
    output reg  [144:0]         ct_data,    // {vdt, Ec, Ea, Kp, Km}
    output reg                  st_we,
    output reg  [4:0]           st_addr,
    output reg  [36:0]          st_data,    // s
    output reg                  vt_we,
    output reg  [2:0]           vt_sel,
    output reg  [4:0]           vt_j,
    output reg  [80:0]          vt_data
);
    localparam NV = 32;
    localparam PW = `LSV_B_PW, PFR = `LSV_B_PFR, MDF = `LSV_B_MDF, VGF = `LSV_B_VGF, WAF = `LSV_B_WAF;
    localparam HF = `LSV_B_HF, VHF = `LSV_B_VHF, DRF = `LSV_B_DRF, A2W = `LSV_B_A2W, A2F = `LSV_B_A2F;
    localparam RSW = `LSV_B_RSW, RSF = `LSV_B_RSF, BF = `LSV_B_BF, QF = `LSV_B_QF, QW = `LSV_B_QW;
    localparam DENW = `LSV_B_DENW, KW = `LSV_KW, NF = `LSV_NF, KF = `LSV_KF, EW = `LSV_EW, EF = `LSV_EF;
    localparam KPW = `LSV_KPW, KPF = `LSV_KPF;
    localparam SH_SA = PFR + WAF - A2F, SH_DR = PFR + VGF - DRF, SH_DA = DRF + HF - A2F, SH_RS = PFR + VHF - RSF;
    localparam SH_EA = A2F + MDF - EF, SH_KP = RSF + MDF - KPF, SH_AN = A2F + MDF - BF;
    localparam SH_N0 = QF - NF, SH_T = 2 * QF - BF, SH_K = QF - KF;
    localparam NUMW = DENW + 2;
    localparam XW = 80;                                     // the helpers' working width
    localparam [NUMW-1:0] ONE_Q = {{(NUMW-QF-1){1'b0}}, 1'b1, {QF{1'b0}}};
    localparam [DENW+1:0] ONE_B = {{(DENW+1-BF){1'b0}}, 1'b1, {BF{1'b0}}};
    localparam [QW:0]     KMAX  = (1 << (KW - 1)) - 1;

    // ---- helpers: round half up by s >= 1, saturate to a signed w-bit word, test that range -------------------
    function signed [XW-1:0] rnds;
        input signed [XW-1:0] x;
        input integer s;
        begin
            rnds = (x + ($signed({{(XW-1){1'b0}}, 1'b1}) <<< (s - 1))) >>> s;
        end
    endfunction
    function oob;
        input signed [XW-1:0] x;
        input integer w;
        begin
            oob = (x > (($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1)) - 1)) ||
                  (x < -($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1)));
        end
    endfunction
    function signed [XW-1:0] satw;
        input signed [XW-1:0] x;
        input integer w;
        begin
            if (x > (($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1)) - 1))
                satw = ($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1)) - 1;
            else if (x < -($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1)))
                satw = -($signed({{(XW-1){1'b0}}, 1'b1}) <<< (w - 1));
            else
                satw = x;
        end
    endfunction

    // ---- control -------------------------------------------------------------------------------------------
    localparam [3:0] S_IDLE = 4'd0, S_V = 4'd1, S_E = 4'd2, S_N = 4'd3, S_LI = 4'd5, S_LP = 4'd7;
    reg [3:0] state = S_IDLE;
    reg [4:0] j = 5'd0;
    reg [3:0] stp = 4'd0;
    reg [2:0] lev = 3'd0;
    reg       cur = 1'b0;                     // the bank of the ag RAM holding this level's alpha, gamma
    reg [5:0] nr = 6'd0;                      // divider results received in this phase or level
    assign busy = (state != S_IDLE);
    assign vrom_addr = j;
    wire [5:0] stride = 6'd1 << lev;
    wire has_m = ({1'b0, j} >= stride);
    wire has_p = (({1'b0, j} + stride) < NV);
    wire [4:0] j_m = j - stride[4:0];
    wire [4:0] j_p = j + stride[4:0];
    wire [4:0] jn  = (j == NV - 1) ? j : j + 5'd1;

    wire signed [26:0] r_v = vrom[242:216], r_wa = vrom[215:189], r_wc = vrom[188:162], r_hm = vrom[161:135];
    wire signed [26:0] r_hp = vrom[134:108], r_idm = vrom[107:81], r_idp = vrom[80:54];
    wire signed [26:0] r_vhm = vrom[53:27], r_vhp = vrom[26:0];

    // ---- RAMs: phase V's rows, phase E's A and C, the level coefficients (two banks), a level's quotients ----
    reg              vop_we = 1'b0;
    reg  [143:0]     vop_wdata = 0;
    wire [143:0]     vop_q;
    wire [4:0]       vop_raddr = (state == S_E && stp == 4'd1) ? jn : j;
    ram_sdp #(.DW(144), .AW(5)) u_vop (.clk(clk), .we(vop_we), .waddr(j), .wdata(vop_wdata), .raddr(vop_raddr),
                                       .rdata(vop_q));
    wire signed [A2W-1:0] q_a2 = vop_q[143:108], q_c2 = vop_q[107:72];
    wire signed [RSW-1:0] q_rvm = vop_q[71:36], q_rvp = vop_q[35:0];

    reg               ac_we = 1'b0;
    reg  [2*DENW-1:0] ac_wdata = 0;
    wire [2*DENW-1:0] ac_q;
    ram_sdp #(.DW(2*DENW), .AW(5)) u_ac (.clk(clk), .we(ac_we), .waddr(j), .wdata(ac_wdata), .raddr(j),
                                         .rdata(ac_q));

    reg              ag_we = 1'b0;
    reg  [5:0]       ag_waddr = 0;
    reg  [2*QW-1:0]  ag_wdata = 0;
    reg  [4:0]       ag_rj;
    wire [2*QW-1:0]  ag_q;
    ram_sdp #(.DW(2*QW), .AW(6)) u_ag (.clk(clk), .we(ag_we), .waddr(ag_waddr), .wdata(ag_wdata),
                                       .raddr({cur, ag_rj}), .rdata(ag_q));
    wire [QW-1:0] ag_al = ag_q[2*QW-1:QW], ag_ga = ag_q[QW-1:0];
    always @(*) begin
        ag_rj = j;
        if (state == S_LI || state == S_LP)
            case (stp)
                4'd0: ag_rj = j_m;
                4'd1: ag_rj = j_p;
                default: ag_rj = j;
            endcase
    end

    reg              kr_we = 1'b0;
    reg  [4:0]       kr_waddr = 0;
    reg  [3*QW-1:0]  kr_wdata = 0;
    wire [3*QW-1:0]  kr_q;
    ram_sdp #(.DW(3*QW), .AW(5)) u_kr (.clk(clk), .we(kr_we), .waddr(kr_waddr), .wdata(kr_wdata), .raddr(j),
                                       .rdata(kr_q));
    wire [QW-1:0] kr_kc = kr_q[3*QW-1:2*QW], kr_k1 = kr_q[2*QW-1:QW], kr_k2 = kr_q[QW-1:0];

    // ---- multipliers, normaliser, divider ---------------------------------------------------------------------
    reg  signed [A2W-1:0]  m_a;
    reg  signed [26:0]     m_b;
    wire signed [A2W+26:0] m_p;
    mul_pipe #(.AW(A2W), .BW(27)) u_m (.clk(clk), .a(m_a), .b(m_b), .p(m_p));
    reg  [QW-1:0] l_a, l_b;
    wire signed [2*QW+1:0] l_p;
    mul_pipe #(.AW(QW + 1), .BW(QW + 1)) u_ml (.clk(clk), .a({1'b0, l_a}), .b({1'b0, l_b}), .p(l_p));
    wire [2*QW-1:0] l_pu = l_p[2*QW-1:0];                  // the operands are non-negative and < 2^QW
    reg  signed [63:0] n_x;
    reg  signed [11:0] n_e;
    wire signed [26:0] n_m;
    wire signed [9:0]  n_eo;
    wire n_ov;
    lf_norm #(.XW(64), .EW(12)) u_n (.clk(clk), .x(n_x), .e(n_e), .mo(n_m), .eo(n_eo), .ovf(n_ov));
    reg              dv_valid = 1'b0;
    reg [NUMW-1:0]   dv_n1 = 0, dv_n2 = 0, dv_n3 = 0;
    reg [DENW-1:0]   dv_d = 1;
    wire             dq_valid, dq_ovf;
    wire [QW-1:0]    dq1, dq2, dq3;
    lsv_div3_seq #(.NW(NUMW), .DW(DENW), .QW(QW), .SH(BF)) u_div (
        .clk(clk), .rst(rst), .in_valid(dv_valid), .n1(dv_n1), .n2(dv_n2), .n3(dv_n3), .d(dv_d), .busy(),
        .out_valid(dq_valid), .q1(dq1), .q2(dq2), .q3(dq3), .ovf(dq_ovf));

    // ---- phase registers ------------------------------------------------------------------------------------
    reg signed [XW-1:0]   sa = 0, sc = 0, da = 0, dc = 0, ua = 0;
    reg signed [PW-1:0]   drift = 0;
    reg signed [RSW-1:0]  rxvm_r = 0, rxvp_r = 0;
    reg signed [A2W-1:0]  a2_r = 0, c2_r = 0, a2n_r = 0;
    reg signed [RSW-1:0]  rvm_r = 0, rvp_r = 0;
    reg [36:0]            e_vdt = 0, e_s = 0, e_al = 0;
    reg signed [EW-1:0]   e_ea = 0, e_ec = 0;
    reg signed [KPW-1:0]  e_kp = 0, e_km = 0;
    reg [DENW-1:0]        e_a = 0;
    reg [QW-1:0]          gam = 0, alp = 0, al_c = 0, ga_c = 0, alm = 0, gap = 0, aln = 0;
    reg [2*QW:0]          t1 = 0;

    initial begin
        done = 1'b0; err = 1'b0; ct_we = 1'b0; ct_addr = 0; ct_data = 0; st_we = 1'b0; st_addr = 0; st_data = 0;
        vt_we = 1'b0; vt_sel = 0; vt_j = 0; vt_data = 0;
    end

    // operands of the multipliers and the normaliser by state and step (a product is there 3 steps later, the
    // normaliser's result 3 steps after its input)
    wire signed [A2W-1:0] x_wa = r_wa, x_wc = r_wc, x_v = r_v, x_vhm = r_vhm, x_vhp = r_vhp, x_dr = drift;
    // al (step 10), be (11) before 2^e (the interface system's top interface is empty; the node system's top
    // node is not)
    wire signed [62:0] ab_w = ((j == NV - 1 && !seg_bwd) || m_p < 0) ? 63'sd0 : m_p;
    always @(*) begin
        m_a = 0; m_b = 0;
        l_a = 0; l_b = 0;
        n_x = 0; n_e = 0;
        case (state)
            S_V: case (stp)
                4'd1:  begin m_a = x_wa;  m_b = p_s2;  end
                4'd2:  begin m_a = x_wc;  m_b = p_s2;  end
                4'd3:  begin m_a = x_v;   m_b = p_kap; end
                4'd4:  begin m_a = x_vhm; m_b = p_rx;  end
                4'd5:  begin m_a = x_vhp; m_b = p_rx;  end
                4'd7:  begin m_a = x_dr;  m_b = r_hm;  end
                4'd8:  begin m_a = x_dr;  m_b = r_hp;  end
                4'd9:  begin m_a = x_dr;  m_b = r_idm; end
                4'd10: begin m_a = x_dr;  m_b = r_idp; end
                default: ;
            endcase
            S_E: begin
                case (stp)
                    4'd1: begin m_a = x_v;   m_b = seg_mdt; end
                    4'd2: begin m_a = x_v;   m_b = seg_thm; end
                    4'd3: begin m_a = a2_r;  m_b = seg_mdt; end
                    4'd4: begin m_a = c2_r;  m_b = seg_mdt; end
                    4'd5: begin m_a = rvp_r; m_b = seg_mdt; end
                    4'd6: begin m_a = rvm_r; m_b = seg_mdt; end
                    4'd7: begin m_a = seg_bwd ? a2_r : c2_r;  m_b = seg_thm; end    // node m's coupling below
                    4'd8: begin m_a = seg_bwd ? c2_r : a2n_r; m_b = seg_thm; end    // and above
                    default: ;
                endcase
                case (stp)
                    4'd4:  begin n_x = m_p;  n_e = -(VGF + MDF); end
                    4'd5:  begin n_x = m_p;  n_e = -(VGF + MDF) - $signed({7'd0, seg_e}); end
                    4'd10: begin n_x = ab_w; n_e = -(A2F + MDF) - $signed({7'd0, seg_e}); end
                    4'd11: begin n_x = ab_w; n_e = -(A2F + MDF) - $signed({7'd0, seg_e}); end
                    default: ;
                endcase
            end
            S_LI: case (stp)
                4'd3: begin l_a = ag_al; l_b = gam; end
                4'd4: begin l_a = ga_c;  l_b = alp; end
                default: ;
            endcase
            S_LP: case (stp)
                4'd2: begin l_a = kr_k1; l_b = alm; end
                4'd3: begin l_a = kr_k2; l_b = gap; end
                default: ;
            endcase
            default: ;
        endcase
    end

    // phase V: the central / upwind choice (uc is this step's product)
    wire signed [XW-1:0] uc  = rnds(m_p, SH_DA);
    wire signed [XW-1:0] ac  = sa + da;
    wire signed [XW-1:0] cc  = sc + dc;
    wire central = (ac >= 0) && (cc >= 0);
    wire signed [XW-1:0] a2w = central ? ac : (drift >= 0) ? sa : (sa - ua);
    wire signed [XW-1:0] c2w = central ? cc : (drift >= 0) ? (sc + uc) : sc;
    wire signed [XW-1:0] a2s = satw(a2w, A2W), c2s = satw(c2w, A2W);
    wire signed [XW-1:0] drw = rnds(($signed({{(XW-27){p_kth[26]}}, p_kth}) <<< VGF) - m_p, SH_DR);
    wire signed [XW-1:0] rsw = rnds(m_p, SH_RS);
    // phase E: the fixed tables; A or C = rnd(al or be before 2^e, SH_AN + e)
    wire signed [XW-1:0] eaw = rnds(m_p, SH_EA);
    wire signed [XW-1:0] kpw = rnds(m_p, SH_KP);
    wire [5:0]  sh_ab = SH_AN + seg_e;
    wire [63:0] ab_r  = ({1'b0, ab_w} + (64'd1 << (sh_ab - 6'd1))) >> sh_ab;
    // phase N: B = 1 + A + C
    wire [DENW-1:0] q_a = ac_q[2*DENW-1:DENW], q_c = ac_q[DENW-1:0];
    wire [DENW+1:0] bn  = ONE_B + {2'b00, q_a} + {2'b00, q_c};
    wire bn_hi = (bn[DENW+1:DENW] != 2'b00);
    wire [DENW-1:0] bn_c = bn_hi ? {DENW{1'b1}} : bn[DENW-1:0];
    // phase L: dd = 1 - rnd(t, 2QF - BF), t = al gam + ga alp
    wire [2*QW:0]  t_sum = t1 + {1'b0, l_pu};
    wire [2*QW:0]  t_r   = (t_sum + ({{(2*QW){1'b0}}, 1'b1} << (SH_T - 1))) >> SH_T;
    wire signed [2*QW+1:0] dd_w = $signed({{(2*QW+1-BF){1'b0}}, 1'b1, {BF{1'b0}}}) - $signed({1'b0, t_r});
    wire dd_lo = (dd_w <= 0);
    wire dd_hi = (dd_w >= $signed({{(2*QW+1-DENW){1'b0}}, 1'b1, {DENW{1'b0}}}));
    wire [DENW-1:0] dd_c = dd_lo ? {{(DENW-1){1'b0}}, 1'b1} : dd_hi ? {DENW{1'b1}} : dd_w[DENW-1:0];
    // the next level's coefficient: satu(rnd(K q * neighbour, QF), QW)
    wire [2*QW:0] ln_r = ({1'b0, l_pu} + ({{(2*QW){1'b0}}, 1'b1} << (QF - 1))) >> QF;
    wire ln_ov = |ln_r[2*QW:QW];
    wire [QW-1:0] ln_c = ln_ov ? {QW{1'b1}} : ln_r[QW-1:0];
    // quotients rounded to the table formats (non-negative: only the upper clamp)
    wire [QW:0] q1r = ({1'b0, dq1}   + ({{QW{1'b0}}, 1'b1} << (SH_N0 - 1))) >> SH_N0;
    wire [QW:0] kcr = ({1'b0, kr_kc} + ({{QW{1'b0}}, 1'b1} << (SH_K - 1))) >> SH_K;
    wire [QW:0] k1r = ({1'b0, kr_k1} + ({{QW{1'b0}}, 1'b1} << (SH_K - 1))) >> SH_K;
    wire [QW:0] k2r = ({1'b0, kr_k2} + ({{QW{1'b0}}, 1'b1} << (SH_K - 1))) >> SH_K;
    wire q1_ov = (q1r > KMAX), kc_ov = (kcr > KMAX), k1_ov = (k1r > KMAX), k2_ov = (k2r > KMAX);
    wire [KW-1:0] q1s = q1_ov ? KMAX[KW-1:0] : q1r[KW-1:0];
    wire [KW-1:0] kcs = kc_ov ? KMAX[KW-1:0] : kcr[KW-1:0];
    wire [KW-1:0] k1s = k1_ov ? KMAX[KW-1:0] : k1r[KW-1:0];
    wire [KW-1:0] k2s = k2_ov ? KMAX[KW-1:0] : k2r[KW-1:0];

    always @(posedge clk) begin
        done     <= 1'b0;
        ct_we    <= 1'b0;
        st_we    <= 1'b0;
        vt_we    <= 1'b0;
        vop_we   <= 1'b0;
        ac_we    <= 1'b0;
        ag_we    <= 1'b0;
        kr_we    <= 1'b0;
        dv_valid <= 1'b0;
        if (err_clear) err <= 1'b0;
        // the divider's results, in order (phase L's come back while its lines are still being issued)
        if (dq_valid) begin
            nr <= nr + 6'd1;
            if (state == S_N) begin
                vt_we <= 1'b1; vt_sel <= 3'd1; vt_j <= nr[4:0]; vt_data <= {54'd0, q1s};
                if (q1_ov | dq_ovf) err <= 1'b1;
                ag_we <= 1'b1; ag_waddr <= {1'b0, nr[4:0]};
                ag_wdata <= {(nr[4:0] == 5'd0) ? {QW{1'b0}} : dq2, dq3};
            end else begin
                kr_we <= 1'b1; kr_waddr <= nr[4:0]; kr_wdata <= {dq1, dq2, dq3};
                if (dq_ovf) err <= 1'b1;
            end
        end
        if (rst) begin
            state <= S_IDLE;
        end else case (state)
            // ------------------------------------------------------------------------------------------------
            S_IDLE: begin
                j <= 5'd0; stp <= 4'd0; lev <= 3'd0; cur <= 1'b0; nr <= 6'd0;
                if (start_v) state <= S_V;
                else if (start_seg) state <= S_E;
            end
            // ---- V: 15 steps a line; the ROM row is there from step 1 --------------------------------------
            S_V: begin
                stp <= stp + 4'd1;
                case (stp)
                    4'd4:  sa <= rnds(m_p, SH_SA);
                    4'd5:  sc <= rnds(m_p, SH_SA);
                    4'd6:  begin drift <= satw(drw, PW); if (oob(drw, PW)) err <= 1'b1; end
                    4'd7:  begin rxvm_r <= satw(rsw, RSW); if (oob(rsw, RSW)) err <= 1'b1; end
                    4'd8:  begin rxvp_r <= satw(rsw, RSW); if (oob(rsw, RSW)) err <= 1'b1; end
                    4'd10: da <= rnds(m_p, SH_DA);
                    4'd11: dc <= rnds(m_p, SH_DA);
                    4'd12: ua <= rnds(m_p, SH_DA);
                    4'd13: begin
                        vop_we <= 1'b1;
                        vop_wdata <= {a2s[A2W-1:0], c2s[A2W-1:0], rxvm_r, rxvp_r};
                        if (oob(a2w, A2W) || oob(c2w, A2W)) err <= 1'b1;
                    end
                    4'd14: begin
                        stp <= 4'd0;
                        if (j == NV - 1) begin state <= S_IDLE; done <= 1'b1; end
                        else j <= j + 5'd1;
                    end
                    default: ;
                endcase
            end
            // ---- E: 15 steps a line ------------------------------------------------------------------------
            S_E: begin
                stp <= stp + 4'd1;
                case (stp)
                    4'd1:  begin a2_r <= q_a2; c2_r <= q_c2; rvm_r <= q_rvm; rvp_r <= q_rvp; end
                    4'd2:  a2n_r <= q_a2;
                    4'd6:  begin e_ea <= satw(eaw, EW); if (oob(eaw, EW)) err <= 1'b1; end
                    4'd7:  begin e_ec <= satw(eaw, EW); if (oob(eaw, EW)) err <= 1'b1; e_vdt <= {n_m, n_eo}; end
                    4'd8:  begin e_kp <= satw(kpw, KPW); if (oob(kpw, KPW)) err <= 1'b1; e_s <= {n_m, n_eo}; end
                    4'd9:  begin e_km <= satw(-kpw, KPW); if (oob(-kpw, KPW)) err <= 1'b1; end
                    4'd10: e_a <= ab_r[DENW-1:0];
                    4'd11: begin ac_we <= 1'b1; ac_wdata <= {e_a, ab_r[DENW-1:0]}; end
                    4'd13: e_al <= {n_m, n_eo};
                    4'd14: begin
                        ct_we <= 1'b1; ct_addr <= j; ct_data <= {e_vdt, e_ec, e_ea, e_kp, e_km};
                        st_we <= 1'b1; st_addr <= j; st_data <= e_s;
                        vt_we <= 1'b1; vt_sel <= 3'd0; vt_j <= j; vt_data <= {7'd0, e_al, n_m, n_eo};
                        stp <= 4'd0;
                        if (j == NV - 1) begin state <= S_N; j <= 5'd0; stp <= 4'd0; end
                        else j <= j + 5'd1;
                    end
                    default: ;
                endcase
            end
            // ---- N: per line, read A and C, divide, wait for the quotients (collected above) --------------
            S_N: case (stp)
                4'd0: stp <= 4'd1;                     // A, C of line j are read
                4'd1: begin
                    dv_valid <= 1'b1;
                    dv_n1 <= ONE_Q;
                    dv_n2 <= {q_a, 2'b00};
                    dv_n3 <= {q_c, 2'b00};
                    dv_d  <= bn_c;
                    if (bn_hi) err <= 1'b1;
                    stp <= 4'd2;
                end
                default: if (nr == {1'b0, j} + 6'd1) begin   // its quotients are in
                    stp <= 4'd0;
                    if (j == NV - 1) begin state <= S_LI; j <= 5'd0; nr <= 6'd0; end
                    else j <= j + 5'd1;
                end
            endcase
            // ---- L, per level: per line t, dd and its division (8 steps and the wait), then per line the
            //      tables and the next level's alpha and gamma (7 steps) --------------------------------------
            S_LI: begin
                stp <= stp + 4'd1;
                case (stp)
                    4'd1: gam <= has_m ? ag_ga : {QW{1'b0}};
                    4'd2: alp <= has_p ? ag_al : {QW{1'b0}};
                    4'd3: begin al_c <= ag_al; ga_c <= ag_ga; end
                    4'd6: t1 <= {1'b0, l_pu};
                    4'd7: begin
                        dv_valid <= 1'b1;
                        dv_n1 <= ONE_Q;
                        dv_n2 <= {{(NUMW-QW){1'b0}}, al_c};
                        dv_n3 <= {{(NUMW-QW){1'b0}}, ga_c};
                        dv_d  <= dd_c;
                        if (dd_lo | dd_hi) err <= 1'b1;
                    end
                    4'd8: begin
                        stp <= 4'd8;
                        if (nr == {1'b0, j} + 6'd1) begin    // its quotients are in
                            stp <= 4'd0;
                            if (j == NV - 1) begin state <= S_LP; j <= 5'd0; end
                            else j <= j + 5'd1;
                        end
                    end
                    default: ;
                endcase
            end
            S_LP: begin
                stp <= stp + 4'd1;
                case (stp)
                    4'd1: begin
                        alm <= has_m ? ag_al : {QW{1'b0}};
                        vt_we <= 1'b1; vt_sel <= 3'd2 + lev; vt_j <= j; vt_data <= {kcs, k1s, k2s};
                        if (kc_ov | k1_ov | k2_ov) err <= 1'b1;
                    end
                    4'd2: gap <= has_p ? ag_ga : {QW{1'b0}};
                    4'd5: begin aln <= ln_c; if (ln_ov) err <= 1'b1; end
                    4'd6: begin
                        ag_we <= 1'b1; ag_waddr <= {~cur, j}; ag_wdata <= {aln, ln_c};
                        if (ln_ov) err <= 1'b1;
                        stp <= 4'd0;
                        if (j == NV - 1) begin
                            j <= 5'd0;
                            cur <= ~cur;
                            if (lev == 3'd4) begin state <= S_IDLE; done <= 1'b1; end
                            else begin lev <= lev + 3'd1; state <= S_LI; nr <= 6'd0; end
                        end else j <= j + 5'd1;
                    end
                    default: ;
                endcase
            end
            default: state <= S_IDLE;
        endcase
    end
endmodule
`default_nettype wire

// Three unsigned fixed-point quotients sharing one denominator (div3_pipe's function, one quotient bit a clock):
//   q_k = floor(n_k 2^SH / d), QW bits; all ones and ovf if it does not fit.
// A request is taken when idle (in_valid while busy is ignored); the quotients come QW + 1 clocks later.
`default_nettype none
module lsv_div3_seq #(
    parameter NW = 48,
    parameter DW = 46,
    parameter QW = 32,
    parameter SH = 28
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          in_valid,
    input  wire [NW-1:0] n1,
    input  wire [NW-1:0] n2,
    input  wire [NW-1:0] n3,
    input  wire [DW-1:0] d,
    output wire          busy,
    output reg           out_valid,
    output reg  [QW-1:0] q1,
    output reg  [QW-1:0] q2,
    output reg  [QW-1:0] q3,
    output reg           ovf
);
    localparam PS = QW - 1 - SH;          // the denominator's pre-shift (div3_pipe)
    localparam PW = DW + PS;
    localparam RW = PW + 1;
    reg [RW-1:0] r1 = 0, r2 = 0, r3 = 0;
    reg [PW-1:0] dp = 0;
    reg [QW-1:0] a1 = 0, a2 = 0, a3 = 0;
    reg [2:0]    of = 3'b000;
    reg [5:0]    cnt = 6'd0;
    reg          run = 1'b0;
    assign busy = run;
    initial begin out_valid = 1'b0; q1 = 0; q2 = 0; q3 = 0; ovf = 1'b0; end
    wire [PW:0] d_x2 = {d, {(PS+1){1'b0}}};
    // step cnt: compare the remainder (doubled after the first step) with Dp
    wire [RW:0] x1 = (cnt == 6'd0) ? {1'b0, r1} : {r1, 1'b0};
    wire [RW:0] x2 = (cnt == 6'd0) ? {1'b0, r2} : {r2, 1'b0};
    wire [RW:0] x3 = (cnt == 6'd0) ? {1'b0, r3} : {r3, 1'b0};
    wire [RW+1:0] y1 = {1'b0, x1} - {{(RW+2-PW){1'b0}}, dp};
    wire [RW+1:0] y2 = {1'b0, x2} - {{(RW+2-PW){1'b0}}, dp};
    wire [RW+1:0] y3 = {1'b0, x3} - {{(RW+2-PW){1'b0}}, dp};
    wire g1 = ~y1[RW+1], g2 = ~y2[RW+1], g3 = ~y3[RW+1];
    wire [QW-1:0] a1n = {a1[QW-2:0], g1}, a2n = {a2[QW-2:0], g2}, a3n = {a3[QW-2:0], g3};
    always @(posedge clk) begin
        out_valid <= 1'b0;
        if (rst) begin
            run <= 1'b0;
        end else if (!run) begin
            if (in_valid) begin
                r1  <= {{(RW-NW){1'b0}}, n1};
                r2  <= {{(RW-NW){1'b0}}, n2};
                r3  <= {{(RW-NW){1'b0}}, n3};
                dp  <= {d, {PS{1'b0}}};
                a1  <= {QW{1'b0}};
                a2  <= {QW{1'b0}};
                a3  <= {QW{1'b0}};
                of  <= {({1'b0, n3} >= d_x2), ({1'b0, n2} >= d_x2), ({1'b0, n1} >= d_x2)};
                cnt <= 6'd0;
                run <= 1'b1;
            end
        end else begin
            r1  <= g1 ? y1[RW-1:0] : x1[RW-1:0];
            r2  <= g2 ? y2[RW-1:0] : x2[RW-1:0];
            r3  <= g3 ? y3[RW-1:0] : x3[RW-1:0];
            a1  <= a1n;
            a2  <= a2n;
            a3  <= a3n;
            cnt <= cnt + 6'd1;
            if (cnt == QW - 1) begin
                run <= 1'b0;
                out_valid <= 1'b1;
                q1  <= of[0] ? {QW{1'b1}} : a1n;
                q2  <= of[1] ? {QW{1'b1}} : a2n;
                q3  <= of[2] ? {QW{1'b1}} : a3n;
                ovf <= |of;
            end
        end
    end
endmodule
`default_nettype wire
