// v-direction solve of (I - theta*dt*A2) x = d by parallel cyclic reduction,
// as a feed-forward streaming pipeline: one unknown per clock, no feedback
// path, lines back to back.
//
// The matrix is the same for every x-line and every sweep of a time step,
// so the reduction of the *matrix* is done once (table builder).  What is
// left for the datapath is the right-hand side:
//
//   prescale     de[j]  = N0[j] * d[j]
//   level s=2^k  de'[j] = KC[j]*de[j] + K1[j]*de[j-s] + K2[j]*de[j+s]
//
// with row-normalised coefficients (unit diagonal at every level), which
// keeps every intermediate value at the size of the solution.  After
// log2(NV) levels the rows are decoupled and de is the solution.
//
// A level with stride s needs de[j+s], so it waits s samples and keeps a
// 2s-deep delay line.  Neighbours that fall outside the line (j-s < 0 or
// j+s >= NV) are whatever the adjacent line left in the delay line; their
// coefficients are exactly zero.
//
// The three multiplier operands are zeroed when their sample is not valid.
// That changes no result (such samples only ever meet zero coefficients), but
// it puts logic between the taps, so the multipliers' input registers no
// longer form a plain shift register.  Quartus 24.1 (Cyclone V) maps such a
// shift register onto the DSP blocks' dedicated input chain, and at stride 2
// the board then behaved as if one delay register of that chain were missing:
// K1 met de[j-1] instead of de[j-2] (found with host/pde_field_probe.py; at
// stride 1 the chain has no delay registers and was right).
//
// Latency: 5 for the prescale, s + 6 per level -> 5 + (NV - 1) + 6*LEVELS.
// Multipliers: 1 + 3*LEVELS, each KW x DW.
`include "pde_defs.vh"
`default_nettype none

