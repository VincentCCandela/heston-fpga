// lsv_rowsum and lsv_pricer against the model (run_rowprice.py): a mass array streams through the row sums,
// then the pricer prices the quotes of build/rp_q.hex from them.
`timescale 1ns/1ps
`default_nettype none
module tb_rowprice;
    parameter PROF = 0;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [41:0]  MS [0:8191];
    reg [117:0] QS [0:511];
    reg [31:0]  NQ [0:0];
    reg in_valid = 1'b0, clear = 1'b0;
    reg [7:0] in_i = 0;
    reg [4:0] in_j = 0;
    reg signed [41:0] in_m = 0;
    wire rs_we;
    wire [7:0] rs_waddr;
    wire [100:0] rs_wdata;
    wire signed [55:0] tot_s0;
    wire signed [63:0] tot_s1;
    wire rsat;
    lsv_rowsum u_rs (.clk(clk), .clear(clear), .in_valid(in_valid), .in_i(in_i), .in_j(in_j), .m(in_m),
                     .rs_we(rs_we), .rs_addr(rs_waddr), .rs_data(rs_wdata), .tot_s0(tot_s0), .tot_s1(tot_s1),
                     .sat(rsat));
    wire [7:0] rs_raddr, rom_addr;
    wire [100:0] rs_q;
    ram_sdp #(.DW(101), .AW(8)) u_ram (.clk(clk), .we(rs_we), .waddr(rs_waddr), .wdata(rs_wdata), .raddr(rs_raddr),
                                       .rdata(rs_q));
    wire [258:0] rom_q;
    wire [221:0] rom = rom_q[221:0];
    lsv_grid_rom u_rom (.clk(clk), .addr({PROF[0], rom_addr}), .q(rom_q));
    wire [9:0] q_addr, res_addr;
    reg  [117:0] q_data = 0;
    always @(posedge clk) q_data <= QS[q_addr];
    wire res_we, pbusy, psat;
    wire [31:0] res_data;
    reg start = 1'b0;
    lsv_pricer u_pr (.clk(clk), .rst(1'b0), .start(start), .qs(10'd0), .qn(NQ[0][9:0]), .tot_s0(tot_s0),
                     .rs_addr(rs_raddr), .rs(rs_q), .rom_addr(rom_addr), .rom(rom), .q_addr(q_addr), .q_data(q_data),
                     .res_we(res_we), .res_addr(res_addr), .res_data(res_data), .busy(pbusy), .sat(psat));
    integer fd, k, t0;
    integer cyc = 0;
    always @(posedge clk) cyc <= cyc + 1;
    always @(posedge clk) begin
        if (rs_we) $fdisplay(fd, "rs %0d %h", rs_waddr, rs_wdata);
        if (res_we) $fdisplay(fd, "q %0d %h", res_addr, res_data);
    end
    initial begin
        $readmemh("build/rp_m.hex", MS);
        $readmemh("build/rp_q.hex", QS);
        $readmemh("build/rp_n.hex", NQ);
        fd = $fopen("build/rp_out.txt", "w");
        @(posedge clk) clear <= 1'b1;
        @(posedge clk) clear <= 1'b0;
        for (k = 0; k < 8192; k = k + 1) begin
            in_valid <= 1'b1; in_i <= k[12:5]; in_j <= k[4:0]; in_m <= MS[k];
            @(posedge clk);
        end
        in_valid <= 1'b0;
        repeat (12) @(posedge clk);
        $fdisplay(fd, "tot %h %h %0d", tot_s0, tot_s1, rsat);
        t0 = cyc;
        start <= 1'b1;
        @(posedge clk) start <= 1'b0;
        @(posedge clk);
        while (pbusy) @(posedge clk);
        repeat (3) @(posedge clk);
        $fdisplay(fd, "psat %0d %0d", psat, cyc - t0);
        $fclose(fd);
        $finish;
    end
endmodule
`default_nettype wire
