// Testbench for pde_builder: runs phase V and then every segment in
// <dir>/bplan.txt, logging each table word the builder writes.
//
// bplan.txt:  "<s2> <kth> <kap> <rs>"  "<nseg>"  then per segment "<e> <mdt> <thm>"
// log line :  "<seg> <table> <addr> <hex word>"   table = X, E, N, K<level>
`timescale 1ns/1ps
`include "pde_defs.vh"
module tb_pde_builder;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg signed [`PDE_B_PW-1:0] p_s2 = 0, p_kth = 0, p_kap = 0, p_rs = 0, seg_mdt = 0, seg_thm = 0;
    reg [3:0] seg_e = 0;
    reg [`PDE_LNPROF-1:0] grid_sel = 0;
    integer v_grid;
    reg start_v = 1'b0, start_seg = 1'b0;
    wire busy, done, err;
    wire xt_we, et_we, n0_we;
    wire [`PDE_AW-1:0] xt_waddr;
    wire [3*`PDE_TW-1:0] xt_wdata;
    wire [`PDE_LNV-1:0] et_waddr, n0_waddr, kt_waddr;
    wire [5*`PDE_CW-1:0] et_wdata;
    wire [`PDE_KW-1:0] n0_wdata;
    wire [`PDE_LEVELS-1:0] kt_we;
    wire [3*`PDE_KW-1:0] kt_wdata;

    pde_builder dut (
        .clk(clk), .rst(rst),
        .p_s2(p_s2), .p_kth(p_kth), .p_kap(p_kap), .p_rs(p_rs), .grid_sel(grid_sel),
        .seg_e(seg_e), .seg_mdt(seg_mdt), .seg_thm(seg_thm),
        .start_v(start_v), .start_seg(start_seg), .busy(busy), .done(done), .err(err), .err_clear(1'b0),
        .xt_we(xt_we), .xt_waddr(xt_waddr), .xt_wdata(xt_wdata),
        .et_we(et_we), .et_waddr(et_waddr), .et_wdata(et_wdata),
        .n0_we(n0_we), .n0_waddr(n0_waddr), .n0_wdata(n0_wdata),
        .kt_we(kt_we), .kt_waddr(kt_waddr), .kt_wdata(kt_wdata));

    reg [1023:0] dir, fname;
    integer fd, fo, r, nseg, seg, i, a, b, c, d, cyc0;
    integer cycles = 0;
    always @(posedge clk) cycles = cycles + 1;

    always @(posedge clk) begin
        if (xt_we) $fdisplay(fo, "%0d X %0d %h", seg, xt_waddr, xt_wdata);
        if (et_we) $fdisplay(fo, "%0d E %0d %h", seg, et_waddr, et_wdata);
        if (n0_we) $fdisplay(fo, "%0d N %0d %h", seg, n0_waddr, n0_wdata);
        for (i = 0; i < `PDE_LEVELS; i = i + 1)
            if (kt_we[i]) $fdisplay(fo, "%0d K%0d %0d %h", seg, i, kt_waddr, kt_wdata);
    end

    task run(input integer which);
        begin
            @(negedge clk);
            if (which == 0) start_v = 1'b1; else start_seg = 1'b1;
            @(negedge clk);
            start_v = 1'b0; start_seg = 1'b0;
            while (!done) @(negedge clk);
        end
    endtask

    initial begin
        if (!$value$plusargs("dir=%s", dir)) dir = "build/tv_builder";
        if ($value$plusargs("grid=%d", v_grid)) grid_sel = v_grid;
        $sformat(fname, "%0s/bplan.txt", dir);
        fd = $fopen(fname, "r");
        if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
        $sformat(fname, "%0s/blog.txt", dir);
        fo = $fopen(fname, "w");
        seg = -1;
        r = $fscanf(fd, "%d %d %d %d", a, b, c, d);
        p_s2 = a; p_kth = b; p_kap = c; p_rs = d;
        r = $fscanf(fd, "%d", nseg);
        repeat (4) @(negedge clk);
        rst = 1'b0;

        cyc0 = cycles;
        run(0);
        $display("phase V: %0d clocks", cycles - cyc0);
        // dump the per-solve row store {a2, c2, rsvm, rsvp}
        $sformat(fname, "%0s/vop.hex", dir);
        $writememh(fname, dut.u_vop.mem);

        for (seg = 0; seg < nseg; seg = seg + 1) begin
            r = $fscanf(fd, "%d %d %d", a, b, c);
            seg_e = a[3:0]; seg_mdt = b; seg_thm = c;
            cyc0 = cycles;
            run(1);
            $display("segment %0d: %0d clocks", seg, cycles - cyc0);
        end
        repeat (4) @(negedge clk);
        $display("builder err flag %0d", err);
        $fclose(fo);
        $display("TB_DONE");
        $finish;
    end

    initial begin
        #400000000;
        $display("FATAL: timeout");
        $finish;
    end
endmodule
