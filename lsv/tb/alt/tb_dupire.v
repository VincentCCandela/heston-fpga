// lsv_dupire against lsv/model/lsv_fixed.py dupire (lsv/tb/run_dupire.py).
`timescale 1ns/1ps
`default_nettype none
module tb_dupire;
    parameter NSL = 3 * 16 * 256;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [45:0]  SL  [0:NSL-1];        // {addr[13:0], data[31:0]}
    reg [221:0] GR  [0:255];
    reg [131:0] PR  [0:15];           // {k[3:0], n[10:0]... } runs: {k, n, a0, da, invdT} = 4 + 11 + 37*3 = 126 bits
    integer NR;
    initial begin
        $readmemh("build/du_sl.hex", SL);
        $readmemh("build/du_grid.hex", GR);
        $readmemh("build/du_runs.hex", PR);
    end
    integer t = 0, ri = 0;
    reg loading = 1'b1;
    wire [45:0] slw = SL[t < NSL ? t : 0];
    reg start = 1'b0;
    reg [131:0] run = 0;
    wire [7:0] ga;
    reg [221:0] gq = 0;
    always @(posedge clk) gq <= GR[ga];
    wire sg_we, busy;
    wire [7:0] sg_addr;
    wire [36:0] sg_data;
    lsv_dupire u (.clk(clk), .rst(1'b0), .sl_we(loading && t < NSL), .sl_addr(slw[45:32]), .sl_data(slw[31:0]),
                  .start(start), .k(run[125:122]), .n(run[121:111]), .a0(run[110:74]), .da(run[73:37]), .invdT(run[36:0]),
                  .rom_addr(ga), .rom(gq), .sg_we(sg_we), .sg_addr(sg_addr), .sg_data(sg_data), .busy(busy));
    integer f;
    initial f = $fopen("build/du_out.txt", "w");
    reg [1:0] st = 2'd0;
    always @(posedge clk) begin
        t <= t + 1;
        start <= 1'b0;
        if (loading && t == NSL + 2) begin loading <= 1'b0; end
        if (!loading) begin
            case (st)
                2'd0: begin run <= PR[ri]; st <= 2'd1; end
                2'd1: begin start <= 1'b1; st <= 2'd2; end
                2'd2: if (!busy && !start) begin
                    ri = ri + 1;
                    if (PR[ri] === 132'bx || ri == 16 || PR[ri] == 0) begin $fclose(f); $finish; end
                    st <= 2'd0;
                end
                default: ;
            endcase
        end
        if (sg_we) $fwrite(f, "%0d %0d %h\n", ri, sg_addr, sg_data);
    end
endmodule
`default_nettype wire
