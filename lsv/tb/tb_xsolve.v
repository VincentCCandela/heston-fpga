// lsv_xelim + lsv_xsub against lsv/model/lsv_fixed.py Datapath.factors / xsolve_T (lsv/tb/run_xsolve.py).
// Phase 1 streams r with the rows descending through the elimination and keeps f' and cq; phase 2 streams them
// with the rows ascending through the substitution.
`timescale 1ns/1ps
`default_nettype none
module tb_xsolve;
    parameter BWD = 0;              // the node system: the engine sends the row's own lam l, lam r as a, b
    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg [41:0]  R    [0:8191];
    reg [73:0]  ROWC [0:255];       // {lr, ll}
    reg [36:0]  COLS [0:31];        // s_j
    reg [45:0]  F    [0:8191];
    reg [27:0]  CQ   [0:8191];
    initial begin
        $readmemh("build/xs_r.hex", R);
        $readmemh("build/xs_row.hex", ROWC);
        $readmemh("build/xs_col.hex", COLS);
    end

    integer k = 0;
    reg phase = 1'b0;               // 0: elimination, 1: substitution
    wire [8:0] rk = k / 32;
    wire [4:0] jk = k % 32;
    wire running = (k < 256 * 32);
    // phase 1: rows 255 .. 0
    wire [7:0] i1 = 8'd255 - rk[7:0];
    wire [7:0] iu = i1 + 8'd1;
    wire [73:0] rc1 = ROWC[i1];
    wire [73:0] rcu = ROWC[iu];
    wire ev, es;
    wire signed [45:0] fo;
    wire [27:0] cqo;
    lsv_xelim u_e (.clk(clk), .bwd(BWD != 0), .in_valid(~phase & running), .in_top(i1 == 8'd255), .r(R[{i1, jk}]),
                   .lr(BWD ? rc1[36:0] : rc1[73:37]), .ll_up(BWD ? rc1[73:37] : rcu[36:0]), .s(COLS[jk]),
                   .out_valid(ev), .fo(fo), .cqo(cqo), .sat(es));
    integer ne = 0;
    always @(posedge clk) if (!phase && ev) begin
        F[{8'd255 - ne[12:5], ne[4:0]}]  <= fo;
        CQ[{8'd255 - ne[12:5], ne[4:0]}] <= cqo;
        ne = ne + 1;
    end
    // phase 2: rows 0 .. 255
    wire [7:0] i2 = rk[7:0];
    wire sv, ss;
    wire signed [41:0] z;
    lsv_xsub u_s (.clk(clk), .bwd(BWD != 0), .in_valid(phase & running), .in_bottom(i2 == 8'd0), .f(F[{i2, jk}]), .cq(CQ[{i2, jk}]),
                  .r(R[{i2, jk}]), .out_valid(sv), .z(z), .sat(ss));
    integer f, nz = 0, nsat = 0;
    initial f = $fopen("build/xs_out.txt", "w");
    always @(posedge clk) begin
        if (phase && sv) begin
            $fwrite(f, "z %0d %0d %h\n", nz / 32, nz % 32, z);
            nz = nz + 1;
        end
        if (ev & es) nsat = nsat + 1;
        if (sv & ss) nsat = nsat + 1;
        k <= k + 1;
        if (!phase && k == 256 * 32 + 60) begin
            phase <= 1'b1;
            k <= 0;
        end
        if (phase && k == 256 * 32 + 20) begin
            for (k = 0; k < 8192; k = k + 1) $fwrite(f, "f %0d %h %h\n", k, F[k], CQ[k]);
            $fwrite(f, "sat %0d\n", nsat);
            $fclose(f);
            $finish;
        end
    end
endmodule
`default_nettype wire
