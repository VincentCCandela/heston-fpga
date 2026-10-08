// y = saturate( (x + 2^(SH-1)) >>> SH , OW bits )   -- round half up, then clamp.
// Combinational.  SH >= 1.
`default_nettype none
module rnd_sat #(
    parameter IW = 63,
    parameter SH = 16,
    parameter OW = 36
) (
    input  wire signed [IW-1:0] x,
    output wire signed [OW-1:0] y,
    output wire                 ovf
);
    localparam RW = IW + 1 - SH;                      // width after the shift
    wire signed [IW:0]   xr = x + $signed({1'b0, 1'b1, {(SH-1){1'b0}}});
    wire signed [RW-1:0] xs = xr[IW:SH];
    generate
        if (RW > OW) begin : g_sat
            sat #(.IW(RW), .OW(OW)) u_s (.x(xs), .y(y), .ovf(ovf));
        end else begin : g_ext
            assign y   = xs;                          // sign-extends
            assign ovf = 1'b0;
        end
    endgenerate
endmodule
`default_nettype wire
