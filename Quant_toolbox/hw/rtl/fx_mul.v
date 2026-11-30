`timescale 1ns / 1ps
// Registered fixed-point multiply with round-to-nearest.
//   result = round(a * b / 2^FRAC)
// FRAC = 24 for Q8.24 x Q8.24, FRAC = 16 when one side is Q16.16.
// Rounding (instead of truncating like fx_mult.v) matters here: truncation
// biases every product by -0.5 LSB, and that bias adds up over hundreds of
// steps along a path.
module fx_mul #(
    parameter FRAC = 24
) (
    input                    clk,
    input  signed     [31:0] a,
    input  signed     [31:0] b,
    output reg signed [31:0] result = 0
);
    wire signed [63:0] product = a * b;
    always @(posedge clk)
        result <= (product + (64'sd1 <<< (FRAC - 1))) >>> FRAC;
endmodule
