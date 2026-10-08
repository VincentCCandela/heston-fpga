// Unit test for div3_pipe: vectors from build/tv_div/vec.hex, results to out.txt
`timescale 1ns/1ps
module tb_div3;
    localparam NW = 48, DW = 46, QW = 32, SH = 28, N = 4000;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [3*NW+DW-1:0] vec [0:N-1];
    reg in_valid = 1'b0;
    reg [15:0] in_tag = 16'd0;
    reg [NW-1:0] n1 = 0, n2 = 0, n3 = 0;
    reg [DW-1:0] d = 0;
    wire out_valid, ovf;
    wire [15:0] out_tag;
    wire [QW-1:0] q1, q2, q3;
    div3_pipe #(.NW(NW), .DW(DW), .QW(QW), .SH(SH), .TGW(16)) dut (
        .clk(clk), .in_valid(in_valid), .in_tag(in_tag), .n1(n1), .n2(n2), .n3(n3), .d(d),
        .out_valid(out_valid), .out_tag(out_tag), .q1(q1), .q2(q2), .q3(q3), .ovf(ovf));
    integer i, fd, lat, t_in;
    integer cyc = 0;
    always @(posedge clk) cyc = cyc + 1;
    always @(posedge clk) if (out_valid) begin
        $fdisplay(fd, "%0d %h %h %h %b", out_tag, q1, q2, q3, ovf);
        if (out_tag == 0) $display("latency %0d clocks", cyc - t_in);
    end
    initial begin
        $readmemh("build/tv_div/vec.hex", vec);
        fd = $fopen("build/tv_div/out.txt", "w");
        repeat (3) @(negedge clk);
        for (i = 0; i < N; i = i + 1) begin
            {n1, n2, n3, d} = vec[i];
            in_valid = 1'b1; in_tag = i[15:0];
            if (i == 0) t_in = cyc + 1;
            @(negedge clk);
            if (i % 7 == 3) begin in_valid = 1'b0; @(negedge clk); end   // bubbles
        end
        in_valid = 1'b0;
        repeat (50) @(negedge clk);
        $fclose(fd);
        $display("TB_DONE");
        $finish;
    end
endmodule
