// Testbench for rb_engine: plays a bus script.
//
// <dir>/script.txt lines:
//     W <addr hex> <data hex>   bus write
//     R <addr hex>              bus read, logged to <dir>/reads.txt
//     G                         start a solve and wait until it is done
//     D <tag>                   dump every lane's state RAM to <dir>/<tag>_lane<p>.hex, its path
//                               statistics RAM to <dir>/<tag>_pst<p>.hex and the histogram RAM to
//                               <dir>/<tag>_hist.hex
`timescale 1ns/1ps
`ifndef RB_TB_P
`define RB_TB_P 2
`endif
`ifndef RB_TB_NF
`define RB_TB_NF 8
`endif
`ifndef RB_TB_LNM
`define RB_TB_LNM 4
`endif
module tb_rb_engine;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg         bus_we = 1'b0, bus_re = 1'b0;
    reg  [14:0] bus_addr = 15'd0;
    reg  [31:0] bus_wdata = 32'd0;
    wire [31:0] bus_rdata;
    wire        bus_rvalid, busy, done_pulse;

    rb_engine #(.P(`RB_TB_P), .NF(`RB_TB_NF), .LNM(`RB_TB_LNM)) dut (
        .clk(clk), .rst(rst), .bus_we(bus_we), .bus_re(bus_re), .bus_addr(bus_addr),
        .bus_wdata(bus_wdata), .bus_rdata(bus_rdata), .bus_rvalid(bus_rvalid),
        .busy(busy), .done_pulse(done_pulse));

    reg [1023:0] dir, fname, tag;
    reg [7:0]    cmd;
    integer fd, fo, r, a, d;

    event dump_ev;
    genvar gp;
    generate
        for (gp = 0; gp < `RB_TB_P; gp = gp + 1) begin : dmp
            reg [1023:0] fn, fp;
            always @(dump_ev) begin
                $sformat(fn, "%0s/%0s_lane%0d.hex", dir, tag, gp);
                $writememh(fn, dut.lane[gp].u_lane.u_state.mem);
                $sformat(fp, "%0s/%0s_pst%0d.hex", dir, tag, gp);
                $writememh(fp, dut.lane[gp].u_lane.u_pst.mem);
            end
        end
    endgenerate
    reg [1023:0] fnh;
    always @(dump_ev) begin
        $sformat(fnh, "%0s/%0s_hist.hex", dir, tag);
        $writememh(fnh, dut.u_acc.u_hist.mem);
    end

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_rb";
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
                    bus_addr = a[14:0]; bus_wdata = d; bus_we = 1'b1;
                    @(negedge clk);
                    bus_we = 1'b0;
                end
                "R": begin
                    r = $fscanf(fd, "%h", a);
                    bus_addr = a[14:0]; bus_re = 1'b1;
                    @(negedge clk);
                    bus_re = 1'b0;
                    $fdisplay(fo, "%h %h", a[14:0], bus_rdata);
                end
                "G": begin
                    bus_addr = 15'h0000; bus_wdata = 32'd1; bus_we = 1'b1;
                    @(negedge clk);
                    bus_we = 1'b0;
                    while (!done_pulse) @(negedge clk);
                    @(negedge clk);
                end
                "D": begin
                    r = $fscanf(fd, "%s", tag);
                    -> dump_ev;
                    #1;
                end
                default: ;
            endcase
        end
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end
endmodule
