// PDE engine: one Heston or Bates solve per start command.
//
//   host registers --> table builder --> core (ADI time stepping) --> sampler --> result RAM
//                      jump kernel   --> jump unit inside the core (JUMP_LNL > 0 only)
//
// The host writes four model scalars, a time-step schedule, a v-interpolation
// window and a table of quotes, then starts the engine.  The engine loads
// the payoff, builds the v-operator rows, and for every schedule segment
// builds that segment's tables, runs its time steps and samples the quotes
// that expire at its end.  The host reads back one 32-bit word per quote
// and weight set.
//
// Bates: with MODE bit1 set the engine also builds the jump kernel from JMU,
// JIDL, JDL and JSH, and every segment whose LMD word is not zero runs Bates
// steps.  With the bit clear (or LMD = 0, or no jump unit in the build) the
// solve is the Heston solve, bit for bit and cycle for cycle.
//
// A jump law per segment: with MODE bits 1 and 2 set the kernel is built
// again at the start of every segment whose LMD word is not zero, from that
// segment's own words in the jump-law table (0x200 + 4k), and the jump unit
// keeps them for the segment's sweeps.  JMU..JSH are then unused.  With bit
// 2 clear the engine is the one-law engine, bit for bit and cycle for cycle.
//
// Register map (word addresses on a 32-bit bus; values are sign-extended)
//   0x000  W  CTRL      bit0 start, bit1 clear error flags
//          R  STATUS    bit0 busy, bit1 done, bit2 datapath overflow, bit3 builder clamp,
//                       bit4 jump kernel clamp
//   0x001  RW S2        sigma^2            Q5.21
//   0x002  RW KTH       kappa*theta        Q5.21
//   0x003  RW KAP       kappa              Q5.21
//   0x004  RW RS        rho*sigma          Q5.21
//   0x005  RW NSEG      schedule length (1..16)
//   0x006  RW NQUOTE    number of quotes (0..256)
//   0x007  RW J0        first v row of the interpolation window
//   0x008..0x00B  RW WV0[0..3]   v weights, set 0   Q2.25
//   0x00C..0x00F  RW WV1[0..3]   v weights, set 1   Q2.25
//   0x010  R  CYCLES    clock cycles taken by the last solve
//   0x011  R  ID        0x48455354 ("HEST")
//   0x012  RW MODE      bit0 x-grid profile (0 wide, 1 short), bit1 jumps on, bit2 a jump law per segment
//   0x013  RW JMU       mu_J               Q3.24
//   0x014  RW JIDL      1 / delta          Q9.18
//   0x015  RW JDL       delta              Q1.24
//   0x016  RW JSH       jump coefficient block shift (0..11)
//   0x017  R  CAPS      {a jump law per segment[8], grid profiles[7:4], log2 jump lanes[3:0]} (0: no jump unit)
//   0x100 + 4k + 0  W   segment k: {hv[12], nsteps[11:4], e[3:0]}
//             + 1  W   segment k: mdt = dt * 2^e            Q1.25
//             + 2  W   segment k: thm = theta * dt * 2^e    Q1.25
//             + 3  W   segment k: lmd = lam * dt * 2^e / 3  Q7.20 (0: no jumps in this segment)
//   0x200 + 4k + 0..3  W   segment k's jump law (MODE bit 2): mu_J, 1/delta, delta, JSH, formats as 0x013..0x016
//   0x400 + 8q + 0  W   quote q: {seg[11:8], i0[6:0]}
//             + 1..4   quote q: wx[0..3]                    Q2.25
//   0x1000 + 2q + s R   result of quote q, weight set s      Q1.31
`include "pde_defs.vh"
`default_nettype none
module pde_engine #(
    parameter JUMP_LNL = 0              // log2 of the jump unit's lanes; 0: build without it
) (
    input  wire         clk,
    input  wire         rst,
    input  wire         bus_we,
    input  wire         bus_re,
    input  wire [15:0]  bus_addr,
    input  wire [31:0]  bus_wdata,
    output reg  [31:0]  bus_rdata,      // valid the cycle after bus_re
    output reg          bus_rvalid,
    output wire         busy,
    output reg          done_pulse,
    output wire [31:0]  cycle_count     // the CYCLES register, for the board's status screen
);
    localparam AW   = `PDE_AW;
    localparam LNV  = `PDE_LNV;
    localparam LNX  = `PDE_LNX;
    localparam DW   = `PDE_DW;
    localparam PW   = `PDE_B_PW;
    localparam WW   = 27;
    localparam LNQ  = 8;
    localparam SEGW = 4;
    localparam CW   = `PDE_CW;
    localparam LNP  = `PDE_LNPROF;
    localparam HAS_JUMP = (JUMP_LNL > 0);

    // ------------------------------------------------------------------
    // host registers
    // ------------------------------------------------------------------
    reg signed [PW-1:0] p_s2, p_kth, p_kap, p_rs;
    reg [SEGW:0]        nseg;
    reg [LNQ:0]         nquote;
    reg [LNV-1:0]       j0;
    reg [8*WW-1:0]      wv;
    reg                 start_r, errclr_r;
    reg                 done_flag;
    reg [31:0]          cycles;
    assign cycle_count = cycles;
    reg [LNP-1:0]       grid_sel;
    reg                 jump_en;
    reg                 jlaw_seg;           // MODE bit2: a jump law per segment
    reg signed [CW-1:0] j_mu, j_idl, j_dl;
    reg [3:0]           j_sh;
    reg signed [CW-1:0] a_mu, a_idl, a_dl;  // the law of the current segment (MODE bit 2)
    reg [3:0]           a_sh;

    wire sel_reg   = (bus_addr[15:8] == 8'h00);
    wire sel_sched = (bus_addr[15:8] == 8'h01);
    wire sel_jlaw  = (bus_addr[15:8] == 8'h02);
    wire sel_q     = (bus_addr >= 16'h0400) & (bus_addr < 16'h0C00);  // 256 quotes * 8 words
    wire sel_res   = (bus_addr[15:12] == 4'h1);

    // schedule: four small tables, registered read
    reg [12:0]          sch_ctl [0:(1<<SEGW)-1];
    reg signed [PW-1:0] sch_mdt [0:(1<<SEGW)-1];
    reg signed [PW-1:0] sch_thm [0:(1<<SEGW)-1];
    reg signed [CW-1:0] sch_lmd [0:(1<<SEGW)-1];
    reg [12:0]          sch_ctl_q;
    reg signed [PW-1:0] sch_mdt_q, sch_thm_q;
    reg signed [CW-1:0] sch_lmd_q;
    reg [SEGW:0]        seg;
    integer k;
    initial begin
        for (k = 0; k < (1<<SEGW); k = k + 1) begin
            sch_ctl[k] = 13'd0; sch_mdt[k] = {PW{1'b0}}; sch_thm[k] = {PW{1'b0}}; sch_lmd[k] = {CW{1'b0}};
        end
        sch_ctl_q = 13'd0; sch_mdt_q = 0; sch_thm_q = 0; sch_lmd_q = 0;
    end
    wire [SEGW-1:0] sch_waddr = bus_addr[SEGW+1:2];
    always @(posedge clk) begin
        if (bus_we & sel_sched) begin
            case (bus_addr[1:0])
                2'd0: sch_ctl[sch_waddr] <= bus_wdata[12:0];
                2'd1: sch_mdt[sch_waddr] <= bus_wdata[PW-1:0];
                2'd2: sch_thm[sch_waddr] <= bus_wdata[PW-1:0];
                2'd3: if (HAS_JUMP) sch_lmd[sch_waddr] <= bus_wdata[CW-1:0];
            endcase
        end
        sch_ctl_q <= sch_ctl[seg[SEGW-1:0]];
        sch_mdt_q <= sch_mdt[seg[SEGW-1:0]];
        sch_thm_q <= sch_thm[seg[SEGW-1:0]];
        sch_lmd_q <= sch_lmd[seg[SEGW-1:0]];
    end

    // jump laws per segment (MODE bit 2): four more small tables, registered read
    reg signed [CW-1:0] sjl_mu  [0:(1<<SEGW)-1];
    reg signed [CW-1:0] sjl_idl [0:(1<<SEGW)-1];
    reg signed [CW-1:0] sjl_dl  [0:(1<<SEGW)-1];
    reg [3:0]           sjl_sh  [0:(1<<SEGW)-1];
    reg signed [CW-1:0] sjl_mu_q, sjl_idl_q, sjl_dl_q;
    reg [3:0]           sjl_sh_q;
    initial begin
        for (k = 0; k < (1<<SEGW); k = k + 1) begin
            sjl_mu[k] = {CW{1'b0}}; sjl_idl[k] = {CW{1'b0}}; sjl_dl[k] = {CW{1'b0}}; sjl_sh[k] = 4'd0;
        end
        sjl_mu_q = 0; sjl_idl_q = 0; sjl_dl_q = 0; sjl_sh_q = 4'd0;
    end
    always @(posedge clk) begin
        if (HAS_JUMP & bus_we & sel_jlaw) begin
            case (bus_addr[1:0])
                2'd0: sjl_mu[sch_waddr]  <= bus_wdata[CW-1:0];
                2'd1: sjl_idl[sch_waddr] <= bus_wdata[CW-1:0];
                2'd2: sjl_dl[sch_waddr]  <= bus_wdata[CW-1:0];
                2'd3: sjl_sh[sch_waddr]  <= bus_wdata[3:0];
            endcase
        end
        sjl_mu_q  <= sjl_mu[seg[SEGW-1:0]];
        sjl_idl_q <= sjl_idl[seg[SEGW-1:0]];
        sjl_dl_q  <= sjl_dl[seg[SEGW-1:0]];
        sjl_sh_q  <= sjl_sh[seg[SEGW-1:0]];
    end

    // quote table: five RAMs sharing the read address
    wire [15:0]      q_off   = bus_addr - 16'h0400;
    wire [LNQ-1:0]   q_waddr = q_off[LNQ+2:3];
    wire [LNQ-1:0]   q_raddr;
    wire [SEGW+LNX-1:0] qm_q;
    wire [WW-1:0]    qw0_q, qw1_q, qw2_q, qw3_q;
    ram_sdp #(.DW(SEGW+LNX), .AW(LNQ)) u_qm (
        .clk(clk), .we(bus_we & sel_q & (q_off[2:0] == 3'd0)), .waddr(q_waddr),
        .wdata({bus_wdata[8+SEGW-1:8], bus_wdata[LNX-1:0]}), .raddr(q_raddr), .rdata(qm_q));
    ram_sdp #(.DW(WW), .AW(LNQ)) u_qw0 (
        .clk(clk), .we(bus_we & sel_q & (q_off[2:0] == 3'd1)), .waddr(q_waddr),
        .wdata(bus_wdata[WW-1:0]), .raddr(q_raddr), .rdata(qw0_q));
    ram_sdp #(.DW(WW), .AW(LNQ)) u_qw1 (
        .clk(clk), .we(bus_we & sel_q & (q_off[2:0] == 3'd2)), .waddr(q_waddr),
        .wdata(bus_wdata[WW-1:0]), .raddr(q_raddr), .rdata(qw1_q));
    ram_sdp #(.DW(WW), .AW(LNQ)) u_qw2 (
        .clk(clk), .we(bus_we & sel_q & (q_off[2:0] == 3'd3)), .waddr(q_waddr),
        .wdata(bus_wdata[WW-1:0]), .raddr(q_raddr), .rdata(qw2_q));
    ram_sdp #(.DW(WW), .AW(LNQ)) u_qw3 (
        .clk(clk), .we(bus_we & sel_q & (q_off[2:0] == 3'd4)), .waddr(q_waddr),
        .wdata(bus_wdata[WW-1:0]), .raddr(q_raddr), .rdata(qw3_q));

    // result RAM
    wire             r_we;
    wire [LNQ:0]     r_waddr;
    wire [31:0]      r_wdata;
    wire [31:0]      res_q;
    ram_sdp #(.DW(32), .AW(LNQ+1)) u_res (
        .clk(clk), .we(r_we), .waddr(r_waddr), .wdata(r_wdata),
        .raddr(bus_addr[LNQ:0]), .rdata(res_q));

    // ------------------------------------------------------------------
    // builder, core, sampler
    // ------------------------------------------------------------------
    reg         b_start_v, b_start_seg, c_init, c_step, c_jbuild, s_start, s_clear;
    reg [3:0]   seg_e;
    reg         seg_hv;
    reg [7:0]   steps_left;
    reg signed [PW-1:0] seg_mdt, seg_thm;
    reg signed [CW-1:0] seg_lmd;
    wire        seg_jump = jump_en & (seg_lmd != {CW{1'b0}});       // this segment runs Bates steps

    wire        b_busy, b_done, b_err;
    wire        xt_we, et_we, n0_we;
    wire [AW-1:0]            xt_waddr;
    wire [3*`PDE_TW-1:0]     xt_wdata;
    wire [LNV-1:0]           et_waddr, n0_waddr, kt_waddr;
    wire [5*`PDE_CW-1:0]     et_wdata;
    wire [`PDE_KW-1:0]       n0_wdata;
    wire [`PDE_LEVELS-1:0]   kt_we;
    wire [3*`PDE_KW-1:0]     kt_wdata;

    pde_builder u_builder (
        .clk(clk), .rst(rst),
        .p_s2(p_s2), .p_kth(p_kth), .p_kap(p_kap), .p_rs(p_rs), .grid_sel(grid_sel),
        .seg_e(seg_e), .seg_mdt(seg_mdt), .seg_thm(seg_thm),
        .start_v(b_start_v), .start_seg(b_start_seg),
        .busy(b_busy), .done(b_done), .err(b_err), .err_clear(errclr_r),
        .xt_we(xt_we), .xt_waddr(xt_waddr), .xt_wdata(xt_wdata),
        .et_we(et_we), .et_waddr(et_waddr), .et_wdata(et_wdata),
        .n0_we(n0_we), .n0_waddr(n0_waddr), .n0_wdata(n0_wdata),
        .kt_we(kt_we), .kt_waddr(kt_waddr), .kt_wdata(kt_wdata));

    wire        c_done, c_busy, c_ovf, j_err;
    wire [AW-1:0]        a_raddr;
    wire signed [DW-1:0] a_rdata;
    pde_core #(.JUMP_LNL(JUMP_LNL)) u_core (
        .clk(clk), .rst(rst), .grid_sel(grid_sel),
        .init_start(c_init), .step_start(c_step), .step_hv(seg_hv), .step_jump(seg_jump), .e(seg_e),
        .done(c_done), .busy(c_busy), .ovf_sticky(c_ovf), .ovf_clear(errclr_r),
        .jbuild_start(c_jbuild), .j_mu(jlaw_seg ? a_mu : j_mu), .j_idl(jlaw_seg ? a_idl : j_idl),
        .j_dl(jlaw_seg ? a_dl : j_dl), .j_sh(jlaw_seg ? a_sh : j_sh), .j_lmd(seg_lmd),
        .j_err(j_err),
        .xt_we(xt_we), .xt_waddr(xt_waddr), .xt_wdata(xt_wdata),
        .et_we(et_we), .et_waddr(et_waddr), .et_wdata(et_wdata),
        .n0_we(n0_we), .n0_waddr(n0_waddr), .n0_wdata(n0_wdata),
        .kt_we(kt_we), .kt_waddr(kt_waddr), .kt_wdata(kt_wdata),
        .ext_raddr(a_raddr), .ext_rdata(a_rdata));

    wire s_busy, s_done;
    pde_sampler #(.WW(WW), .WF(25), .RW(32), .RF(31), .LNQ(LNQ), .SEGW(SEGW)) u_sampler (
        .clk(clk), .rst(rst), .clear(s_clear), .start(s_start), .seg(seg[SEGW-1:0]),
        .busy(s_busy), .done(s_done),
        .nquote(nquote), .j0(j0), .wv(wv),
        .q_raddr(q_raddr), .q_rdata({qm_q, qw3_q, qw2_q, qw1_q, qw0_q}),
        .a_raddr(a_raddr), .a_rdata(a_rdata),
        .r_we(r_we), .r_waddr(r_waddr), .r_wdata(r_wdata));

    // ------------------------------------------------------------------
    // sequencer
    // ------------------------------------------------------------------
    localparam [3:0] E_IDLE = 4'd0, E_INIT = 4'd1, E_V = 4'd2, E_SEG0 = 4'd3, E_SEG1 = 4'd4,
                     E_BUILD = 4'd5, E_STEP = 4'd6, E_STEPW = 4'd7, E_SAMP = 4'd8, E_SAMPW = 4'd9,
                     E_NEXT = 4'd10, E_JB = 4'd11, E_JBS = 4'd12;
    reg [3:0] state;
    assign busy = (state != E_IDLE);

    initial begin
        state = E_IDLE; seg = 0; done_flag = 1'b0; done_pulse = 1'b0; cycles = 32'd0;
        b_start_v = 1'b0; b_start_seg = 1'b0; c_init = 1'b0; c_step = 1'b0; s_start = 1'b0; s_clear = 1'b0;
        c_jbuild = 1'b0;
        seg_e = 4'd0; seg_hv = 1'b0; steps_left = 8'd0; seg_mdt = 0; seg_thm = 0; seg_lmd = 0;
        p_s2 = 0; p_kth = 0; p_kap = 0; p_rs = 0; nseg = 0; nquote = 0; j0 = 0; wv = 0;
        grid_sel = 0; jump_en = 1'b0; jlaw_seg = 1'b0; j_mu = 0; j_idl = 0; j_dl = 0; j_sh = 4'd0;
        a_mu = 0; a_idl = 0; a_dl = 0; a_sh = 4'd0;
        start_r = 1'b0; errclr_r = 1'b0; bus_rdata = 32'd0; bus_rvalid = 1'b0;
    end

    always @(posedge clk) begin
        b_start_v   <= 1'b0;
        b_start_seg <= 1'b0;
        c_init      <= 1'b0;
        c_step      <= 1'b0;
        c_jbuild    <= 1'b0;
        s_start     <= 1'b0;
        s_clear     <= 1'b0;
        done_pulse  <= 1'b0;
        if (state != E_IDLE) cycles <= cycles + 32'd1;

        if (rst) begin
            state     <= E_IDLE;
            done_flag <= 1'b0;
        end else begin
            case (state)
                E_IDLE: if (start_r) begin
                    state     <= E_INIT;
                    c_init    <= 1'b1;
                    s_clear   <= 1'b1;
                    seg       <= {(SEGW+1){1'b0}};
                    done_flag <= 1'b0;
                    cycles    <= 32'd0;
                end
                E_INIT: if (c_done) begin
                    state     <= E_V;
                    b_start_v <= 1'b1;
                end
                E_V: if (b_done) begin
                    if (jump_en & ~jlaw_seg) begin         // Bates, one law: build the jump kernel
                        state    <= E_JB;
                        c_jbuild <= 1'b1;
                    end else begin
                        state <= E_SEG0;
                    end
                end
                E_JB: if (c_done) state <= E_SEG0;
                E_SEG0: state <= E_SEG1;                   // schedule read latency
                E_SEG1: begin
                    seg_e       <= sch_ctl_q[3:0];
                    steps_left  <= sch_ctl_q[11:4];
                    seg_hv      <= sch_ctl_q[12];
                    seg_mdt     <= sch_mdt_q;
                    seg_thm     <= sch_thm_q;
                    seg_lmd     <= sch_lmd_q;
                    if (jump_en & jlaw_seg & (sch_lmd_q != {CW{1'b0}})) begin
                        a_mu     <= sjl_mu_q;              // a law per segment: this segment's kernel
                        a_idl    <= sjl_idl_q;
                        a_dl     <= sjl_dl_q;
                        a_sh     <= sjl_sh_q;
                        c_jbuild <= 1'b1;
                        state    <= E_JBS;
                    end else begin
                        b_start_seg <= 1'b1;
                        state       <= E_BUILD;
                    end
                end
                E_JBS: if (c_done) begin
                    b_start_seg <= 1'b1;
                    state       <= E_BUILD;
                end
                E_BUILD: if (b_done) state <= E_STEP;
                E_STEP: begin
                    if (steps_left == 8'd0) begin
                        state <= E_SAMP;
                    end else begin
                        c_step     <= 1'b1;
                        steps_left <= steps_left - 8'd1;
                        state      <= E_STEPW;
                    end
                end
                E_STEPW: if (c_done) state <= E_STEP;
                E_SAMP: begin
                    s_start <= 1'b1;
                    state   <= E_SAMPW;
                end
                E_SAMPW: if (s_done) state <= E_NEXT;
                E_NEXT: begin
                    if (seg + 1'b1 == nseg) begin
                        state      <= E_IDLE;
                        done_flag  <= 1'b1;
                        done_pulse <= 1'b1;
                    end else begin
                        seg   <= seg + 1'b1;
                        state <= E_SEG0;
                    end
                end
                default: state <= E_IDLE;
            endcase
        end
    end

    // ------------------------------------------------------------------
    // bus
    // ------------------------------------------------------------------
    wire [3:0] waddr4 = bus_addr[3:0];
    always @(posedge clk) begin
        start_r  <= 1'b0;
        errclr_r <= 1'b0;
        if (bus_we & sel_reg) begin
            case (bus_addr[7:0])
                8'h00: begin start_r <= bus_wdata[0]; errclr_r <= bus_wdata[1]; end
                8'h01: p_s2   <= bus_wdata[PW-1:0];
                8'h02: p_kth  <= bus_wdata[PW-1:0];
                8'h03: p_kap  <= bus_wdata[PW-1:0];
                8'h04: p_rs   <= bus_wdata[PW-1:0];
                8'h05: nseg   <= bus_wdata[SEGW:0];
                8'h06: nquote <= bus_wdata[LNQ:0];
                8'h07: j0     <= bus_wdata[LNV-1:0];
                8'h08, 8'h09, 8'h0A, 8'h0B, 8'h0C, 8'h0D, 8'h0E, 8'h0F:
                       wv[waddr4[2:0]*WW +: WW] <= bus_wdata[WW-1:0];
                8'h12: begin grid_sel <= bus_wdata[0]; jump_en <= bus_wdata[1] & HAS_JUMP;      // two profiles: one bit
                             jlaw_seg <= bus_wdata[2] & HAS_JUMP; end
                8'h13: if (HAS_JUMP) j_mu  <= bus_wdata[CW-1:0];
                8'h14: if (HAS_JUMP) j_idl <= bus_wdata[CW-1:0];
                8'h15: if (HAS_JUMP) j_dl  <= bus_wdata[CW-1:0];
                8'h16: if (HAS_JUMP) j_sh  <= bus_wdata[3:0];
                default: ;
            endcase
        end
    end

    reg        rd_res;
    reg [31:0] rd_reg;
    always @(posedge clk) begin
        bus_rvalid <= bus_re;
        rd_res     <= sel_res;
        case (bus_addr[7:0])
            8'h00:   rd_reg <= {27'd0, j_err, b_err, c_ovf, done_flag, busy};
            8'h01:   rd_reg <= {{(32-PW){p_s2[PW-1]}},  p_s2};
            8'h02:   rd_reg <= {{(32-PW){p_kth[PW-1]}}, p_kth};
            8'h03:   rd_reg <= {{(32-PW){p_kap[PW-1]}}, p_kap};
            8'h04:   rd_reg <= {{(32-PW){p_rs[PW-1]}},  p_rs};
            8'h05:   rd_reg <= {{(31-SEGW){1'b0}}, nseg};
            8'h06:   rd_reg <= {{(31-LNQ){1'b0}}, nquote};
            8'h07:   rd_reg <= {{(32-LNV){1'b0}}, j0};
            8'h10:   rd_reg <= cycles;
            8'h11:   rd_reg <= 32'h48455354;
            8'h12:   rd_reg <= {29'd0, jlaw_seg, jump_en, grid_sel[0]};
            8'h13:   rd_reg <= {{(32-CW){j_mu[CW-1]}},  j_mu};
            8'h14:   rd_reg <= {{(32-CW){j_idl[CW-1]}}, j_idl};
            8'h15:   rd_reg <= {{(32-CW){j_dl[CW-1]}},  j_dl};
            8'h16:   rd_reg <= {28'd0, j_sh};
            8'h17:   rd_reg <= {23'd0, HAS_JUMP, 4'd`PDE_NPROF, JUMP_LNL[3:0]};
            default: rd_reg <= 32'd0;
        endcase
    end
    always @(*) bus_rdata = rd_res ? res_q : rd_reg;
endmodule
`default_nettype wire
