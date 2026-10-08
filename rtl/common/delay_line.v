// Fixed delay of N clock cycles for a W-bit word (N = 0 is a wire).
//
// No reset and no enable on purpose: Quartus then maps long instances onto
// RAM-based shift registers (altshift_taps) instead of flip-flops.  Contents
// power up as zero, and the design never depends on a line being cleared -
// stale words only ever meet coefficients that are exactly zero.
`default_nettype none
module delay_line #(
    parameter W = 1,
    parameter N = 1
) (
    input  wire         clk,
    input  wire [W-1:0] d,
    output wire [W-1:0] q
);
    generate
        if (N == 0) begin : g_wire
            assign q = d;
        end else begin : g_sr
            reg [W-1:0] sr [0:N-1];
            integer k;
            initial begin
                for (k = 0; k < N; k = k + 1) sr[k] = {W{1'b0}};
            end
            always @(posedge clk) begin
                sr[0] <= d;
                for (k = 1; k < N; k = k + 1) sr[k] <= sr[k-1];
            end
            assign q = sr[N-1];
        end
    endgenerate
endmodule
`default_nettype wire
