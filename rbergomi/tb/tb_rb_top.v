// Testbench for the rough Bergomi build at the serial pins.
//
// A behavioural host plays <dir>/stream.txt onto uart_rxd and records every
// byte the design sends back in <dir>/rx.txt:
//     T <hex byte>     transmit a byte
//     E <n>            wait until n reply bytes have arrived in total
//     D <n>            do nothing for n clocks
//     Z <n>            hold reset for n clocks
//     B                report whether the engine is busy right now
`timescale 1ns/1ps
`ifndef TOP_TB_DIV
`define TOP_TB_DIV 8
`endif
`ifndef RB_TB_P
`define RB_TB_P 2
`endif
`ifndef RB_TB_NF
`define RB_TB_NF 8
`endif
`ifndef RB_TB_LNM
`define RB_TB_LNM 4
`endif
module tb_rb_top;
    localparam DIV = `TOP_TB_DIV;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;
    reg rxd = 1'b1;
    wire txd, busy, rx_overflow, rx_activity;

    rb_top #(.CLK_HZ(DIV * 1000000), .BAUD(1000000), .P(`RB_TB_P), .NF(`RB_TB_NF), .LNM(`RB_TB_LNM)) dut (
        .clk(clk), .rst(rst), .uart_rxd(rxd), .uart_txd(txd), .tx_hold(1'b0),
        .busy(busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));

    reg [1023:0] dir, fname;
    reg [7:0]    cmd;
    integer fd, fo, r, v, i;
    integer nrx = 0;

    // receive side of the host
    reg [7:0] rb;
    integer   j;
    initial begin
        forever begin
            @(negedge txd);
            repeat (DIV + DIV / 2) @(posedge clk);          // middle of data bit 0
            for (j = 0; j < 8; j = j + 1) begin
                rb[j] = txd;
                repeat (DIV) @(posedge clk);
            end
            if (txd !== 1'b1) $display("ERROR: framing error on reply byte %0d", nrx);
            $fdisplay(fo, "%h", rb);
            nrx = nrx + 1;
        end
    end

    task send(input [7:0] b);
        begin
            @(posedge clk); rxd = 1'b0;
            repeat (DIV) @(posedge clk);
            for (i = 0; i < 8; i = i + 1) begin
                rxd = b[i];
                repeat (DIV) @(posedge clk);
            end
            rxd = 1'b1;
            repeat (DIV) @(posedge clk);
        end
    endtask

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_rb_top";
        $sformat(fname, "%0s/stream.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        $sformat(fname, "%0s/rx.txt", dir);
        fo = $fopen(fname, "w");
        repeat (8) @(posedge clk);
        rst = 1'b0;
        repeat (8) @(posedge clk);
        while (!$feof(fd)) begin
            r = $fscanf(fd, "%c", cmd);
            if (r != 1) cmd = 8'd0;
            case (cmd)
                "T": begin r = $fscanf(fd, "%h", v); send(v[7:0]); end
                "E": begin r = $fscanf(fd, "%d", v); while (nrx < v) @(posedge clk); end
                "D": begin r = $fscanf(fd, "%d", v); repeat (v) @(posedge clk); end
                "B": $display("busy now: %b after %0d reply bytes", busy, nrx);
                "Z": begin
                    r = $fscanf(fd, "%d", v);
                    $display("reset asserted while busy=%b", busy);
                    @(negedge clk); rst = 1'b1;
                    repeat (v) @(posedge clk);
                    @(negedge clk); rst = 1'b0;
                end
                default: ;
            endcase
        end
        repeat (40 * DIV) @(posedge clk);
        $display("received %0d bytes, rx fifo overflow %0d", nrx, rx_overflow);
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end
endmodule
