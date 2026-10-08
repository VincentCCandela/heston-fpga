// PDE engine core: three field arrays, the four kernels, and the pass
// sequencer for one time step of the Hundsdorfer-Verwer ADI scheme in delta
// form.  One step is two or four passes over the grid, one grid point per
// clock:
//
//   pass A   A --stencil--> D0 --> B          D0 --forward-x--> C
//   pass B   C --backward-x--> D1 --PCR-v--> D2 ;  A <- A + D2 ;  C <- D2
//   pass C   A --stencil--> FY ;  E0 = (B + FY)/2 - C ;  E0 --forward-x--> C
//   pass D   C --backward-x--> E1 --PCR-v--> E2 ;  A <- A + E2
//
// A Douglas step (step_hv = 0) is passes A and B only.
//
// With the jump unit (JUMP_LNL > 0) and step_jump = 1 the step is a Bates
// step: the jump term lam*dt*J(.) is explicit, next to the mixed derivative.
// The jump unit sweeps the field before pass A and before pass C and leaves
// its result in array B:
//
//   sweep 0  B <- J(U)          pass A   D0 = stencil(U) + B --> B
//   sweep 1  B <- B + J(Y)      pass C   as above (B = D0 + J(Y))
//
// With step_jump = 0 nothing below differs from the Heston step, cycle for
// cycle.  jbuild_start builds the jump kernel (once per solve).
//
// Arrays (NX*NV words of DW bits, address = i*NV + j):
//   A  the field U (and the intermediate Y)
//   B  D0 = dt*F(U), kept for the corrector
//   C  scratch: forward-sweep result, then the increment
//
// Passes A/C read in raster order.  Passes B/D read with the x index
// descending (the backward sweep) and the v index ascending (what the PCR
// stream wants), i.e. address {~i, j}.
//
// Nothing in a pass can stall: array reads, table reads and writes are all
// scheduled by fixed latencies.
`include "pde_defs.vh"
`default_nettype none
module pde_core #(
    parameter JUMP_LNL = 0                           // log2 of the jump unit's lanes; 0: no jump unit
) (
    input  wire                        clk,
    input  wire                        rst,
    // ---- control -------------------------------------------------------
    input  wire [`PDE_LNPROF-1:0]      grid_sel,     // x-grid profile, constant during a solve
    input  wire                        init_start,   // load the payoff into A
    input  wire                        step_start,   // run one time step
    input  wire                        step_hv,      // 1: four passes, 0: two
    input  wire                        step_jump,    // 1: Bates step (ignored without the jump unit)
    input  wire [3:0]                  e,            // block exponent of the explicit tables
    output reg                         done,         // pulse: init, step or kernel build finished
    output wire                        busy,
    output reg                         ovf_sticky,   // a datapath result saturated
    input  wire                        ovf_clear,
    // ---- jump unit ------------------------------------------------------
    input  wire                        jbuild_start, // build the jump kernel
    input  wire signed [`PDE_CW-1:0]   j_mu,         // mu_J              Q3.24
    input  wire signed [`PDE_CW-1:0]   j_idl,        // 1 / delta         Q9.18
    input  wire signed [`PDE_CW-1:0]   j_dl,         // delta             Q1.24
    input  wire [3:0]                  j_sh,         // coefficient block shift
    input  wire signed [`PDE_CW-1:0]   j_lmd,        // lam dt 2^e / 3    Q7.20, constant during a step
    output wire                        j_err,        // sticky: a kernel coefficient did not fit
    // ---- table write ports (from the builder) --------------------------
    input  wire                        xt_we,
    input  wire [`PDE_AW-1:0]          xt_waddr,
    input  wire [3*`PDE_TW-1:0]        xt_wdata,     // {P, Q, CP}
    input  wire                        et_we,
    input  wire [`PDE_LNV-1:0]         et_waddr,
    input  wire [5*`PDE_CW-1:0]        et_wdata,     // {vdt, Ea, Ec, Mm, Mp}
    input  wire                        n0_we,
    input  wire [`PDE_LNV-1:0]         n0_waddr,
    input  wire [`PDE_KW-1:0]          n0_wdata,
    input  wire [`PDE_LEVELS-1:0]      kt_we,
    input  wire [`PDE_LNV-1:0]         kt_waddr,
    input  wire [3*`PDE_KW-1:0]        kt_wdata,     // {KC, K1, K2}
    // ---- read port on A while idle (sampler, debug) --------------------
    input  wire [`PDE_AW-1:0]          ext_raddr,
    output wire signed [`PDE_DW-1:0]   ext_rdata
);
    localparam AW  = `PDE_AW;
    localparam LNV = `PDE_LNV;
    localparam LNX = `PDE_LNX;
    localparam DW  = `PDE_DW;
    localparam TW  = `PDE_TW;
    localparam [AW-1:0] LAST = {AW{1'b1}};

    // ------------------------------------------------------------------
    // sequencer
    // ------------------------------------------------------------------
    localparam [3:0] S_IDLE = 4'd0,
                     S_INIT = 4'd1,
                     S_A0   = 4'd2,  S_A = 4'd3,
                     S_B0   = 4'd4,  S_B = 4'd5,
                     S_C0   = 4'd6,  S_C = 4'd7,
                     S_D0   = 4'd8,  S_D = 4'd9,
                     S_J0   = 4'd10,                // jump sweep before pass A
                     S_J1   = 4'd11,                // jump sweep before pass C
                     S_JB   = 4'd12;                // jump kernel build
    localparam HAS_JUMP = (JUMP_LNL > 0);
    reg [3:0] state;
    reg       hv_r;
    reg       jon_r;                      // this step is a Bates step
    reg       j_sweep, j_add, j_build;    // pulses / mode to the jump unit
    wire      j_done;
    reg       pass_start;                 // clears kernel index counters
    reg       rd_run;                     // read counter active
    reg [AW-1:0] rd_cnt;

    initial begin
        state = S_IDLE; hv_r = 1'b0; pass_start = 1'b0; rd_run = 1'b0;
        rd_cnt = {AW{1'b0}}; done = 1'b0; ovf_sticky = 1'b0;
        jon_r = 1'b0; j_sweep = 1'b0; j_add = 1'b0; j_build = 1'b0;
    end

    wire in_ac   = (state == S_A) | (state == S_C);
    wire in_bd   = (state == S_B) | (state == S_D);
    wire in_j    = (state == S_J0) | (state == S_J1);
    wire pass_a  = (state == S_A);
    wire pass_b  = (state == S_B);
    wire pass_c  = (state == S_C);
    assign busy  = (state != S_IDLE);

    wire ac_done, bd_done, init_last;

    always @(posedge clk) begin
        pass_start <= 1'b0;
        done       <= 1'b0;
        j_sweep    <= 1'b0;
        j_build    <= 1'b0;
        if (rst) begin
            state  <= S_IDLE;
            rd_run <= 1'b0;
            rd_cnt <= {AW{1'b0}};
            hv_r   <= 1'b0;
            jon_r  <= 1'b0;
        end else begin
            case (state)
                S_IDLE: begin
                    if (init_start) begin
                        state  <= S_INIT;
                        rd_run <= 1'b1;
                        rd_cnt <= {AW{1'b0}};
                    end else if (jbuild_start & HAS_JUMP) begin
                        state   <= S_JB;
                        j_build <= 1'b1;
                    end else if (step_start) begin
                        hv_r  <= step_hv;
                        jon_r <= step_jump & HAS_JUMP;
                        if (step_jump & HAS_JUMP) begin
                            state   <= S_J0;
                            j_sweep <= 1'b1;
                            j_add   <= 1'b0;
                        end else begin
                            state      <= S_A0;
                            pass_start <= 1'b1;
                        end
                    end
                end
                S_J0, S_J1: begin
                    if (j_done) begin
                        state      <= (state == S_J0) ? S_A0 : S_C0;
                        pass_start <= 1'b1;
                    end
                end
                S_JB: begin
                    if (j_done) begin
                        state <= S_IDLE;
                        done  <= 1'b1;
                    end
                end
                S_INIT: begin
                    if (rd_run) begin
                        rd_cnt <= rd_cnt + 1'b1;
                        if (rd_cnt == LAST) rd_run <= 1'b0;
                    end
                    if (init_last) begin
                        state <= S_IDLE;
                        done  <= 1'b1;
                    end
                end
                S_A0, S_B0, S_C0, S_D0: begin
                    state  <= state + 4'd1;
                    rd_run <= 1'b1;
                    rd_cnt <= {AW{1'b0}};
                end
                S_A, S_C: begin
                    if (rd_run) begin
                        rd_cnt <= rd_cnt + 1'b1;
                        if (rd_cnt == LAST) rd_run <= 1'b0;
                    end
                    if (ac_done) begin
                        state      <= state + 4'd1;        // -> S_B0 / S_D0
                        pass_start <= 1'b1;
                    end
                end
                S_B: begin
                    if (rd_run) begin
                        rd_cnt <= rd_cnt + 1'b1;
                        if (rd_cnt == LAST) rd_run <= 1'b0;
                    end
                    if (bd_done) begin
                        if (~hv_r) begin
                            state <= S_IDLE;
                            done  <= 1'b1;
                        end else if (jon_r) begin
                            state   <= S_J1;
                            j_sweep <= 1'b1;
                            j_add   <= 1'b1;
                        end else begin
                            state      <= S_C0;
                            pass_start <= 1'b1;
                        end
                    end
                end
                S_D: begin
                    if (rd_run) begin
                        rd_cnt <= rd_cnt + 1'b1;
                        if (rd_cnt == LAST) rd_run <= 1'b0;
                    end
                    if (bd_done) begin
                        state <= S_IDLE;
                        done  <= 1'b1;
                    end
                end
                default: state <= S_IDLE;
            endcase
        end
    end

    // read strobe delayed by the RAM latency
    reg rd_v1;
    initial rd_v1 = 1'b0;
    always @(posedge clk) rd_v1 <= rd_run & ~rst;

    // ------------------------------------------------------------------
    // memories
    // ------------------------------------------------------------------
    reg  [AW-1:0]        a_raddr;
    wire signed [DW-1:0] a_q;
    reg                  a_we;
    reg  [AW-1:0]        a_waddr;
    reg  signed [DW-1:0] a_wdata;
    ram_sdp #(.DW(DW), .AW(AW)) u_ram_a (
        .clk(clk), .we(a_we), .waddr(a_waddr), .wdata(a_wdata),
        .raddr(a_raddr), .rdata(a_q));
    assign ext_rdata = a_q;

    wire [AW-1:0]        b_raddr;
    wire signed [DW-1:0] b_q;
    wire                 b_we;
    wire [AW-1:0]        b_waddr;
    wire signed [DW-1:0] b_wdata;
    ram_sdp #(.DW(DW), .AW(AW)) u_ram_b (
        .clk(clk), .we(b_we), .waddr(b_waddr), .wdata(b_wdata),
        .raddr(b_raddr), .rdata(b_q));

    reg  [AW-1:0]        c_raddr;
    wire signed [DW-1:0] c_q;
    reg                  c_we;
    reg  [AW-1:0]        c_waddr;
    reg  signed [DW-1:0] c_wdata;
    ram_sdp #(.DW(DW), .AW(AW)) u_ram_c (
        .clk(clk), .we(c_we), .waddr(c_waddr), .wdata(c_wdata),
        .raddr(c_raddr), .rdata(c_q));

    reg  [AW-1:0]   xt_raddr;
    wire [3*TW-1:0] xt_q;
    ram_sdp #(.DW(3*TW), .AW(AW)) u_xtab (
        .clk(clk), .we(xt_we), .waddr(xt_waddr), .wdata(xt_wdata),
        .raddr(xt_raddr), .rdata(xt_q));
    wire signed [TW-1:0] xt_p  = xt_q[3*TW-1:2*TW];
    wire signed [TW-1:0] xt_qq = xt_q[2*TW-1:TW];
    wire signed [TW-1:0] xt_cp = xt_q[TW-1:0];

    wire [DW-1:0] pay_q;
    pde_payoff_rom u_pay (.clk(clk), .addr({grid_sel, rd_cnt[AW-1:LNV]}), .q(pay_q));

    // ------------------------------------------------------------------
    // jump unit (reads A, updates B)
    // ------------------------------------------------------------------
    wire [AW-1:0]        j_a_raddr, j_b_raddr, j_b_waddr;
    wire                 j_b_we, j_ovf;
    wire signed [DW-1:0] j_b_wdata;
    generate
        if (HAS_JUMP) begin : g_jump
            pde_jump #(.LNL(JUMP_LNL)) u_jump (
                .clk(clk), .rst(rst), .grid_sel(grid_sel),
                .j_mu(j_mu), .j_idl(j_idl), .j_dl(j_dl), .j_sh(j_sh),
                .build_start(j_build), .sweep_start(j_sweep), .sweep_add(j_add), .lmd(j_lmd), .e(e),
                .done(j_done), .busy(), .err(j_err), .err_clear(ovf_clear), .ovf(j_ovf),
                .a_raddr(j_a_raddr), .a_rdata(a_q),
                .b_raddr(j_b_raddr), .b_rdata(b_q), .b_we(j_b_we), .b_waddr(j_b_waddr), .b_wdata(j_b_wdata));
        end else begin : g_nojump
            assign j_done    = 1'b0;
            assign j_err     = 1'b0;
            assign j_ovf     = 1'b0;
            assign j_a_raddr = {AW{1'b0}};
            assign j_b_raddr = {AW{1'b0}};
            assign j_b_waddr = {AW{1'b0}};
            assign j_b_we    = 1'b0;
            assign j_b_wdata = {DW{1'b0}};
        end
    endgenerate

    // ------------------------------------------------------------------
    // passes A and C: stencil -> (corrector combine) -> forward sweep
    // ------------------------------------------------------------------
    wire                 st_valid, st_ovf;
    wire signed [DW-1:0] st_d;
    pde_stencil u_stencil (
        .clk(clk), .start(pass_start), .grid_sel(grid_sel),
        .in_valid(rd_v1 & in_ac), .u_in(a_q), .e(e),
        .et_we(et_we), .et_waddr(et_waddr), .et_wdata(et_wdata),
        .out_valid(st_valid), .d_out(st_d), .ovf(st_ovf));

    reg [AW-1:0] k_cnt;                       // index of the stencil output
    initial k_cnt = {AW{1'b0}};
    always @(posedge clk) begin
        if (pass_start)    k_cnt <= {AW{1'b0}};
        else if (st_valid) k_cnt <= k_cnt + 1'b1;
    end

    // one cycle later: B and C words are out, combine
    reg signed [DW-1:0] st_d1;
    reg                 st_v1;
    reg [AW-1:0]        k_cnt1;
    initial begin st_d1 = 0; st_v1 = 1'b0; k_cnt1 = {AW{1'b0}}; end
    always @(posedge clk) begin
        st_d1  <= st_d;
        st_v1  <= st_valid & ~rst;
        k_cnt1 <= k_cnt;
    end
    wire signed [DW:0]   h_sum = {b_q[DW-1], b_q} + {st_d1[DW-1], st_d1};
    wire signed [DW+1:0] h_rnd = h_sum + $signed(2'sd1);
    wire signed [DW:0]   h_avg = h_rnd[DW+1:1];                     // (D0 + FY + 1) >> 1
    // pass A of a Bates step: D0 = stencil + J(U), where B holds J(U)
    wire signed [DW-1:0] d0_s;
    wire                 d0_ovf;
    sat #(.IW(DW+1), .OW(DW)) u_sd0 (.x(h_sum), .y(d0_s), .ovf(d0_ovf));

    // second cycle: subtract D2 (pass C); D0 is final (pass A)
    reg signed [DW:0]   h_r;
    reg signed [DW-1:0] cq_r, d0_r;
    reg                 st_v2, d0_ovf_r;
    reg [AW-1:0]        k_cnt2;
    initial begin h_r = 0; cq_r = 0; d0_r = 0; st_v2 = 1'b0; d0_ovf_r = 1'b0; k_cnt2 = {AW{1'b0}}; end
    always @(posedge clk) begin
        h_r      <= h_avg;
        cq_r     <= c_q;
        d0_r     <= (pass_a & jon_r) ? d0_s : st_d1;
        d0_ovf_r <= pass_a & jon_r & st_v1 & d0_ovf & ~rst;
        st_v2    <= st_v1 & ~rst;
        k_cnt2   <= k_cnt1;
    end
    // B: D0 is stored in pass A; the jump unit owns the array during its sweeps
    assign b_raddr = in_j ? j_b_raddr : k_cnt;
    assign b_we    = in_j ? j_b_we    : (st_v2 & pass_a);
    assign b_waddr = in_j ? j_b_waddr : k_cnt2;
    assign b_wdata = in_j ? j_b_wdata : d0_r;
    wire signed [DW+1:0] e0_w  = h_r - cq_r;                        // both signed: sign-extends
    wire signed [DW-1:0] e0_s;
    wire                 e0_ovf;
    sat #(.IW(DW+2), .OW(DW)) u_se0 (.x(e0_w), .y(e0_s), .ovf(e0_ovf));

    reg signed [DW-1:0] fw_d;
    reg                 fw_v;
    reg                 e0_ovf_r;
    initial begin fw_d = 0; fw_v = 1'b0; e0_ovf_r = 1'b0; end
    always @(posedge clk) begin
        fw_d     <= pass_c ? e0_s : d0_r;
        fw_v     <= st_v2 & ~rst;
        e0_ovf_r <= pass_c & st_v2 & e0_ovf;
    end

    wire                 fw_valid, fw_ovf;
    wire signed [DW-1:0] fw_f;
    pde_fwd u_fwd (
        .clk(clk), .in_valid(fw_v), .d_in(fw_d), .c_p(xt_p), .c_q(xt_qq),
        .out_valid(fw_valid), .f_out(fw_f), .ovf(fw_ovf));

    reg [AW-1:0] w_cnt;                       // index of the forward-sweep output
    initial w_cnt = {AW{1'b0}};
    always @(posedge clk) begin
        if (pass_start)    w_cnt <= {AW{1'b0}};
        else if (fw_valid) w_cnt <= w_cnt + 1'b1;
    end
    assign ac_done = in_ac & fw_valid & (w_cnt == LAST);

    // ------------------------------------------------------------------
    // passes B and D: backward sweep -> PCR -> field update
    // ------------------------------------------------------------------
    wire [AW-1:0] bd_raddr = {~rd_cnt[AW-1:LNV], rd_cnt[LNV-1:0]};

    wire                 bw_valid, bw_ovf;
    wire signed [DW-1:0] bw_y;
    pde_bwd u_bwd (
        .clk(clk), .in_valid(rd_v1 & in_bd), .f_in(c_q), .c_cp(xt_cp),
        .out_valid(bw_valid), .y_out(bw_y), .ovf(bw_ovf));

    wire                 pc_valid, pc_ovf;
    wire signed [DW-1:0] pc_x;
    pde_pcr u_pcr (
        .clk(clk), .start(pass_start),
        .in_valid(bw_valid), .d_in(bw_y),
        .n0_we(n0_we), .n0_waddr(n0_waddr), .n0_wdata(n0_wdata),
        .kt_we(kt_we), .kt_waddr(kt_waddr), .kt_wdata(kt_wdata),
        .out_valid(pc_valid), .x_out(pc_x), .ovf(pc_ovf));

    reg [AW-1:0] o_cnt;                       // index of the PCR output
    initial o_cnt = {AW{1'b0}};
    always @(posedge clk) begin
        if (pass_start)    o_cnt <= {AW{1'b0}};
        else if (pc_valid) o_cnt <= o_cnt + 1'b1;
    end
    wire [AW-1:0] o_addr = {~o_cnt[AW-1:LNV], o_cnt[LNV-1:0]};

    reg signed [DW-1:0] pc_x1, pc_x2;
    reg                 pc_v1, pc_v2;
    reg [AW-1:0]        o_addr1, o_addr2;
    reg                 o_last1, o_last2;
    wire signed [DW:0]  y_w = {a_q[DW-1], a_q} + {pc_x1[DW-1], pc_x1};
    wire signed [DW-1:0] y_s;
    wire                 y_ovf;
    sat #(.IW(DW+1), .OW(DW)) u_sy (.x(y_w), .y(y_s), .ovf(y_ovf));
    reg signed [DW-1:0] y_r;
    reg                 y_ovf_r;
    initial begin
        pc_x1 = 0; pc_x2 = 0; pc_v1 = 1'b0; pc_v2 = 1'b0;
        o_addr1 = {AW{1'b0}}; o_addr2 = {AW{1'b0}}; o_last1 = 1'b0; o_last2 = 1'b0;
        y_r = 0; y_ovf_r = 1'b0;
    end
    always @(posedge clk) begin
        pc_x1   <= pc_x;
        pc_v1   <= pc_valid & ~rst;
        o_addr1 <= o_addr;
        o_last1 <= (o_cnt == LAST);
        pc_x2   <= pc_x1;
        pc_v2   <= pc_v1 & ~rst;
        o_addr2 <= o_addr1;
        o_last2 <= o_last1;
        y_r     <= y_s;
        y_ovf_r <= pc_v1 & y_ovf;
    end
    assign bd_done = in_bd & pc_v2 & o_last2;

    // ------------------------------------------------------------------
    // payoff load
    // ------------------------------------------------------------------
    reg [AW-1:0] init_a1;
    reg          init_v1;
    initial begin init_a1 = {AW{1'b0}}; init_v1 = 1'b0; end
    always @(posedge clk) begin
        init_a1 <= rd_cnt;
        init_v1 <= rd_run & (state == S_INIT) & ~rst;
    end
    assign init_last = init_v1 & (init_a1 == LAST);

    // ------------------------------------------------------------------
    // shared ports
    // ------------------------------------------------------------------
    always @(*) begin
        // A: read
        if (in_ac)      a_raddr = rd_cnt;
        else if (in_bd) a_raddr = o_addr;
        else if (in_j)  a_raddr = j_a_raddr;
        else            a_raddr = ext_raddr;
        // A: write
        if (state == S_INIT) begin
            a_we = init_v1;  a_waddr = init_a1;  a_wdata = pay_q;
        end else begin
            a_we = pc_v2 & in_bd;  a_waddr = o_addr2;  a_wdata = y_r;
        end
        // C: read
        c_raddr = in_bd ? bd_raddr : k_cnt;
        // C: write
        if (in_bd) begin
            c_we = pc_v2 & pass_b;  c_waddr = o_addr2;  c_wdata = pc_x2;
        end else begin
            c_we = fw_valid & in_ac;  c_waddr = w_cnt;  c_wdata = fw_f;
        end
        // x-table: read
        xt_raddr = in_bd ? bd_raddr : k_cnt2;
    end

    // ------------------------------------------------------------------
    // overflow flag
    // ------------------------------------------------------------------
    wire ovf_any = (st_ovf & st_valid) | e0_ovf_r | (fw_ovf & fw_valid)
                 | (bw_ovf & bw_valid) | pc_ovf | y_ovf_r | d0_ovf_r | j_ovf;
    always @(posedge clk) begin
        if (rst | ovf_clear) ovf_sticky <= 1'b0;
        else if (ovf_any)    ovf_sticky <= 1'b1;
    end
endmodule
`default_nettype wire
