// On-chip table builder.
//
// Turns four model scalars (per solve) and one schedule entry (per segment)
// into every coefficient table of the datapath.  Bit-exact specification:
// model/builder_fixed.py.
//
//   phase V  (start_v, once per solve)
//       rows of the v operator from sigma^2, kappa*theta, kappa and the
//       v-grid ROM: central differences where they give an M-matrix, upwind
//       drift otherwise.  Also rho*sigma*v*d/dv for the mixed term.
//   phases E, N, L, X  (start_seg, once per schedule segment)
//       E  explicit tables scaled by dt*2^e, and s_j = theta*dt*2^e*v_j
//       N  row-normalise I - theta*dt*A2            -> N0, al, ga
//       L  six PCR levels                           -> KC, K1, K2 per level
//       X  Thomas factors of I - theta*dt*v_j*L1    -> P, Q, CP for all (i, j)
//
// V, E, N and L are sequential micro-programs on one shared multiplier
// (they touch 64 rows; speed is irrelevant).  X is a streaming pipeline, one
// table entry per clock, with the cp recurrence closed through a delay line
// exactly like the forward sweep it prepares.  All divisions go through one
// pipelined tri-divider (three numerators, one denominator).
//
// Cost per segment: about 16k clocks, of which 8.2k are phase X.
`include "pde_defs.vh"
`default_nettype none
module pde_builder (
    input  wire                         clk,
    input  wire                         rst,
    // host scalars, Q5.21
    input  wire signed [`PDE_B_PW-1:0]  p_s2,      // sigma^2
    input  wire signed [`PDE_B_PW-1:0]  p_kth,     // kappa * theta
    input  wire signed [`PDE_B_PW-1:0]  p_kap,     // kappa
    input  wire signed [`PDE_B_PW-1:0]  p_rs,      // rho * sigma
    input  wire [`PDE_LNPROF-1:0]       grid_sel,  // x-grid profile
    // current schedule segment
    input  wire [3:0]                   seg_e,     // block exponent
    input  wire signed [`PDE_B_PW-1:0]  seg_mdt,   // dt * 2^e          Q1.25
    input  wire signed [`PDE_B_PW-1:0]  seg_thm,   // theta * dt * 2^e  Q1.25
    // control
    input  wire                         start_v,
    input  wire                         start_seg,
    output wire                         busy,
    output reg                          done,      // pulse
    output reg                          err,       // sticky: a table word clamped
    input  wire                         err_clear,
    // table write ports
    output reg                          xt_we,
    output reg  [`PDE_AW-1:0]           xt_waddr,
    output reg  [3*`PDE_TW-1:0]         xt_wdata,
    output reg                          et_we,
    output reg  [`PDE_LNV-1:0]          et_waddr,
    output reg  [5*`PDE_CW-1:0]         et_wdata,
    output reg                          n0_we,
    output reg  [`PDE_LNV-1:0]          n0_waddr,
    output reg  [`PDE_KW-1:0]           n0_wdata,
    output reg  [`PDE_LEVELS-1:0]       kt_we,
    output reg  [`PDE_LNV-1:0]          kt_waddr,
    output reg  [3*`PDE_KW-1:0]         kt_wdata
);
    localparam NV     = `PDE_NV;
    localparam LNV    = `PDE_LNV;
    localparam AW     = `PDE_AW;
    localparam LEVELS = `PDE_LEVELS;
    localparam CW     = `PDE_CW;
    localparam TW     = `PDE_TW;
    localparam KW     = `PDE_KW;
    localparam PW     = `PDE_B_PW;
    localparam A2W    = `PDE_B_A2W;
    localparam RSW    = `PDE_B_RSW;
    localparam BF     = `PDE_B_BF;
    localparam QF     = `PDE_B_QF;
    localparam QW     = `PDE_B_QW;
    localparam DENW   = `PDE_B_DENW;
    localparam NUMW   = DENW + 2;                       // numerator: QF = BF + 2 fraction bits
    localparam MW     = A2W + PW;                       // shared multiplier product
    // shift amounts (see builder_fixed.py)
    localparam SH_SA  = `PDE_B_PFR + `PDE_B_WAF - `PDE_B_A2F;
    localparam SH_DR  = `PDE_B_PFR + `PDE_B_VGF - `PDE_B_DRF;
    localparam SH_DA  = `PDE_B_DRF + `PDE_B_HF  - `PDE_B_A2F;
    localparam SH_RS  = `PDE_B_PFR + `PDE_B_VHF - `PDE_B_RSF;
    localparam SH_VDT = `PDE_B_VGF + `PDE_B_MDF - `PDE_VF;
    localparam SH_EA  = `PDE_B_A2F + `PDE_B_MDF - `PDE_EF;
    localparam SH_MM  = `PDE_B_RSF + `PDE_B_MDF - `PDE_MF;
    localparam SH_SV  = `PDE_B_VGF + `PDE_B_MDF - `PDE_B_SVF;
    localparam SH_AN  = `PDE_B_A2F + `PDE_B_MDF - BF;   // plus e
    localparam SH_N0  = QF - `PDE_NF;
    localparam SH_T   = 2*QF - BF;
    localparam SH_K   = QF - `PDE_KF;
    localparam SH_AX  = `PDE_B_SVF + `PDE_LF0 - BF;     // plus e, plus the row's lsh
    localparam SH_P   = QF - `PDE_TF;
    localparam TF     = `PDE_TF;
    localparam XPW    = PW + CW;                        // s_j * l_i product
    localparam XAW    = DENW + 1;                       // A, C in phase X (signed, clamped to [0, 2^DENW))
    localparam OMW    = TW + 1;                         // 1 - cp
    localparam CPD    = NV - 40;                        // cp feedback delay, see phase X

    localparam [3:0] B_IDLE = 4'd0, B_V = 4'd1, B_EN = 4'd2, B_NW = 4'd3,
                     B_LI = 4'd4, B_LW = 4'd5, B_LP = 4'd6, B_X = 4'd7, B_XW = 4'd8;

    reg [3:0]      state;
    reg [LNV-1:0]  j;
    reg [3:0]      st;
    reg [2:0]      lev;
    reg            cur;                 // which al/ga RAM holds the current level
    reg [LNV:0]    jr;                  // divider results received in this phase
    assign busy = (state != B_IDLE);

    wire [LNV:0]   stride = {{LNV{1'b0}}, 1'b1} << lev;
    wire           has_m  = ({1'b0, j} >= stride);                 // j - s >= 0
    wire [LNV+1:0] j_plus = {2'b00, j} + {1'b0, stride};
    wire           has_p  = (j_plus < NV);                         // j + s < NV
    wire [LNV-1:0] j_m    = j - stride[LNV-1:0];
    wire [LNV-1:0] j_p    = j + stride[LNV-1:0];

    // ------------------------------------------------------------------
    // v-grid ROM and the per-solve row store
    // ------------------------------------------------------------------
    wire [9*PW-1:0] vr_q;
    pde_vgrid_rom u_vrom (.clk(clk), .addr(j), .q(vr_q));
    wire signed [PW-1:0] r_v   = vr_q[9*PW-1:8*PW];
    wire signed [PW-1:0] r_wa  = vr_q[8*PW-1:7*PW];
    wire signed [PW-1:0] r_wc  = vr_q[7*PW-1:6*PW];
    wire signed [PW-1:0] r_hm  = vr_q[6*PW-1:5*PW];
    wire signed [PW-1:0] r_hp  = vr_q[5*PW-1:4*PW];
    wire signed [PW-1:0] r_idm = vr_q[4*PW-1:3*PW];
    wire signed [PW-1:0] r_idp = vr_q[3*PW-1:2*PW];
    wire signed [PW-1:0] r_vhm = vr_q[2*PW-1:PW];
    wire signed [PW-1:0] r_vhp = vr_q[PW-1:0];

    reg                      vop_we;
    reg  [2*A2W+2*RSW-1:0]   vop_wdata;
    wire [2*A2W+2*RSW-1:0]   vop_q;
    ram_sdp #(.DW(2*A2W+2*RSW), .AW(LNV)) u_vop (
        .clk(clk), .we(vop_we), .waddr(j), .wdata(vop_wdata), .raddr(j), .rdata(vop_q));
    wire signed [A2W-1:0] o_a2   = vop_q[2*A2W+2*RSW-1:A2W+2*RSW];
    wire signed [A2W-1:0] o_c2   = vop_q[A2W+2*RSW-1:2*RSW];
    wire signed [RSW-1:0] o_rsvm = vop_q[2*RSW-1:RSW];
    wire signed [RSW-1:0] o_rsvp = vop_q[RSW-1:0];

    // ------------------------------------------------------------------
    // shared multiplier (phases V, E, N):  A2W x PW
    // ------------------------------------------------------------------
    reg  signed [A2W-1:0] m_a;
    reg  signed [PW-1:0]  m_b;
    wire signed [MW-1:0]  m_p;
    mul_pipe #(.AW(A2W), .BW(PW)) u_m (.clk(clk), .a(m_a), .b(m_b), .p(m_p));

    reg signed [PW-1:0] drift;
    wire signed [A2W-1:0] x_v     = r_v;        // sign-extensions to the multiplier width
    wire signed [A2W-1:0] x_wa    = r_wa;
    wire signed [A2W-1:0] x_wc    = r_wc;
    wire signed [A2W-1:0] x_vhm   = r_vhm;
    wire signed [A2W-1:0] x_vhp   = r_vhp;
    wire signed [A2W-1:0] x_drift = drift;

    always @(*) begin
        m_a = {A2W{1'b0}};
        m_b = {PW{1'b0}};
        if (state == B_V) begin
            case (st)
                4'd1:  begin m_a = x_wa;    m_b = p_s2;  end
                4'd2:  begin m_a = x_wc;    m_b = p_s2;  end
                4'd3:  begin m_a = x_v;     m_b = p_kap; end
                4'd4:  begin m_a = x_vhm;   m_b = p_rs;  end
                4'd5:  begin m_a = x_vhp;   m_b = p_rs;  end
                4'd7:  begin m_a = x_drift; m_b = r_hm;  end
                4'd8:  begin m_a = x_drift; m_b = r_hp;  end
                4'd9:  begin m_a = x_drift; m_b = r_idm; end
                4'd10: begin m_a = x_drift; m_b = r_idp; end
                default: ;
            endcase
        end else if (state == B_EN) begin
            case (st)
                4'd1: begin m_a = x_v;    m_b = seg_mdt; end
                4'd2: begin m_a = o_a2;   m_b = seg_mdt; end
                4'd3: begin m_a = o_c2;   m_b = seg_mdt; end
                4'd4: begin m_a = o_rsvm; m_b = seg_mdt; end
                4'd5: begin m_a = o_rsvp; m_b = seg_mdt; end
                4'd6: begin m_a = x_v;    m_b = seg_thm; end
                4'd7: begin m_a = o_a2;   m_b = seg_thm; end
                4'd8: begin m_a = o_c2;   m_b = seg_thm; end
                default: ;
            endcase
        end
    end

    // rounded views of the product
    wire signed [MW-SH_SA:0] mp_sa;                       // sigma^2 * w      -> A2F
    wire signed [MW-SH_DA:0] mp_da;                       // drift * weight   -> A2F
    wire signed [RSW-1:0]    mp_rs;   wire mp_rs_ov;      // rho*sigma*v*h    -> RSF
    wire signed [CW-1:0]     mp_vdt;  wire mp_vdt_ov;     // v * mdt (also s_j: same shift)
    wire signed [CW-1:0]     mp_ea;   wire mp_ea_ov;      // a2 * mdt
    wire signed [CW-1:0]     mp_mm;   wire mp_mm_ov;      // rsv * mdt
    rnd_sat #(.IW(MW), .SH(SH_SA),  .OW(MW+1-SH_SA)) u_r1 (.x(m_p), .y(mp_sa),  .ovf());
    rnd_sat #(.IW(MW), .SH(SH_DA),  .OW(MW+1-SH_DA)) u_r2 (.x(m_p), .y(mp_da),  .ovf());
    rnd_sat #(.IW(MW), .SH(SH_RS),  .OW(RSW))        u_r3 (.x(m_p), .y(mp_rs),  .ovf(mp_rs_ov));
    rnd_sat #(.IW(MW), .SH(SH_VDT), .OW(CW))         u_r4 (.x(m_p), .y(mp_vdt), .ovf(mp_vdt_ov));
    rnd_sat #(.IW(MW), .SH(SH_EA),  .OW(CW))         u_r5 (.x(m_p), .y(mp_ea),  .ovf(mp_ea_ov));
    rnd_sat #(.IW(MW), .SH(SH_MM),  .OW(CW))         u_r6 (.x(m_p), .y(mp_mm),  .ovf(mp_mm_ov));

    // drift = kappa*theta - kappa*v
    wire signed [MW:0]   dr_w = $signed({p_kth, {`PDE_B_VGF{1'b0}}}) - m_p;
    wire signed [PW-1:0] dr_s;
    wire                 dr_ov;
    rnd_sat #(.IW(MW+1), .SH(SH_DR), .OW(PW)) u_r7 (.x(dr_w), .y(dr_s), .ovf(dr_ov));

    // theta*dt*a2 : >> e, round, clamp at zero
    wire signed [MW-1:0]     mp_e = m_p >>> seg_e;
    wire signed [MW-SH_AN:0] mp_an;
    rnd_sat #(.IW(MW), .SH(SH_AN), .OW(MW+1-SH_AN)) u_r8 (.x(mp_e), .y(mp_an), .ovf());
    wire [DENW-1:0] an_c = mp_an[MW-SH_AN] ? {DENW{1'b0}} : mp_an[DENW-1:0];

    // phase V row registers and the central / upwind choice
    reg signed [MW-SH_SA:0] sa, sc;
    reg signed [MW-SH_DA:0] da, dc, ua;
    reg signed [RSW-1:0]    rsvm_r, rsvp_r;
    wire signed [MW:0] ac = sa + da;
    wire signed [MW:0] cc = sc + dc;
    wire central = ~ac[MW] & ~cc[MW];
    wire signed [MW:0] a2_w = central ? ac : (drift[PW-1] ? (sa - ua) : sa);
    wire signed [MW:0] c2_w = central ? cc : (drift[PW-1] ? sc : (sc + mp_da));   // mp_da = uc at st 13
    wire signed [A2W-1:0] a2_s, c2_s;
    wire                  a2_ov, c2_ov;
    sat #(.IW(MW+1), .OW(A2W)) u_sa2 (.x(a2_w), .y(a2_s), .ovf(a2_ov));
    sat #(.IW(MW+1), .OW(A2W)) u_sc2 (.x(c2_w), .y(c2_s), .ovf(c2_ov));

    // phase E/N row registers
    reg signed [CW-1:0] e_vdt, e_ea, e_ec, e_mm, e_mp, e_sv;
    reg [DENW-1:0]      n_a, n_c;
    wire [DENW+1:0]     n_b_w = {2'b00, {{(DENW-BF-1){1'b0}}, 1'b1, {BF{1'b0}}}} + {2'b00, n_a} + {2'b00, n_c};
    wire                n_b_ov = |n_b_w[DENW+1:DENW];
    wire [DENW-1:0]     n_b    = n_b_ov ? {DENW{1'b1}} : n_b_w[DENW-1:0];

    reg                 sv_we;
    reg  [PW-1:0]       sv_wdata;
    wire [PW-1:0]       sv_q;
    reg  [AW-1:0]       xn;
    ram_sdp #(.DW(PW), .AW(LNV)) u_sv (
        .clk(clk), .we(sv_we), .waddr(j), .wdata(sv_wdata), .raddr(xn[LNV-1:0]), .rdata(sv_q));

    // ------------------------------------------------------------------
    // tri-divider
    // ------------------------------------------------------------------
    reg              dv_valid;
    reg [NUMW-1:0]   dv_n1, dv_n2, dv_n3;
    reg [DENW-1:0]   dv_d;
    wire             dq_valid, dq_ovf;
    wire [QW-1:0]    dq1, dq2, dq3;
    div3_pipe #(.NW(NUMW), .DW(DENW), .QW(QW), .SH(BF), .TGW(1)) u_div (
        .clk(clk), .in_valid(dv_valid), .in_tag(1'b0),
        .n1(dv_n1), .n2(dv_n2), .n3(dv_n3), .d(dv_d),
        .out_valid(dq_valid), .out_tag(), .q1(dq1), .q2(dq2), .q3(dq3), .ovf(dq_ovf));
    localparam [NUMW-1:0] ONE_Q = {{(NUMW-QF-1){1'b0}}, 1'b1, {QF{1'b0}}};

    // quotients rounded to the table formats
    wire signed [KW-1:0] q_n0;            wire q_n0_ov;
    wire signed [KW-1:0] q_kc, q_k1, q_k2; wire q_kc_ov, q_k1_ov, q_k2_ov;
    wire signed [TW-1:0] q_p, q_q, q_cp;   wire q_p_ov, q_q_ov, q_cp_ov;
    rnd_sat #(.IW(QW+1), .SH(SH_N0), .OW(KW)) u_q0 (.x({1'b0, dq1}), .y(q_n0), .ovf(q_n0_ov));
    rnd_sat #(.IW(QW+1), .SH(SH_P),  .OW(TW)) u_q4 (.x({1'b0, dq1}), .y(q_p),  .ovf(q_p_ov));
    rnd_sat #(.IW(QW+1), .SH(SH_P),  .OW(TW)) u_q5 (.x({1'b0, dq2}), .y(q_q),  .ovf(q_q_ov));
    rnd_sat #(.IW(QW+1), .SH(SH_P),  .OW(TW)) u_q6 (.x({1'b0, dq3}), .y(q_cp), .ovf(q_cp_ov));

    // ------------------------------------------------------------------
    // PCR level storage: current/next (al, ga) and the raw quotients of a level
    // ------------------------------------------------------------------
    reg                 ag_we;
    reg                 ag_wsel;
    reg  [LNV-1:0]      ag_waddr;
    reg  [2*QW-1:0]     ag_wdata;
    reg  [LNV-1:0]      ag_raddr;
    wire [2*QW-1:0]     ag_q0, ag_q1;
    ram_sdp #(.DW(2*QW), .AW(LNV)) u_ag0 (
        .clk(clk), .we(ag_we & ~ag_wsel), .waddr(ag_waddr), .wdata(ag_wdata), .raddr(ag_raddr), .rdata(ag_q0));
    ram_sdp #(.DW(2*QW), .AW(LNV)) u_ag1 (
        .clk(clk), .we(ag_we &  ag_wsel), .waddr(ag_waddr), .wdata(ag_wdata), .raddr(ag_raddr), .rdata(ag_q1));
    wire [2*QW-1:0] ag_q  = cur ? ag_q1 : ag_q0;
    wire [QW-1:0]   ag_al = ag_q[2*QW-1:QW];
    wire [QW-1:0]   ag_ga = ag_q[QW-1:0];

    reg              kr_we;
    reg  [LNV-1:0]   kr_waddr;
    reg  [3*QW-1:0]  kr_wdata;
    wire [3*QW-1:0]  kr_q;
    ram_sdp #(.DW(3*QW), .AW(LNV)) u_kr (
        .clk(clk), .we(kr_we), .waddr(kr_waddr), .wdata(kr_wdata), .raddr(j), .rdata(kr_q));
    wire [QW-1:0] kr_kc = kr_q[3*QW-1:2*QW];
    wire [QW-1:0] kr_k1 = kr_q[2*QW-1:QW];
    wire [QW-1:0] kr_k2 = kr_q[QW-1:0];
    rnd_sat #(.IW(QW+1), .SH(SH_K), .OW(KW)) u_q1 (.x({1'b0, kr_kc}), .y(q_kc), .ovf(q_kc_ov));
    rnd_sat #(.IW(QW+1), .SH(SH_K), .OW(KW)) u_q2 (.x({1'b0, kr_k1}), .y(q_k1), .ovf(q_k1_ov));
    rnd_sat #(.IW(QW+1), .SH(SH_K), .OW(KW)) u_q3 (.x({1'b0, kr_k2}), .y(q_k2), .ovf(q_k2_ov));

    always @(*) begin
        ag_raddr = j;
        if (state == B_LI) begin
            case (st)
                4'd0:    ag_raddr = j_m;
                4'd1:    ag_raddr = j_p;
                default: ag_raddr = j;
            endcase
        end else if (state == B_LP) begin
            ag_raddr = (st == 4'd0) ? j_m : j_p;
        end
    end

    // level multiplier: (QW+1) x (QW+1), operands are non-negative
    reg  [QW-1:0] l_a, l_b;
    wire signed [2*QW+1:0] l_p;
    mul_pipe #(.AW(QW+1), .BW(QW+1)) u_ml (.clk(clk), .a({1'b0, l_a}), .b({1'b0, l_b}), .p(l_p));

    reg [QW-1:0] alm, gam, alp, gap, al_c, ga_c, aln;
    reg [2*QW+2:0] t1;                        // first product, then the sum of both
    always @(*) begin
        l_a = {QW{1'b0}};
        l_b = {QW{1'b0}};
        if (state == B_LI) begin
            if (st == 4'd4) begin l_a = al_c; l_b = gam; end
            if (st == 4'd5) begin l_a = ga_c; l_b = alp; end
        end else if (state == B_LP) begin
            if (st == 4'd2) begin l_a = kr_k1; l_b = alm; end
            if (st == 4'd3) begin l_a = kr_k2; l_b = gap; end
        end
    end

    // dd = 1 - round(al*ga_m + ga*al_p)
    wire [2*QW+2:0]        t_sum = t1 + {1'b0, l_p[2*QW+1:0]};
    wire [2*QW+3:0]        t_rnd = {1'b0, t1} + {{(2*QW+4-SH_T){1'b0}}, 1'b1, {(SH_T-1){1'b0}}};
    wire [2*QW+3-SH_T:0]   t_shf = t_rnd[2*QW+3:SH_T];
    wire signed [2*QW+5-SH_T:0] dd_w = $signed({{(2*QW+5-SH_T-BF){1'b0}}, 1'b1, {BF{1'b0}}}) - $signed({1'b0, t_shf});
    wire                   dd_bad = dd_w[2*QW+5-SH_T] | ~(|dd_w);          // <= 0
    wire [DENW-1:0]        dd_ext = dd_w;                                   // positive here: zero-extends
    wire [DENW-1:0]        dd_c   = dd_bad ? {{(DENW-1){1'b0}}, 1'b1} : dd_ext;
    reg  [DENW-1:0]        dd_r;

    // reduced coefficients for the next level: round(K * neighbour), clamp to QW bits
    wire [2*QW+2:0]      ln_rnd = {1'b0, l_p[2*QW+1:0]} + {{(2*QW+3-QF){1'b0}}, 1'b1, {(QF-1){1'b0}}};
    wire [2*QW+2-QF:0]   ln_shf = ln_rnd[2*QW+2:QF];
    wire                 ln_ov  = |ln_shf[2*QW+2-QF:QW];
    wire [QW-1:0]        ln_c   = ln_ov ? {QW{1'b1}} : ln_shf[QW-1:0];

    // ------------------------------------------------------------------
    // phase X pipeline
    // ------------------------------------------------------------------
    reg  x_run;
    wire [4*CW+5:0] gx_q;
    pde_grid_rom u_grom (.clk(clk), .addr({grid_sel, xn[AW-1:LNV]}), .q(gx_q));
    wire signed [CW-1:0] gx_l = gx_q[4*CW+5:3*CW+6];
    wire signed [CW-1:0] gx_r = gx_q[3*CW+5:2*CW+6];
    wire [2:0] gx_lsh;                                     // the row's shift, aligned with the products
    delay_line #(.W(3), .N(3)) u_xlsh (.clk(clk), .d(gx_q[5:3]), .q(gx_lsh));
    wire signed [PW-1:0] sv_s = sv_q;

    wire signed [XPW-1:0] x_pl, x_pr;
    mul_pipe #(.AW(PW), .BW(CW)) u_xl (.clk(clk), .a(sv_s), .b(gx_l), .p(x_pl));
    mul_pipe #(.AW(PW), .BW(CW)) u_xr (.clk(clk), .a(sv_s), .b(gx_r), .p(x_pr));

    wire [4:0] x_shamt = {1'b0, seg_e} + {2'b00, gx_lsh};
    wire signed [XPW-1:0] x_pl_e = x_pl >>> x_shamt;
    wire signed [XPW-1:0] x_pr_e = x_pr >>> x_shamt;
    wire signed [XAW-1:0] x_a_w, x_c_w;
    wire                  x_a_ovw, x_c_ovw;
    rnd_sat #(.IW(XPW), .SH(SH_AX), .OW(XAW)) u_xa (.x(x_pl_e), .y(x_a_w), .ovf(x_a_ovw));
    rnd_sat #(.IW(XPW), .SH(SH_AX), .OW(XAW)) u_xc (.x(x_pr_e), .y(x_c_w), .ovf(x_c_ovw));
    wire x_v4;                                             // products valid
    delay_line #(.W(1), .N(4)) u_xv4 (.clk(clk), .d(x_run), .q(x_v4));
    wire x_ac_ov = x_v4 & ((x_a_ovw & ~x_pl_e[XPW-1]) | (x_c_ovw & ~x_pr_e[XPW-1]));   // clamped from above
    reg signed [XAW-1:0] x_a, x_c;                         // clamped at zero
    always @(posedge clk) begin
        x_a <= x_a_w[XAW-1] ? {XAW{1'b0}} : x_a_w;
        x_c <= x_c_w[XAW-1] ? {XAW{1'b0}} : x_c_w;
    end

    wire signed [TW-1:0]  cp_prev;
    wire signed [OMW-1:0] x_om = $signed({{(OMW-TF-1){1'b0}}, 1'b1, {TF{1'b0}}}) - cp_prev;
    wire signed [XAW+OMW-1:0] x_pm;
    mul_pipe #(.AW(XAW), .BW(OMW)) u_xm (.clk(clk), .a(x_a), .b(x_om), .p(x_pm));

    wire signed [XAW-1:0] x_a3, x_c3;                       // aligned with the denominator
    delay_line #(.W(XAW), .N(4)) u_xa3 (.clk(clk), .d(x_a), .q(x_a3));
    delay_line #(.W(XAW), .N(4)) u_xc3 (.clk(clk), .d(x_c), .q(x_c3));

    wire signed [XAW+OMW-TF:0] x_pm_w;
    rnd_sat #(.IW(XAW+OMW), .SH(TF), .OW(XAW+OMW+1-TF)) u_xpm (.x(x_pm), .y(x_pm_w), .ovf());
    reg  signed [XAW+OMW-TF:0] x_pm_r;
    initial x_pm_r = 0;
    always @(posedge clk) x_pm_r <= x_pm_w;
    wire signed [XAW+OMW+2-TF:0] x_den_w = $signed({1'b0, 1'b1, {BF{1'b0}}}) + x_c3 + x_pm_r;
    wire x_den_neg = x_den_w[XAW+OMW+2-TF] | ~(|x_den_w);
    wire x_den_big = ~x_den_w[XAW+OMW+2-TF] & (|x_den_w[XAW+OMW+1-TF:DENW]);
    wire [DENW-1:0] x_den = x_den_neg ? {{(DENW-1){1'b0}}, 1'b1}
                          : x_den_big ? {DENW{1'b1}} : x_den_w[DENW-1:0];

    wire x_v8;                                             // request valid one cycle early
    delay_line #(.W(1), .N(9)) u_xv (.clk(clk), .d(x_run), .q(x_v8));

    reg [AW-1:0] xw;                                       // write index
    delay_line #(.W(TW), .N(CPD)) u_cpfb (.clk(clk), .d(xt_wdata[TW-1:0]), .q(cp_prev));

    wire in_x = (state == B_X) | (state == B_XW);
    wire in_n = (state == B_EN) | (state == B_NW);
    wire in_l = (state == B_LI) | (state == B_LW);

    // ------------------------------------------------------------------
    // control
    // ------------------------------------------------------------------
    initial begin
        state = B_IDLE; j = 0; st = 0; lev = 0; cur = 1'b0; jr = 0; done = 1'b0; err = 1'b0;
        xt_we = 1'b0; et_we = 1'b0; n0_we = 1'b0; kt_we = 0; vop_we = 1'b0; sv_we = 1'b0;
        ag_we = 1'b0; kr_we = 1'b0; dv_valid = 1'b0; x_run = 1'b0; xn = 0; xw = 0;
        xt_waddr = 0; xt_wdata = 0; et_waddr = 0; et_wdata = 0; n0_waddr = 0; n0_wdata = 0;
        kt_waddr = 0; kt_wdata = 0; vop_wdata = 0; sv_wdata = 0; ag_wsel = 1'b0; ag_waddr = 0;
        ag_wdata = 0; kr_waddr = 0; kr_wdata = 0; dv_n1 = 0; dv_n2 = 0; dv_n3 = 0; dv_d = 1;
        drift = 0; sa = 0; sc = 0; da = 0; dc = 0; ua = 0; rsvm_r = 0; rsvp_r = 0;
        e_vdt = 0; e_ea = 0; e_ec = 0; e_mm = 0; e_mp = 0; e_sv = 0; n_a = 0; n_c = 0;
        alm = 0; gam = 0; alp = 0; gap = 0; al_c = 0; ga_c = 0; aln = 0; t1 = 0; dd_r = 1;
        x_a = 0; x_c = 0;
    end

    always @(posedge clk) begin
        done     <= 1'b0;
        xt_we    <= 1'b0;
        et_we    <= 1'b0;
        n0_we    <= 1'b0;
        kt_we    <= {LEVELS{1'b0}};
        vop_we   <= 1'b0;
        sv_we    <= 1'b0;
        ag_we    <= 1'b0;
        kr_we    <= 1'b0;
        dv_valid <= 1'b0;
        if (err_clear) err <= 1'b0;

        if (rst) begin
            state <= B_IDLE;
            x_run <= 1'b0;
        end else begin
            case (state)
                // ------------------------------------------------------
                B_IDLE: begin
                    j  <= {LNV{1'b0}};
                    st <= 4'd0;
                    jr <= {(LNV+1){1'b0}};
                    if (start_v) begin
                        state <= B_V;
                    end else if (start_seg) begin
                        state <= B_EN;
                        cur   <= 1'b0;
                        lev   <= 3'd0;
                    end
                end
                // ------------------------------------------------------
                B_V: begin
                    st <= st + 4'd1;
                    case (st)
                        4'd4:  sa <= mp_sa;
                        4'd5:  sc <= mp_sa;
                        4'd6:  begin drift <= dr_s; if (dr_ov) err <= 1'b1; end
                        4'd7:  begin rsvm_r <= mp_rs; if (mp_rs_ov) err <= 1'b1; end
                        4'd8:  begin rsvp_r <= mp_rs; if (mp_rs_ov) err <= 1'b1; end
                        4'd10: da <= mp_da;
                        4'd11: dc <= mp_da;
                        4'd12: ua <= mp_da;
                        4'd13: begin
                            // uc is on the multiplier output right now (mp_da)
                            vop_we    <= 1'b1;
                            vop_wdata <= {a2_s, c2_s, rsvm_r, rsvp_r};
                            if (a2_ov | c2_ov) err <= 1'b1;
                        end
                        4'd14: begin
                            st <= 4'd0;
                            if (j == NV-1) begin
                                state <= B_IDLE;
                                done  <= 1'b1;
                            end else begin
                                j <= j + 1'b1;
                            end
                        end
                        default: ;
                    endcase
                end
                // ------------------------------------------------------
                B_EN: begin
                    st <= st + 4'd1;
                    case (st)
                        4'd4:  begin e_vdt <= mp_vdt; if (mp_vdt_ov) err <= 1'b1; end
                        4'd5:  begin e_ea  <= mp_ea;  if (mp_ea_ov)  err <= 1'b1; end
                        4'd6:  begin e_ec  <= mp_ea;  if (mp_ea_ov)  err <= 1'b1; end
                        4'd7:  begin e_mm  <= mp_mm;  if (mp_mm_ov)  err <= 1'b1; end
                        4'd8:  begin e_mp  <= mp_mm;  if (mp_mm_ov)  err <= 1'b1; end
                        4'd9:  begin
                            e_sv     <= mp_vdt;                       // same shift as vdt
                            if (mp_vdt_ov) err <= 1'b1;
                            et_we    <= 1'b1;
                            et_waddr <= j;
                            et_wdata <= {e_vdt, e_ea, e_ec, e_mm, e_mp};
                        end
                        4'd10: begin
                            n_a      <= an_c;
                            sv_we    <= 1'b1;
                            sv_wdata <= e_sv;
                        end
                        4'd11: n_c <= an_c;
                        4'd12: begin                          // B = 1 + A + C
                            dv_valid <= 1'b1;
                            dv_n1    <= ONE_Q;
                            dv_n2    <= {n_a, {(QF-BF){1'b0}}};
                            dv_n3    <= {n_c, {(QF-BF){1'b0}}};
                            dv_d     <= n_b;
                            if (n_b_ov) err <= 1'b1;
                        end
                        4'd13: begin
                            st <= 4'd0;
                            if (j == NV-1) state <= B_NW;
                            else           j <= j + 1'b1;
                        end
                        default: ;
                    endcase
                end
                B_NW: begin
                    if (jr == NV) begin
                        state <= B_LI;
                        j     <= {LNV{1'b0}};
                        st    <= 4'd0;
                        jr    <= {(LNV+1){1'b0}};
                    end
                end
                // ------------------------------------------------------
                B_LI: begin
                    st <= st + 4'd1;
                    case (st)
                        4'd1: begin alm <= has_m ? ag_al : {QW{1'b0}};  gam <= has_m ? ag_ga : {QW{1'b0}}; end
                        4'd2: begin alp <= has_p ? ag_al : {QW{1'b0}};  gap <= has_p ? ag_ga : {QW{1'b0}}; end
                        4'd3: begin al_c <= ag_al;  ga_c <= ag_ga; end
                        4'd7: t1 <= {1'b0, l_p[2*QW+1:0]};
                        4'd8: t1 <= t_sum;
                        4'd9: begin dd_r <= dd_c; if (dd_bad) err <= 1'b1; end
                        4'd10: begin
                            dv_valid <= 1'b1;
                            dv_n1    <= ONE_Q;
                            dv_n2    <= {{(NUMW-QW){1'b0}}, al_c};
                            dv_n3    <= {{(NUMW-QW){1'b0}}, ga_c};
                            dv_d     <= dd_r;
                            st <= 4'd0;
                            if (j == NV-1) state <= B_LW;
                            else           j <= j + 1'b1;
                        end
                        default: ;
                    endcase
                end
                B_LW: begin
                    if (jr == NV) begin
                        state <= B_LP;
                        j     <= {LNV{1'b0}};
                        st    <= 4'd0;
                    end
                end
                B_LP: begin
                    st <= st + 4'd1;
                    case (st)
                        4'd1: alm <= has_m ? ag_al : {QW{1'b0}};
                        4'd2: gap <= has_p ? ag_ga : {QW{1'b0}};
                        4'd3: begin
                            kt_we[lev] <= 1'b1;
                            kt_waddr   <= j;
                            kt_wdata   <= {q_kc, q_k1, q_k2};
                            if (q_kc_ov | q_k1_ov | q_k2_ov) err <= 1'b1;
                        end
                        4'd5: begin aln <= ln_c; if (ln_ov) err <= 1'b1; end
                        4'd6: begin
                            ag_we    <= 1'b1;
                            ag_wsel  <= ~cur;
                            ag_waddr <= j;
                            ag_wdata <= {aln, ln_c};
                            if (ln_ov) err <= 1'b1;
                            st <= 4'd0;
                            if (j == NV-1) begin
                                cur <= ~cur;
                                j   <= {LNV{1'b0}};
                                jr  <= {(LNV+1){1'b0}};
                                if (lev == LEVELS-1) begin
                                    state <= B_X;
                                    x_run <= 1'b1;
                                    xn    <= {AW{1'b0}};
                                    xw    <= {AW{1'b0}};
                                end else begin
                                    lev   <= lev + 3'd1;
                                    state <= B_LI;
                                end
                            end else begin
                                j <= j + 1'b1;
                            end
                        end
                        default: ;
                    endcase
                end
                // ------------------------------------------------------
                B_X: begin
                    xn <= xn + 1'b1;
                    if (xn == {AW{1'b1}}) begin
                        x_run <= 1'b0;
                        state <= B_XW;
                    end
                end
                B_XW: begin
                    if (xt_we && xt_waddr == {AW{1'b1}}) begin
                        state <= B_IDLE;
                        done  <= 1'b1;
                    end
                end
                default: state <= B_IDLE;
            endcase

            // ---- phase X: feed the divider one entry per clock ----------
            if (in_x & x_ac_ov) err <= 1'b1;
            if (in_x & x_v8) begin
                dv_valid <= 1'b1;
                dv_n1    <= ONE_Q;
                dv_n2    <= {x_a3[DENW-1:0], {(QF-BF){1'b0}}};
                dv_n3    <= {x_c3[DENW-1:0], {(QF-BF){1'b0}}};
                dv_d     <= x_den;
                if (x_den_neg | x_den_big) err <= 1'b1;
            end

            // ---- divider results ----------------------------------------
            if (dq_valid) begin
                if (dq_ovf) err <= 1'b1;
                if (in_n) begin
                    n0_we    <= 1'b1;
                    n0_waddr <= jr[LNV-1:0];
                    n0_wdata <= q_n0;
                    if (q_n0_ov) err <= 1'b1;
                    ag_we    <= 1'b1;
                    ag_wsel  <= 1'b0;                     // cur == 0 during phase N
                    ag_waddr <= jr[LNV-1:0];
                    ag_wdata <= {dq2, dq3};
                    jr       <= jr + 1'b1;
                end else if (in_l) begin
                    kr_we    <= 1'b1;
                    kr_waddr <= jr[LNV-1:0];
                    kr_wdata <= {dq1, dq2, dq3};
                    jr       <= jr + 1'b1;
                end else if (in_x) begin
                    xt_we    <= 1'b1;
                    xt_waddr <= xw;
                    xt_wdata <= {q_p, q_q, q_cp};
                    xw       <= xw + 1'b1;
                    if (q_p_ov | q_q_ov | q_cp_ov) err <= 1'b1;
                end
            end
        end
    end
endmodule
`default_nettype wire
