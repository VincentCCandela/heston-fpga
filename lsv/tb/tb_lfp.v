// lsv_lfp against lsv/model/lfp.py's programs (run_lfp.py): the load port answers from build/lp_ports.hex
// (word {sel, row}: an LF word in the low 37 bits, or a fixed word), the program of build/lp_job.hex runs, every
// store goes to build/lp_out.txt.
`timescale 1ns/1ps
`default_nettype none
module tb_lfp;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [63:0]  PORTS [0:32*256-1];
    reg [155:0] JOB [0:0];                   // {entry[6:0] (in 155:149, padded), in0, in1, in2, in3}
    reg start = 1'b0;
    wire busy, ld_en, st_we, flag;
    wire [4:0] ld_sel;
    wire [7:0] ld_row, st_row;
    wire [3:0] st_sel;
    wire [36:0] st_data;
    reg  [63:0] ld_w = 64'd0;
    always @(posedge clk) ld_w <= PORTS[{ld_sel, ld_row}];
    lsv_lfp dut (.clk(clk), .rst(1'b0), .start(start), .entry({1'b0, JOB[0][154:148]}), .busy(busy),
                 .in0(JOB[0][147:111]), .in1(JOB[0][110:74]), .in2(JOB[0][73:37]), .in3(JOB[0][36:0]),
                 .ld_en(ld_en), .ld_sel(ld_sel), .ld_row(ld_row), .ld_lf(ld_w[36:0]), .ld_fix(ld_w),
                 .st_we(st_we), .st_sel(st_sel), .st_row(st_row), .st_data(st_data), .flag(flag));
    integer fd, cyc, t0;
    initial cyc = 0;
    integer nbusy = 0;
    always @(posedge clk) begin
        cyc <= cyc + 1;
        if (busy) nbusy <= nbusy + 1;
        if (st_we) $fdisplay(fd, "st %0d %0d %h", st_sel, st_row, st_data);
    end
    initial begin
        $readmemh("build/lp_ports.hex", PORTS);
        $readmemh("build/lp_job.hex", JOB);
        fd = $fopen("build/lp_out.txt", "w");
        repeat (3) @(posedge clk);
        t0 = cyc;
        start <= 1'b1;
        @(posedge clk) start <= 1'b0;
        @(posedge clk);
        while (busy) @(posedge clk);
        $fdisplay(fd, "done %0d %0d", flag, nbusy);
        $fclose(fd);
        $finish;
    end
endmodule
`default_nettype wire
