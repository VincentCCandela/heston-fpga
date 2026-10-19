// lsv_stencil against lsv/model/lsv_fixed.py Datapath.explicit_T (lsv/tb/run_stencil.py writes the inputs and
// compares).  The field streams in as the engine sends it: rows 255 down to 0, then the flush row; 32 lines a row.
`timescale 1ns/1ps
`default_nettype none
module tb_stencil;
    parameter E = 10;
    parameter BWD = 0;                // the backward operator: the row coefficients of the row above (the node's)
    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg [41:0]  A    [0:8191];      // the field, address i * 32 + j
    reg [147:0] ROWC [0:255];       // {lr, ll, gpl, gml}
    reg [144:0] COLT [0:31];        // {vdt, Ec, Ea, Kp, Km}
    initial begin
        $readmemh("build/st_a.hex", A);
        $readmemh("build/st_row.hex", ROWC);
        $readmemh("build/st_col.hex", COLT);
    end

    // stream position: k = 0 .. 257*32-1; row = 255 - k/32 (row -1 is the flush row)
    integer k = 0;
    wire [8:0] rk = k / 32;
    wire [4:0] jk = k % 32;
    wire signed [9:0] row = 10'sd255 - $signed({1'b0, rk});
    wire flush = (row < 0);
    wire top = (row == 255);
    wire running = (k < 257 * 32);
    wire [7:0] ri = flush ? 8'd0 : row[7:0];
    wire [41:0] a_in = (flush || !running) ? 42'd0 : A[{ri, jk}];
    wire [7:0] rci = BWD ? (flush ? 8'd0 : ri + 8'd1) : ri;   // (the engine: row 255 + 1 wraps to 0 in the flush row)
    wire [147:0] rc = ROWC[rci];
    wire [144:0] ct = COLT[jk];

    wire ov, sat;
    wire [4:0] oj;
    wire signed [41:0] o;
    lsv_stencil u (.clk(clk), .bwd(BWD != 0), .in_valid(running), .in_j(jk), .in_top(top & running), .in_flush(flush & running),
                   .a(a_in), .lr(rc[147:111]), .ll(rc[110:74]), .gpl(rc[73:37]), .gml(rc[36:0]),
                   .vdt(ct[144:108]), .Ec(ct[107:81]), .Ea(ct[80:54]), .Kp(ct[53:27]), .Km(ct[26:0]), .e(E[4:0]),
                   .out_valid(ov), .out_j(oj), .out(o), .sat(sat));

    integer f, nout = 0, nsat = 0;
    initial f = $fopen("build/st_out.txt", "w");
    always @(posedge clk) begin
        if (ov) begin
            // outputs come in the order of the rows 255 .. 0
            $fwrite(f, "%0d %0d %h\n", 255 - nout / 32, oj, o);
            nout = nout + 1;
            if (sat) nsat = nsat + 1;
        end
        k <= k + 1;
        if (k == 257 * 32 + 40) begin
            $fwrite(f, "sat %0d\n", nsat);
            $fclose(f);
            $finish;
        end
    end
endmodule
`default_nettype wire
