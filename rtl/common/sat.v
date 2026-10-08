// Combinational signed saturation from IW bits to OW bits (IW > OW).
`default_nettype none
module sat #(
    parameter IW = 64,
    parameter OW = 36
) (
    input  wire signed [IW-1:0] x,
    output wire signed [OW-1:0] y,
    output wire                 ovf
);
    wire fits = (&x[IW-1:OW-1]) | ~(|x[IW-1:OW-1]);
    assign ovf = ~fits;
    assign y   = fits ? x[OW-1:0] : {x[IW-1], {(OW-1){~x[IW-1]}}};
endmodule
`default_nettype wire
