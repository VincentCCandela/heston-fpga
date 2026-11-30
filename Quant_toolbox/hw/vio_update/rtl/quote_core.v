`timescale 1ns / 1ps
// Live call-option quote engine (no bus, plain registers in/out).
//
//     dS    = S - S_ref
//     C_now = C_ref + delta * dS + 0.5 * gamma * dS^2        (clamped at 0)
//
// Recomputed every clock as a 4-stage pipeline, so C_now always follows the
// inputs 4 clocks later. tag_in travels down the pipeline next to the data;
// when tag_out equals the tag the laptop sent, C_now belongs to that request.
//
// Formats: S, S_ref, C_ref, C_now are Q16.16 dollars; delta, gamma are Q8.24.
module quote_core (
    input                    clk,
    input  signed     [31:0] S, S_ref, C_ref, delta, gamma,
    input             [15:0] tag_in,
    output reg signed [31:0] C_now = 0,
    output reg        [15:0] tag_out = 0
);
    reg signed [31:0] dS = 0, lin = 0, sq = 0, lin2 = 0, quad = 0;
    reg signed [31:0] c_ref1 = 0, c_ref2 = 0, c_ref3 = 0, gamma1 = 0;
    reg        [15:0] t1 = 0, t2 = 0, t3 = 0;
    reg signed [31:0] delta1 = 0, gamma2 = 0;

    wire signed [63:0] p_lin  = delta1 * dS;    // Q8.24 * Q16.16
    wire signed [63:0] p_sq   = dS * dS;        // Q16.16 * Q16.16
    wire signed [63:0] p_quad = gamma2 * sq;    // Q8.24 * Q16.16
    wire signed [31:0] c_sum  = c_ref3 + lin2 + quad;

    always @(posedge clk) begin
        // 1: price change (inputs that belong to it are carried along)
        dS     <= S - S_ref;
        delta1 <= delta;
        gamma1 <= gamma;
        c_ref1 <= C_ref;
        t1     <= tag_in;
        // 2: delta * dS and dS^2, rounded back to Q16.16
        lin    <= (p_lin + (64'sd1 <<< 23)) >>> 24;
        sq     <= (p_sq  + (64'sd1 <<< 15)) >>> 16;
        gamma2 <= gamma1;
        c_ref2 <= c_ref1;
        t2     <= t1;
        // 3: 0.5 * gamma * dS^2 (the extra shift is the 0.5)
        quad   <= (p_quad + (64'sd1 <<< 24)) >>> 25;
        lin2   <= lin;
        c_ref3 <= c_ref2;
        t3     <= t2;
        // 4: sum; a call can't be worth less than 0
        C_now   <= c_sum[31] ? 32'sd0 : c_sum;
        tag_out <= t3;
    end
endmodule
