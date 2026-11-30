`timescale 1ns / 1ps
// One approximately-normal Z per clock (Irwin-Hall: sum of 12 uniforms - 6),
// the same method as normalGenerator.v, but with the 12 uniforms produced in
// parallel instead of one per tick.
//
// 6 xorshift128 generators give 192 random bits = 12 x 16-bit uniforms.
// Output z is signed Q8.24.
module normal_par (
    input                    clk,
    input                    load,       // RNG load chain (see xorshift128.v)
    input             [31:0] load_in,
    output            [31:0] load_out,
    output reg signed [31:0] z = 0       // Q8.24
);
    wire [31:0] w     [0:5];
    wire [31:0] chain [0:6];
    assign chain[0] = load_in;
    assign load_out = chain[6];

    genvar g;
    generate
        for (g = 0; g < 6; g = g + 1) begin : gen
            xorshift128 rng (
                .clk(clk), .load(load),
                .load_in(chain[g]), .load_out(chain[g + 1]),
                .out(w[g])
            );
        end
    endgenerate

    // Stage 1: add the two 16-bit halves of each word
    reg [16:0] pair [0:5];
    // Stage 2: sum of all 12 uniforms (max 12 * 65535 < 2^20)
    reg [19:0] sum = 0;
    integer k;
    always @(posedge clk) begin
        for (k = 0; k < 6; k = k + 1)
            pair[k] <= w[k][31:16] + w[k][15:0];
        sum <= pair[0] + pair[1] + pair[2] + pair[3] + pair[4] + pair[5];
        // u = (k + 0.5) / 65536 so the mean is exactly 0.5: the +6 below is
        // 12 * 0.5 LSB. Then subtract 6.0 and convert Q16.16 -> Q8.24.
        z <= (($signed({12'b0, sum}) + 32'sd6) - 32'sd393216) <<< 8;
    end
endmodule
