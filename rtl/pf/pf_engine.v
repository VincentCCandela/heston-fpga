// Particle-filter engine: P processing elements in a ring, the central
// unit that combines them, and a burst interface to the host.
//
// The host loads up to 2^LNB observations (four words each), starts a run,
// and reads back two words per observation: the posterior mean of
// l = -(1/2) log2 v and of l^2.  Per observation:
//
//   W1  all elements: log-weights           -> global block maximum
//   W2  all elements: weights, sums         -> W, M1, M2 ; group weights for the next step
//   R   all elements: resample + propagate  -> next buffers, ring exchange of 2^LNM particles
//
// and a sequential divider turns (M1, M2, W) into the two result words
// while pass R runs.  Bit-exact reference: model/pf_fixed.py.
//
// Jumps (parameter JUMPS = 1, and MODE bit0 set by the host): every
// observation carries three more words.  Between W1 and W2 the central unit
// forms the common jump weight j0 = 2^(LJ - max(block maximum, LJ)) and its
// share jg[p] = (j0 * g[p]) >> GF of every element's group weight; the
// elements add j0 to each particle weight and split their resampling
// accordingly.  With the bit clear the engine is the Heston filter, bit for
// bit and cycle for cycle.
//
// Register map (word addresses, 32-bit data)
//   0x0000  W  CTRL    bit0 init (draw the prior), bit1 run NOBS observations
//           R  STATUS  bit0 busy, bit1 done
//   0x0001  RW L0      prior centre of l            Q5.27
//   0x0002  RW S0      prior spread of l            Q0.32
//   0x0003  RW NOBS    observations in this run
//   0x0004  RW SEED    random seed, applied by init
//   0x0005  R  CYCLES  clock cycles of the last init/run
//   0x0006  R  ID      0x50464C54 ("PFLT")
//   0x0007  R  DEGEN   observations of the last run where every weight underflowed
//   0x0008  RW MODE    bit0 jumps on (reads 0 in a build without them)
//   0x1000 + 2k + {0,1}      R  result k: mean l (Q5.26), mean l^2 (Q10.22)
//   0x2000 + 4k + {0,1,2,3}  W  observation k: LY (Q8.24), B (Q1.31), C0 (l LSBs), C3 (Q0.32)
//   0x3000 + 4k + {0,1,2}    W  observation k, jump words: LJ (Q8.24), BJ (Q1.31), C3J (Q0.32)
`include "pf_defs.vh"
`default_nettype none
module pf_engine #(
    parameter P   = 4,
    parameter LNP = 10,
    parameter LNM = 7,
    parameter LNB = 10,                   // log2 of the burst length; at most 10
    parameter JUMPS = 0                   // 1: jump-aware filter (Bates)
) (
    input  wire         clk,
    input  wire         rst,
    input  wire         bus_we,
    input  wire         bus_re,
    input  wire [13:0]  bus_addr,
    input  wire [31:0]  bus_wdata,
    output reg  [31:0]  bus_rdata,      // valid the cycle after bus_re
    output reg          bus_rvalid,
    output wire         busy,
    output reg          done_pulse,
    output wire [31:0]  cycle_count     // the CYCLES register, for the board's status screen
);
    localparam LW  = `PF_LW;
    localparam GF  = `PF_GF;
    localparam SW  = 26 + LNP;            // per-element weight sum
    localparam M1W = 51 + LNP;            // per-element first moment (signed)
    localparam M2W = 53 + LNP;            // per-element second moment
    localparam PL  = $clog2(P);
    localparam WSW = SW + PL;             // global sums
    localparam G1W = M1W + PL;
    localparam G2W = M2W + PL;
    localparam NW  = 80;                  // divider numerator
    localparam DW  = 48;                  // divider denominator
    localparam WW  = `PF_W0F + 2;         // particle weight word
    localparam EF  = `PF_EF;
    localparam PB  = `PF_PB;
    localparam TM  = `PF_TM;

    // ------------------------------------------------------------------
    // host registers
    // ------------------------------------------------------------------
    reg signed [31:0] r_l0;
    reg [31:0]        r_s0, r_seed;
    reg [LNB:0]       r_nobs;
    reg               cmd_init, cmd_run;
    reg               done_flag;
    reg [31:0]        cycles, degen;
    assign cycle_count = cycles;
    reg               r_jumps;            // MODE bit0
    wire              jump_on = r_jumps & (JUMPS != 0);

    wire sel_reg = (bus_addr[13:12] == 2'b00);
    wire sel_log = (bus_addr[13:12] == 2'b01);
    // without jumps the observations own the whole upper half, as they always did
    wire sel_obs = (JUMPS != 0) ? (bus_addr[13:12] == 2'b10) : bus_addr[13];
    wire sel_obj = (bus_addr[13:12] == 2'b11);            // jump words

    // observation store: four RAMs, one per word
    reg  [LNB-1:0]  k;                    // observation index of the run
    wire [31:0]     ob_q [0:3];
    genvar gi;
    generate
        for (gi = 0; gi < 4; gi = gi + 1) begin : obs
            ram_sdp #(.DW(32), .AW(LNB)) u_ram (
                .clk(clk), .we(bus_we & sel_obs & (bus_addr[1:0] == gi)), .waddr(bus_addr[LNB+1:2]),
                .wdata(bus_wdata), .raddr(k), .rdata(ob_q[gi]));
        end
    endgenerate

    // jump words of the observations: three more RAMs
    wire [31:0]     oj_q [0:2];
    generate
        if (JUMPS != 0) begin : g_objump
            for (gi = 0; gi < 3; gi = gi + 1) begin : obj
                ram_sdp #(.DW(32), .AW(LNB)) u_ram (
                    .clk(clk), .we(bus_we & sel_obj & (bus_addr[1:0] == gi)), .waddr(bus_addr[LNB+1:2]),
                    .wdata(bus_wdata), .raddr(k), .rdata(oj_q[gi]));
            end
        end else begin : g_noobjump
            assign oj_q[0] = 32'd0;
            assign oj_q[1] = 32'd0;
            assign oj_q[2] = 32'd0;
        end
    endgenerate

    // result log: two RAMs
    reg             lg_we;
    reg  [31:0]     lg_mean, lg_m2;
    wire [31:0]     lg_q0, lg_q1;
    ram_sdp #(.DW(32), .AW(LNB)) u_log0 (
        .clk(clk), .we(lg_we), .waddr(k), .wdata(lg_mean), .raddr(bus_addr[LNB:1]), .rdata(lg_q0));
    ram_sdp #(.DW(32), .AW(LNB)) u_log1 (
        .clk(clk), .we(lg_we), .waddr(k), .wdata(lg_m2),   .raddr(bus_addr[LNB:1]), .rdata(lg_q1));

    // ------------------------------------------------------------------
    // processing elements
    // ------------------------------------------------------------------
    reg                    go_w1, go_w2, go_r, mode_init, seed_load, cur;
    reg  signed [31:0]     ob_ly, ob_b, ob_c0, ob_lj, ob_bj;
    reg  [31:0]            ob_c3, ob_c3j;
    reg  signed [32:0]     lwmax_g;
    reg  [GF:0]            g [0:P-1];
    reg  [WW-1:0]          j0_r;          // common jump weight of this observation
    reg  [WW-1:0]          jg [0:P-1];    // its share of each element's group weight
    wire [WW-1:0]          j0_pe = jump_on ? j0_r : {WW{1'b0}};
    wire signed [LW-1:0]   l0 = {r_l0, 4'b0000};

    wire [P-1:0]           pe_idle;
    wire signed [32:0]     pe_lwmax [0:P-1];
    wire [SW-1:0]          pe_s     [0:P-1];
    wire signed [M1W-1:0]  pe_m1    [0:P-1];
    wire [M2W-1:0]         pe_m2    [0:P-1];
    wire                   x_we     [0:P-1];
    wire [LNM-1:0]         x_addr   [0:P-1];
    wire [LW-1:0]          x_data   [0:P-1];

    generate
        for (gi = 0; gi < P; gi = gi + 1) begin : pe
            localparam LEFT = (gi + P - 1) % P;
            pf_pe #(.LNP(LNP), .LNM(LNM), .PE_ID(gi)) u_pe (
                .clk(clk), .rst(rst),
                .go_w1(go_w1), .go_w2(go_w2), .go_r(go_r), .mode_init(mode_init),
                .seed_load(seed_load), .seed(r_seed), .idle(pe_idle[gi]),
                .ob_ly(ob_ly), .ob_b(ob_b), .ob_c0(ob_c0), .ob_c3(ob_c3),
                .ob_bj(ob_bj), .ob_c3j(ob_c3j), .j0(j0_pe),
                .jg_own(jump_on ? jg[gi] : {WW{1'b0}}), .jg_imp(jump_on ? jg[LEFT] : {WW{1'b0}}), .l0(l0),
                .lwmax_g(lwmax_g), .g_own(g[gi]), .g_imp(g[LEFT]), .cur(cur),
                .lwmax_l(pe_lwmax[gi]), .s_sum(pe_s[gi]), .m1_sum(pe_m1[gi]), .m2_sum(pe_m2[gi]),
                .imp_we(x_we[LEFT]), .imp_addr(x_addr[LEFT]), .imp_data(x_data[LEFT]),
                .exp_we(x_we[gi]), .exp_addr(x_addr[gi]), .exp_data(x_data[gi]));
        end
    endgenerate
    wire all_idle = &pe_idle;

    // ------------------------------------------------------------------
    // central unit: reductions over the elements
    // ------------------------------------------------------------------
    // The reductions over the elements run one element per clock (index sp),
    // so no path is longer than one adder or comparator.
    reg [PL:0]           sp;
    reg signed [32:0]    max_lw;
    reg [WSW-1:0]        wsum;
    reg signed [G1W-1:0] m1;
    reg [G2W-1:0]        m2;
    reg [SW-1:0]         smax;
    wire [PL-1:0]        spi = sp[PL-1:0];

    // group weights: put the largest element sum into [2^GF, 2^(GF+1))
    reg [5:0] msb_w, msb;
    integer bi;
    always @(*) begin
        msb_w = 6'd0;
        for (bi = 0; bi < SW; bi = bi + 1)
            if (smax[bi]) msb_w = bi[5:0];
    end
    reg [GF:0] gn [0:P-1];
    reg [SW+GF:0] gsh;
    integer pj;
    always @(*) begin
        gsh = {(SW+GF+1){1'b0}};
        for (pj = 0; pj < P; pj = pj + 1) begin
            if (smax == {SW{1'b0}}) begin
                gn[pj] = {1'b1, {GF{1'b0}}};
            end else if (msb >= GF) begin
                gsh    = {{(GF+1){1'b0}}, pe_s[pj]} >> (msb - GF);
                gn[pj] = gsh[GF:0];
            end else begin
                gsh    = {{(GF+1){1'b0}}, pe_s[pj]} << (GF - msb);
                gn[pj] = gsh[GF:0];
            end
        end
    end

    // ------------------------------------------------------------------
    // jump weight: j0 = 2^(LJ - lwmax_g) from the 2^x table, then j0 * g[p]
    // ------------------------------------------------------------------
    wire signed [32:0] lj_x = {ob_lj[31], ob_lj};
    wire signed [33:0] xj   = {lj_x[32], lj_x} - {lwmax_g[32], lwmax_g};   // <= 0 once lwmax_g is set
    reg  signed [9:0]  nj_r;
    reg  [PL+2:0]      jc;                 // element counter of the jg products (0 .. P+3)
    wire [PL-1:0]      jci = jc[PL-1:0];
    wire [PL+2:0]      jcm = jc - 3;       // the product leaving the multiplier belongs to element jc - 3
    wire [TM:0]        pwj_q;
    wire [WW-1:0]      j0_w;
    wire signed [WW+GF+2:0] p_jg;
    generate
        if (JUMPS != 0) begin : g_jw
            wire [TM:0] pwj_unused;
            pf_pow2_rom u_pow2 (.clk(clk), .addr_a(xj[EF-1:EF-PB]), .addr_b({PB{1'b0}}),
                                .q_a(pwj_q), .q_b(pwj_unused));
            // m * 2^sh as an unsigned WW-bit word (the same function as in pf_pe.v)
            wire signed [10:0] sh = nj_r + 11'sd7;                         // W0F - TM
            wire [WW-1:0] mx = {{(WW-TM-1){1'b0}}, pwj_q};
            assign j0_w = (sh >= 11'sd0)   ? (mx << sh[2:0])
                        : (sh <= -11'sd18) ? {WW{1'b0}}
                        :                    (mx >> (-sh));
            mul_pipe #(.AW(WW+1), .BW(GF+2)) u_mjg (.clk(clk), .a({1'b0, j0_r}), .b({1'b0, g[jci]}), .p(p_jg));
        end else begin : g_nojw
            assign pwj_q = {(TM+1){1'b0}};
            assign j0_w  = {WW{1'b0}};
            assign p_jg  = {(WW+GF+3){1'b0}};
        end
    endgenerate

    // result divider: mean = trunc((M1 << 7) / W), m2 = floor((M2 << 5) / W)
    reg              dv_start;
    reg  [NW-1:0]    dv_num;
    wire             dv_busy, dv_done;
    wire [NW-1:0]    dv_quo;
    div_seq #(.NW(NW), .DW(DW)) u_div (
        .clk(clk), .rst(rst), .start(dv_start), .num(dv_num),
        .den({{(DW-WSW){1'b0}}, wsum}), .busy(dv_busy), .done(dv_done), .quo(dv_quo));
    wire [G1W-1:0] m1_abs = m1[G1W-1] ? (~m1 + 1'b1) : m1;
    reg  [1:0]     dv_ph;                 // 0 idle, 1 mean running, 2 m2 running, 3 finished
    reg  [31:0]    res_mean, res_m2;

    // ------------------------------------------------------------------
    // sequencer
    // ------------------------------------------------------------------
    localparam [4:0] F_IDLE = 5'd0, F_SEED = 5'd1, F_IR = 5'd2, F_IRA = 5'd3, F_IRW = 5'd4, F_IEND = 5'd5,
                     F_OB0 = 5'd6, F_OB1 = 5'd7, F_W1 = 5'd8, F_W1A = 5'd9, F_W1W = 5'd10,
                     F_W2 = 5'd11, F_W2A = 5'd12, F_W2W = 5'd13, F_SUM = 5'd14, F_NRM = 5'd15,
                     F_R = 5'd16, F_RA = 5'd17, F_RW = 5'd18, F_DW = 5'd19, F_LOG = 5'd20, F_NEXT = 5'd21,
                     F_MAX = 5'd22, F_MSB = 5'd23, F_J0 = 5'd24, F_J1 = 5'd25, F_JG = 5'd26;
    reg [4:0]   state;
    reg [LNB:0] left;
    reg [GF:0]  gn_r [0:P-1];
    assign busy = (state != F_IDLE);

    integer ii;
    initial begin
        state = F_IDLE; k = 0; left = 0; cur = 1'b0; go_w1 = 1'b0; go_w2 = 1'b0; go_r = 1'b0;
        sp = 0; max_lw = 0; msb = 6'd0;
        mode_init = 1'b0; seed_load = 1'b0; ob_ly = 0; ob_b = 0; ob_c0 = 0; ob_c3 = 0; lwmax_g = 0;
        ob_lj = 0; ob_bj = 0; ob_c3j = 0; j0_r = 0; nj_r = 0; r_jumps = 1'b0; jc = 0;
        for (ii = 0; ii < P; ii = ii + 1) jg[ii] = {WW{1'b0}};
        wsum = 0; m1 = 0; m2 = 0; smax = 0; dv_start = 1'b0; dv_num = 0; dv_ph = 2'd0; res_mean = 0; res_m2 = 0;
        lg_we = 1'b0; lg_mean = 0; lg_m2 = 0; done_flag = 1'b0; done_pulse = 1'b0; cycles = 0; degen = 0;
        r_l0 = 0; r_s0 = 0; r_seed = 32'h1234ABCD; r_nobs = 0; cmd_init = 1'b0; cmd_run = 1'b0;
        bus_rdata = 0; bus_rvalid = 1'b0;
        for (ii = 0; ii < P; ii = ii + 1) begin g[ii] = {1'b1, {GF{1'b0}}}; gn_r[ii] = {1'b1, {GF{1'b0}}}; end
    end

    always @(posedge clk) begin
        go_w1      <= 1'b0;
        go_w2      <= 1'b0;
        go_r       <= 1'b0;
        seed_load  <= 1'b0;
        dv_start   <= 1'b0;
        lg_we      <= 1'b0;
        done_pulse <= 1'b0;
        if (state != F_IDLE) cycles <= cycles + 32'd1;

        // result divider: two divisions back to back
        if (dv_done) begin
            if (dv_ph == 2'd1) begin
                res_mean <= m1[G1W-1] ? (~dv_quo[31:0] + 32'd1) : dv_quo[31:0];
                dv_num   <= {{(NW-G2W-`PF_M2_SH){1'b0}}, m2, {`PF_M2_SH{1'b0}}};
                dv_start <= 1'b1;
                dv_ph    <= 2'd2;
            end else begin
                res_m2 <= dv_quo[31:0];
                dv_ph  <= 2'd3;
            end
        end

        if (rst) begin
            state     <= F_IDLE;
            done_flag <= 1'b0;
            dv_ph     <= 2'd0;
        end else begin
            case (state)
                F_IDLE: begin
                    if (cmd_init) begin
                        state     <= F_SEED;
                        seed_load <= 1'b1;
                        done_flag <= 1'b0;
                        cycles    <= 32'd0;
                    end else if (cmd_run) begin
                        done_flag <= 1'b0;
                        cycles    <= 32'd0;
                        degen     <= 32'd0;
                        k         <= {LNB{1'b0}};
                        left      <= r_nobs;
                        state     <= (r_nobs == 0) ? F_NEXT : F_OB0;
                    end
                end
                // ---- prior draw ------------------------------------------
                F_SEED: begin
                    ob_ly     <= 32'sd0;
                    ob_b      <= 32'sd0;
                    ob_c0     <= 32'sd0;
                    ob_c3     <= r_s0;
                    mode_init <= 1'b1;
                    go_r      <= 1'b1;
                    state     <= F_IR;
                end
                F_IR:  state <= F_IRA;
                F_IRA: state <= F_IRW;
                F_IRW: if (all_idle) state <= F_IEND;
                F_IEND: begin
                    cur       <= ~cur;
                    mode_init <= 1'b0;
                    for (ii = 0; ii < P; ii = ii + 1) g[ii] <= {1'b1, {GF{1'b0}}};
                    done_flag  <= 1'b1;
                    done_pulse <= 1'b1;
                    state      <= F_IDLE;
                end
                // ---- one observation --------------------------------------
                F_OB0: state <= F_OB1;                    // observation RAM latency
                F_OB1: begin
                    ob_ly  <= ob_q[0];
                    ob_b   <= ob_q[1];
                    ob_c0  <= ob_q[2];
                    ob_c3  <= ob_q[3];
                    ob_lj  <= oj_q[0];
                    ob_bj  <= oj_q[1];
                    ob_c3j <= oj_q[2];
                    go_w1  <= 1'b1;
                    state  <= F_W1;
                end
                F_W1:  state <= F_W1A;
                F_W1A: state <= F_W1W;
                F_W1W: if (all_idle) begin
                    sp    <= {(PL+1){1'b0}};
                    state <= F_MAX;
                end
                F_MAX: begin                              // block maximum, one element per clock
                    if (sp == P) begin
                        if (jump_on) begin                // the jump component takes part in the maximum
                            lwmax_g <= (lj_x > max_lw) ? lj_x : max_lw;
                            state   <= F_J0;
                        end else begin
                            lwmax_g <= max_lw;
                            go_w2   <= 1'b1;
                            state   <= F_W2;
                        end
                    end else begin
                        if (sp == 0 || pe_lwmax[spi] > max_lw) max_lw <= pe_lwmax[spi];
                        sp <= sp + 1'b1;
                    end
                end
                F_J0: begin                               // table address is on xj
                    nj_r  <= xj[33:EF];
                    state <= F_J1;
                end
                F_J1: begin
                    j0_r  <= j0_w;
                    jc    <= {(PL+3){1'b0}};
                    state <= F_JG;
                end
                F_JG: begin                               // jg[p] = (j0 * g[p]) >> GF, one element per clock
                    if (jc >= 3 && jc < P + 3) jg[jcm[PL-1:0]] <= p_jg[WW+GF-1:GF];
                    if (jc == P + 3) begin
                        go_w2 <= 1'b1;
                        state <= F_W2;
                    end else begin
                        jc <= jc + 1'b1;
                    end
                end
                F_W2:  state <= F_W2A;
                F_W2A: state <= F_W2W;
                F_W2W: if (all_idle) begin
                    sp    <= {(PL+1){1'b0}};
                    wsum  <= {WSW{1'b0}};
                    m1    <= {G1W{1'b0}};
                    m2    <= {G2W{1'b0}};
                    smax  <= {SW{1'b0}};
                    state <= F_SUM;
                end
                F_SUM: begin                              // W, M1, M2 and the largest element sum
                    if (sp == P) begin
                        state <= F_MSB;
                    end else begin
                        wsum <= wsum + {{PL{1'b0}}, pe_s[spi]};
                        m1   <= m1 + pe_m1[spi];
                        m2   <= m2 + {{PL{1'b0}}, pe_m2[spi]};
                        if (pe_s[spi] > smax) smax <= pe_s[spi];
                        sp   <= sp + 1'b1;
                    end
                end
                F_MSB: begin
                    msb   <= msb_w;
                    state <= F_NRM;
                end
                F_NRM: begin
                    for (ii = 0; ii < P; ii = ii + 1) gn_r[ii] <= gn[ii];
                    if (wsum == {WSW{1'b0}}) begin
                        res_mean <= 32'd0;
                        res_m2   <= 32'd0;
                        dv_ph    <= 2'd3;
                        degen    <= degen + 32'd1;
                    end else begin
                        dv_num   <= {{(NW-G1W-`PF_MEAN_SH){1'b0}}, m1_abs, {`PF_MEAN_SH{1'b0}}};
                        dv_start <= 1'b1;
                        dv_ph    <= 2'd1;
                    end
                    go_r  <= 1'b1;
                    state <= F_R;
                end
                F_R:   state <= F_RA;
                F_RA:  state <= F_RW;
                F_RW:  if (all_idle) state <= F_DW;
                F_DW:  if (dv_ph == 2'd3) state <= F_LOG;
                F_LOG: begin
                    lg_we   <= 1'b1;
                    lg_mean <= res_mean;
                    lg_m2   <= res_m2;
                    cur     <= ~cur;
                    for (ii = 0; ii < P; ii = ii + 1) g[ii] <= gn_r[ii];
                    dv_ph   <= 2'd0;
                    left    <= left - 1'b1;
                    state   <= F_NEXT;
                end
                F_NEXT: begin
                    if (left == 0) begin
                        done_flag  <= 1'b1;
                        done_pulse <= 1'b1;
                        state      <= F_IDLE;
                    end else begin
                        k     <= k + 1'b1;
                        state <= F_OB0;
                    end
                end
                default: state <= F_IDLE;
            endcase
        end
    end

    // ------------------------------------------------------------------
    // bus
    // ------------------------------------------------------------------
    always @(posedge clk) begin
        cmd_init <= 1'b0;
        cmd_run  <= 1'b0;
        if (bus_we & sel_reg) begin
            case (bus_addr[3:0])
                4'h0: begin cmd_init <= bus_wdata[0]; cmd_run <= bus_wdata[1]; end
                4'h1: r_l0   <= bus_wdata;
                4'h2: r_s0   <= bus_wdata;
                4'h3: r_nobs <= bus_wdata[LNB:0];
                4'h4: r_seed <= bus_wdata;
                4'h8: r_jumps <= bus_wdata[0] & (JUMPS != 0);
                default: ;
            endcase
        end
    end

    reg        rd_log, rd_lsb;
    reg [31:0] rd_reg;
    always @(posedge clk) begin
        bus_rvalid <= bus_re;
        rd_log     <= sel_log;
        rd_lsb     <= bus_addr[0];
        case (bus_addr[3:0])
            4'h0:    rd_reg <= {30'd0, done_flag, busy};
            4'h1:    rd_reg <= r_l0;
            4'h2:    rd_reg <= r_s0;
            4'h3:    rd_reg <= {{(31-LNB){1'b0}}, r_nobs};
            4'h4:    rd_reg <= r_seed;
            4'h5:    rd_reg <= cycles;
            4'h6:    rd_reg <= 32'h50464C54;
            4'h7:    rd_reg <= degen;
            4'h8:    rd_reg <= {31'd0, jump_on};
            default: rd_reg <= 32'd0;
        endcase
    end
    always @(*) bus_rdata = rd_log ? (rd_lsb ? lg_q1 : lg_q0) : rd_reg;
endmodule
`default_nettype wire
