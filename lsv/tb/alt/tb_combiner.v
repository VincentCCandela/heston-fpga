// lsv_combiner against lsv/model/lsv_fixed.py Leverage.combine (lsv/tb/run_combiner.py).
`timescale 1ns/1ps
`default_nettype none
module tb_combiner;
    parameter LEV = 1;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [46:0]  S0 [0:255];
    reg [53:0]  S1 [0:255];
    reg [36:0]  SG [0:255];
    reg [36:0]  EB [0:255];
    reg [221:0] GR [0:255];          // {r, l, gp, gm, x/2, de}
    reg [36:0]  F  [0:0];
    reg [55:0]  T0 [0:0];
    reg [63:0]  T1 [0:0];
    initial begin
        $readmemh("build/cb_s0.hex", S0); $readmemh("build/cb_s1.hex", S1); $readmemh("build/cb_sg.hex", SG);
        $readmemh("build/cb_eb.hex", EB); $readmemh("build/cb_grid.hex", GR); $readmemh("build/cb_f.hex", F);
        $readmemh("build/cb_t0.hex", T0); $readmemh("build/cb_t1.hex", T1);
    end
    wire [7:0] ra, sa, ea, ga;
    reg [46:0] s0q = 0; reg [53:0] s1q = 0; reg [36:0] sgq = 0, ebq = 0; reg [147:0] gq = 0;
    wire [221:0] grow = GR[ga];
    always @(posedge clk) begin
        s0q <= S0[ra]; s1q <= S1[ra]; sgq <= SG[sa]; ebq <= EB[ea]; gq <= grow[221:74];
    end
    reg start = 1'b0;
    wire e_we, co_we, busy, lev_flag;
    wire [7:0] e_addr, co_addr;
    wire [36:0] e_data;
    wire [147:0] co_data;
    lsv_combiner u (.clk(clk), .rst(1'b0), .start(start), .lev_on(LEV[0]), .f(F[0]), .tot_s0(T0[0]), .tot_s1(T1[0]),
                    .rs_addr(ra), .rs_s0(s0q), .rs_s1(s1q), .sg_addr(sa), .sg(sgq), .eb_addr(ea), .eb(ebq),
                    .e_we(e_we), .e_addr(e_addr), .e_data(e_data), .rom_addr(ga), .rom(gq),
                    .co_we(co_we), .co_addr(co_addr), .co_data(co_data), .busy(busy), .lev_flag(lev_flag));
    integer f, t = 0;
    initial f = $fopen("build/cb_out.txt", "w");
    always @(posedge clk) begin
        t <= t + 1;
        start <= (t == 5);
        if (e_we) $fwrite(f, "e %0d %h\n", e_addr, e_data);
        if (co_we) $fwrite(f, "c %0d %h\n", co_addr, co_data);
        if (t > 20 && !busy && !start && t > 400) begin
            $fwrite(f, "flag %0d\n", lev_flag);
            $fclose(f);
            $finish;
        end
    end
endmodule
`default_nettype wire
