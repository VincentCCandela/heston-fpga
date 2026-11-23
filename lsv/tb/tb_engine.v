// lsv_engine on its bus (run_engine.py writes the program and compares the readback with the model):
// the writes of build/en_wr.hex, start, wait, then the status, the prices and the final marginal.
`timescale 1ns/1ps
`default_nettype none
module tb_engine;
    parameter MAXW = 32768;
    parameter FWD_ONLY = 0;           // the board-only build's engine (forward marches alone)
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [47:0] WR [0:MAXW-1];                // {addr[14:0], data[31:0]}
    reg [47:0] WR2 [0:MAXW-1];               // a second march's (a backward one after the forward)
    reg [31:0] NW [0:3];                     // writes, quotes to read, the second march's writes, read M back
    reg bus_we = 1'b0, bus_re = 1'b0;
    reg [14:0] bus_addr = 15'd0;
    reg [31:0] bus_wdata = 32'd0;
    wire [31:0] bus_rdata;
    wire bus_rvalid, busy, done_pulse;
    lsv_engine #(.FWD_ONLY(FWD_ONLY)) dut (.clk(clk), .rst(1'b0), .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr),
                    .bus_wdata(bus_wdata), .bus_rdata(bus_rdata), .bus_rvalid(bus_rvalid), .busy(busy),
                    .done_pulse(done_pulse));
    task wr(input [14:0] a, input [31:0] d);
        begin
            @(negedge clk);
            bus_we = 1'b1; bus_addr = a; bus_wdata = d;
            @(negedge clk);
            bus_we = 1'b0;
        end
    endtask
    reg [31:0] rv;
    task rd(input [14:0] a);
        begin
            @(negedge clk);
            bus_re = 1'b1; bus_addr = a;
            @(negedge clk);
            bus_re = 1'b0;
            rv = bus_rdata;
        end
    endtask
    integer fd, k, cyc, last;
    initial cyc = 0;
    always @(posedge clk) cyc <= cyc + 1;
    initial begin
        $readmemh("build/en_wr.hex", WR);
        $readmemh("build/en_n.hex", NW);
        if (NW[2] != 0) $readmemh("build/en_wr2.hex", WR2);
        fd = $fopen("build/en_out.txt", "w");
        for (k = 0; k < NW[0]; k = k + 1) wr(WR[k][46:32], WR[k][31:0]);
        wr(15'h0000, 32'd1);
        @(negedge clk);
        last = 0;
        while (busy) begin
            @(negedge clk);
            if (dut.steps != last) begin
                last = dut.steps;
                $display("tb_engine: step %0d at clock %0d", last, cyc);
                $fflush;
            end
        end
        if (NW[2] != 0) begin                // the first march's own readback, then the second march
            rd(15'h0000); $fdisplay(fd, "status1 %h", rv);
            rd(15'h0010); $fdisplay(fd, "cycles1 %0d", rv);
            rd(15'h0028); $fdisplay(fd, "nsnap %0d", rv);
            for (k = 0; k < NW[1]; k = k + 1) begin
                rd(15'h2000 + k[14:0]); $fdisplay(fd, "p %0d %h", k, rv);
            end
            for (k = 0; k < NW[2]; k = k + 1) wr(WR2[k][46:32], WR2[k][31:0]);
            wr(15'h0000, 32'd1);
            @(negedge clk);
            last = 0;
            while (busy) begin
                @(negedge clk);
                if (dut.steps != last) begin
                    last = dut.steps;
                    $display("tb_engine: second march, step %0d at clock %0d", last, cyc);
                    $fflush;
                end
            end
        end
        rd(15'h0000); $fdisplay(fd, "status %h", rv);
        rd(15'h0010); $fdisplay(fd, "cycles %0d", rv);
        rd(15'h0011); $fdisplay(fd, "steps %0d", rv);
        rd(15'h0012); $fdisplay(fd, "id %h", rv);
        if (NW[2] == 0)
            for (k = 0; k < NW[1]; k = k + 1) begin
                rd(15'h2000 + k[14:0]); $fdisplay(fd, "p %0d %h", k, rv);
            end
        for (k = 0; k < 512; k = k + 1) begin
            rd(15'h2400 + k[14:0]); $fdisplay(fd, "s %0d %h", k, rv);
        end
        if (NW[3] != 0)                      // the value at every node (0x4000 + 2 node + h)
            for (k = 0; k < 16384; k = k + 1) begin
                rd(15'h4000 + k[14:0]); $fdisplay(fd, "m %0d %h", k, rv);
            end
        $fclose(fd);
        $finish;
    end
endmodule
`default_nettype wire
