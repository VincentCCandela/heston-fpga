`timescale 1ns / 1ps
// Marsaglia xorshift128: one 32-bit word per clock, period 2^128 - 1.
//
// The four state words also form a shift register so every generator in the
// design can be chained together and loaded with true random bits at power-up:
// while `load` is high the state shifts by one word, taking `load_in` and
// passing its oldest word out on `load_out` to the next generator.
module xorshift128 (
    input             clk,
    input             load,
    input      [31:0] load_in,
    output     [31:0] load_out,
    output     [31:0] out
);
    reg [31:0] x = 0, y = 0, z = 0, w = 0;

    wire [31:0] t      = x ^ (x << 11);
    wire [31:0] w_next = w ^ (w >> 19) ^ t ^ (t >> 8);

    assign out      = w;
    assign load_out = x;

    always @(posedge clk) begin
        x <= y;
        y <= z;
        z <= w;
        w <= load ? load_in : w_next;
    end
endmodule
