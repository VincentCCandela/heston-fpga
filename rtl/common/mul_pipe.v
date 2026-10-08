// Signed AW x BW multiplier with three register stages.
//
//   cycle 0   operands sampled
//   cycle 1   product registered
//   cycle 2   product registered again
//   => p is valid LAT = 3 cycles after a, b are presented.
//
// Written as a plain `*` between registers so Quartus packs the first and
// last stage into the DSP block's own input/output registers and uses the
// middle one to break up the partial-product adder of the wide (27x36)
// cases.  Every kernel in the design relies on LAT == 3.
`default_nettype none
module mul_pipe #(
    parameter AW = 27,
    parameter BW = 36
) (
    input  wire                      clk,
    input  wire signed [AW-1:0]      a,
    input  wire signed [BW-1:0]      b,
    output wire signed [AW+BW-1:0]   p
);
    reg signed [AW-1:0]    a_r;
    reg signed [BW-1:0]    b_r;
    reg signed [AW+BW-1:0] p_r1;
    reg signed [AW+BW-1:0] p_r2;

    initial begin
        a_r  = {AW{1'b0}};
        b_r  = {BW{1'b0}};
        p_r1 = {(AW+BW){1'b0}};
        p_r2 = {(AW+BW){1'b0}};
    end

    always @(posedge clk) begin
        a_r  <= a;
        b_r  <= b;
        p_r1 <= a_r * b_r;
        p_r2 <= p_r1;
    end

    assign p = p_r2;
endmodule
`default_nettype wire