module pde_pcr_level #(
    parameter S = 1                       // stride of this level
) (
    input  wire                        clk,
    input  wire                        start,
    input  wire                        in_valid,
    input  wire signed [`PDE_DW-1:0]   d_in,
    // coefficient write port {KC, K1, K2}
    input  wire                        kt_we,
    input  wire [`PDE_LNV-1:0]         kt_waddr,
    input  wire [3*`PDE_KW-1:0]        kt_wdata,
    output wire                        out_valid,
    output reg  signed [`PDE_DW-1:0]   d_out,
    output reg                         ovf
);
    localparam LNV = `PDE_LNV;
    localparam DW  = `PDE_DW;
    localparam KW  = `PDE_KW;
    localparam KF  = `PDE_KF;
    localparam PW  = KW + DW;

    wire signed [DW-1:0] ctr, far;
    delay_line #(.W(DW), .N(S)) u_d1 (.clk(clk), .d(d_in), .q(ctr));   // de[j]
    delay_line #(.W(DW), .N(S)) u_d2 (.clk(clk), .d(ctr),  .q(far));   // de[j-s]

    wire vc, vf;                                                       // ctr, far hold real samples
    delay_line #(.W(1), .N(S)) u_vc (.clk(clk), .d(in_valid), .q(vc));
    delay_line #(.W(1), .N(S)) u_vf (.clk(clk), .d(vc), .q(vf));

    reg [LNV-1:0] jcnt;
    initial jcnt = {LNV{1'b0}};
    always @(posedge clk) begin
        if (start)   jcnt <= {LNV{1'b0}};
        else if (vc) jcnt <= jcnt + 1'b1;
    end

    wire [3*KW-1:0] kt_q;
    ram_sdp #(.DW(3*KW), .AW(LNV)) u_kt (
        .clk(clk), .we(kt_we), .waddr(kt_waddr), .wdata(kt_wdata),
        .raddr(jcnt), .rdata(kt_q));
    wire signed [KW-1:0] c_kc = kt_q[3*KW-1:2*KW];
    wire signed [KW-1:0] c_k1 = kt_q[2*KW-1:KW];
    wire signed [KW-1:0] c_k2 = kt_q[KW-1:0];

    // operands, zero where the sample is not valid (see the header: this keeps
    // Quartus from chaining the multipliers' input registers)
    reg signed [DW-1:0] dn_r, dc_r, df_r;
    initial begin dn_r = 0; dc_r = 0; df_r = 0; end
    always @(posedge clk) begin
        dn_r <= in_valid ? d_in : {DW{1'b0}};      // de[j+s]
        dc_r <= vc       ? ctr  : {DW{1'b0}};      // de[j]
        df_r <= vf       ? far  : {DW{1'b0}};      // de[j-s]
    end

    wire signed [PW-1:0] pc, p1, p2;
    mul_pipe #(.AW(KW), .BW(DW)) u_mc (.clk(clk), .a(c_kc), .b(dc_r), .p(pc));
    mul_pipe #(.AW(KW), .BW(DW)) u_m1 (.clk(clk), .a(c_k1), .b(df_r), .p(p1));
    mul_pipe #(.AW(KW), .BW(DW)) u_m2 (.clk(clk), .a(c_k2), .b(dn_r), .p(p2));

    reg  signed [PW:0]      s01;
    reg  signed [PW-1:0]    p2_r;
    initial begin s01 = 0; p2_r = 0; end
    always @(posedge clk) begin
        s01  <= pc + p1;
        p2_r <= p2;
    end
    wire signed [PW+1:0]    s  = s01 + p2_r;
    wire signed [PW+2:0]    sr = s + $signed({{(PW+2-KF){1'b0}}, 1'b1, {(KF-1){1'b0}}});
    wire signed [PW+2-KF:0] sh = sr[PW+2:KF];
    wire signed [DW-1:0]    y_s;
    wire                    y_ovf;
    sat #(.IW(PW+3-KF), .OW(DW)) u_s (.x(sh), .y(y_s), .ovf(y_ovf));

    initial begin d_out = 0; ovf = 1'b0; end
    always @(posedge clk) begin
        d_out <= y_s;
        ovf   <= y_ovf;
    end

    delay_line #(.W(1), .N(6)) u_vo (.clk(clk), .d(vc), .q(out_valid));
endmodule


module pde_pcr (
    input  wire                        clk,
    input  wire                        start,
    input  wire                        in_valid,
    input  wire signed [`PDE_DW-1:0]   d_in,
    // prescale table N0
    input  wire                        n0_we,
    input  wire [`PDE_LNV-1:0]         n0_waddr,
    input  wire [`PDE_KW-1:0]          n0_wdata,
    // level tables {KC, K1, K2}; kt_we has one bit per level
    input  wire [`PDE_LEVELS-1:0]      kt_we,
    input  wire [`PDE_LNV-1:0]         kt_waddr,
    input  wire [3*`PDE_KW-1:0]        kt_wdata,
    output wire                        out_valid,
    output wire signed [`PDE_DW-1:0]   x_out,
    output wire                        ovf
);
    localparam LNV    = `PDE_LNV;
    localparam LEVELS = `PDE_LEVELS;
    localparam DW     = `PDE_DW;
    localparam KW     = `PDE_KW;
    localparam NF     = `PDE_NF;
    localparam PW     = KW + DW;

    // ---- prescale: de = N0 * d ----------------------------------------
    reg [LNV-1:0] jcnt;
    initial jcnt = {LNV{1'b0}};
    always @(posedge clk) begin
        if (start)         jcnt <= {LNV{1'b0}};
        else if (in_valid) jcnt <= jcnt + 1'b1;
    end

    wire [KW-1:0] n0_q;
    ram_sdp #(.DW(KW), .AW(LNV)) u_n0 (
        .clk(clk), .we(n0_we), .waddr(n0_waddr), .wdata(n0_wdata),
        .raddr(jcnt), .rdata(n0_q));
    wire signed [KW-1:0] c_n0 = n0_q;

    reg signed [DW-1:0] d_r;
    initial d_r = 0;
    always @(posedge clk) d_r <= d_in;

    wire signed [PW-1:0] p0;
    mul_pipe #(.AW(KW), .BW(DW)) u_m0 (.clk(clk), .a(c_n0), .b(d_r), .p(p0));

    wire signed [PW:0]    p0r = p0 + $signed({{(PW-NF){1'b0}}, 1'b1, {(NF-1){1'b0}}});
    wire signed [PW-NF:0] p0h = p0r[PW:NF];
    wire signed [DW-1:0]  de0_s;
    wire                  de0_ovf;
    sat #(.IW(PW+1-NF), .OW(DW)) u_s0 (.x(p0h), .y(de0_s), .ovf(de0_ovf));

    reg signed [DW-1:0] de0;
    reg                 ovf0;
    initial begin de0 = 0; ovf0 = 1'b0; end
    always @(posedge clk) begin
        de0  <= de0_s;
        ovf0 <= de0_ovf;
    end
    wire v0;
    delay_line #(.W(1), .N(5)) u_v0 (.clk(clk), .d(in_valid), .q(v0));

    // ---- reduction levels ---------------------------------------------
    wire signed [DW-1:0] lv_d [0:LEVELS];
    wire                 lv_v [0:LEVELS];
    wire [LEVELS:0]      lv_o;
    assign lv_d[0] = de0;
    assign lv_v[0] = v0;
    assign lv_o[0] = ovf0 & v0;

    genvar k;
    generate
        for (k = 0; k < LEVELS; k = k + 1) begin : lev
            wire o;
            pde_pcr_level #(.S(1 << k)) u_lvl (
                .clk(clk), .start(start),
                .in_valid(lv_v[k]), .d_in(lv_d[k]),
                .kt_we(kt_we[k]), .kt_waddr(kt_waddr), .kt_wdata(kt_wdata),
                .out_valid(lv_v[k+1]), .d_out(lv_d[k+1]), .ovf(o));
            assign lv_o[k+1] = o & lv_v[k+1];
        end
    endgenerate

    assign x_out     = lv_d[LEVELS];
    assign out_valid = lv_v[LEVELS];
    assign ovf       = |lv_o;       // not time-aligned across levels: use as a sticky flag source
endmodule
`default_nettype wire
