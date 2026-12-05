// The LSV engine: the forward Fokker-Planck march of the masses on the 256 x 32 grid, the leverage fitted at
// every step, and the prices of the quotes at the priced expiries (lsv/model/lsv_fixed.py run_program, bit for
// bit).
//
// A march: the start masses (the init pass, which also makes their row sums) and the builder's phase V; with
// the leverage off, the unit row coefficients once.  Then per segment the builder's tables, and per step
//   (leverage on)  Dupire: sigma^2 of every row at the step's midpoint;  combiner: E[v|x] from the row sums, its
//                  extrapolation, the leverage, the row coefficients
//   pass A (rows down)   D0/2 = stencil(m) -> B;  2 D0/2 -> x elimination -> f', cq -> C, Q
//   pass B (rows up)     x substitution -> v solve -> D2;  Y = m + D2 -> M;  D2 -> C
//   pass C (rows down)   F(Y)/2 = stencil(Y);  E0 = D0/2 + F(Y)/2 - D2 -> B;  E0 -> x elimination -> C, Q
//   pass D (rows up)     x substitution -> v solve -> E2;  m' = Y + E2 -> M
// (a Douglas step: passes A and B, Y being the new masses); the step's last pass feeds the row sums.  At the end
// of a priced segment the pricer prices that segment's quotes from the marginal.
//
// The backward march (MODE bit 3; lsv/model/lsv_fixed.py BackwardProg, run_backward): the value u of an option
// marched from its payoff at the maturity back to t = 0 with the same passes in the backward operators (difference
// form, the node systems' solves: the units' bwd input), the leverage at each step from Dupire's sigma^2 over E[v|x]
// interpolated between two snapshots the forward march left in M2 (the CMB_B program), and, with the exercise on
// (MODE bit 5), after every step the projection u = max(u, A_n + B_n e^x) on the exercise value the PAY program
// makes per row (the payoff RAM).  The payoff at the maturity is the same program's at n = 0 (TERMA, TERMB), with
// two rows from the host (BROW, BH1, BH2).  The forward march keeps those snapshots with MODE bit 4: at each
// segment's absorbing steps (word 12) the combiner's Em goes to M2[{slot, row}], slot 0 .. 31 (NSNAP counts them).
// The host reads u back at 0x4000 + 2 node + h.
//
// The second density (MODE bit 2; lsv/model/lsv_fixed.py SecondProg): a mass array M2 of its own, with its own
// start, marched with the first one's leverage and tables: every step's passes run again on M2 after the first
// density's (B, C and Q are scratch).  Its last pass feeds M2's row sums S0 and, at the segment's absorbing steps
// (every one, or e.g. only those that end on a fixing), zeroes the rows at or beyond the segment's barriers.
// With it on, the pricer prices M2's marginal (and a mass quote gives its total: the mass not yet absorbed), and
// the final marginal read back is M2's.
//
// Every pass streams one node a clock without gaps (the units' recurrences close on the same line of the next
// row, 32 clocks later): a down pass takes 257 x 32 + 61 clocks, an up pass 256 x 32 + 85.
//
// Register map (15-bit word addresses, 32-bit data)
//   0x0000  W  CTRL      bit0 start
//           R  STATUS    bit0 busy, bit1 done, bit2 a datum or product of the march saturated, bit3 a builder
//                        table word clamped, bit4 the leverage clamped in a row with mass, bit5 a product of the
//                        pricer saturated (bits 1 .. 5 are cleared by start)
//   0x0001  RW MODE      bit0 profile (0 coarse, 1 fine), bit1 leverage on, bit2 the second density on,
//                        bit3 the backward march, bit4 keep snapshots (forward), bit5 the exercise (backward)
//   0x0002  RW NSEG      segments, 1 .. 64
//   0x0003  RW S2        xi^2              Q5.21 (27 bits)
//   0x0004  RW KTH       kappa theta
//   0x0005  RW KAP       kappa
//   0x0006  RW RX        rho xi
//   0x0007  RW J0        the start's v node j0: the masses sit at (i0, j0), (i0, j0+1), (i0+1, j0), (i0+1, j0+1)
//   0x0008 + 2 q + h  RW start mass q = 0 .. 3 (DF fraction bits): h = 0 bits 31:0, h = 1 bits 41:32
//   0x0010  R  CYCLES    clock cycles of the last march
//   0x0011  R  STEPS     steps of the last march
//   0x0012  R  ID        0x4C535633 ("LSV3", with the backward march; "LSV2" before it, "LSV1" before the second
//                        density)
//   0x0013  RW NEXP      expiries 0 .. NEXP-1 whose smiles the march evaluates (with the leverage), 0 .. 16
//   0x0014  RW M2POS     the second density's start nodes {j2[12:8], i2[7:0]}: (i2, j2), (i2, j2+1), (i2+1, j2),
//                        (i2+1, j2+1)
//   0x0018 + 2 q + h  RW its start mass q = 0 .. 3, as 0x0008
//   0x0020  RW LUNIT     the leverage off: lam in every row (a host float word; 1, or 1/c with the variance scaled)
//   0x0021  RW TERMA     the payoff at the maturity: max(A + B e^x, 0) per row (host float words A, B) ...
//   0x0022  RW TERMB
//   0x0023  RW BROW      ... but rows BROW + 1 and BROW + 2 (the forward quote's blend window) take
//   0x0024 + 2 q + h  RW BH1 (q = 0), BH2 (q = 1) (DF fraction bits, h = 0 bits 31:0, 1 bits 41:32)
//   0x0028  R  NSNAP     snapshots the last forward march kept (0 .. 32)
//   0x0400 + 16 s + w  W  segment s = 0 .. 63: w = 0 {price[31], hv[30], e[20:16], nsteps[10:0]},
//                         1 dt 2^e, 2 th dt 2^e (Q1.25), 3 k: the slice interval, 4 a0, 5 da, 6 1/(T_k - T_(k-1)),
//                         7 .. 9 the extrapolation factor at the segment's step 0, 1, the later ones (host float
//                         words {mantissa[31:8], exponent[7:0]}), 10 {qn[25:16], qs[9:0]}: the quotes priced at
//                         the segment's end, 11 the second density's barriers {up_on[31], up[23:16], down_on[15],
//                         down[7:0]}: after each absorbing step its rows <= down and >= up are zeroed, 12 the
//                         absorbing steps {every - 1 [31:16], first - 1 [15:0]}: steps first, first + every, ...
//                         (1-based within the segment; 0: every step); the backward march's words 7 .. 13:
//                         7 w0, 8 dw (the step's place between the snapshots), 9 {sb[12:8], sa[4:0]} (the
//                         snapshots), 10 A0, 11 dA, 12 B0, 13 dB (the exercise value at the n-th step's end, A_n =
//                         A0 + n dA, B_n = B0 + n dB; host float words)
//   0x1000 + 8 q + w   W  quote q = 0 .. 511: w = 0 {mass[9], call[8], i0[7:0]}, 1 .. 4 the weights (Q2.25); a
//                         mass quote's price is the marginal's total mass
//   0x2000 + q         R  quote q's price (Q0.32)
//   0x2400 + 2 i + h   R  row i's mass S0 at the end of the march (idle only): h = 0 bits 31:0, 1 bits 46:32 (the
//                         second density's when it is on)
//   0x4000 + 2 n + h   R  node n = {row, line}'s word of M (idle only; the backward march's u): h = 0 bits 31:0,
//                         1 bits 41:32
//   0x4000 + 256 e + w W  expiry e's smile (e = 0 .. 15): w = 0 .. 4 raw SVI a, b, rho, m, sigma, 5 the number
//                         of pieces n (<= 48), 8 + 5 j + 0 .. 4 piece j: its knot and cubic p0 .. p3 (host float words;
//                         lsv/model/lfp.py smile_words).  The engine evaluates w, w', w'' at the rows itself.
//
// FWD_ONLY = 1 (the board-only build, docs/all_on_board.md): forward marches alone, the room for the board's
// processor: no second density, no snapshots, no backward march (MODE bits 2 .. 5 read and stay 0), no M2 array.
// ID 0x4C535646 ("LSVF").
`include "lsv_defs.vh"
`default_nettype none
module lsv_engine #(
    parameter FWD_ONLY = 0
) (
    input  wire         clk,
    input  wire         rst,
    input  wire         bus_we,
    input  wire         bus_re,
    input  wire [14:0]  bus_addr,
    input  wire [31:0]  bus_wdata,
    output reg  [31:0]  bus_rdata,      // valid the cycle after bus_re
    output reg          bus_rvalid,
    output wire         busy,
    output reg          done_pulse,
    output wire [31:0]  cycle_count     // the CYCLES register, for the board's status screen
);
    localparam DW = `LSV_DW, XW = `LSV_XW, RF = `LSV_RF;
    localparam [31:0] ID = FWD_ONLY ? 32'h4C535646 : 32'h4C535633;
    localparam        FULL = (FWD_ONLY == 0);
    localparam NDN = 257 * 32, NUP = 256 * 32;
    localparam [13:0] T_INIT = NUP + 12, T_DN = NDN + 60, T_UP = NUP + 84;
    localparam [36:0] LF_ZERO = `LSV_ZERO;

    // ---- registers -------------------------------------------------------------------------------------------
    reg        r_prof = 1'b0, r_lev = 1'b0, r_m2 = 1'b0, r_bwd = 1'b0, r_snap = 1'b0, r_ex = 1'b0;
    reg [31:0] r_lunit = 32'd0, r_terma = 32'd0, r_termb = 32'd0;
    reg [7:0]  r_brow = 8'd0;
    reg [31:0] r_bh1lo = 32'd0, r_bh2lo = 32'd0;
    reg [9:0]  r_bh1hi = 10'd0, r_bh2hi = 10'd0;
    reg [5:0]  r_nsnap = 6'd0;                   // snapshots kept so far (forward march, MODE bit 4)
    reg [6:0]  r_nseg = 7'd1;
    reg signed [26:0] r_s2 = 0, r_kth = 0, r_kap = 0, r_rx = 0;
    reg [4:0]  r_j0 = 5'd0;
    reg [4:0]  r_nexp = 5'd0;                    // expiries whose smiles the march evaluates (0 .. 16)
    reg [31:0] r_mlo0 = 0, r_mlo1 = 0, r_mlo2 = 0, r_mlo3 = 0;
    reg [9:0]  r_mhi0 = 0, r_mhi1 = 0, r_mhi2 = 0, r_mhi3 = 0;
    reg [7:0]  r_i2 = 8'd0;                      // the second density's start
    reg [4:0]  r_j2 = 5'd0;
    reg [31:0] r_nlo0 = 0, r_nlo1 = 0, r_nlo2 = 0, r_nlo3 = 0;
    reg [9:0]  r_nhi0 = 0, r_nhi1 = 0, r_nhi2 = 0, r_nhi3 = 0;
    reg [31:0] cycles = 0, steps = 0;
    assign cycle_count = cycles;
    reg        f_done = 1'b0, f_sat = 1'b0, f_lev = 1'b0, f_psat = 1'b0;
    reg        cmd_start = 1'b0;
    initial begin bus_rvalid = 1'b0; done_pulse = 1'b0; end

    // host float word -> LF (lfloat.from_host_word)
    function [36:0] widen;
        input [31:0] w;
        reg signed [23:0] m;
        reg signed [7:0]  e;
        begin
            m = w[31:8];
            e = w[7:0];
            widen = (m == 24'sd0) ? LF_ZERO : {m, 3'b000, $signed({{2{e[7]}}, e}) - 10'sd3};
        end
    endfunction

    // ---- the program: segment words (host), quotes (host), prices (pricer) ---------------------------------
    wire        prog_we = bus_we && (bus_addr[14:10] == 5'd1);
    reg  [9:0]  prog_ra = 10'd0;
    wire [31:0] prog_q;
    ram_sdp #(.DW(32), .AW(10)) u_prog (.clk(clk), .we(prog_we), .waddr(bus_addr[9:0]), .wdata(bus_wdata),
                                        .raddr(prog_ra), .rdata(prog_q));
    wire        q_we = bus_we && (bus_addr[14:12] == 3'b001);
    wire [9:0]  pr_q_addr;
    wire [9:0]  qa_q;
    wire [26:0] qw0_q, qw1_q, qw2_q, qw3_q;
    ram_sdp #(.DW(10), .AW(9)) u_qa (.clk(clk), .we(q_we && bus_addr[2:0] == 3'd0), .waddr(bus_addr[11:3]),
                                     .wdata(bus_wdata[9:0]), .raddr(pr_q_addr[8:0]), .rdata(qa_q));
    ram_sdp #(.DW(27), .AW(9)) u_qw0 (.clk(clk), .we(q_we && bus_addr[2:0] == 3'd1), .waddr(bus_addr[11:3]),
                                     .wdata(bus_wdata[26:0]), .raddr(pr_q_addr[8:0]), .rdata(qw0_q));
    ram_sdp #(.DW(27), .AW(9)) u_qw1 (.clk(clk), .we(q_we && bus_addr[2:0] == 3'd2), .waddr(bus_addr[11:3]),
                                     .wdata(bus_wdata[26:0]), .raddr(pr_q_addr[8:0]), .rdata(qw1_q));
    ram_sdp #(.DW(27), .AW(9)) u_qw2 (.clk(clk), .we(q_we && bus_addr[2:0] == 3'd3), .waddr(bus_addr[11:3]),
                                     .wdata(bus_wdata[26:0]), .raddr(pr_q_addr[8:0]), .rdata(qw2_q));
    ram_sdp #(.DW(27), .AW(9)) u_qw3 (.clk(clk), .we(q_we && bus_addr[2:0] == 3'd4), .waddr(bus_addr[11:3]),
                                     .wdata(bus_wdata[26:0]), .raddr(pr_q_addr[8:0]), .rdata(qw3_q));
    wire        pr_res_we;
    wire [9:0]  pr_res_addr;
    wire [31:0] pr_res_data, res_q;
    ram_sdp #(.DW(32), .AW(9)) u_res (.clk(clk), .we(pr_res_we), .waddr(pr_res_addr[8:0]), .wdata(pr_res_data),
                                      .raddr(bus_addr[8:0]), .rdata(res_q));

    // ---- the sequencer's state (declared early: the RAM ports below are muxed by it) ------------------------
    localparam [3:0] E_IDLE = 4'd0, E_INIT = 4'd1, E_UNIT = 4'd2, E_SEGRD = 4'd3, E_BUILD = 4'd4, E_STEP = 4'd5,
                     E_NXRD = 4'd6, E_CMB = 4'd7, E_PASS = 4'd8, E_NEXT = 4'd9, E_PRICE = 4'd10,
                     E_SEGEND = 4'd11, E_GATH = 4'd12, E_SMI = 4'd13, E_TERM = 4'd14, E_PAY = 4'd15;
    reg [3:0] es = E_IDLE;
    assign busy = (es != E_IDLE);

    // ---- segment registers ----------------------------------------------------------------------------------
    reg [10:0] sg_nsteps = 11'd1;
    reg        sg_hv = 1'b0, sg_price = 1'b0;
    reg [4:0]  sg_e = 5'd0;
    reg signed [26:0] sg_mdt = 0, sg_thm = 0;
    reg [3:0]  sg_k = 4'd0;
    reg [31:0] sg_a0 = 0, sg_da = 0, sg_idt = 0, sg_f0 = 0, sg_f1 = 0, sg_f2 = 0;
    reg [9:0]  sg_qs = 10'd0, sg_qn = 10'd0;
    reg        sg_dn_on = 1'b0, sg_up_on = 1'b0; // the second density's barrier rows
    reg [7:0]  sg_dn = 8'd0, sg_up = 8'd0;
    reg [15:0] sg_ae = 16'd0, sg_af = 16'd0;     // its absorbing steps: every - 1, first - 1
    reg [15:0] ab = 16'd0;                       // steps to the next absorbing one (0: this step absorbs)
    reg [31:0] sg_A0 = 0, sg_dA = 0, sg_B0 = 0, sg_dB = 0;   // the backward march's exercise value (words 10 .. 13)
    reg [4:0]  sg_sa = 5'd0, sg_sb = 5'd0;       // and its snapshots (word 9)
    reg [10:0] n = 11'd0;                        // the step within the segment

    // ---- ROMs ---------------------------------------------------------------------------------------------
    reg  [7:0]   grom_a;
    wire [258:0] grom_q;                         // {e^x, r, l, gp, gm, x/2, de}
    lsv_grid_rom u_grom (.clk(clk), .addr({r_prof, grom_a}), .q(grom_q));
    wire [4:0]   vrom_a;
    wire [242:0] vrom_q;
    lsv_vgrid_rom u_vrom (.clk(clk), .addr(vrom_a), .q(vrom_q));

    // ---- the builder and its tables ------------------------------------------------------------------------
    reg          bld_v = 1'b0, bld_seg = 1'b0, bld_clr = 1'b0;
    wire         bld_busy, bld_done, bld_err;
    wire         ct_we, st_we, vt_we;
    wire [4:0]   ct_wa, st_wa, vt_j;
    wire [144:0] ct_wd;
    wire [36:0]  st_wd;
    wire [2:0]   vt_sel;
    wire [80:0]  vt_data;
    lsv_builder u_bld (
        .clk(clk), .rst(rst), .p_s2(r_s2), .p_kth(r_kth), .p_kap(r_kap), .p_rx(r_rx),
        .seg_e(sg_e), .seg_mdt(sg_mdt), .seg_thm(sg_thm), .seg_bwd(r_bwd), .start_v(bld_v), .start_seg(bld_seg),
        .busy(bld_busy), .done(bld_done), .err(bld_err), .err_clear(bld_clr), .vrom_addr(vrom_a), .vrom(vrom_q),
        .ct_we(ct_we), .ct_addr(ct_wa), .ct_data(ct_wd), .st_we(st_we), .st_addr(st_wa), .st_data(st_wd),
        .vt_we(vt_we), .vt_sel(vt_sel), .vt_j(vt_j), .vt_data(vt_data));
    reg  [4:0]   ct_ra;
    wire [144:0] ct_q;
    ram_sdp #(.DW(145), .AW(5)) u_ct (.clk(clk), .we(ct_we), .waddr(ct_wa), .wdata(ct_wd), .raddr(ct_ra),
                                      .rdata(ct_q));
    reg [36:0] ST [0:31];
    integer zz;
    initial for (zz = 0; zz < 32; zz = zz + 1) ST[zz] = 37'd0;
    always @(posedge clk) if (st_we) ST[st_wa] <= st_wd;

    // ---- row sums -------------------------------------------------------------------------------------------
    reg          rsu_clr = 1'b0, rsu_v = 1'b0;
    reg  [7:0]   rsu_i = 8'd0;
    reg  [4:0]   rsu_j = 5'd0;
    reg  signed [DW-1:0] rsu_m = 0;
    wire         rs_we, rsu_sat;
    wire [7:0]   rs_wa;
    wire [100:0] rs_wd;
    wire signed [55:0] tot_s0;
    wire signed [63:0] tot_s1;
    lsv_rowsum u_rsu (.clk(clk), .clear(rsu_clr), .in_valid(rsu_v), .in_i(rsu_i), .in_j(rsu_j), .m(rsu_m),
                      .rs_we(rs_we), .rs_addr(rs_wa), .rs_data(rs_wd), .tot_s0(tot_s0), .tot_s1(tot_s1),
                      .sat(rsu_sat));
    reg  [7:0]   rs_ra;
    wire [100:0] rs_q;
    ram_sdp #(.DW(101), .AW(8)) u_rs (.clk(clk), .we(rs_we), .waddr(rs_wa), .wdata(rs_wd), .raddr(rs_ra),
                                      .rdata(rs_q));
    // the second density's: S0 only (exact), from its last pass, each row's 32 lines back to back
    reg          r2_v = 1'b0, r2_clr = 1'b0;
    reg  [12:0]  r2_a = 13'd0;
    reg  signed [DW-1:0] r2_m = 0;
    reg  signed [46:0] a2 = 0;
    reg  signed [55:0] tot2 = 0;
    reg          rs2_we = 1'b0;
    reg  [7:0]   rs2_wa = 8'd0;
    reg  [46:0]  rs2_wd = 47'd0;
    wire signed [46:0] s2n = ((r2_a[4:0] == 5'd0) ? 47'sd0 : a2) + r2_m;
    always @(posedge clk) begin
        rs2_we <= 1'b0;
        if (r2_v) begin
            a2 <= s2n;
            if (r2_a[4:0] == 5'd31) begin
                rs2_we <= 1'b1; rs2_wa <= r2_a[12:5]; rs2_wd <= s2n;
                tot2 <= tot2 + s2n;
            end
        end
        if (r2_clr) tot2 <= 56'sd0;
    end
    wire [46:0]  rs2_q;
    ram_sdp #(.DW(47), .AW(8)) u_rs2 (.clk(clk), .we(rs2_we), .waddr(rs2_wa), .wdata(rs2_wd), .raddr(rs_ra),
                                      .rdata(rs2_q));

    // the LF processor's ports (below)
    wire         ld_en, ls_we;
    wire [4:0]   ld_sel;
    wire [7:0]   ld_row, ls_row;
    wire [3:0]   ls_sel;
    wire [36:0]  ls_data;

    // ---- the smiles (host words, address {e, w}: lfp.smile_words) and the slices the processor makes of them --
    reg  [3:0]  cur_e = 4'd0;                    // the expiry whose smile is evaluated
    wire        sm_we = bus_we && bus_addr[14] && (bus_addr[13:12] == 2'd0);
    reg  [11:0] sm_ra;
    wire [31:0] sm_q;
    ram_sdp #(.DW(32), .AW(12)) u_sm (.clk(clk), .we(sm_we), .waddr(bus_addr[11:0]), .wdata(bus_wdata),
                                      .raddr(sm_ra), .rdata(sm_q));
    // the walk: each row's piece of the smile -> the piece RAM {t, p0, p1, p2, p3}
    reg          gat_go = 1'b0;
    wire         gat_busy, nd_we;
    wire [11:0]  gat_sm_a;
    wire [7:0]   gat_row, nd_row;
    wire [184:0] nd_data, pc_q;
    lsv_gather u_gat (.clk(clk), .rst(rst), .start(gat_go), .e(cur_e), .busy(gat_busy), .sm_addr(gat_sm_a),
                      .sm_q(sm_q), .rom_row(gat_row), .xh(grom_q[73:37]), .nd_we(nd_we), .nd_row(nd_row),
                      .nd_data(nd_data));
    ram_sdp #(.DW(185), .AW(8)) u_pc (.clk(clk), .we(nd_we), .waddr(nd_row), .wdata(nd_data), .raddr(ld_row),
                                      .rdata(pc_q));
    // the slices w, w', w'' of each expiry at the rows (LF), address {e, row}
    reg  [11:0] w_ra;
    wire [36:0] w0_q, w1_q, w2_q;
    ram_sdp #(.DW(37), .AW(12)) u_w0 (.clk(clk), .we(ls_we && ls_sel == 4'd7), .waddr({cur_e, ls_row}),
                                      .wdata(ls_data), .raddr(w_ra), .rdata(w0_q));
    ram_sdp #(.DW(37), .AW(12)) u_w1 (.clk(clk), .we(ls_we && ls_sel == 4'd8), .waddr({cur_e, ls_row}),
                                      .wdata(ls_data), .raddr(w_ra), .rdata(w1_q));
    ram_sdp #(.DW(37), .AW(12)) u_w2 (.clk(clk), .we(ls_we && ls_sel == 4'd9), .waddr({cur_e, ls_row}),
                                      .wdata(ls_data), .raddr(w_ra), .rdata(w2_q));

    // ---- the LF processor: the Dupire unit's and the combiner's programs (lsv/model/lfp.py) -------------------
    // The Dupire job: the step whose sigma^2 it makes next (under the passes of the step before)
    reg  [3:0]   dj_k = 4'd0;
    reg  [31:0]  dj_a0 = 32'd0, dj_da = 32'd0, dj_idt = 32'd0;
    reg  [10:0]  dj_n = 11'd0;
    reg          lfp_go = 1'b0;
    localparam [2:0] SRC_DUP = 3'd0, SRC_CMB = 3'd1, SRC_UNIT = 3'd2, SRC_CMBB = 3'd3, SRC_PAY = 3'd4,
                     SRC_TERM = 3'd5;
    reg  [2:0]   lfp_src = 3'd0;                 // the run's inputs: Dupire's, the combiner's f, the unit leverage,
                                                 // the backward combiner's w0 and dw, the exercise value's words
    reg  [7:0]   lfp_entry = 8'd0;
    wire         lfp_busy, lfp_flag;
    reg  [36:0]  ld_lf;
    reg  [63:0]  ld_fix;
    wire [36:0]  cmb_f = widen((n == 11'd0) ? sg_f0 : (n == 11'd1) ? sg_f1 : sg_f2);
    reg  [36:0]  li0, li1, li2, li3;
    always @(*) begin
        li0 = widen(dj_a0); li1 = widen(dj_da); li2 = widen(dj_idt); li3 = LF_ZERO;
        case (lfp_src)
            SRC_CMB:  li0 = cmb_f;
            SRC_UNIT: li0 = widen(r_lunit);
            SRC_CMBB: begin li0 = widen(sg_f0); li1 = widen(sg_f1); end
            SRC_PAY:  begin li0 = widen(sg_A0); li1 = widen(sg_dA); li2 = widen(sg_B0); li3 = widen(sg_dB); end
            SRC_TERM: begin li0 = widen(r_terma); li1 = LF_ZERO; li2 = widen(r_termb); li3 = LF_ZERO; end
            default: ;
        endcase
    end
    lsv_lfp u_lfp (
        .clk(clk), .rst(rst), .start(lfp_go), .entry(lfp_entry), .busy(lfp_busy),
        .in0(li0), .in1(li1), .in2(li2), .in3(li3),
        .ld_en(ld_en), .ld_sel(ld_sel), .ld_row(ld_row), .ld_lf(ld_lf), .ld_fix(ld_fix),
        .st_we(ls_we), .st_sel(ls_sel), .st_row(ls_row), .st_data(ls_data), .flag(lfp_flag));
    // the load port: RAM addresses at the request, the word the clock after
    localparam [4:0] L_WLO = 5'd1, L_WHI = 5'd2, L_W1LO = 5'd3, L_W1HI = 5'd4, L_W2LO = 5'd5, L_W2HI = 5'd6,
                     L_XH = 5'd7, L_NFIX = 5'd8, L_S0 = 5'd9, L_S1 = 5'd10, L_TOT0 = 5'd11, L_TOT1 = 5'd12,
                     L_EB = 5'd13, L_SG = 5'd14, L_R = 5'd15, L_L = 5'd16, L_GP = 5'd17, L_GM = 5'd18,
                     L_SVA = 5'd19, L_SVS = 5'd23, L_TJ = 5'd24, L_P0 = 5'd25, L_P1 = 5'd26, L_P2 = 5'd27,
                     L_P3 = 5'd28, L_EX = 5'd29, L_SA = 5'd30, L_SB = 5'd31;
    wire ld_lo = (ld_sel == L_WLO) || (ld_sel == L_W1LO) || (ld_sel == L_W2LO);
    always @(*) begin
        w_ra  = {ld_lo ? dj_k - 4'd1 : dj_k, ld_row};
        sm_ra = gat_busy ? gat_sm_a : {cur_e, 3'd0, ld_sel - L_SVA};       // the walk, or SVI a .. sigma
    end
    reg  [4:0]   ld_sel1 = 5'd0;
    reg          lo0_1 = 1'b0;                   // the lower slice of the first interval: zero
    always @(posedge clk) begin
        ld_sel1 <= ld_sel;
        lo0_1   <= ld_lo && (dj_k == 4'd0);
    end
    reg  [1:0]   e3 = 2'd0;                      // the E history's bank of this global step (mod 3)
    wire [1:0]   e3r = (e3 == 2'd2) ? 2'd0 : e3 + 2'd1;      // two steps back
    wire [36:0]  sg_q, eb_q;
    ram_sdp #(.DW(37), .AW(8)) u_sg (.clk(clk), .we(ls_we && ls_sel == 4'd1), .waddr(ls_row), .wdata(ls_data),
                                     .raddr(ld_row), .rdata(sg_q));
    ram_sdp #(.DW(37), .AW(10)) u_eh (.clk(clk), .we(ls_we && ls_sel == 4'd2), .waddr({e3, ls_row}), .wdata(ls_data),
                                      .raddr({e3r, ld_row}), .rdata(eb_q));
    always @(*) begin
        ld_lf  = LF_ZERO;
        ld_fix = 64'd0;
        case (ld_sel1)
            L_WLO, L_WHI:   ld_lf = lo0_1 ? LF_ZERO : w0_q;
            L_W1LO, L_W1HI: ld_lf = lo0_1 ? LF_ZERO : w1_q;
            L_W2LO, L_W2HI: ld_lf = lo0_1 ? LF_ZERO : w2_q;
            5'd19, 5'd20, 5'd21, 5'd22, 5'd23: ld_lf = widen(sm_q);
            L_TJ:   ld_lf = pc_q[184:148];
            L_P0:   ld_lf = pc_q[147:111];
            L_P1:   ld_lf = pc_q[110:74];
            L_P2:   ld_lf = pc_q[73:37];
            L_P3:   ld_lf = pc_q[36:0];
            L_XH:   ld_lf = grom_q[73:37];
            L_NFIX: ld_fix = {53'd0, (lfp_src == SRC_DUP) ? dj_n : (lfp_src == SRC_TERM) ? 11'd0 : n};  // Dupire's
                                                 // job's step; the combiner's and the exercise value's: this step
            L_S0:   ld_fix = {{17{rs_q[100]}}, rs_q[100:54]};
            L_S1:   ld_fix = {{10{rs_q[53]}}, rs_q[53:0]};
            L_TOT0: ld_fix = {{8{tot_s0[55]}}, tot_s0};
            L_TOT1: ld_fix = tot_s1;
            L_EB:   ld_lf = eb_q;
            L_SG:   ld_lf = sg_q;
            L_R:    ld_lf = grom_q[221:185];
            L_L:    ld_lf = grom_q[184:148];
            L_GP:   ld_lf = grom_q[147:111];
            L_GM:   ld_lf = grom_q[110:74];
            L_EX:   ld_lf = grom_q[258:222];
            L_SA, L_SB: ld_lf = m2_q[36:0];      // a snapshot (M2 at {slot, row}: the read below)
            default: ;
        endcase
    end
    // the row coefficients {lam r, lam l, gp L, gm L}, one RAM each (the store port writes one at a time)
    reg  [7:0]   co_ra;
    wire [36:0]  clr_q, cll_q, cgp_q, cgm_q;
    ram_sdp #(.DW(37), .AW(8)) u_clr (.clk(clk), .we(ls_we && ls_sel == 4'd3), .waddr(ls_row), .wdata(ls_data),
                                      .raddr(co_ra), .rdata(clr_q));
    ram_sdp #(.DW(37), .AW(8)) u_cll (.clk(clk), .we(ls_we && ls_sel == 4'd4), .waddr(ls_row), .wdata(ls_data),
                                      .raddr(co_ra), .rdata(cll_q));
    ram_sdp #(.DW(37), .AW(8)) u_cgp (.clk(clk), .we(ls_we && ls_sel == 4'd5), .waddr(ls_row), .wdata(ls_data),
                                      .raddr(co_ra), .rdata(cgp_q));
    ram_sdp #(.DW(37), .AW(8)) u_cgm (.clk(clk), .we(ls_we && ls_sel == 4'd6), .waddr(ls_row), .wdata(ls_data),
                                      .raddr(co_ra), .rdata(cgm_q));
    wire [147:0] co_q = {clr_q, cll_q, cgp_q, cgm_q};
    // the exercise value per row (the PAY program's store, to DF fraction bits): the backward march's payoff RAM
    wire signed [DW-1:0] pf_y, pay_q;
    wire         pf_sat;
    lf_to_fix #(.W(DW)) u_pf (.clk(clk), .am(ls_data[36:10]), .ae(ls_data[9:0]), .F(10'sd40), .y(pf_y), .sat(pf_sat));
    reg  [1:0]   pf_we = 2'd0;
    reg  [7:0]   pf_r1 = 8'd0, pf_r2 = 8'd0;
    always @(posedge clk) begin
        pf_we <= {pf_we[0], ls_we && ls_sel == 4'd11};
        pf_r1 <= ls_row;
        pf_r2 <= pf_r1;
    end
    reg  [7:0]   pay_ra;
    ram_sdp #(.DW(DW), .AW(8)) u_pay (.clk(clk), .we(pf_we[1]), .waddr(pf_r2), .wdata(pf_y), .raddr(pay_ra),
                                      .rdata(pay_q));

    // ---- the pricer -----------------------------------------------------------------------------------------
    reg          pr_go = 1'b0;
    wire         pr_busy, pr_sat;
    wire [7:0]   pr_rs_a, pr_rom_a;
    lsv_pricer u_pr (
        .clk(clk), .rst(rst), .start(pr_go), .qs(sg_qs), .qn(sg_qn), .tot_s0(r_m2 ? tot2 : tot_s0),
        .rs_addr(pr_rs_a), .rs(r_m2 ? {rs2_q, 54'd0} : rs_q), .rom_addr(pr_rom_a), .rom(grom_q[221:0]),
        .q_addr(pr_q_addr), .q_data({qa_q, qw0_q, qw1_q, qw2_q, qw3_q}),
        .res_we(pr_res_we), .res_addr(pr_res_addr), .res_data(pr_res_data), .busy(pr_busy), .sat(pr_sat));

    // shared read ports: the grid ROM and the row sums (the pricer, the processor, the bus when idle)
    always @(*) begin
        grom_a = (es == E_PRICE) ? pr_rom_a : gat_busy ? gat_row : ld_row;
        case (es)
            E_IDLE:  rs_ra = bus_addr[8:1];
            E_PRICE: rs_ra = pr_rs_a;
            default: rs_ra = ld_row;
        endcase
    end

    // ---- the arrays -------------------------------------------------------------------------------------------
    reg              m_we = 1'b0, b_we = 1'b0, c_we = 1'b0, q_we2 = 1'b0;
    reg  [12:0]      m_wa = 0, b_wa = 0, c_wa = 0, q_wa2 = 0;
    reg  [DW-1:0]    m_wd = 0, b_wd = 0;
    reg  [XW-1:0]    c_wd = 0;
    reg  [RF+1:0]    q_wd2 = 0;
    reg  [12:0]      m_ra, b_ra, c_ra, q_ra;
    wire [DW-1:0]    m_q, b_q;
    wire [XW-1:0]    c_q;
    wire [RF+1:0]    q_q;
    ram_sdp #(.DW(DW), .AW(13))   u_M (.clk(clk), .we(m_we), .waddr(m_wa), .wdata(m_wd), .raddr(m_ra), .rdata(m_q));
    reg              m2_we = 1'b0;               // the second density (same addresses as M)
    reg  [DW-1:0]    m2_wd = 0;
    wire [DW-1:0]    m2_q;
    generate if (FULL) begin : g_m2
        ram_sdp #(.DW(DW), .AW(13)) u_M2 (.clk(clk), .we(m2_we), .waddr(m_wa), .wdata(m2_wd), .raddr(m_ra),
                                          .rdata(m2_q));
    end else begin : g_no_m2
        assign m2_q = {DW{1'b0}};
    end endgenerate
    ram_sdp #(.DW(DW), .AW(13))   u_B (.clk(clk), .we(b_we), .waddr(b_wa), .wdata(b_wd), .raddr(b_ra), .rdata(b_q));
    ram_sdp #(.DW(XW), .AW(13))   u_C (.clk(clk), .we(c_we), .waddr(c_wa), .wdata(c_wd), .raddr(c_ra), .rdata(c_q));
    ram_sdp #(.DW(RF+2), .AW(13)) u_Q (.clk(clk), .we(q_we2), .waddr(q_wa2), .wdata(q_wd2), .raddr(q_ra),
                                       .rdata(q_q));

    // ---- the pass machine -------------------------------------------------------------------------------------
    localparam [2:0] P_NONE = 3'd0, P_INIT = 3'd1, P_A = 3'd2, P_B = 3'd3, P_C = 3'd4, P_D = 3'd5;
    reg  [2:0]  pk = P_NONE;
    reg  [13:0] t = 14'd0;
    reg         pass_go = 1'b0;
    reg  [2:0]  pass_kind = P_NONE;
    reg         sel2 = 1'b0;                     // the passes run on the second density
    wire        dn = (pk == P_A) || (pk == P_C);
    wire        up = (pk == P_B) || (pk == P_D);
    wire        last_up = (pk == P_D) || (pk == P_B && !sg_hv);
    wire        in_dn = dn && (t < NDN);
    wire        in_up = up && (t < NUP);
    wire [8:0]  tr = t[13:5];
    wire [7:0]  i_dn = 8'd255 - tr[7:0];         // the row a down pass reads
    wire [8:0]  nrow = 9'd256 - tr;              // the node row the stencil finishes with it
    wire [12:0] u = t[12:0];                     // an up pass's node {row, line}
    wire [12:0] na12, u7, u69;                   // node addresses down the pipelines (below)

    // reads at t
    always @(*) begin
        m_ra  = {i_dn, t[4:0]};
        co_ra = r_bwd ? i_dn + 8'd1 : i_dn;      // backward: the node's row (the stencil finishes row i + 1)
        ct_ra = t[4:0];
        b_ra  = u;
        c_ra  = u;
        q_ra  = u;
        if (dn) begin
            b_ra = na12;
            c_ra = na12;
        end
        if (up) m_ra = u69;
        // between passes, a snapshot for the backward combiner; idle, the bus
        if (pk == P_NONE && ld_en && (ld_sel == L_SA || ld_sel == L_SB)) m_ra = {(ld_sel == L_SB) ? sg_sb : sg_sa, ld_row};
        if (es == E_IDLE) m_ra = bus_addr[13:1];
        pay_ra = (pk == P_INIT) ? u[12:5] : u69[12:5];
    end

    // ---- down passes: stencil -> (B, x elimination) -> (C, Q) ---------------------------------------------
    reg         v1 = 1'b0, top1 = 1'b0, fl1 = 1'b0;
    reg  [4:0]  j1 = 5'd0;
    reg  [12:0] na1 = 13'd0;
    always @(posedge clk) begin
        v1   <= in_dn;
        top1 <= (tr == 9'd0);
        fl1  <= tr[8];
        j1   <= t[4:0];
        na1  <= {nrow[7:0], t[4:0]};
    end
    wire        st_ov, st_sat;
    wire [4:0]  st_oj;
    wire signed [DW-1:0] st_out;
    wire [DW-1:0] mq = sel2 ? m2_q : m_q;        // the density the passes run on
    lsv_stencil #(.DW(DW), .DF(`LSV_DF), .FW(`LSV_FW), .EF(`LSV_EF), .KPF(`LSV_KPF)) u_st (
        .clk(clk), .bwd(r_bwd), .in_valid(v1), .in_j(j1), .in_top(top1), .in_flush(fl1), .a(mq),
        .lr(co_q[147:111]), .ll(co_q[110:74]), .gpl(co_q[73:37]), .gml(co_q[36:0]),
        .vdt(ct_q[144:108]), .Ec(ct_q[107:81]), .Ea(ct_q[80:54]), .Kp(ct_q[53:27]), .Km(ct_q[26:0]), .e(sg_e),
        .out_valid(st_ov), .out_j(st_oj), .out(st_out), .sat(st_sat));
    delay_line #(.W(13), .N(11)) d_na12 (.clk(clk), .d(na1), .q(na12));
    reg  [12:0] na13 = 13'd0;
    always @(posedge clk) na13 <= na12;
    // t + 13: the stencil's node; pass A: r = 2 D0/2, pass C: E0 = D0/2 + F(Y)/2 - D2
    wire signed [DW:0]   two  = {st_out, 1'b0};
    wire two_hi = (two > $signed({2'b00, {(DW-1){1'b1}}}));
    wire two_lo = (two < -$signed({2'b01, {(DW-1){1'b0}}}));
    wire signed [DW-1:0] two_s = two_hi ? {1'b0, {(DW-1){1'b1}}} : two_lo ? {1'b1, {(DW-1){1'b0}}} : two[DW-1:0];
    wire signed [XW+1:0] e0 = $signed({{(XW+2-DW){b_q[DW-1]}}, b_q}) + $signed({{(XW+2-DW){st_out[DW-1]}}, st_out})
                              - $signed({{2{c_q[XW-1]}}, c_q});
    wire e0_hi = (e0 > $signed({{(XW+3-DW){1'b0}}, {(DW-1){1'b1}}}));
    wire e0_lo = (e0 < -$signed({{(XW+3-DW){1'b0}}, 1'b1, {(DW-1){1'b0}}}));
    wire signed [DW-1:0] e0_s = e0_hi ? {1'b0, {(DW-1){1'b1}}} : e0_lo ? {1'b1, {(DW-1){1'b0}}} : e0[DW-1:0];
    reg              xe_v = 1'b0, xe_top = 1'b0;
    reg  [12:0]      xe_a = 13'd0;
    reg  signed [DW-1:0] xe_r = 0;
    // the x elimination's coefficients: forward (lam r) of the node's row and (lam l) of the row above (45 and 77
    // clocks after the read: the stencil's row lag and its pipeline); backward a = (lam l) and b = (lam r) of the
    // node's own row, which co_ra already reads (13 clocks)
    wire [36:0]      lr13, lr45, ll13, ll77;
    delay_line #(.W(37), .N(13)) d_lr (.clk(clk), .d(co_q[147:111]), .q(lr13));
    delay_line #(.W(37), .N(32)) d_lr2 (.clk(clk), .d(lr13), .q(lr45));
    delay_line #(.W(37), .N(13)) d_ll (.clk(clk), .d(co_q[110:74]), .q(ll13));
    delay_line #(.W(37), .N(64)) d_ll2 (.clk(clk), .d(ll13), .q(ll77));
    wire             xo_v, xe_sat;
    wire signed [XW-1:0] xo_f;
    wire [RF+1:0]    xo_cq;
    lsv_xelim #(.DW(DW), .XW(XW), .PW(`LSV_PW), .PF(`LSV_PF), .RF(RF)) u_xe (
        .clk(clk), .bwd(r_bwd), .in_valid(xe_v), .in_top(xe_top), .r(xe_r), .lr(r_bwd ? ll13 : lr45),
        .ll_up(r_bwd ? lr13 : ll77), .s(ST[xe_a[4:0]]),
        .out_valid(xo_v), .fo(xo_f), .cqo(xo_cq), .sat(xe_sat));
    wire [12:0] xa40;
    delay_line #(.W(13), .N(40)) d_xa (.clk(clk), .d(xe_a), .q(xa40));

    // ---- up passes: (C, Q, B) -> x substitution -> v solve -> (M, C, row sums) ---------------------------------
    reg              v1u = 1'b0, bot1 = 1'b0;
    reg  [12:0]      u1 = 13'd0;
    always @(posedge clk) begin
        v1u  <= in_up;
        bot1 <= (u[12:5] == 8'd0);
        u1   <= u;
    end
    wire signed [DW:0]   twob = {b_q, 1'b0};
    wire twob_hi = (twob > $signed({2'b00, {(DW-1){1'b1}}}));
    wire twob_lo = (twob < -$signed({2'b01, {(DW-1){1'b0}}}));
    wire signed [DW-1:0] twob_s = twob_hi ? {1'b0, {(DW-1){1'b1}}} : twob_lo ? {1'b1, {(DW-1){1'b0}}} : twob[DW-1:0];
    wire             xs_ov, xs_sat;
    wire signed [DW-1:0] xs_z;
    lsv_xsub #(.DW(DW), .XW(XW), .RF(RF)) u_xs (
        .clk(clk), .bwd(r_bwd), .in_valid(v1u), .in_bottom(bot1), .f(c_q), .cq(q_q), .r((pk == P_B) ? twob_s : b_q),
        .out_valid(xs_ov), .z(xs_z), .sat(xs_sat));
    delay_line #(.W(13), .N(6)) d_u7 (.clk(clk), .d(u1), .q(u7));
    delay_line #(.W(13), .N(62)) d_u69 (.clk(clk), .d(u7), .q(u69));
    reg  [12:0] u70 = 13'd0;
    always @(posedge clk) u70 <= u69;
    wire             vs_ov, vs_sat;
    wire [4:0]       vs_oj;
    wire signed [DW-1:0] vs_y;
    lsv_vsolve #(.DW(DW), .XW(XW), .KW(`LSV_KW), .NF(`LSV_NF), .KF(`LSV_KF)) u_vs (
        .clk(clk), .bwd(r_bwd), .tw(vt_we), .tsel(vt_sel), .tj(vt_j), .tdata(vt_data),
        .in_valid(xs_ov), .in_j(u7[4:0]), .r(xs_z), .out_valid(vs_ov), .out_j(vs_oj), .y(vs_y), .sat(vs_sat));
    wire signed [DW:0] nm = $signed({mq[DW-1], mq}) + $signed({vs_y[DW-1], vs_y});
    wire nm_hi = (nm > $signed({2'b00, {(DW-1){1'b1}}}));
    wire nm_lo = (nm < -$signed({2'b01, {(DW-1){1'b0}}}));
    wire signed [DW-1:0] nm_s = nm_hi ? {1'b0, {(DW-1){1'b1}}} : nm_lo ? {1'b1, {(DW-1){1'b0}}} : nm[DW-1:0];

    // ---- the init pass's masses ---------------------------------------------------------------------------
    wire [7:0] i0 = r_prof ? `LSV_I0_FINE : `LSV_I0_COARSE;
    wire [7:0] i0p = i0 + 8'd1;
    wire [4:0] j0p = r_j0 + 5'd1;
    wire [DW-1:0] m_init = (u == {i0, r_j0})  ? {r_mhi0, r_mlo0} :
                           (u == {i0, j0p})   ? {r_mhi1, r_mlo1} :
                           (u == {i0p, r_j0}) ? {r_mhi2, r_mlo2} :
                           (u == {i0p, j0p})  ? {r_mhi3, r_mlo3} : {DW{1'b0}};
    wire [7:0] i2p = r_i2 + 8'd1;
    wire [4:0] j2p = r_j2 + 5'd1;
    wire [DW-1:0] m2_init = (u == {r_i2, r_j2}) ? {r_nhi0, r_nlo0} :
                            (u == {r_i2, j2p})  ? {r_nhi1, r_nlo1} :
                            (u == {i2p, r_j2})  ? {r_nhi2, r_nlo2} :
                            (u == {i2p, j2p})   ? {r_nhi3, r_nlo3} : {DW{1'b0}};
    // the backward march's start: the payoff at the maturity, max(A + B e^x, 0) of the row (the payoff RAM, read
    // a clock before), but in the blend window's middle rows the host's words
    reg  [12:0] u_i1 = 13'd0;
    always @(posedge clk) u_i1 <= u;
    wire [7:0]  trow = u_i1[12:5];
    wire signed [DW-1:0] term_v = (trow == r_brow + 8'd1) ? $signed({r_bh1hi, r_bh1lo}) :
                                  (trow == r_brow + 8'd2) ? $signed({r_bh2hi, r_bh2lo}) :
                                  (pay_q[DW-1] ? {DW{1'b0}} : pay_q);
    // the second density's last pass: the node written is at or beyond a barrier
    wire [7:0] wrow = u70[12:5];
    wire absorb = (ab == 16'd0) && ((sg_dn_on && (wrow <= sg_dn)) || (sg_up_on && (wrow >= sg_up)));

    // ---- array writes, row-sum input, flags ----------------------------------------------------------------
    always @(posedge clk) begin
        m_we  <= 1'b0;
        m2_we <= 1'b0;
        b_we  <= 1'b0;
        c_we  <= 1'b0;
        q_we2 <= 1'b0;
        rsu_v <= 1'b0;
        r2_v  <= 1'b0;
        rsu_clr <= pass_go && (pass_kind == P_INIT || (!sel2 && (pass_kind == P_D || (pass_kind == P_B && !sg_hv))));
        r2_clr  <= pass_go && sel2 && (pass_kind == P_D || (pass_kind == P_B && !sg_hv));
        xe_v  <= 1'b0;
        // init: the start masses (both densities), and the first one's row sums; backward the payoff at the
        // maturity (M2 holds the forward march's snapshots: untouched)
        if (pk == P_INIT && !r_bwd && t < NUP) begin
            m_we <= 1'b1; m_wa <= u; m_wd <= m_init;
            m2_we <= 1'b1; m2_wd <= m2_init;
            rsu_v <= 1'b1; rsu_i <= u[12:5]; rsu_j <= u[4:0]; rsu_m <= m_init;
        end
        if (pk == P_INIT && r_bwd && t >= 14'd1 && t <= NUP) begin
            m_we <= 1'b1; m_wa <= u_i1; m_wd <= term_v;
        end
        // a snapshot of the combiner's Em (forward, MODE bit 4, at the segment's absorbing steps), between passes
        if (pk == P_NONE && ls_we && ls_sel == 4'd10 && r_snap && !r_bwd && ab == 16'd0 && !r_nsnap[5]) begin
            m2_we <= 1'b1; m_wa <= {r_nsnap[4:0], ls_row}; m2_wd <= {5'd0, ls_data};
        end
        if (pf_we[1] && pf_sat) f_sat <= 1'b1;
        // down passes: B and the x elimination's input at t + 14, C and Q at its output
        if (dn) begin
            b_we  <= st_ov;
            b_wa  <= na13;
            b_wd  <= (pk == P_A) ? st_out : e0_s;
            xe_v  <= st_ov;
            xe_top <= (na13[12:5] == 8'd255);
            xe_a  <= na13;
            xe_r  <= (pk == P_A) ? two_s : e0_s;
            if (st_ov && (((pk == P_A) && (two_hi || two_lo)) || ((pk == P_C) && (e0_hi || e0_lo)))) f_sat <= 1'b1;
            c_we  <= xo_v;
            c_wa  <= xa40;
            c_wd  <= xo_f;
            q_we2 <= xo_v;
            q_wa2 <= xa40;
            q_wd2 <= xo_cq;
        end
        // up passes: the new masses at t + 71 (and D2 for pass C); the second density's last pass zeroes the
        // rows at or beyond the barriers
        if (up) begin
            m_we <= vs_ov && !sel2; m2_we <= vs_ov && sel2; m_wa <= u70;
            // backward with the exercise: the step's last pass projects on the exercise value of the row
            m_wd <= (r_bwd && r_ex && last_up && (pay_q > nm_s)) ? pay_q : nm_s;
            m2_wd <= (last_up && absorb) ? {DW{1'b0}} : nm_s;
            if (pk == P_B && sg_hv) begin
                c_we <= vs_ov; c_wa <= u70; c_wd <= {{(XW-DW){vs_y[DW-1]}}, vs_y};
            end
            if (last_up && !sel2) begin
                rsu_v <= vs_ov; rsu_i <= u70[12:5]; rsu_j <= u70[4:0]; rsu_m <= nm_s;
            end
            if (last_up && sel2) begin
                r2_v <= vs_ov; r2_a <= u70; r2_m <= absorb ? {DW{1'b0}} : nm_s;
            end
            if (vs_ov && (nm_hi || nm_lo)) f_sat <= 1'b1;
            if (v1u && (pk == P_B) && (twob_hi || twob_lo)) f_sat <= 1'b1;
        end
        if (st_sat || xe_sat || (xs_sat && xs_ov) || vs_sat || rsu_sat) f_sat <= 1'b1;
        if (lfp_flag && lfp_busy) f_lev <= 1'b1;     // (the processor's flag stays until its next start)
        if (pr_sat) f_psat <= 1'b1;
        if (es == E_IDLE && cmd_start) begin f_sat <= 1'b0; f_lev <= 1'b0; f_psat <= 1'b0; end
    end

    // the pass counter
    always @(posedge clk) begin
        if (rst) begin
            pk <= P_NONE;
        end else if (pass_go) begin
            pk <= pass_kind;
            t  <= 14'd0;
        end else if (pk != P_NONE) begin
            t <= t + 14'd1;
            if ((pk == P_INIT && t == T_INIT) || (dn && t == T_DN) || (up && t == T_UP)) pk <= P_NONE;
        end
    end

    // ---- the sequencer ----------------------------------------------------------------------------------------
    reg [1:0]  guard = 2'd0;
    reg [5:0]  seg = 6'd0;
    reg [3:0]  sw = 4'd0;                        // segment word being read
    reg [2:0]  cur = P_NONE;                     // the pass running
    wire units_idle = (guard == 2'd0) && !bld_busy && !lfp_busy && !pr_busy && !gat_busy && (pk == P_NONE);
    always @(posedge clk) begin
        bld_v   <= 1'b0;
        bld_seg <= 1'b0;
        bld_clr <= 1'b0;
        lfp_go  <= 1'b0;
        gat_go  <= 1'b0;
        pr_go   <= 1'b0;
        pass_go <= 1'b0;
        done_pulse <= 1'b0;
        if (guard != 2'd0) guard <= guard - 2'd1;
        if (es != E_IDLE) cycles <= cycles + 32'd1;
        if (rst) begin
            es <= E_IDLE;
        end else case (es)
            E_IDLE: if (cmd_start) begin
                f_done <= 1'b0; cycles <= 32'd0; steps <= 32'd0; seg <= 6'd0; e3 <= 2'd0; r_nsnap <= 6'd0;
                bld_clr <= 1'b1; bld_v <= 1'b1;
                guard <= 2'd3;
                if (r_bwd) begin                         // the payoff at the maturity first (the PAY program, n = 0)
                    dj_n <= 11'd0;
                    lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_PAY; lfp_src <= SRC_TERM;
                    es <= E_TERM;
                end else begin
                    pass_go <= 1'b1; pass_kind <= P_INIT;
                    es <= E_INIT;
                end
            end
            E_TERM: if (units_idle) begin
                pass_go <= 1'b1; pass_kind <= P_INIT; guard <= 2'd3; es <= E_INIT;
            end
            E_INIT: if (units_idle) begin
                if (r_lev) begin                         // the smiles first: expiry 0 .. NEXP - 1
                    cur_e <= 4'd0;
                    if (r_nexp != 5'd0) begin gat_go <= 1'b1; guard <= 2'd3; es <= E_GATH; end
                    else begin es <= E_SEGRD; sw <= 4'd0; end
                end else begin                   // the unit coefficients, once
                    lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_UNIT; lfp_src <= SRC_UNIT; guard <= 2'd3; es <= E_UNIT;
                end
            end
            E_UNIT: if (units_idle) begin es <= E_SEGRD; sw <= 4'd0; end
            // an expiry's smile: the rows' pieces, then the SMILE program (w, w', w'' into the slices)
            E_GATH: if (units_idle) begin
                lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_SMILE; lfp_src <= SRC_CMB; guard <= 2'd3; es <= E_SMI;
            end
            E_SMI: if (units_idle) begin
                if ({1'b0, cur_e} + 5'd1 < r_nexp) begin
                    cur_e <= cur_e + 4'd1; gat_go <= 1'b1; guard <= 2'd3; es <= E_GATH;
                end else begin
                    es <= E_SEGRD; sw <= 4'd0;
                end
            end
            // the segment's words: w = 0 .. 13 (asked for at sw = w, there at sw = w + 2)
            E_SEGRD: begin
                prog_ra <= {seg, sw};
                sw <= sw + 4'd1;
                case (sw)
                    4'd2:  begin sg_price <= prog_q[31]; sg_hv <= prog_q[30]; sg_e <= prog_q[20:16];
                                 sg_nsteps <= prog_q[10:0]; end
                    4'd3:  sg_mdt <= prog_q[26:0];
                    4'd4:  sg_thm <= prog_q[26:0];
                    4'd5:  sg_k   <= prog_q[3:0];
                    4'd6:  sg_a0  <= prog_q;
                    4'd7:  sg_da  <= prog_q;
                    4'd8:  sg_idt <= prog_q;
                    4'd9:  sg_f0  <= prog_q;
                    4'd10: sg_f1  <= prog_q;
                    4'd11: begin sg_f2 <= prog_q; sg_sa <= prog_q[4:0]; sg_sb <= prog_q[12:8]; end
                    4'd12: begin sg_qs <= prog_q[9:0]; sg_qn <= prog_q[25:16]; sg_A0 <= prog_q; end
                    4'd13: begin
                        sg_up_on <= prog_q[31]; sg_up <= prog_q[23:16]; sg_dn_on <= prog_q[15]; sg_dn <= prog_q[7:0];
                        sg_dA <= prog_q;
                    end
                    4'd14: begin sg_ae <= prog_q[31:16]; sg_af <= prog_q[15:0]; sg_B0 <= prog_q; end
                    4'd15: begin
                        sg_dB <= prog_q;
                        bld_seg <= 1'b1; guard <= 2'd3; es <= E_BUILD;
                        if (r_lev && seg == 6'd0) begin  // the first step's sigma^2, under the builder
                            dj_k <= sg_k; dj_a0 <= sg_a0; dj_da <= sg_da; dj_idt <= sg_idt; dj_n <= 11'd0;
                            lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_DUPIRE; lfp_src <= SRC_DUP;
                        end
                    end
                    default: ;
                endcase
            end
            E_BUILD: if (units_idle) begin n <= 11'd0; ab <= sg_af; es <= E_STEP; end
            E_STEP: begin
                guard <= 2'd3;
                if (r_lev) begin                         // the combiner (forward with the trend when f is not zero;
                    lfp_go <= 1'b1; es <= E_CMB;         // backward from the snapshots)
                    if (r_bwd) begin
                        lfp_src <= SRC_CMBB; lfp_entry <= `LSV_LFP_CMB_B;
                    end else begin
                        lfp_src <= SRC_CMB;
                        lfp_entry <= (cmb_f[36:10] != 27'd0) ? `LSV_LFP_CMB_F : `LSV_LFP_CMB;
                    end
                end else if (r_bwd && r_ex) begin        // the exercise value (no leverage)
                    lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_PAY; lfp_src <= SRC_PAY; es <= E_PAY;
                end else begin
                    pass_go <= 1'b1; pass_kind <= P_A; cur <= P_A; sel2 <= 1'b0; es <= E_PASS;
                end
            end
            E_CMB, E_PAY: if (units_idle) begin
                if (es == E_CMB && r_bwd && r_ex) begin  // the step's exercise value, before its passes
                    lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_PAY; lfp_src <= SRC_PAY; guard <= 2'd3; es <= E_PAY;
                end else begin
                    pass_go <= 1'b1; pass_kind <= P_A; cur <= P_A; sel2 <= 1'b0; guard <= 2'd3; es <= E_PASS;
                    // the next step's sigma^2, under the passes
                    if (r_lev && n + 11'd1 < sg_nsteps) begin
                        dj_k <= sg_k; dj_a0 <= sg_a0; dj_da <= sg_da; dj_idt <= sg_idt; dj_n <= n + 11'd1;
                        lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_DUPIRE; lfp_src <= SRC_DUP;
                    end else if (r_lev && {1'b0, seg} + 7'd1 < r_nseg) begin
                        sw <= 4'd0; es <= E_NXRD;
                    end
                end
            end
            // the next segment's words 3 .. 6 (k, a0, da, 1/dT) for its first step's sigma^2 (read at sw, there
            // at sw + 2), while pass A runs
            E_NXRD: begin
                prog_ra <= {seg + 6'd1, sw + 4'd3};
                sw <= sw + 4'd1;
                case (sw)
                    4'd2: dj_k  <= prog_q[3:0];
                    4'd3: dj_a0 <= prog_q;
                    4'd4: dj_da <= prog_q;
                    4'd5: begin
                        dj_idt <= prog_q; dj_n <= 11'd0;
                        lfp_go <= 1'b1; lfp_entry <= `LSV_LFP_DUPIRE; lfp_src <= SRC_DUP; guard <= 2'd3;
                        es <= E_PASS;
                    end
                    default: ;
                endcase
            end
            // the step's passes; then (the second density on) the same passes on M2
            E_PASS: if (units_idle) begin
                guard <= 2'd3;
                case (cur)
                    P_A: begin pass_go <= 1'b1; pass_kind <= P_B; cur <= P_B; end
                    P_C: begin pass_go <= 1'b1; pass_kind <= P_D; cur <= P_D; end
                    default:
                        if (cur == P_B && sg_hv) begin
                            pass_go <= 1'b1; pass_kind <= P_C; cur <= P_C;
                        end else if (r_m2 && !sel2) begin
                            pass_go <= 1'b1; pass_kind <= P_A; cur <= P_A; sel2 <= 1'b1;
                        end else
                            es <= E_NEXT;
                endcase
            end
            E_NEXT: begin
                steps <= steps + 32'd1;
                e3    <= e3r;
                ab    <= (ab == 16'd0) ? sg_ae : ab - 16'd1;
                if (r_snap && !r_bwd && r_lev && ab == 16'd0 && !r_nsnap[5]) r_nsnap <= r_nsnap + 6'd1;
                if (n + 11'd1 < sg_nsteps) begin
                    n <= n + 11'd1; es <= E_STEP;
                end else if (sg_price) begin
                    pr_go <= 1'b1; guard <= 2'd3; es <= E_PRICE;
                end else
                    es <= E_SEGEND;
            end
            E_PRICE: if (units_idle) es <= E_SEGEND;
            E_SEGEND: begin
                if ({1'b0, seg} + 7'd1 < r_nseg) begin
                    seg <= seg + 6'd1; sw <= 4'd0; es <= E_SEGRD;
                end else begin
                    f_done <= 1'b1; done_pulse <= 1'b1; es <= E_IDLE;
                end
            end
            default: es <= E_IDLE;
        endcase
    end

    // ---- the bus ---------------------------------------------------------------------------------------------
    wire reg_sel = (bus_addr[14:10] == 5'd0);
    always @(posedge clk) begin
        cmd_start <= 1'b0;
        if (bus_we && reg_sel) begin
            case (bus_addr[5:0])
                6'h00: cmd_start <= bus_wdata[0];
                6'h01: begin
                    r_prof <= bus_wdata[0]; r_lev <= bus_wdata[1]; r_m2 <= bus_wdata[2] && FULL;
                    r_bwd <= bus_wdata[3] && FULL; r_snap <= bus_wdata[4] && FULL; r_ex <= bus_wdata[5] && FULL;
                end
                6'h20: r_lunit <= bus_wdata;
                6'h21: r_terma <= bus_wdata;
                6'h22: r_termb <= bus_wdata;
                6'h23: r_brow  <= bus_wdata[7:0];
                6'h24: r_bh1lo <= bus_wdata;
                6'h25: r_bh1hi <= bus_wdata[9:0];
                6'h26: r_bh2lo <= bus_wdata;
                6'h27: r_bh2hi <= bus_wdata[9:0];
                6'h02: r_nseg <= bus_wdata[6:0];
                6'h03: r_s2  <= bus_wdata[26:0];
                6'h04: r_kth <= bus_wdata[26:0];
                6'h05: r_kap <= bus_wdata[26:0];
                6'h06: r_rx  <= bus_wdata[26:0];
                6'h07: r_j0  <= bus_wdata[4:0];
                6'h08: r_mlo0 <= bus_wdata;
                6'h09: r_mhi0 <= bus_wdata[9:0];
                6'h0A: r_mlo1 <= bus_wdata;
                6'h0B: r_mhi1 <= bus_wdata[9:0];
                6'h0C: r_mlo2 <= bus_wdata;
                6'h0D: r_mhi2 <= bus_wdata[9:0];
                6'h0E: r_mlo3 <= bus_wdata;
                6'h0F: r_mhi3 <= bus_wdata[9:0];
                6'h13: r_nexp <= bus_wdata[4:0];
                6'h14: begin r_i2 <= bus_wdata[7:0]; r_j2 <= bus_wdata[12:8]; end
                6'h18: r_nlo0 <= bus_wdata;
                6'h19: r_nhi0 <= bus_wdata[9:0];
                6'h1A: r_nlo1 <= bus_wdata;
                6'h1B: r_nhi1 <= bus_wdata[9:0];
                6'h1C: r_nlo2 <= bus_wdata;
                6'h1D: r_nhi2 <= bus_wdata[9:0];
                6'h1E: r_nlo3 <= bus_wdata;
                6'h1F: r_nhi3 <= bus_wdata[9:0];
                default: ;
            endcase
        end
    end
    localparam [1:0] RD_REG = 2'd0, RD_RES = 2'd1, RD_RS = 2'd2, RD_M = 2'd3;
    reg [1:0]  rd_kind = RD_REG;
    reg        rd_h = 1'b0;
    reg [31:0] rd_reg = 32'd0;
    always @(posedge clk) begin
        bus_rvalid <= bus_re;
        rd_h <= bus_addr[0];
        rd_kind <= bus_addr[14] ? RD_M : (bus_addr[14:9] == 6'd16) ? RD_RES : (bus_addr[14:9] == 6'd18) ? RD_RS
                   : RD_REG;
        case (bus_addr[5:0])
            6'h00: rd_reg <= {26'd0, f_psat, f_lev, bld_err, f_sat, f_done, busy};
            6'h01: rd_reg <= {26'd0, r_ex, r_snap, r_bwd, r_m2, r_lev, r_prof};
            6'h20: rd_reg <= r_lunit;
            6'h21: rd_reg <= r_terma;
            6'h22: rd_reg <= r_termb;
            6'h23: rd_reg <= {24'd0, r_brow};
            6'h24: rd_reg <= r_bh1lo;
            6'h25: rd_reg <= {22'd0, r_bh1hi};
            6'h26: rd_reg <= r_bh2lo;
            6'h27: rd_reg <= {22'd0, r_bh2hi};
            6'h28: rd_reg <= {26'd0, r_nsnap};
            6'h02: rd_reg <= {25'd0, r_nseg};
            6'h03: rd_reg <= {{5{r_s2[26]}}, r_s2};
            6'h04: rd_reg <= {{5{r_kth[26]}}, r_kth};
            6'h05: rd_reg <= {{5{r_kap[26]}}, r_kap};
            6'h06: rd_reg <= {{5{r_rx[26]}}, r_rx};
            6'h07: rd_reg <= {27'd0, r_j0};
            6'h08: rd_reg <= r_mlo0;
            6'h09: rd_reg <= {22'd0, r_mhi0};
            6'h0A: rd_reg <= r_mlo1;
            6'h0B: rd_reg <= {22'd0, r_mhi1};
            6'h0C: rd_reg <= r_mlo2;
            6'h0D: rd_reg <= {22'd0, r_mhi2};
            6'h0E: rd_reg <= r_mlo3;
            6'h0F: rd_reg <= {22'd0, r_mhi3};
            6'h10: rd_reg <= cycles;
            6'h11: rd_reg <= steps;
            6'h12: rd_reg <= ID;
            6'h13: rd_reg <= {27'd0, r_nexp};
            6'h14: rd_reg <= {19'd0, r_j2, r_i2};
            6'h18: rd_reg <= r_nlo0;
            6'h19: rd_reg <= {22'd0, r_nhi0};
            6'h1A: rd_reg <= r_nlo1;
            6'h1B: rd_reg <= {22'd0, r_nhi1};
            6'h1C: rd_reg <= r_nlo2;
            6'h1D: rd_reg <= {22'd0, r_nhi2};
            6'h1E: rd_reg <= r_nlo3;
            6'h1F: rd_reg <= {22'd0, r_nhi3};
            default: rd_reg <= 32'd0;
        endcase
    end
    always @(*) begin
        case (rd_kind)
            RD_RES:  bus_rdata = res_q;
            RD_RS:   bus_rdata = r_m2 ? (rd_h ? {{17{rs2_q[46]}}, rs2_q[46:32]} : rs2_q[31:0])
                                      : (rd_h ? {{17{rs_q[100]}}, rs_q[100:86]} : rs_q[85:54]);
            RD_M:    bus_rdata = rd_h ? {{22{m_q[DW-1]}}, m_q[DW-1:32]} : m_q[31:0];
            default: bus_rdata = rd_reg;
        endcase
    end
endmodule
`default_nettype wire
