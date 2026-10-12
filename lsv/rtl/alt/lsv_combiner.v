// The LSV engine's leverage combiner (lsv/model/lsv_fixed.py Leverage.combine and coefficients), bit for bit.
// It runs after a step's last pass, when every row sum of the new masses is known:
//
//   vbar = (sum S1) / (sum S0),  ev = eps vbar                                   (once)
//   per row, one a clock:
//   E  = (S1 + ev) / (S0 + eps)
//   Em = min(max(E + f (E - E_back), 0.8 E), 1.2 E)       (Em = E when f is zero: no history yet, or none wanted)
//   lam = min(max(sigma^2 / Em, LAM_MIN), LAM_MAX)        (lam = 1 when the leverage is off)
//   L = sqrt(lam);  lr = lam r,  ll = lam l,  gpL = gp L,  gmL = gm L      -> the coefficient RAM
//   E -> the history RAM (read again two steps later as E_back)
//
// S0 is the row's mass (DF fraction bits), S1 its sum of v m (SF fraction bits).  Every value in between is LF
// ({m[26:0], e[9:0]}).  The clamp of lam raises lev_flag in a row that holds mass (S0 > 2^(DF-30)).
`include "lsv_defs.vh"
`default_nettype none
module lsv_combiner #(
    parameter DF = 40,
    parameter SF = 44
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          start,          // pulse: combine the rows of the step just made
    input  wire          lev_on,         // 0: lam = 1 in every row
    input  wire [36:0]   f,              // the step's extrapolation factor (LF; zero: none)
    input  wire [55:0]   tot_s0,         // sum over the rows of S0
    input  wire [63:0]   tot_s1,         // sum over the rows of S1
    // row sums (RAM, 1-clock read)
    output wire [7:0]    rs_addr,
    input  wire [46:0]   rs_s0,
    input  wire [53:0]   rs_s1,
    // sigma^2 of the step (RAM, 1-clock read)
    output wire [7:0]    sg_addr,
    input  wire [36:0]   sg,
    // E two steps back (RAM, 1-clock read) and this step's E (write)
    output wire [7:0]    eb_addr,
    input  wire [36:0]   eb,
    output reg           e_we,
    output reg  [7:0]    e_addr,
    output reg  [36:0]   e_data,
    // the grid ROM's row: {r, l, gp, gm} (1-clock read)
    output wire [7:0]    rom_addr,
    input  wire [147:0]  rom,
    // the coefficient RAM: {lr, ll, gpL, gmL}
    output reg           co_we,
    output reg  [7:0]    co_addr,
    output reg  [147:0]  co_data,
    output reg           busy,
    output reg           lev_flag        // sticky until start
);
    // constants (lsv_fixed.py: EPS, EX_LO, EX_HI, LAM_MIN, LAM_MAX, ONE)
    initial begin
        e_we = 1'b0; e_addr = 8'd0; e_data = 37'd0; co_we = 1'b0; co_addr = 8'd0; co_data = 148'd0;
        busy = 1'b0; lev_flag = 1'b0;
    end
    localparam [36:0] EPS     = `LSV_EPS;
    localparam [36:0] EX_LO   = `LSV_EX_LO;
    localparam [36:0] EX_HI   = `LSV_EX_HI;
    localparam [36:0] LAM_MIN = `LSV_LAM_MIN;
    localparam [36:0] LAM_MAX = `LSV_LAM_MAX;
    localparam [36:0] ONE     = `LSV_ONE;
    localparam [36:0] ZERO    = `LSV_ZERO;
    // ---- control: phase 0 pushes the totals through (vbar), phase 1 streams the rows -------------------------
    localparam P_VB = 26;                     // vbar ready this many clocks after it is pushed
    localparam LATR = 72;                     // a row's coefficients are written this many clocks after its read
    reg [1:0]  ph = 2'd0;
    reg [8:0]  cnt = 9'd0;
    reg [8:0]  row = 9'd0;
    reg [7:0]  rd_addr = 8'd0;            // the address the RAMs see this clock ...
    reg        rd_v = 1'b0;               // ... and whether it is a row's read
    reg        tot_go = 1'b0;             // the totals are presented this clock
    always @(posedge clk) begin
        tot_go <= 1'b0;
        rd_v   <= 1'b0;
        if (rst) begin
            ph <= 2'd0; busy <= 1'b0;
        end else case (ph)
            2'd0: if (start) begin
                ph <= 2'd1; cnt <= 9'd0; busy <= 1'b1; tot_go <= 1'b1;
            end
            2'd1: begin                       // wait for vbar and ev
                cnt <= cnt + 9'd1;
                if (cnt == P_VB + 6) begin
                    ph <= 2'd2; cnt <= 9'd0; row <= 9'd0;
                end
            end
            2'd2: begin                       // read rows 0 .. 255, one a clock
                rd_addr <= row[7:0];
                rd_v    <= 1'b1;
                row     <= row + 9'd1;
                if (row == 9'd255) begin ph <= 2'd3; cnt <= 9'd0; end
            end
            2'd3: begin                       // drain
                cnt <= cnt + 9'd1;
                if (cnt == LATR + 4) begin ph <= 2'd0; busy <= 1'b0; end
            end
        endcase
    end
    assign rs_addr  = rd_addr;
    assign sg_addr  = rd_addr;
    assign eb_addr  = rd_addr;
    assign rom_addr = rd_addr;
    // the RAMs answer one clock after the address: v1 / r1 mark the answers
    reg       v1 = 1'b0;
    reg [7:0] r1 = 8'd0;
    always @(posedge clk) begin
        v1 <= rd_v;
        r1 <= rd_addr;
    end
    // ---- the norm units: totals in phase 1, rows in phase 2 ------------------------------------------------
    wire signed [63:0] x0 = tot_go ? $signed({{8{tot_s0[55]}}, tot_s0}) : $signed({{17{rs_s0[46]}}, rs_s0});
    wire signed [63:0] x1 = tot_go ? $signed(tot_s1) : $signed({{10{rs_s1[53]}}, rs_s1});
    wire signed [26:0] s0m, s1m;
    wire signed [9:0]  s0e, s1e;
    wire o0, o1;
    localparam signed [11:0] EDF = -DF, ESF = -SF;
    lf_norm #(.XW(64), .EW(12)) u_s0 (.clk(clk), .x(x0), .e(EDF), .mo(s0m), .eo(s0e), .ovf(o0));
    lf_norm #(.XW(64), .EW(12)) u_s1 (.clk(clk), .x(x1), .e(ESF), .mo(s1m), .eo(s1e), .ovf(o1));
    // vbar mode: num = s1 + 0, den = s0 + 0 (exact); row mode: num = s1 + ev, den = s0 + eps
    reg [3:0] tg = 4'd0;                   // the totals' way through the norm (3 clocks)
    always @(posedge clk) tg <= {tg[2:0], tot_go};
    reg [36:0] ev = 37'd0;
    wire [36:0] add_n = tg[2] ? ZERO : ev;
    wire [36:0] add_d = tg[2] ? ZERO : EPS;
    wire signed [26:0] num_m, den_m, E_m;
    wire signed [9:0]  num_e, den_e, E_e;
    wire on_, od_;
    lf_add u_num (.clk(clk), .am(s1m), .ae(s1e), .bm(add_n[36:10]), .be(add_n[9:0]), .mo(num_m), .eo(num_e), .ovf(on_));
    lf_add u_den (.clk(clk), .am(s0m), .ae(s0e), .bm(add_d[36:10]), .be(add_d[9:0]), .mo(den_m), .eo(den_e), .ovf(od_));
    wire dz1;
    lf_div #(.K(4)) u_E (.clk(clk), .am(num_m), .ae(num_e), .bm(den_m), .be(den_e), .mo(E_m), .eo(E_e), .dz(dz1));
    // vbar comes out 3 + 5 + 12 = 20 clocks after the totals; ev = eps vbar 6 later
    reg [25:0] tgd = 26'd0;
    always @(posedge clk) tgd <= {tgd[24:0], tot_go};
    wire signed [26:0] evm;
    wire signed [9:0]  eve;
    wire oev;
    lf_mul u_ev (.clk(clk), .am(EPS[36:10]), .ae(EPS[9:0]), .bm(E_m), .be(E_e), .mo(evm), .eo(eve), .ovf(oev));
    always @(posedge clk) if (tgd[25]) ev <= {evm, eve};
    // ---- per row: E at r + 1 + 20 = r + 21 -------------------------------------------------------------------
    // (r: the clock of the row's read; v1/r1 mark the RAMs' answers at r + 1)
    wire [36:0] eb21, sg21;
    wire [46:0] s0_21;
    delay_line #(.W(37 + 37 + 47), .N(20)) d_in (.clk(clk), .d({eb, sg, rs_s0}), .q({eb21, sg21, s0_21}));
    wire [147:0] rom21;
    delay_line #(.W(148), .N(20)) d_rom (.clk(clk), .d(rom), .q(rom21));
    wire v21;
    wire [7:0] r21;
    delay_line #(.W(9), .N(20)) d_vr (.clk(clk), .d({v1, r1}), .q({v21, r21}));
    // the history write: this step's E
    always @(posedge clk) begin
        e_we   <= v21;
        e_addr <= r21;
        e_data <= {E_m, E_e};
    end
    // dE = E - E_back (r + 26), f dE (r + 32), E + f dE (r + 37); 0.8 E, 1.2 E (r + 27, kept to r + 37)
    wire signed [26:0] dEm, fdm, em1m, lom, him;
    wire signed [9:0]  dEe, fde, em1e, loe, hie;
    wire q1, q2, q3, q4, q5;
    lf_add u_dE (.clk(clk), .am(E_m), .ae(E_e), .bm(-eb21[36:10]), .be(eb21[9:0]), .mo(dEm), .eo(dEe), .ovf(q1));
    lf_mul u_fd (.clk(clk), .am(f[36:10]), .ae(f[9:0]), .bm(dEm), .be(dEe), .mo(fdm), .eo(fde), .ovf(q2));
    wire [36:0] E26, E32;
    delay_line #(.W(37), .N(5)) d_E26 (.clk(clk), .d({E_m, E_e}), .q(E26));
    delay_line #(.W(37), .N(6)) d_E32 (.clk(clk), .d(E26), .q(E32));
    lf_add u_em (.clk(clk), .am(E32[36:10]), .ae(E32[9:0]), .bm(fdm), .be(fde), .mo(em1m), .eo(em1e), .ovf(q3));
    lf_mul u_lo (.clk(clk), .am(E_m), .ae(E_e), .bm(EX_LO[36:10]), .be(EX_LO[9:0]), .mo(lom), .eo(loe), .ovf(q4));
    lf_mul u_hi (.clk(clk), .am(E_m), .ae(E_e), .bm(EX_HI[36:10]), .be(EX_HI[9:0]), .mo(him), .eo(hie), .ovf(q5));
    wire [36:0] lo37, hi37, E37;
    delay_line #(.W(74), .N(10)) d_lh (.clk(clk), .d({lom, loe, him, hie}), .q({lo37, hi37}));
    delay_line #(.W(37), .N(5)) d_E37 (.clk(clk), .d(E32), .q(E37));
    // r + 37: Em = min(max(Em1, lo), hi), or E
    wire lt_a, lt_b;
    lf_lt u_c1 (.am(em1m), .ae(em1e), .bm(lo37[36:10]), .be(lo37[9:0]), .lt(lt_a));       // Em1 < lo
    wire [36:0] mx = lt_a ? lo37 : {em1m, em1e};
    lf_lt u_c2 (.am(hi37[36:10]), .ae(hi37[9:0]), .bm(mx[36:10]), .be(mx[9:0]), .lt(lt_b));   // hi < max
    wire [36:0] mn = lt_b ? hi37 : mx;
    wire f_on = (f[36:10] != 27'sd0);
    reg [36:0] Em38 = 37'd0;
    always @(posedge clk) Em38 <= f_on ? mn : E37;
    // r + 38: lam0 = sigma^2 / Em (r + 50)
    wire [36:0] sg38;
    delay_line #(.W(37), .N(17)) d_sg (.clk(clk), .d(sg21), .q(sg38));
    wire signed [26:0] l0m;
    wire signed [9:0]  l0e;
    wire dz2;
    lf_div #(.K(4)) u_lam (.clk(clk), .am(sg38[36:10]), .ae(sg38[9:0]), .bm(Em38[36:10]), .be(Em38[9:0]),
                           .mo(l0m), .eo(l0e), .dz(dz2));
    // r + 50: clamp (r + 51)
    wire lt_lo, lt_hi;
    lf_lt u_c3 (.am(l0m), .ae(l0e), .bm(LAM_MIN[36:10]), .be(LAM_MIN[9:0]), .lt(lt_lo));
    lf_lt u_c4 (.am(LAM_MAX[36:10]), .ae(LAM_MAX[9:0]), .bm(l0m), .be(l0e), .lt(lt_hi));
    wire [46:0] s0_50;
    delay_line #(.W(47), .N(29)) d_s0 (.clk(clk), .d(s0_21), .q(s0_50));
    wire v50;
    delay_line #(.W(1), .N(29)) d_v50 (.clk(clk), .d(v21), .q(v50));
    reg [36:0] lam51 = 37'd0;
    always @(posedge clk) begin
        lam51 <= ~lev_on ? ONE : lt_lo ? LAM_MIN : lt_hi ? LAM_MAX : {l0m, l0e};
        if (start) lev_flag <= 1'b0;
        else if (v50 && lev_on && (lt_lo || lt_hi) && ($signed(s0_50) > $signed(47'sd1 <<< (DF - 30)))) lev_flag <= 1'b1;
    end
    // r + 51: L = sqrt(lam) (r + 65), lam r and lam l (r + 57, kept to r + 71); gp L, gm L (r + 71)
    wire signed [26:0] Lm, lrm, llm, gpm, gmm;
    wire signed [9:0]  Le, lre, lle, gpe, gme;
    wire nq, w1, w2, w3, w4;
    lf_sqrt #(.K(3)) u_L (.clk(clk), .am(lam51[36:10]), .ae(lam51[9:0]), .mo(Lm), .eo(Le), .neg(nq));
    wire [147:0] rom51;
    delay_line #(.W(148), .N(30)) d_r51 (.clk(clk), .d(rom21), .q(rom51));
    lf_mul u_lr (.clk(clk), .am(lam51[36:10]), .ae(lam51[9:0]), .bm(rom51[147:121]), .be(rom51[120:111]), .mo(lrm), .eo(lre), .ovf(w1));
    lf_mul u_ll (.clk(clk), .am(lam51[36:10]), .ae(lam51[9:0]), .bm(rom51[110:84]), .be(rom51[83:74]), .mo(llm), .eo(lle), .ovf(w2));
    wire [73:0] gg65;
    delay_line #(.W(74), .N(14)) d_gg (.clk(clk), .d(rom51[73:0]), .q(gg65));
    lf_mul u_gp (.clk(clk), .am(gg65[73:47]), .ae(gg65[46:37]), .bm(Lm), .be(Le), .mo(gpm), .eo(gpe), .ovf(w3));
    lf_mul u_gm (.clk(clk), .am(gg65[36:10]), .ae(gg65[9:0]), .bm(Lm), .be(Le), .mo(gmm), .eo(gme), .ovf(w4));
    wire [73:0] lrl71;
    delay_line #(.W(74), .N(14)) d_ll (.clk(clk), .d({lrm, lre, llm, lle}), .q(lrl71));
    wire v71;
    wire [7:0] r71;
    delay_line #(.W(9), .N(50)) d_v71 (.clk(clk), .d({v21, r21}), .q({v71, r71}));
    always @(posedge clk) begin
        co_we   <= v71;
        co_addr <= r71;
        co_data <= {lrl71, gpm, gpe, gmm, gme};
    end
endmodule
`default_nettype wire
