// Simple dual-port RAM: one write port, one registered read port (1-cycle
// read latency, read-during-write returns the old word).  Infers M10K or
// MLAB on Cyclone V.
`default_nettype none
module ram_sdp #(
    parameter DW = 36,
    parameter AW = 13
) (
    input  wire          clk,
    input  wire          we,
    input  wire [AW-1:0] waddr,
    input  wire [DW-1:0] wdata,
    input  wire [AW-1:0] raddr,
    output reg  [DW-1:0] rdata
);
    reg [DW-1:0] mem [0:(1<<AW)-1];

`ifndef SYNTHESIS
    // simulation only: start from zeros like the FPGA does after configuration
    integer k;
    initial begin
        for (k = 0; k < (1<<AW); k = k + 1) mem[k] = {DW{1'b0}};
        rdata = {DW{1'b0}};
    end
`endif

    always @(posedge clk) begin
        if (we) mem[waddr] <= wdata;
        rdata <= mem[raddr];
    end
endmodule
`default_nettype wire
