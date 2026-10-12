// Row sums of a mass stream (lsv/model/lsv_fixed.py Datapath.row_sums), bit for bit: per row i, from its 32
// lines in order, S0 = sum m (exact) and S1 = sum v_j (x) m (lf_prod to SF fraction bits); the totals over the
// rows.  One line a clock, each row's 32 lines back to back; a row's sums are written 7 clocks after its last
// line went in.
`include "lsv_defs.vh"
`default_nettype none
module lsv_rowsum (
    input  wire                 clk,
    input  wire                 clear,      // before a stream: the totals and the flag to zero
    input  wire                 in_valid,
    input  wire [7:0]           in_i,
    input  wire [4:0]           in_j,
    input  wire signed [41:0]   m,
    output reg                  rs_we,
    output reg  [7:0]           rs_addr,
    output reg  [100:0]         rs_data,    // {S0[46:0], S1[53:0]}
    output reg  signed [55:0]   tot_s0,
    output reg  signed [63:0]   tot_s1,
    output reg                  sat         // an S1 term saturated (sticky until clear)
);
    localparam DW = `LSV_DW, DF = `LSV_DF, SF = `LSV_SF;
    localparam signed [9:0] SB = DF - SF;
    wire [36:0] vq;
    lsv_vlf_rom u_v (.clk(clk), .addr(in_j), .q(vq));
    reg signed [DW-1:0] m1 = 0;
    always @(posedge clk) m1 <= m;
    wire signed [62:0] y;
    wire ys;
    lf_prod #(.DW(DW)) u_p (.clk(clk), .cm(vq[36:10]), .ce(vq[9:0]), .d(m1), .sb(SB), .y(y), .sat(ys));
    wire signed [DW-1:0] m6;
    wire [7:0] i6;
    wire [4:0] j6;
    wire v6;
    delay_line #(.W(DW + 14), .N(6)) d_6 (.clk(clk), .d({m, in_i, in_j, in_valid}), .q({m6, i6, j6, v6}));
    reg signed [46:0] a0 = 0;
    reg signed [53:0] a1 = 0;
    wire signed [46:0] s0n = ((j6 == 5'd0) ? 47'sd0 : a0) + m6;
    wire signed [53:0] s1n = ((j6 == 5'd0) ? 54'sd0 : a1) + y[53:0];      // |y| < 2^49: v <= 8, |m| < 2^41
    initial begin rs_we = 1'b0; rs_addr = 8'd0; rs_data = 101'd0; tot_s0 = 56'sd0; tot_s1 = 64'sd0; sat = 1'b0; end
    always @(posedge clk) begin
        rs_we <= 1'b0;
        if (v6) begin
            a0 <= s0n;
            a1 <= s1n;
            if (ys) sat <= 1'b1;
            if (j6 == 5'd31) begin
                rs_we   <= 1'b1;
                rs_addr <= i6;
                rs_data <= {s0n, s1n};
                tot_s0  <= tot_s0 + s0n;
                tot_s1  <= tot_s1 + s1n;
            end
        end
        if (clear) begin
            tot_s0 <= 56'sd0;
            tot_s1 <= 64'sd0;
            sat    <= 1'b0;
        end
    end
endmodule
`default_nettype wire
