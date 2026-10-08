// Testbench for pde_engine: plays a bus script and logs reads.
//
// <dir>/script.txt lines:
//     W <addr hex> <data hex>     bus write
//     G                           start a solve and wait for it to finish
//     R <addr hex>                bus read, logged as "<addr hex> <data hex>" in <dir>/reads.txt
//     D <name>                    dump field array A to <dir>/<name>.hex
`timescale 1ns/1ps
`include "pde_defs.vh"
module tb_pde_engine;
    parameter JUMP_LNL = 0;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg         bus_we = 1'b0, bus_re = 1'b0;
    reg  [15:0] bus_addr = 16'd0;
    reg  [31:0] bus_wdata = 32'd0;
    wire [31:0] bus_rdata;
    wire        bus_rvalid, busy, done_pulse;

    pde_engine #(.JUMP_LNL(JUMP_LNL)) dut (
        .clk(clk), .rst(rst), .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr),
        .bus_wdata(bus_wdata), .bus_rdata(bus_rdata), .bus_rvalid(bus_rvalid),
        .busy(busy), .done_pulse(done_pulse));

    reg [1023:0] dir, fname, name;
    reg [7:0]    cmd;
    integer fd, fo, r, a, d;
    integer cycles = 0;
    always @(posedge clk) cycles = cycles + 1;

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_engine";
        $sformat(fname, "%0s/script.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        $sformat(fname, "%0s/reads.txt", dir);
        fo = $fopen(fname, "w");
        repeat (4) @(negedge clk);
        rst = 1'b0;
        @(negedge clk);

        while (!$feof(fd)) begin
            r = $fscanf(fd, "%c", cmd);
            if (r != 1) cmd = 8'd0;
            case (cmd)
                "W": begin
                    r = $fscanf(fd, "%h %h", a, d);
                    bus_addr = a[15:0]; bus_wdata = d; bus_we = 1'b1;
                    @(negedge clk);
                    bus_we = 1'b0;
                end
                "R": begin
                    r = $fscanf(fd, "%h", a);
                    bus_addr = a[15:0]; bus_re = 1'b1;
                    @(negedge clk);
                    bus_re = 1'b0;
                    $fdisplay(fo, "%h %h", a[15:0], bus_rdata);
                end
                "G": begin
                    bus_addr = 16'h0000; bus_wdata = 32'd1; bus_we = 1'b1;
                    @(negedge clk);
                    bus_we = 1'b0;
                    while (!done_pulse) @(negedge clk);
                    @(negedge clk);
                end
                "D": begin
                    r = $fscanf(fd, "%s", name);
                    $sformat(fname, "%0s/%0s.hex", dir, name);
                    $writememh(fname, dut.u_core.u_ram_a.mem);
                end
                default: ;
            endcase
        end
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end
endmodule
