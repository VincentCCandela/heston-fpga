`timescale 1ns/1ps
// pairs_z.v - spread z-score signal, no sqrt or divide. Matches pairs_z() in hft_signals.py.
//
//   s1: s = A*16 - beta*B                         (DSP)
//   s2: d = s - mean; mean += d >>> K             (recurrence: closes in ONE clock)
//   s3: d2 = d*d                                  (DSP)
//   s4: var = var - var>>>K + (d2 - d2>>>K)>>>K   (recurrence: ONE clock)
//   s5: lim_in = Z_in^2*var, lim_out = Z_out^2*var, snapshot var
//   s6: compare
//
// The rule that decides where stages can go: anything that feeds back into
// itself (mean, var) must read and write its register in the same stage.
// If d were computed in s2 and mean updated in s3, the next sample would
// compute its d from a mean that is one sample out of date.
module pairs_z #(
    parameter               K        = 6          // alpha = 1/64
)(
    input  wire               clk,
    input  wire               rst,
    input  wire signed [31:0] beta_q16,           // hedge ratio, Q16
    input  wire signed [31:0] zin2_q8,            // z_in^2,  Q8 (2.0 -> 1024)
    input  wire signed [31:0] zout2_q8,           // z_out^2, Q8 (0.5 -> 64)
    input  wire               in_valid,
    input  wire        [31:0] px_a, px_b,
    output reg                out_valid,
    output reg                go_short, go_long, go_flat,
    output reg  signed [63:0] d_q4,
    output reg  signed [95:0] var_q8
);
    // s1
    reg               v1;
    reg signed [63:0] s1;
    always @(posedge clk) begin
        v1 <= in_valid & ~rst;
        s1 <= ($signed({1'b0, px_a}) <<< 4) - ((beta_q16 * $signed({1'b0, px_b})) >>> 12);
    end

    // s2: mean recurrence
    reg               v2, first2, seeded;
    reg signed [63:0] mean, d2r;
    wire signed [63:0] dd = s1 - mean;
    always @(posedge clk) begin
        v2 <= v1 & ~rst;
        if (rst) begin
            seeded <= 1'b0;
            mean   <= 0;
        end else if (v1) begin
            if (!seeded) begin
                mean   <= s1;              // first sample seeds the mean
                seeded <= 1'b1;
                d2r    <= 0;
                first2 <= 1'b1;
            end else begin
                mean   <= mean + (dd >>> K);
                d2r    <= dd;
                first2 <= 1'b0;
            end
        end
    end

    // s3: square
    reg               v3, first3, pos3, neg3;
    reg signed [63:0] d3;
    reg signed [95:0] sq3;
    always @(posedge clk) begin
        v3     <= v2 & ~rst;
        first3 <= first2;
        d3     <= d2r;
        sq3    <= d2r * d2r;
        pos3   <= d2r > 0;
        neg3   <= d2r < 0;
    end

    // s4: variance recurrence
    reg               v4, first4, pos4, neg4;
    reg signed [63:0] d4;
    reg signed [95:0] sq4, var_r;
    always @(posedge clk) begin
        v4 <= v3 & ~rst;
        if (rst)
            var_r <= 0;
        else if (v3)
            var_r <= first3 ? 96'sd0
                            : var_r - (var_r >>> K) + ((sq3 - (sq3 >>> K)) >>> K);
        first4 <= first3; pos4 <= pos3; neg4 <= neg3; d4 <= d3; sq4 <= sq3;
    end

    // s5: limits. var_r already holds this sample's update; snapshot it now,
    // because next clock it may already include the following sample.
    reg               v5, first5, pos5, neg5;
    reg signed [63:0] d5;
    reg signed [95:0] sq5, var5, lim_in, lim_out;
    always @(posedge clk) begin
        v5      <= v4 & ~rst;
        lim_in  <= (zin2_q8  * var_r) >>> 8;
        lim_out <= (zout2_q8 * var_r) >>> 8;
        var5    <= var_r;
        first5 <= first4; pos5 <= pos4; neg5 <= neg4; d5 <= d4; sq5 <= sq4;
    end

    // s6: decisions
    always @(posedge clk) begin
        out_valid <= v5 & ~rst;
        go_short  <= !first5 && pos5 && (sq5 > lim_in);
        go_long   <= !first5 && neg5 && (sq5 > lim_in);
        go_flat   <= !first5 && (sq5 < lim_out);
        d_q4      <= d5;
        var_q8    <= var5;
    end
endmodule
