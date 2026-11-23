// The board's processor's fast RAM (rtl/soc/soc.v): 2^AW words in block RAMs, for its stack.  A request (held
// until s_ready, as PicoRV32's memory interface does) is answered in the clock after it; writes by byte.
`default_nettype none
module scratch #(
    parameter AW = 11
) (
    input  wire          clk,
    input  wire          s_valid,
    input  wire          s_we,
    input  wire [AW-1:0] s_addr,                // a word address
    input  wire [31:0]   s_wdata,
    input  wire [3:0]    s_wstrb,
    output wire          s_ready,
    output wire [31:0]   s_rdata
);
    reg [7:0] b0 [0:(1 << AW) - 1];
    reg [7:0] b1 [0:(1 << AW) - 1];
    reg [7:0] b2 [0:(1 << AW) - 1];
    reg [7:0] b3 [0:(1 << AW) - 1];
    reg [31:0] q;
    reg        ok = 1'b0;
    wire       wr = s_valid && s_we && ok;
    always @(posedge clk) begin
        q <= {b3[s_addr], b2[s_addr], b1[s_addr], b0[s_addr]};
        if (wr && s_wstrb[0]) b0[s_addr] <= s_wdata[7:0];
        if (wr && s_wstrb[1]) b1[s_addr] <= s_wdata[15:8];
        if (wr && s_wstrb[2]) b2[s_addr] <= s_wdata[23:16];
        if (wr && s_wstrb[3]) b3[s_addr] <= s_wdata[31:24];
        ok <= s_valid && !s_ready;
    end
    assign s_ready = s_valid && ok;
    assign s_rdata = q;
endmodule
`default_nettype wire
