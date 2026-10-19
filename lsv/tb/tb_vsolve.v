// lsv_vsolve against lsv/model/lsv_fixed.py Datapath.vsolve_T (lsv/tb/run_vsolve.py): the tables go in through
// the write port, then the field streams row after row.
`timescale 1ns/1ps
`default_nettype none
module tb_vsolve;
    parameter BWD = 0;               // the node system (the backward march's tables and datapath)
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [41:0] R   [0:8191];
    reg [88:0] TBL [0:223];          // {tsel[2:0], tj[4:0], data[80:0]}, 7 * 32 words
    initial begin
        $readmemh("build/vs_r.hex", R);
        $readmemh("build/vs_tbl.hex", TBL);
    end
    integer k = 0;
    reg loading = 1'b1;
    wire [88:0] tw_ = TBL[k < 224 ? k : 0];
    wire running = ~loading && (k < 8192);
    wire ov, sat;
    wire [4:0] oj;
    wire signed [41:0] y;
    lsv_vsolve u (.clk(clk), .bwd(BWD != 0), .tw(loading && k < 224), .tsel(tw_[88:86]), .tj(tw_[85:81]), .tdata(tw_[80:0]),
                  .in_valid(running), .in_j(k[4:0]), .r(running ? R[k] : 42'd0),
                  .out_valid(ov), .out_j(oj), .y(y), .sat(sat));
    integer f, n = 0;
    initial f = $fopen("build/vs_out.txt", "w");
    always @(posedge clk) begin
        if (ov) begin
            $fwrite(f, "%0d %h\n", n, y);
            n = n + 1;
        end
        k <= k + 1;
        if (loading && k == 230) begin
            loading <= 1'b0;
            k <= 0;
        end
        if (!loading && k == 8192 + 80) begin
            $fclose(f);
            $finish;
        end
    end
endmodule
`default_nettype wire
