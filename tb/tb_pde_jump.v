// Testbench for pde_jump (the Bates jump unit) on its own.
//
// The Python harness (tb/run_pde_jump.py) writes, under +dir=<path>:
//     plan.txt     "<grid> <mu> <idl> <dl> <jsh>"  kernel words
//                  "<nsweep>"
//                  per sweep "<add> <lmd> <e>"
//     u<k>.hex     the field array A for sweep k
// The bench builds the kernel, logging every coefficient it writes
// (coef.txt: "i m value"), then runs the sweeps and dumps array B after each
// (b<k>.hex).  Cycle counts of the build and of every sweep are printed.
`timescale 1ns/1ps
`include "pde_defs.vh"
module tb_pde_jump;
    parameter LNL = 5;
    localparam AW = `PDE_AW;
    localparam DW = `PDE_DW;
    localparam CW = `PDE_CW;

    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg rst = 1'b1;
    reg [`PDE_LNPROF-1:0] grid_sel = 0;
    reg signed [CW-1:0] j_mu = 0, j_idl = 0, j_dl = 0, lmd = 0;
    reg [3:0] j_sh = 0, e = 0;
    reg build_start = 1'b0, sweep_start = 1'b0, sweep_add = 1'b0;
    wire done, busy, err, ovf;

    wire [AW-1:0]        a_raddr, b_raddr, b_waddr;
    wire signed [DW-1:0] a_q, b_q, b_wdata;
    wire                 b_we;
    ram_sdp #(.DW(DW), .AW(AW)) u_a (
        .clk(clk), .we(1'b0), .waddr({AW{1'b0}}), .wdata({DW{1'b0}}), .raddr(a_raddr), .rdata(a_q));
    ram_sdp #(.DW(DW), .AW(AW)) u_b (
        .clk(clk), .we(b_we), .waddr(b_waddr), .wdata(b_wdata), .raddr(b_raddr), .rdata(b_q));

    pde_jump #(.LNL(LNL)) dut (
        .clk(clk), .rst(rst), .grid_sel(grid_sel),
        .j_mu(j_mu), .j_idl(j_idl), .j_dl(j_dl), .j_sh(j_sh),
        .build_start(build_start), .sweep_start(sweep_start), .sweep_add(sweep_add), .lmd(lmd), .e(e),
        .done(done), .busy(busy), .err(err), .err_clear(1'b0), .ovf(ovf),
        .a_raddr(a_raddr), .a_rdata(a_q),
        .b_raddr(b_raddr), .b_rdata(b_q), .b_we(b_we), .b_waddr(b_waddr), .b_wdata(b_wdata));

    reg [1023:0] dir, fname;
    integer fd, cfd, r, k, nsweep, v_grid, v_mu, v_idl, v_dl, v_sh, v_add, v_lmd, v_e, cyc0;
    integer cycles = 0;
    always @(posedge clk) cycles = cycles + 1;

    reg ovf_seen = 1'b0;
    always @(posedge clk) if (ovf) ovf_seen = 1'b1;

    reg logging = 1'b0;
    always @(posedge clk) if (logging && dut.c_we) $fdisplay(cfd, "%0d %0d %0d", dut.c_i, dut.c_m, dut.c_r);

    task wait_done;
        begin
            @(negedge clk);
            build_start = 1'b0; sweep_start = 1'b0;
            while (!done) @(negedge clk);
        end
    endtask

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_jump";
        repeat (4) @(negedge clk);
        rst = 1'b0;
        $sformat(fname, "%0s/plan.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        r = $fscanf(fd, "%d %d %d %d %d", v_grid, v_mu, v_idl, v_dl, v_sh);
        grid_sel = v_grid; j_mu = v_mu; j_idl = v_idl; j_dl = v_dl; j_sh = v_sh;

        $sformat(fname, "%0s/coef.txt", dir);
        cfd = $fopen(fname, "w");
        logging = 1'b1;
        @(negedge clk);
        cyc0 = cycles;
        build_start = 1'b1;
        wait_done;
        $display("kernel build: %0d clock cycles, err %0d", cycles - cyc0, err);
        logging = 1'b0;
        $fclose(cfd);

        r = $fscanf(fd, "%d", nsweep);
        for (k = 0; k < nsweep; k = k + 1) begin
            r = $fscanf(fd, "%d %d %d", v_add, v_lmd, v_e);
            $sformat(fname, "%0s/u%0d.hex", dir, k); $readmemh(fname, u_a.mem);
            ovf_seen = 1'b0;
            @(negedge clk);
            sweep_add = v_add; lmd = v_lmd; e = v_e;
            cyc0 = cycles;
            sweep_start = 1'b1;
            wait_done;
            cyc0 = cycles - cyc0;
            @(negedge clk);
            $display("sweep %0d: add %0d, %0d clock cycles, ovf %0d", k, v_add, cyc0, ovf_seen);
            $sformat(fname, "%0s/b%0d.hex", dir, k); $writememh(fname, u_b.mem);
        end
        $display("TB_DONE");
        $finish;
    end

    initial begin
        #2000000000;
        $display("FATAL: timeout");
        $finish;
    end
endmodule
