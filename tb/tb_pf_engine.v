// Testbench for pf_engine: plays a bus script.
//
// <dir>/script.txt lines:
//     W <addr hex> <data hex>   bus write
//     R <addr hex>              bus read, logged to <dir>/reads.txt
//     I                         init (draw the prior) and wait
//     G                         run the loaded burst and wait
//     D <tag>                   dump every element's particle RAMs to <dir>/<tag>_pe<p>_{m0,m1,i0,i1}.hex
//                               and log "cur <bit>" to reads.txt
`timescale 1ns/1ps
`ifndef PF_TB_P
`define PF_TB_P 4
`endif
`ifndef PF_TB_LNP
`define PF_TB_LNP 10
`endif
`ifndef PF_TB_LNM
`define PF_TB_LNM 7
`endif
`ifndef PF_TB_LNB
`define PF_TB_LNB 10
`endif
`ifndef PF_TB_JUMPS
`define PF_TB_JUMPS 0
`endif
module tb_pf_engine;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg         bus_we = 1'b0, bus_re = 1'b0;
    reg  [13:0] bus_addr = 14'd0;
    reg  [31:0] bus_wdata = 32'd0;
    wire [31:0] bus_rdata;
    wire        bus_rvalid, busy, done_pulse;

    pf_engine #(.P(`PF_TB_P), .LNP(`PF_TB_LNP), .LNM(`PF_TB_LNM), .LNB(`PF_TB_LNB), .JUMPS(`PF_TB_JUMPS)) dut (
        .clk(clk), .rst(rst), .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr),
        .bus_wdata(bus_wdata), .bus_rdata(bus_rdata), .bus_rvalid(bus_rvalid),
        .busy(busy), .done_pulse(done_pulse));

    reg [1023:0] dir, fname, tag;
    reg [7:0]    cmd;
    integer fd, fo, r, a, d;

    event dump_ev;
    genvar gp;
    generate
        for (gp = 0; gp < `PF_TB_P; gp = gp + 1) begin : dmp
            reg [1023:0] fn;
            always @(dump_ev) begin
                $sformat(fn, "%0s/%0s_pe%0d_m0.hex", dir, tag, gp); $writememh(fn, dut.pe[gp].u_pe.u_main0.mem);
                $sformat(fn, "%0s/%0s_pe%0d_m1.hex", dir, tag, gp); $writememh(fn, dut.pe[gp].u_pe.u_main1.mem);
                $sformat(fn, "%0s/%0s_pe%0d_i0.hex", dir, tag, gp); $writememh(fn, dut.pe[gp].u_pe.u_imp0.mem);
                $sformat(fn, "%0s/%0s_pe%0d_i1.hex", dir, tag, gp); $writememh(fn, dut.pe[gp].u_pe.u_imp1.mem);
            end
        end
    endgenerate

    task command(input [31:0] bits);
        begin
            bus_addr = 14'h0000; bus_wdata = bits; bus_we = 1'b1;
            @(negedge clk);
            bus_we = 1'b0;
            while (!done_pulse) @(negedge clk);
            @(negedge clk);
        end
    endtask

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_pf";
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
                    bus_addr = a[13:0]; bus_wdata = d; bus_we = 1'b1;
                    @(negedge clk);
                    bus_we = 1'b0;
                end
                "R": begin
                    r = $fscanf(fd, "%h", a);
                    bus_addr = a[13:0]; bus_re = 1'b1;
                    @(negedge clk);
                    bus_re = 1'b0;
                    $fdisplay(fo, "%h %h", a[13:0], bus_rdata);
                end
                "I": command(32'd1);
                "G": command(32'd2);
                "D": begin
                    r = $fscanf(fd, "%s", tag);
                    -> dump_ev;
                    #1;
                    $fdisplay(fo, "cur %0d", dut.cur);
                end
                default: ;
            endcase
        end
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end
endmodule
