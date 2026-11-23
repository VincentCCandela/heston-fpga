// A behavioural IS61WV25616 (256 K x 16, asynchronous) for simulation, with the data pins split as
// sram_ctrl.v drives them.  Reads answer at once (the controller samples a clock later); a write lands when WE
// rises, per byte lane.  +sram=FILE loads it from a hex file of 16-bit words.
`timescale 1ns/1ps
`default_nettype none
module sram_model (
    input  wire [17:0] addr,
    input  wire [15:0] dq_out,
    input  wire        dq_oe,
    output wire [15:0] dq_in,
    input  wire        ce_n,
    input  wire        oe_n,
    input  wire        we_n,
    input  wire        lb_n,
    input  wire        ub_n
);
    reg [15:0] mem [0:262143];
    reg [1023:0] file;
    integer i;
    initial begin
        for (i = 0; i < 262144; i = i + 1) mem[i] = 16'h0000;
        if ($value$plusargs("sram=%s", file)) $readmemh(file, mem);
    end
    assign dq_in = (!ce_n && !oe_n && !dq_oe) ? mem[addr] : 16'hxxxx;
    always @(posedge we_n) begin
        if (!ce_n && dq_oe) begin
            if (!lb_n) mem[addr][7:0]  <= dq_out[7:0];
            if (!ub_n) mem[addr][15:8] <= dq_out[15:8];
        end
    end
endmodule
`default_nettype wire
