// LF units against vectors from lsv/model/lfloat.py (lsv/tb/run_lf.py writes the vectors and compares).
// One operation per clock into every unit; each unit's result is written out after its latency.
`timescale 1ns/1ps
`default_nettype none
module tb_lf;
    parameter N = 4096;
    parameter PDW = 47;
    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg [73:0]        v_ab  [0:N-1];   // {am, ae, bm, be}
    reg [75:0]        v_nx  [0:N-1];   // {x[63:0], e[11:0]}
    reg [46:0]        v_tf  [0:N-1];   // {am, ae, F}
    reg [27+10+PDW+10-1:0] v_pr [0:N-1];   // {cm, ce, d, sb}
    initial begin
        $readmemh("build/lf_ab.hex", v_ab);
        $readmemh("build/lf_nx.hex", v_nx);
        $readmemh("build/lf_tf.hex", v_tf);
        $readmemh("build/lf_pr.hex", v_pr);
    end

    integer i = 0;
    wire [73:0] ab = v_ab[i < N ? i : 0];
    wire signed [26:0] am = ab[73:47];
    wire signed [9:0]  ae = ab[46:37];
    wire signed [26:0] bm = ab[36:10];
    wire signed [9:0]  be = ab[9:0];
    wire [75:0] nx = v_nx[i < N ? i : 0];
    wire [46:0] tf = v_tf[i < N ? i : 0];
    wire [27+10+PDW+10-1:0] pr = v_pr[i < N ? i : 0];

    wire signed [26:0] mul_m, add_m, div_m, sq_m, n_m;
    wire signed [9:0]  mul_e, add_e, div_e, sq_e, n_e;
    wire mul_o, add_o, div_z, sq_n, n_o;
    lf_mul  u_mul (.clk(clk), .am(am), .ae(ae), .bm(bm), .be(be), .mo(mul_m), .eo(mul_e), .ovf(mul_o));
    lf_add  u_add (.clk(clk), .am(am), .ae(ae), .bm(bm), .be(be), .mo(add_m), .eo(add_e), .ovf(add_o));
    lf_div #(.K(4)) u_div (.clk(clk), .am(am), .ae(ae), .bm(bm), .be(be), .mo(div_m), .eo(div_e), .dz(div_z));
    lf_sqrt #(.K(3)) u_sq (.clk(clk), .am(am), .ae(ae), .mo(sq_m), .eo(sq_e), .neg(sq_n));
    lf_norm #(.XW(64), .EW(12)) u_n (.clk(clk), .x(nx[75:12]), .e(nx[11:0]), .mo(n_m), .eo(n_e), .ovf(n_o));
    wire signed [27:0] tf_y;
    wire tf_s;
    lf_to_fix #(.W(28)) u_tf (.clk(clk), .am(tf[46:20]), .ae(tf[19:10]), .F(tf[9:0]), .y(tf_y), .sat(tf_s));
    wire signed [62:0] pr_y;
    wire pr_s;
    lf_prod #(.DW(PDW)) u_pr (.clk(clk), .cm(pr[27+10+PDW+10-1:10+PDW+10]), .ce(pr[10+PDW+10-1:PDW+10]),
                              .d(pr[PDW+10-1:10]), .sb(pr[9:0]), .y(pr_y), .sat(pr_s));
    wire lt;
    lf_lt u_lt (.am(am), .ae(ae), .bm(bm), .be(be), .lt(lt));

    integer f;
    localparam L_MUL = 6, L_ADD = 5, L_DIV = 12, L_SQ = 14, L_N = 3, L_TF = 2, L_PR = 5;
    initial begin
        f = $fopen("build/lf_out.txt", "w");
    end
    always @(posedge clk) begin
        if (i >= L_MUL && i - L_MUL < N) $fwrite(f, "mul %0d %h %h %0d\n", i - L_MUL, mul_m, mul_e, mul_o);
        if (i >= L_ADD && i - L_ADD < N) $fwrite(f, "add %0d %h %h %0d\n", i - L_ADD, add_m, add_e, add_o);
        if (i >= L_DIV && i - L_DIV < N) $fwrite(f, "div %0d %h %h %0d\n", i - L_DIV, div_m, div_e, div_z);
        if (i >= L_SQ && i - L_SQ < N)   $fwrite(f, "sqrt %0d %h %h %0d\n", i - L_SQ, sq_m, sq_e, sq_n);
        if (i >= L_N && i - L_N < N)     $fwrite(f, "norm %0d %h %h %0d\n", i - L_N, n_m, n_e, n_o);
        if (i >= L_TF && i - L_TF < N)   $fwrite(f, "tofix %0d %h %0d\n", i - L_TF, tf_y, tf_s);
        if (i >= L_PR && i - L_PR < N)   $fwrite(f, "prod %0d %h %0d\n", i - L_PR, pr_y, pr_s);
        if (i < N)                       $fwrite(f, "lt %0d %0d\n", i, lt);
        i <= i + 1;
        if (i == N + 20) begin
            $fclose(f);
            $finish;
        end
    end
endmodule
`default_nettype wire
