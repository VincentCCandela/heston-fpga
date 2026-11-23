// The floating-point unit (rtl/soc/fpu.v) on its own, driven on its coprocessor port as PicoRV32 drives it:
// every vector of +vec=FILE (tb/soc/fpu_vectors.py) through FA, FOP and FHI, the result compared with the
// expected one.  Prints a line per vector that differs (the first 20 of each operation), then per operation the
// vectors and the differences, and the most clocks one took.
`timescale 1ns/1ps
`default_nettype none
module tb_fpu;
    parameter NARROW = 0;            // rtl/soc/fpu.v NARROW: the LSV build's unit
    reg clk = 1'b0;
    always #10 clk = ~clk;
    reg resetn = 1'b0;
    reg        pcpi_valid = 1'b0;
    reg [31:0] insn = 32'd0, rs1 = 32'd0, rs2 = 32'd0;
    wire       pcpi_wr, pcpi_wait, pcpi_ready;
    wire [31:0] pcpi_rd;
    fpu #(.NARROW(NARROW)) dut (.clk(clk), .resetn(resetn), .pcpi_valid(pcpi_valid), .pcpi_insn(insn), .pcpi_rs1(rs1), .pcpi_rs2(rs2),
             .pcpi_wr(pcpi_wr), .pcpi_rd(pcpi_rd), .pcpi_wait(pcpi_wait), .pcpi_ready(pcpi_ready));

    integer clocks;
    task issue(input [2:0] f3, input [6:0] f7, input [31:0] a1, input [31:0] a2, output [31:0] rd);
        begin
            @(negedge clk);
            insn = {f7, 5'd2, 5'd1, f3, 5'd3, 7'b0001011}; rs1 = a1; rs2 = a2; pcpi_valid = 1'b1;
            clocks = 0;
            @(posedge clk); #1;
            while (!pcpi_ready) begin @(posedge clk); #1; clocks = clocks + 1; end
            rd = pcpi_rd;
            @(negedge clk); pcpi_valid = 1'b0;
        end
    endtask

    reg [1023:0] file;
    integer fd, r, n, bad, i;
    reg [3:0]  op, how;
    reg [63:0] a, b, e, got;
    reg [31:0] lo, hi;
    integer nv [0:15];
    integer nb [0:15];
    integer lat [0:15];
    initial begin
        for (i = 0; i < 16; i = i + 1) begin nv[i] = 0; nb[i] = 0; lat[i] = -1; end
        if (!$value$plusargs("vec=%s", file)) begin $display("FATAL: +vec=FILE"); $finish; end
        fd = $fopen(file, "r");
        if (fd == 0) begin $display("FATAL: cannot open the vectors"); $finish; end
        #105 resetn = 1'b1;
        n = 0; bad = 0;
        while (!$feof(fd)) begin
            r = $fscanf(fd, "%h %h %h %h %h\n", op, a, b, e, how);
            if (r == 5) begin
                issue(3'd0, 7'd0, a[31:0], a[63:32], lo);                   // FA
                issue(3'd1, {3'd0, op}, b[31:0], b[63:32], lo);             // FOP
                if (clocks > lat[op]) lat[op] = clocks;
                issue(3'd2, 7'd0, 32'd0, 32'd0, hi);                        // FHI
                got = (how == 4'd2 || how == 4'd3) ? {32'd0, lo} : {hi, lo};
                nv[op] = nv[op] + 1;
                if (!(how == 4'd0 ? got == e :
                      how == 4'd1 ? (got[62:52] == 11'h7FF && got[51:0] != 0) :
                      how == 4'd2 ? got[31:0] == e[31:0] :
                                    (got[30:23] == 8'hFF && got[22:0] != 0))) begin
                    if (nb[op] < 20)
                        $display("DIFF op %0d a %016x b %016x got %016x want %016x", op, a, b, got, e);
                    nb[op] = nb[op] + 1;
                    bad = bad + 1;
                end
                n = n + 1;
            end
        end
        for (i = 0; i < 16; i = i + 1) $display("OP %0d vectors %0d differ %0d clocks %0d", i, nv[i], nb[i], lat[i]);
        $display("TOTAL %0d %0d", n, bad);
        $finish;
    end
endmodule
`default_nettype wire
