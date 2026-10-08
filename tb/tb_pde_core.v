// Testbench for pde_core with tables supplied from files.
//
// The Python harness (tb/run_pde_core.py) writes, under +dir=<path>:
//     plan.txt                      "<nseg> <grid> <jump> <mu> <idl> <dl> <jsh>"
//                                   then per segment "<nsteps> <hv> <e> <lmd>"
//     seg<k>_xt.hex / _et.hex / _n0.hex / _k<l>.hex   coefficient images
// The bench loads the payoff, builds the jump kernel if <jump> is set, runs
// every segment, and dumps array A after each segment (seg<k>_a.hex).  With
// +trace it also dumps the arrays after every pass (and jump sweep) of the
// very first step, so a mismatch can be pinned to a kernel.
//
// JUMP_LNL = 0 is the core without the jump unit (the Heston-only build).
`timescale 1ns/1ps
`include "pde_defs.vh"
module tb_pde_core;
    parameter JUMP_LNL = 0;
    reg clk = 1'b0;
    always #5 clk = ~clk;

    reg rst = 1'b1;
    reg init_start = 1'b0, step_start = 1'b0, step_hv = 1'b0, step_jump = 1'b0, jbuild_start = 1'b0;
    reg [3:0] e = 4'd0;
    reg [`PDE_LNPROF-1:0] grid_sel = 0;
    reg signed [`PDE_CW-1:0] j_mu = 0, j_idl = 0, j_dl = 0, j_lmd = 0;
    reg [3:0] j_sh = 4'd0;
    wire done, busy, ovf_sticky, j_err;
    wire signed [`PDE_DW-1:0] ext_rdata;

    pde_core #(.JUMP_LNL(JUMP_LNL)) dut (
        .clk(clk), .rst(rst), .grid_sel(grid_sel),
        .init_start(init_start), .step_start(step_start), .step_hv(step_hv), .step_jump(step_jump), .e(e),
        .done(done), .busy(busy), .ovf_sticky(ovf_sticky), .ovf_clear(1'b0),
        .jbuild_start(jbuild_start), .j_mu(j_mu), .j_idl(j_idl), .j_dl(j_dl), .j_sh(j_sh), .j_lmd(j_lmd),
        .j_err(j_err),
        .xt_we(1'b0), .xt_waddr({`PDE_AW{1'b0}}), .xt_wdata({(3*`PDE_TW){1'b0}}),
        .et_we(1'b0), .et_waddr({`PDE_LNV{1'b0}}), .et_wdata({(5*`PDE_CW){1'b0}}),
        .n0_we(1'b0), .n0_waddr({`PDE_LNV{1'b0}}), .n0_wdata({`PDE_KW{1'b0}}),
        .kt_we({`PDE_LEVELS{1'b0}}), .kt_waddr({`PDE_LNV{1'b0}}), .kt_wdata({(3*`PDE_KW){1'b0}}),
        .ext_raddr({`PDE_AW{1'b0}}), .ext_rdata(ext_rdata));

    reg [1023:0] dir;
    reg [1023:0] fname;
    integer seg, nseg, nsteps, hv, ee, st, fd, r, trace, cyc0, cyc_step;
    integer v_grid, v_jump, v_mu, v_idl, v_dl, v_sh, v_lmd;
    integer cycles = 0;
    always @(posedge clk) cycles = cycles + 1;

    // per-level coefficient load (generate, because of the hierarchical path)
    event load_tables;
    genvar gk;
    generate
        for (gk = 0; gk < `PDE_LEVELS; gk = gk + 1) begin : ld
            reg [1023:0] fn;
            always @(load_tables) begin
                $sformat(fn, "%0s/seg%0d_k%0d.hex", dir, seg, gk);
                $readmemh(fn, dut.u_pcr.lev[gk].u_lvl.u_kt.mem);
            end
        end
    endgenerate

    task pulse_and_wait(input integer which);
        begin
            @(negedge clk);
            if (which == 0) init_start = 1'b1; else if (which == 2) jbuild_start = 1'b1; else step_start = 1'b1;
            @(negedge clk);
            init_start = 1'b0; step_start = 1'b0; jbuild_start = 1'b0;
            while (!done) @(negedge clk);
        end
    endtask

    // pass-level dumps for the first step
    reg tracing = 1'b0;
    always @(negedge clk) if (tracing) begin
        if (dut.state == 4'd2 && dut.pass_start && dut.jon_r) begin   // jump sweep 0 just finished
            $sformat(fname, "%0s/trace_J0_b.hex", dir); $writememh(fname, dut.u_ram_b.mem);
        end
        if (dut.state == 4'd6 && dut.pass_start && dut.jon_r) begin   // jump sweep 1 just finished
            $sformat(fname, "%0s/trace_J1_b.hex", dir); $writememh(fname, dut.u_ram_b.mem);
        end
        if (dut.state == 4'd4 && dut.pass_start) begin       // pass A just finished
            $sformat(fname, "%0s/trace_A_b.hex", dir); $writememh(fname, dut.u_ram_b.mem);
            $sformat(fname, "%0s/trace_A_c.hex", dir); $writememh(fname, dut.u_ram_c.mem);
        end
        if (dut.state == 4'd8 && dut.pass_start) begin       // pass C just finished
            $sformat(fname, "%0s/trace_C_c.hex", dir); $writememh(fname, dut.u_ram_c.mem);
        end
        if (dut.state == 4'd6 && dut.pass_start) begin       // pass B finished (HV step)
            $sformat(fname, "%0s/trace_B_a.hex", dir); $writememh(fname, dut.u_ram_a.mem);
            $sformat(fname, "%0s/trace_B_c.hex", dir); $writememh(fname, dut.u_ram_c.mem);
        end
    end

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv";
        trace = $test$plusargs("trace");
        repeat (4) @(negedge clk);
        rst = 1'b0;

        $sformat(fname, "%0s/plan.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        r = $fscanf(fd, "%d %d %d %d %d %d %d", nseg, v_grid, v_jump, v_mu, v_idl, v_dl, v_sh);
        grid_sel = v_grid; j_mu = v_mu; j_idl = v_idl; j_dl = v_dl; j_sh = v_sh;

        pulse_and_wait(0);                                   // payoff -> A
        $sformat(fname, "%0s/init_a.hex", dir); $writememh(fname, dut.u_ram_a.mem);
        if (v_jump != 0) begin
            cyc0 = cycles;
            pulse_and_wait(2);                               // jump kernel
            $display("jump kernel: %0d clock cycles, err %0d", cycles - cyc0, j_err);
        end

        for (seg = 0; seg < nseg; seg = seg + 1) begin
            r = $fscanf(fd, "%d %d %d %d", nsteps, hv, ee, v_lmd);
            $sformat(fname, "%0s/seg%0d_xt.hex", dir, seg); $readmemh(fname, dut.u_xtab.mem);
            $sformat(fname, "%0s/seg%0d_et.hex", dir, seg); $readmemh(fname, dut.u_stencil.u_et.mem);
            $sformat(fname, "%0s/seg%0d_n0.hex", dir, seg); $readmemh(fname, dut.u_pcr.u_n0.mem);
            -> load_tables;
            #1;
            e = ee[3:0];
            step_hv = hv[0];
            j_lmd = v_lmd;
            step_jump = (v_jump != 0) && (v_lmd != 0);
            for (st = 0; st < nsteps; st = st + 1) begin
                tracing = (trace != 0) && (seg == 0) && (st == 0);
                cyc0 = cycles;
                pulse_and_wait(1);
                cyc_step = cycles - cyc0;
                if (tracing && !hv) begin
                    $sformat(fname, "%0s/trace_B_a.hex", dir); $writememh(fname, dut.u_ram_a.mem);
                    $sformat(fname, "%0s/trace_B_c.hex", dir); $writememh(fname, dut.u_ram_c.mem);
                end
                if (tracing && hv) begin
                    $sformat(fname, "%0s/trace_D_a.hex", dir); $writememh(fname, dut.u_ram_a.mem);
                end
                tracing = 1'b0;
            end
            $sformat(fname, "%0s/seg%0d_a.hex", dir, seg); $writememh(fname, dut.u_ram_a.mem);
            $display("segment %0d: %0d steps (hv=%0d, e=%0d, jump=%0d), %0d clock cycles per step", seg, nsteps, hv, ee, step_jump, cyc_step);
        end
        $display("total cycles %0d, overflow flag %0d", cycles, ovf_sticky);
        $display("TB_DONE");
        $finish;
    end

    // report the first source of an overflow flag
    reg seen_ovf = 1'b0;
    always @(posedge clk) if (!seen_ovf && dut.ovf_any) begin
        seen_ovf = 1'b1;
        $display("ovf at cycle %0d state %0d: st=%b e0=%b fw=%b bw=%b pcr=%b (lv %b) y=%b d0=%b jump=%b", cycles, dut.state,
                 dut.st_ovf & dut.st_valid, dut.e0_ovf_r, dut.fw_ovf & dut.fw_valid,
                 dut.bw_ovf & dut.bw_valid, dut.pc_ovf, dut.u_pcr.lv_o, dut.y_ovf_r, dut.d0_ovf_r, dut.j_ovf);
    end

    initial begin
        #2000000000;
        $display("FATAL: timeout");
        $finish;
    end
endmodule
