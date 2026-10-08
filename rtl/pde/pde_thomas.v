// x-direction solve of (I - theta*dt*v_j*L1) y = d by the Thomas algorithm,
// all NV lines interleaved.
//
// The factorisation is done ahead of time (table builder), in normalised
// form, so the sweeps contain no division and every coefficient lies in
// [0, 1]:
//
//   forward   f[i][j] = P[i][j] * d[i][j] + Q[i][j]  * f[i-1][j]
//   backward  y[i][j] = f[i][j]           + CP[i][j] * y[i+1][j]
//
// Samples arrive in raster order with the v index fast, so the value needed
// by the recurrence is exactly NV samples old.  That gives the feedback path
// NV clock cycles: four are used by the multiply-add, the rest is a delay
// line.  The stream must therefore be contiguous (no stalls) within a pass.
`include "pde_defs.vh"
`default_nettype none

module pde_fwd (
    input  wire                        clk,
    input  wire                        in_valid,
    input  wire signed [`PDE_DW-1:0]   d_in,
    input  wire signed [`PDE_TW-1:0]   c_p,      // P, aligned with d_in
    input  wire signed [`PDE_TW-1:0]   c_q,      // Q, aligned with d_in
    output wire                        out_valid,
    output reg  signed [`PDE_DW-1:0]   f_out,
    output reg                         ovf
);
    localparam NV = `PDE_NV;
    localparam DW = `PDE_DW;
    localparam TW = `PDE_TW;
    localparam TF = `PDE_TF;
    localparam PW = TW + DW;
    localparam LAT = 4;

    wire signed [DW-1:0] f_prev;
    wire signed [PW-1:0] pp, pq;
    mul_pipe #(.AW(TW), .BW(DW)) u_mp (.clk(clk), .a(c_p), .b(d_in),   .p(pp));
    mul_pipe #(.AW(TW), .BW(DW)) u_mq (.clk(clk), .a(c_q), .b(f_prev), .p(pq));

    wire signed [PW:0]      s   = pp + pq;
    wire signed [PW+1:0]    sr  = s + $signed({{(PW+1-TF){1'b0}}, 1'b1, {(TF-1){1'b0}}});
    wire signed [PW+1-TF:0] sh  = sr[PW+1:TF];
    wire signed [DW-1:0]    f_s;
    wire                    f_ovf;
    sat #(.IW(PW+2-TF), .OW(DW)) u_s (.x(sh), .y(f_s), .ovf(f_ovf));

    initial begin f_out = 0; ovf = 1'b0; end
    always @(posedge clk) begin
        f_out <= f_s;
        ovf   <= f_ovf;
    end

    delay_line #(.W(DW), .N(NV-LAT)) u_fb (.clk(clk), .d(f_out),    .q(f_prev));
    delay_line #(.W(1),  .N(LAT))    u_v  (.clk(clk), .d(in_valid), .q(out_valid));
endmodule

module pde_bwd (
    input  wire                        clk,
    input  wire                        in_valid,
    input  wire signed [`PDE_DW-1:0]   f_in,
    input  wire signed [`PDE_TW-1:0]   c_cp,     // CP, aligned with f_in
    output wire                        out_valid,
    output reg  signed [`PDE_DW-1:0]   y_out,
    output reg                         ovf
);
    localparam NV = `PDE_NV;
    localparam DW = `PDE_DW;
    localparam TW = `PDE_TW;
    localparam TF = `PDE_TF;
    localparam PW = TW + DW;
    localparam LAT = 4;

    wire signed [DW-1:0] y_prev;
    wire signed [PW-1:0] pc;
    mul_pipe #(.AW(TW), .BW(DW)) u_mc (.clk(clk), .a(c_cp), .b(y_prev), .p(pc));

    wire signed [DW-1:0] f_d;
    delay_line #(.W(DW), .N(3)) u_fd (.clk(clk), .d(f_in), .q(f_d));

    wire signed [PW:0]      pr  = pc + $signed({{(PW-TF){1'b0}}, 1'b1, {(TF-1){1'b0}}});
    wire signed [PW-TF:0]   ph  = pr[PW:TF];
    wire signed [PW+1-TF:0] s   = ph + f_d;
    wire signed [DW-1:0]    y_s;
    wire                    y_ovf;
    sat #(.IW(PW+2-TF), .OW(DW)) u_s (.x(s), .y(y_s), .ovf(y_ovf));

    initial begin y_out = 0; ovf = 1'b0; end
    always @(posedge clk) begin
        y_out <= y_s;
        ovf   <= y_ovf;
    end

    delay_line #(.W(DW), .N(NV-LAT)) u_fb (.clk(clk), .d(y_out),    .q(y_prev));
    delay_line #(.W(1),  .N(LAT))    u_v  (.clk(clk), .d(in_valid), .q(out_valid));
endmodule
`default_nettype wire
