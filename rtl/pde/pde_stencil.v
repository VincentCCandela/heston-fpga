// Explicit operator  D0 = dt * F(U),  F = A0 + A1 + A2, one grid point per clock.
//
// Input is the field in raster order (x index slow, v index fast).  Two
// NV-deep line buffers give the x neighbours, single-cycle delays give the
// v neighbours.  Every operator is evaluated in difference form, so a
// boundary is nothing more than a zero in a coefficient table:
//
//   X  = l_i (u[i-1][j] - u[i][j]) + r_i (u[i+1][j] - u[i][j])       ~ (u_xx - u_x)/2
//   G  = gm_i(u[i-1][j] - u[i][j]) + gp_i(u[i+1][j] - u[i][j])       ~ u_x
//   D0 = ( vdt_j * X
//        + Mm_j (G[j-1] - G[j]) + Mp_j (G[j+1] - G[j])               mixed derivative
//        + Ea_j (u[i][j-1] - u[i][j]) + Ec_j (u[i][j+1] - u[i][j])   v operator
//        ) >> e
//
// The five j-indexed tables hold their values pre-multiplied by 2^e (block
// exponent of the current time step) so small time steps keep full precision.
// The x weights carry a binary point per row: l, r have LF0 + lsh fraction
// bits and gm, gp GF0 + gsh, with lsh, gsh in the same ROM word.
//
// Timing: sample k enters at cycle k, D0(k) leaves at cycle k + LAT,
// LAT = NV + 13.  Nine 27x36 multipliers.
`include "pde_defs.vh"
`default_nettype none
module pde_stencil (
    input  wire                          clk,
    input  wire                          start,      // pulse before a pass: clears index counters
    input  wire [`PDE_LNPROF-1:0]        grid_sel,   // x-grid profile, constant during a solve
    input  wire                          in_valid,
    input  wire signed [`PDE_DW-1:0]     u_in,
    input  wire [3:0]                    e,          // block exponent, constant during a pass
    // explicit-table write port {vdt, Ea, Ec, Mm, Mp}
    input  wire                          et_we,
    input  wire [`PDE_LNV-1:0]           et_waddr,
    input  wire [5*`PDE_CW-1:0]          et_wdata,
    output wire                          out_valid,
    output reg  signed [`PDE_DW-1:0]     d_out,
    output reg                           ovf         // a result saturated (qualify with out_valid)
);
    localparam NV  = `PDE_NV;
    localparam LNV = `PDE_LNV;
    localparam LNX = `PDE_LNX;
    localparam AW  = `PDE_AW;
    localparam DW  = `PDE_DW;
    localparam CW  = `PDE_CW;
    localparam PW  = CW + DW;                          // product width
    localparam SH_X  = `PDE_LF0 + `PDE_DF - `PDE_XF;   // (l*Dm + r*Dp) >> lsh -> XF fraction bits
    localparam SH_G  = `PDE_GF0;                       // (gm*Dm + gp*Dp) >> gsh -> DF fraction bits
    localparam SH_T1 = `PDE_VF + `PDE_XF - `PDE_SF;    // vdt*X           -> SF
    localparam SH_T2 = `PDE_MF + `PDE_DF - `PDE_SF;    // mixed           -> SF
    localparam SH_T3 = `PDE_EF + `PDE_DF - `PDE_SF;    // v operator      -> SF
    localparam SH_S  = `PDE_SF - `PDE_DF;              // accumulator     -> DF (plus e)
    localparam SWD   = PW + 2;                         // accumulator width

    // ------------------------------------------------------------------
    // x neighbours: cur = u[i+1][j], mid = u[i][j], old = u[i-1][j]
    // ------------------------------------------------------------------
    wire signed [DW-1:0] mid, old;
    delay_line #(.W(DW), .N(NV)) u_lb1 (.clk(clk), .d(u_in), .q(mid));
    delay_line #(.W(DW), .N(NV)) u_lb2 (.clk(clk), .d(mid),  .q(old));

    wire vm;                                            // 'mid' holds a real sample
    delay_line #(.W(1), .N(NV)) u_vm (.clk(clk), .d(in_valid), .q(vm));

    reg [AW-1:0] mcnt;
    initial mcnt = {AW{1'b0}};
    always @(posedge clk) begin
        if (start)   mcnt <= {AW{1'b0}};
        else if (vm) mcnt <= mcnt + 1'b1;
    end

    // grid ROM {l, r, gm, gp, lsh, gsh}, one row per x index
    wire [4*CW+5:0] grom_q;
    pde_grid_rom u_grom (.clk(clk), .addr({grid_sel, mcnt[AW-1:LNV]}), .q(grom_q));
    wire signed [CW-1:0] c_l  = grom_q[4*CW+5:3*CW+6];
    wire signed [CW-1:0] c_r  = grom_q[3*CW+5:2*CW+6];
    wire signed [CW-1:0] c_gm = grom_q[2*CW+5:CW+6];
    wire signed [CW-1:0] c_gp = grom_q[CW+5:6];
    wire [5:0] rsh_d;                                   // {lsh, gsh} aligned with the products
    delay_line #(.W(6), .N(3)) u_rsh (.clk(clk), .d(grom_q[5:0]), .q(rsh_d));

    // saturating differences in x
    wire signed [DW:0]   dm_w = {old[DW-1],  old}  - {mid[DW-1], mid};
    wire signed [DW:0]   dp_w = {u_in[DW-1], u_in} - {mid[DW-1], mid};
    wire signed [DW-1:0] dm_s, dp_s;
    sat #(.IW(DW+1), .OW(DW)) u_sdm (.x(dm_w), .y(dm_s), .ovf());
    sat #(.IW(DW+1), .OW(DW)) u_sdp (.x(dp_w), .y(dp_s), .ovf());
    reg signed [DW-1:0] dm_r, dp_r;
    initial begin dm_r = 0; dp_r = 0; end
    always @(posedge clk) begin
        dm_r <= dm_s;
        dp_r <= dp_s;
    end

    wire signed [PW-1:0] p_l, p_r, p_gm, p_gp;
    mul_pipe #(.AW(CW), .BW(DW)) u_ml  (.clk(clk), .a(c_l),  .b(dm_r), .p(p_l));
    mul_pipe #(.AW(CW), .BW(DW)) u_mr  (.clk(clk), .a(c_r),  .b(dp_r), .p(p_r));
    mul_pipe #(.AW(CW), .BW(DW)) u_mgm (.clk(clk), .a(c_gm), .b(dm_r), .p(p_gm));
    mul_pipe #(.AW(CW), .BW(DW)) u_mgp (.clk(clk), .a(c_gp), .b(dp_r), .p(p_gp));

    wire signed [PW:0]   x_raw = p_l  + p_r;
    wire signed [PW:0]   g_raw = p_gm + p_gp;
    wire signed [PW:0]   x_sum = x_raw >>> rsh_d[5:3];  // the row's own shift (floor), then one rounding
    wire signed [PW:0]   g_sum = g_raw >>> rsh_d[2:0];
    wire signed [PW+1:0] x_rnd = x_sum + $signed({{(PW+1-SH_X){1'b0}}, 1'b1, {(SH_X-1){1'b0}}});
    wire signed [PW+1:0] g_rnd = g_sum + $signed({{(PW+1-SH_G){1'b0}}, 1'b1, {(SH_G-1){1'b0}}});
    wire signed [PW+1-SH_X:0] x_shf = x_rnd[PW+1:SH_X];
    wire signed [PW+1-SH_G:0] g_shf = g_rnd[PW+1:SH_G];
    wire signed [DW-1:0] x_s, g_s;
    wire                 x_ovf, g_ovf;
    sat #(.IW(PW+2-SH_X), .OW(DW)) u_sx (.x(x_shf), .y(x_s), .ovf(x_ovf));
    sat #(.IW(PW+2-SH_G), .OW(DW)) u_sg (.x(g_shf), .y(g_s), .ovf(g_ovf));

    reg signed [DW-1:0] X_r, G_r;
    reg                 xg_ovf_r;
    initial begin X_r = 0; G_r = 0; xg_ovf_r = 1'b0; end
    always @(posedge clk) begin
        X_r      <= x_s;
        G_r      <= g_s;
        xg_ovf_r <= x_ovf | g_ovf;
    end

    // ------------------------------------------------------------------
    // v neighbours of point k = m - 1 (one sample behind the x stage)
    // ------------------------------------------------------------------
    wire signed [DW-1:0] u5, u6, u7, g1, g2, x1;
    delay_line #(.W(DW), .N(5)) u_du5 (.clk(clk), .d(mid), .q(u5));   // u[i][j+1]
    delay_line #(.W(DW), .N(1)) u_du6 (.clk(clk), .d(u5),  .q(u6));   // u[i][j]
    delay_line #(.W(DW), .N(1)) u_du7 (.clk(clk), .d(u6),  .q(u7));   // u[i][j-1]
    delay_line #(.W(DW), .N(1)) u_dg1 (.clk(clk), .d(G_r), .q(g1));   // G[j]
    delay_line #(.W(DW), .N(1)) u_dg2 (.clk(clk), .d(g1),  .q(g2));   // G[j-1]
    delay_line #(.W(DW), .N(1)) u_dx1 (.clk(clk), .d(X_r), .q(x1));   // X[j]
    wire xg_ovf_1;
    delay_line #(.W(1), .N(1)) u_dxo (.clk(clk), .d(xg_ovf_r), .q(xg_ovf_1));

    wire vk;                                            // stage holds a real point k
    delay_line #(.W(1), .N(6)) u_vk (.clk(clk), .d(vm), .q(vk));
    reg [LNV-1:0] kcnt;
    initial kcnt = {LNV{1'b0}};
    always @(posedge clk) begin
        if (start)   kcnt <= {LNV{1'b0}};
        else if (vk) kcnt <= kcnt + 1'b1;
    end

    wire [5*CW-1:0] et_q;
    ram_sdp #(.DW(5*CW), .AW(LNV)) u_et (
        .clk(clk), .we(et_we), .waddr(et_waddr), .wdata(et_wdata),
        .raddr(kcnt), .rdata(et_q));
    wire signed [CW-1:0] c_vdt = et_q[5*CW-1:4*CW];
    wire signed [CW-1:0] c_ea  = et_q[4*CW-1:3*CW];
    wire signed [CW-1:0] c_ec  = et_q[3*CW-1:2*CW];
    wire signed [CW-1:0] c_mm  = et_q[2*CW-1:CW];
    wire signed [CW-1:0] c_mp  = et_q[CW-1:0];

    wire signed [DW:0]   dgm_w = {g2[DW-1],  g2}  - {g1[DW-1], g1};
    wire signed [DW:0]   dgp_w = {G_r[DW-1], G_r} - {g1[DW-1], g1};
    wire signed [DW:0]   dum_w = {u7[DW-1],  u7}  - {u6[DW-1], u6};
    wire signed [DW:0]   dup_w = {u5[DW-1],  u5}  - {u6[DW-1], u6};
    wire signed [DW-1:0] dgm_s, dgp_s, dum_s, dup_s;
    sat #(.IW(DW+1), .OW(DW)) u_s1 (.x(dgm_w), .y(dgm_s), .ovf());
    sat #(.IW(DW+1), .OW(DW)) u_s2 (.x(dgp_w), .y(dgp_s), .ovf());
    sat #(.IW(DW+1), .OW(DW)) u_s3 (.x(dum_w), .y(dum_s), .ovf());
    sat #(.IW(DW+1), .OW(DW)) u_s4 (.x(dup_w), .y(dup_s), .ovf());

    reg signed [DW-1:0] dgm_r, dgp_r, dum_r, dup_r, xk_r;
    reg                 ovf_a;
    initial begin dgm_r = 0; dgp_r = 0; dum_r = 0; dup_r = 0; xk_r = 0; ovf_a = 1'b0; end
    always @(posedge clk) begin
        dgm_r <= dgm_s;
        dgp_r <= dgp_s;
        dum_r <= dum_s;
        dup_r <= dup_s;
        xk_r  <= x1;
        ovf_a <= xg_ovf_1;
    end

    wire signed [PW-1:0] p1, p2, p3, p4, p5;
    mul_pipe #(.AW(CW), .BW(DW)) u_m1 (.clk(clk), .a(c_vdt), .b(xk_r),  .p(p1));
    mul_pipe #(.AW(CW), .BW(DW)) u_m2 (.clk(clk), .a(c_mm),  .b(dgm_r), .p(p2));
    mul_pipe #(.AW(CW), .BW(DW)) u_m3 (.clk(clk), .a(c_mp),  .b(dgp_r), .p(p3));
    mul_pipe #(.AW(CW), .BW(DW)) u_m4 (.clk(clk), .a(c_ea),  .b(dum_r), .p(p4));
    mul_pipe #(.AW(CW), .BW(DW)) u_m5 (.clk(clk), .a(c_ec),  .b(dup_r), .p(p5));
    wire ovf_b;
    delay_line #(.W(1), .N(3)) u_dob (.clk(clk), .d(ovf_a), .q(ovf_b));

    // pair sums first (one adder level per clock), then align the three
    // groups on SF fraction bits (floor) and add
    reg signed [PW:0]   s23, s45;
    reg signed [PW-1:0] p1_r;
    reg                 ovf_b2;
    initial begin s23 = 0; s45 = 0; p1_r = 0; ovf_b2 = 1'b0; end
    always @(posedge clk) begin
        s23    <= p2 + p3;
        s45    <= p4 + p5;
        p1_r   <= p1;
        ovf_b2 <= ovf_b;
    end
    wire signed [SWD-1:0] t1 = p1_r >>> SH_T1;
    wire signed [SWD-1:0] t2 = s23  >>> SH_T2;
    wire signed [SWD-1:0] t3 = s45  >>> SH_T3;
    reg  signed [SWD-1:0] S_r;
    reg                   ovf_c;
    initial begin S_r = 0; ovf_c = 1'b0; end
    always @(posedge clk) begin
        S_r   <= t1 + t2 + t3;
        ovf_c <= ovf_b2;
    end

    // >> e, round half up, saturate
    wire signed [SWD-1:0] s_e   = S_r >>> e;
    wire signed [SWD:0]   s_rnd = s_e + $signed({{(SWD+1-SH_S){1'b0}}, 1'b1, {(SH_S-1){1'b0}}});
    wire signed [SWD-SH_S:0] s_shf = s_rnd[SWD:SH_S];
    wire signed [DW-1:0] d_s;
    wire                 d_ovf;
    sat #(.IW(SWD+1-SH_S), .OW(DW)) u_sd (.x(s_shf), .y(d_s), .ovf(d_ovf));

    initial begin d_out = 0; ovf = 1'b0; end
    always @(posedge clk) begin
        d_out <= d_s;
        ovf   <= d_ovf | ovf_c;
    end

    delay_line #(.W(1), .N(7)) u_vo (.clk(clk), .d(vk), .q(out_valid));
endmodule
`default_nettype wire
