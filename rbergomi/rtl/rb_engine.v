// Rough Bergomi Monte Carlo engine: P path lanes, a histogram unit, the
// schedule and coefficient stores, and a register interface.  Bit-exact
// reference: rbergomi/model/rb_fixed.py (RbEngine; timing: solve_cycles).
//
// A solve: clear the histograms of the NSEG segments (2 NSEG with MODE
// bit 1); then NBATCH batches, each sending P x M paths through every
// segment (per segment: load its coefficients, then its steps, M slots per
// step, one slot per clock in every lane); at the end of a segment the
// lanes hand the histogram unit every path's key (the forward, a running
// extreme or the Asian average over its window) and whether it was knocked
// out; at the end, every histogram becomes running sums.  The clock count
// depends on the schedule only.
//
// Register map (15-bit word addresses, 32-bit data)
//   0x0000  W  CTRL      bit0 start
//           R  STATUS    bit0 busy, bit1 done, bit2 datapath saturated, bit3 histogram overrun,
//                        bit4 f = 2^key saturated (a key at or above 8, 2^8 F_w), bit5 an emitted path
//                        statistic saturated; bits 2..5 are cleared by start
//   0x0001  RW NSEG      segments (expiries), 1 .. 16 (1 .. 8 with MODE bit 1)
//   0x0002  RW NBATCH    batches of P x M paths, 1 .. 2^24 - 1
//   0x0003  RW SEED
//   0x0004  RW MODE      bit0 antithetic pairs, bit1 knocked paths of segment s go to histogram NSEG + s
//                        (otherwise they are left out)
//   0x0005  RW R1        rho / ln 2, Q2.16
//   0x0006  RW R3        sqrt(1 - rho^2) / ln 2, Q2.16
//   0x0007  R  CYCLES    clock cycles of the last solve
//   0x0008  R  ID        0x52425247 ("RBRG")
//   0x0009  R  CAPS      {LNSTEP[31:28], LNSEG[27:24], LNB[23:20], LNM[19:16], NF[15:8], P[7:0]}
//   0x0400 + 64 s + w    W  segment s:  w = 0 {sh[19:16], nsteps[9:0]}, 1 x0 (Q6.26), 2 c1, 3 c2 (Q4.23),
//                           4 m (Q2.16), 5 CQ_s (Q2.21),
//                           6 path {ms[11:8], dn[4], up[3], win[2], key[1:0]}, 7 bu, 8 bd (Q6.26),
//                           16 + l d_l (Q1.25), 32 + l a_l (Q4.23)
//                           nsteps 1 .. 1023 (the host never sends 0)
//                           key: 0 X - Xw, 1 Mx - Xw, 2 Mn - Xw, 3 2^-ms S (linear: f = key)
//   0x0800 + i           W  step i: B_i (Q7.21); at most 1024 steps in all
//   0x4000 + 4 e + w     R  histogram entry e = {histogram[3:0], bin[7:0]}: w = 0 cnt, 1 s1[31:0], 2 s1[55:32]
`include "rb_defs.vh"
`default_nettype none
module rb_engine #(
    parameter P   = 6,
    parameter NF  = 8,
    parameter LNM = 5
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
    localparam CW    = `RB_CW;
    localparam LNSEG = `RB_LNSEG;
    localparam LNST  = `RB_LNSTEP;
    localparam M     = 1 << LNM;
    localparam NW0   = 9;                           // segment words 0 .. 8, then d_l and a_l
    localparam NW    = NW0 + 2 * NF;                // segment words kept per segment
    localparam PWW   = 2 + 1 + 1 + 4 + 32 + 32;     // path words to the lanes {key, up, dn, ms, bu, bd}
    localparam [3:0] CAP_LNST = `RB_LNSTEP, CAP_LNSEG = `RB_LNSEG, CAP_LNB = `RB_LNB, CAP_LNM = LNM;
    localparam [7:0] CAP_NF = NF, CAP_P = P;

    // ------------------------------------------------------------------
    // registers
    // ------------------------------------------------------------------
    reg  [LNSEG:0]  r_nseg = 1;
    reg  [23:0]     r_nbatch = 1;
    reg  [31:0]     r_seed = 32'h1234ABCD;
    reg             r_anti = 1'b0, r_ki = 1'b0;
    reg  signed [`RB_RW-1:0] r_r1 = 0, r_r3 = 0;
    reg  [31:0]     cycles = 0;
    assign cycle_count = cycles;
    reg             done_flag = 1'b0, f_sat = 1'b0, f_ovr = 1'b0, f_fsat = 1'b0, f_psat = 1'b0;
    reg             cmd_start = 1'b0;

    wire reg_sel  = (bus_addr[14:10] == 5'd0);
    wire seg_sel  = (bus_addr[14:10] == 5'd1);
    wire step_sel = (bus_addr[14:10] == 5'd2);
    wire hist_sel = bus_addr[14];

    // ------------------------------------------------------------------
    // segment words: one small RAM per word, all read at once
    // ------------------------------------------------------------------
    reg  [LNSEG-1:0] s_rd = 0;                      // segment whose words the RAMs show
    wire [31:0]      sw_q [0:NW-1];
    genvar gi;
    generate
        for (gi = 0; gi < NW; gi = gi + 1) begin : segw
            // word index on the bus: 0..8 as they are, d_l at 16 + l, a_l at 32 + l
            localparam integer WA = (gi < NW0) ? gi : (gi < NW0 + NF) ? 16 + (gi - NW0) : 32 + (gi - NW0 - NF);
            ram_sdp #(.DW(32), .AW(LNSEG)) u_w (
                .clk(clk), .we(bus_we & seg_sel & (bus_addr[5:0] == WA)), .waddr(bus_addr[LNSEG+5:6]),
                .wdata(bus_wdata), .raddr(s_rd), .rdata(sw_q[gi]));
        end
    endgenerate

    // the coefficients of the segment being run
    reg  [9:0]       cur_n = 0;
    reg  [3:0]       cur_sh = 0;
    reg  signed [31:0] cur_x0 = 0;
    reg  signed [CW-1:0] cur_c1 = 0, cur_c2 = 0;
    reg  signed [`RB_MBW-1:0]  cur_mb = 0;
    reg  signed [`RB_CQSW-1:0] cur_cqs = 0;
    reg  [NF*CW-1:0] cur_d = 0, cur_a = 0;
    reg  [1:0]       cur_key = 2'd0;
    reg              cur_win = 1'b0, cur_up = 1'b0, cur_dn = 1'b0;
    reg  [3:0]       cur_ms = 4'd0;
    reg  [31:0]      cur_bu = 0, cur_bd = 0;

    // ------------------------------------------------------------------
    // step words
    // ------------------------------------------------------------------
    reg  [LNST-1:0]  iss_i = 0;
    wire [31:0]      b_q;
    ram_sdp #(.DW(32), .AW(LNST)) u_steps (
        .clk(clk), .we(bus_we & step_sel), .waddr(bus_addr[LNST-1:0]), .wdata(bus_wdata),
        .raddr(iss_i), .rdata(b_q));

    // ------------------------------------------------------------------
    // lanes
    // ------------------------------------------------------------------
    reg              iss_v = 1'b0, iss_first = 1'b0, iss_last = 1'b0, iss_odd = 1'b0, iss_win = 1'b0;
    reg  [LNM-1:0]   iss_m = 0;
    reg              seed_load = 1'b0;
    wire [LNM-1:0]   buf_raddr;
    wire [P*(`RB_XW+1)-1:0] buf_rdata;
    wire [P-1:0]     sat_y, sat_x, sat_p;
    // the segment's path words reach the lanes with its path-steps at c12: one delay for all lanes
    // (a path-step issued at clock t sees the words of clock t, as the coefficients at c2)
    wire [1:0]       pw_key;
    wire             pw_up, pw_dn;
    wire [3:0]       pw_ms;
    wire [31:0]      pw_bu, pw_bd;
    delay_line #(.W(PWW), .N(`RB_PW_LAT)) u_pw (
        .clk(clk), .d({cur_key, cur_up, cur_dn, cur_ms, cur_bu, cur_bd}),
        .q({pw_key, pw_up, pw_dn, pw_ms, pw_bu, pw_bd}));
    generate
        for (gi = 0; gi < P; gi = gi + 1) begin : lane
            rb_lane #(.NF(NF), .LNM(LNM), .LANE(gi)) u_lane (
                .clk(clk), .seed_load(seed_load), .seed(r_seed),
                .iss_v(iss_v), .iss_m(iss_m), .iss_first(iss_first), .iss_last(iss_last), .iss_odd(iss_odd),
                .iss_win(iss_win), .b1(b_q[`RB_BW-1:0]),
                .r1(r_r1), .r3(r_r3), .c1(cur_c1), .c2(cur_c2), .mb(cur_mb), .cqs(cur_cqs),
                .d_flat(cur_d), .a_flat(cur_a),
                .pw_key(pw_key), .pw_up(pw_up), .pw_dn(pw_dn), .pw_ms(pw_ms), .pw_bu(pw_bu), .pw_bd(pw_bd),
                .buf_raddr(buf_raddr), .buf_rdata(buf_rdata[gi*(`RB_XW+1) +: `RB_XW+1]),
                .sat_y(sat_y[gi]), .sat_x(sat_x[gi]), .sat_p(sat_p[gi]));
        end
    endgenerate

    // ------------------------------------------------------------------
    // histogram unit; an emission starts BUF_LAT + ACC_LAG clocks after slot 0 of a segment's
    // last step is issued (the lanes write their buffers from BUF_LAT on)
    // ------------------------------------------------------------------
    reg              clr_go = 1'b0, pfx_go = 1'b0;
    reg  [LNSEG-1:0] seg = 0;
    wire             emit0 = iss_v & iss_last & (iss_m == 0);
    wire             acc_go;
    wire [LNSEG-1:0] acc_seg;
    delay_line #(.W(1 + LNSEG), .N(`RB_BUF_LAT + `RB_ACC_LAG)) u_emit (
        .clk(clk), .d({emit0, seg}), .q({acc_go, acc_seg}));
    wire             acc_busy, acc_ovr, acc_fsat;
    wire [`RB_CNTW+`RB_S1W-1:0] h_rd;
    wire [LNSEG:0]   nslot = r_ki ? {r_nseg[LNSEG-1:0], 1'b0} : r_nseg;     // the host keeps NSEG <= 8 then
    rb_acc #(.P(P), .LNM(LNM)) u_acc (
        .clk(clk), .rst(rst), .clr_go(clr_go), .pfx_go(pfx_go), .nslot(nslot), .nseg(r_nseg), .ki(r_ki),
        .acc_go(acc_go), .acc_seg(acc_seg), .acc_sh(cur_sh), .acc_x0(cur_x0), .acc_lin(cur_key == 2'd3),
        .busy(acc_busy), .overrun(acc_ovr), .fsat(acc_fsat),
        .buf_raddr(buf_raddr), .buf_rdata(buf_rdata),
        .rd_entry(bus_addr[LNSEG+`RB_LNB+1:2]), .rd_q(h_rd));

    // ------------------------------------------------------------------
    // sequencer
    // ------------------------------------------------------------------
    localparam [3:0] S_IDLE = 4'd0, S_CLR = 4'd1, S_CLRW = 4'd2, S_SEGA = 4'd3, S_SEGW = 4'd4,
                     S_SEGB = 4'd5, S_RUN = 4'd6, S_DRAIN = 4'd7, S_PFX = 4'd8, S_PFXW = 4'd9, S_DONE = 4'd10;
    reg  [3:0]       state = S_IDLE;
    reg  [23:0]      batch = 0;
    reg  [9:0]       k = 0;                         // step within the segment
    reg  [LNM-1:0]   m = 0;                         // slot
    reg  [LNST-1:0]  i = 0;                         // step within the batch
    reg  [4:0]       dr = 0;                        // drain counter
    integer          fi;
    assign busy = (state != S_IDLE);

    always @(posedge clk) begin
        iss_v      <= 1'b0;
        seed_load  <= 1'b0;
        clr_go     <= 1'b0;
        pfx_go     <= 1'b0;
        done_pulse <= 1'b0;
        if (state != S_IDLE) cycles <= cycles + 32'd1;
        if (|sat_y | |sat_x) f_sat  <= 1'b1;
        if (acc_ovr)         f_ovr  <= 1'b1;
        if (acc_fsat)        f_fsat <= 1'b1;
        if (|sat_p)          f_psat <= 1'b1;
        if (rst) begin
            state <= S_IDLE;
            done_flag <= 1'b0;
        end else begin
            case (state)
                S_IDLE: if (cmd_start) begin
                    done_flag <= 1'b0; f_sat <= 1'b0; f_ovr <= 1'b0; f_fsat <= 1'b0; f_psat <= 1'b0;
                    cycles    <= 32'd0;
                    seed_load <= 1'b1;
                    clr_go    <= 1'b1;
                    batch     <= 24'd0;
                    seg       <= 0;
                    s_rd      <= 0;
                    i         <= 0;                 // (a solve that ran before left it at its last step)
                    state     <= S_CLR;
                end
                S_CLR:  state <= S_CLRW;                // the histogram unit has taken the command
                S_CLRW: if (!acc_busy) state <= S_SEGA;
                // ---- a segment: its words are read (s_rd = seg), then loaded
                S_SEGA: state <= S_SEGW;
                S_SEGW: state <= S_SEGB;
                S_SEGB: begin
                    cur_n   <= sw_q[0][9:0];
                    cur_sh  <= sw_q[0][19:16];
                    cur_x0  <= sw_q[1];
                    cur_c1  <= sw_q[2][CW-1:0];
                    cur_c2  <= sw_q[3][CW-1:0];
                    cur_mb  <= sw_q[4][`RB_MBW-1:0];
                    cur_cqs <= sw_q[5][`RB_CQSW-1:0];
                    cur_key <= sw_q[6][1:0];
                    cur_win <= sw_q[6][2];
                    cur_up  <= sw_q[6][3];
                    cur_dn  <= sw_q[6][4];
                    cur_ms  <= sw_q[6][11:8];
                    cur_bu  <= sw_q[7];
                    cur_bd  <= sw_q[8];
                    for (fi = 0; fi < NF; fi = fi + 1) begin
                        cur_d[fi*CW +: CW] <= sw_q[NW0 + fi][CW-1:0];
                        cur_a[fi*CW +: CW] <= sw_q[NW0 + NF + fi][CW-1:0];
                    end
                    k     <= 10'd0;
                    m     <= 0;
                    state <= S_RUN;
                end
                S_RUN: begin
                    iss_v     <= 1'b1;
                    iss_m     <= m;
                    iss_first <= (seg == 0) && (k == 0);
                    iss_last  <= (k == cur_n - 1'b1);
                    iss_odd   <= r_anti & m[0];
                    iss_win   <= cur_win && (k == 0);
                    iss_i     <= i;
                    m         <= m + 1'b1;
                    if (m == M - 1) begin
                        i <= i + 1'b1;
                        if (k == cur_n - 1'b1) begin                    // last step of the segment
                            if (seg != r_nseg - 1'b1) begin
                                seg   <= seg + 1'b1;
                                s_rd  <= seg + 1'b1;
                                state <= S_SEGA;
                            end else if (batch != r_nbatch - 1'b1) begin
                                batch <= batch + 1'b1;
                                seg   <= 0;
                                s_rd  <= 0;
                                i     <= 0;
                                state <= S_SEGA;
                            end else begin
                                dr    <= 0;
                                state <= S_DRAIN;
                            end
                        end else begin
                            k <= k + 1'b1;
                        end
                    end
                end
                // ---- the last emission goes through the lanes and the histogram unit
                S_DRAIN: begin
                    if (dr != 5'd31) dr <= dr + 1'b1;
                    if (dr >= `RB_BUF_LAT + `RB_ACC_LAG && !acc_busy) begin
                        pfx_go <= 1'b1;
                        state  <= S_PFX;
                    end
                end
                S_PFX:  state <= S_PFXW;
                S_PFXW: if (!acc_busy) state <= S_DONE;
                S_DONE: begin
                    done_flag  <= 1'b1;
                    done_pulse <= 1'b1;
                    state      <= S_IDLE;
                end
                default: state <= S_IDLE;
            endcase
        end
    end

    // ------------------------------------------------------------------
    // bus
    // ------------------------------------------------------------------
    always @(posedge clk) begin
        cmd_start <= 1'b0;
        if (bus_we & reg_sel) begin
            case (bus_addr[3:0])
                4'h0: cmd_start <= bus_wdata[0];
                4'h1: r_nseg    <= bus_wdata[LNSEG:0];
                4'h2: r_nbatch  <= bus_wdata[23:0];
                4'h3: r_seed    <= bus_wdata;
                4'h4: begin r_anti <= bus_wdata[0]; r_ki <= bus_wdata[1]; end
                4'h5: r_r1      <= bus_wdata[`RB_RW-1:0];
                4'h6: r_r3      <= bus_wdata[`RB_RW-1:0];
                default: ;
            endcase
        end
    end

    reg        rd_hist = 1'b0;
    reg [1:0]  rd_w = 0;
    reg [31:0] rd_reg = 0;
    always @(posedge clk) begin
        bus_rvalid <= bus_re;
        rd_hist    <= hist_sel;
        rd_w       <= bus_addr[1:0];
        case (bus_addr[3:0])
            4'h0:    rd_reg <= {26'd0, f_psat, f_fsat, f_ovr, f_sat, done_flag, busy};
            4'h1:    rd_reg <= {{(31-LNSEG){1'b0}}, r_nseg};
            4'h2:    rd_reg <= {8'd0, r_nbatch};
            4'h3:    rd_reg <= r_seed;
            4'h4:    rd_reg <= {30'd0, r_ki, r_anti};
            4'h5:    rd_reg <= {{(32-`RB_RW){r_r1[`RB_RW-1]}}, r_r1};
            4'h6:    rd_reg <= {{(32-`RB_RW){r_r3[`RB_RW-1]}}, r_r3};
            4'h7:    rd_reg <= cycles;
            4'h8:    rd_reg <= 32'h52425247;
            4'h9:    rd_reg <= {CAP_LNST, CAP_LNSEG, CAP_LNB, CAP_LNM, CAP_NF, CAP_P};
            default: rd_reg <= 32'd0;
        endcase
    end
    always @(*) begin
        if (!rd_hist)        bus_rdata = rd_reg;
        else if (rd_w == 0)  bus_rdata = h_rd[`RB_CNTW+`RB_S1W-1:`RB_S1W];
        else if (rd_w == 1)  bus_rdata = h_rd[31:0];
        else if (rd_w == 2)  bus_rdata = {{(64-`RB_S1W){1'b0}}, h_rd[`RB_S1W-1:32]};
        else                 bus_rdata = 32'd0;
    end
endmodule
`default_nettype wire
