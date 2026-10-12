// lsv_gather against lsv/model/lfp.py gather (run_gather.py): the expiry's words in build/ga_sm.hex, the grid's x/2
// in build/ga_xh.hex; every row's piece goes to build/ga_out.txt, then the busy clocks.
`timescale 1ns/1ps
`default_nettype none
module tb_gather;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [31:0] SM [0:4095];
    reg [36:0] XH [0:255];
    reg [31:0] E [0:0];
    reg start = 1'b0;
    wire busy, nd_we;
    wire [11:0] sm_addr;
    wire [7:0] rom_row, nd_row;
    wire [184:0] nd_data;
    reg [31:0] sm_q = 32'd0;
    reg [36:0] xh = 37'd0;
    always @(posedge clk) begin
        sm_q <= SM[sm_addr];
        xh <= XH[rom_row];
    end
    lsv_gather dut (.clk(clk), .rst(1'b0), .start(start), .e(E[0][3:0]), .busy(busy), .sm_addr(sm_addr), .sm_q(sm_q),
                    .rom_row(rom_row), .xh(xh), .nd_we(nd_we), .nd_row(nd_row), .nd_data(nd_data));
    integer fd, nb;
    initial nb = 0;
    always @(posedge clk) begin
        if (busy) nb <= nb + 1;
        if (nd_we) $fdisplay(fd, "nd %0d %h", nd_row, nd_data);
    end
    initial begin
        $readmemh("build/ga_sm.hex", SM);
        $readmemh("build/ga_xh.hex", XH);
        $readmemh("build/ga_e.hex", E);
        fd = $fopen("build/ga_out.txt", "w");
        repeat (3) @(posedge clk);
        start <= 1'b1;
        @(posedge clk) start <= 1'b0;
        @(posedge clk);
        while (busy) @(posedge clk);
        $fdisplay(fd, "clocks %0d", nb);
        $fclose(fd);
        $finish;
    end
endmodule
`default_nettype wire
