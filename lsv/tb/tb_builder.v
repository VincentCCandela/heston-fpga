// lsv_builder against lsv/model/lsv_builder.py (run_builder.py writes the inputs and compares the outputs):
// phase V once, then every segment of build/bd_seg.hex; every table write goes to build/bd_out.txt.
`timescale 1ns/1ps
`default_nettype none
module tb_builder;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg [26:0] PAR [0:3];                    // xi^2, kappa theta, kappa, rho xi
    reg [63:0] SEG [0:255];                  // {bwd[63], e[58:54], mdt[53:27], thm[26:0]}
    reg [31:0] NSEG [0:0];
    reg start_v = 1'b0, start_seg = 1'b0;
    reg [4:0] seg_e = 0;
    reg signed [26:0] seg_mdt = 0, seg_thm = 0;
    reg seg_bwd = 1'b0;
    wire busy, done, err, ct_we, st_we, vt_we;
    wire [4:0] vrom_addr, ct_addr, st_addr, vt_j;
    wire [242:0] vrom;
    wire [144:0] ct_data;
    wire [36:0] st_data;
    wire [2:0] vt_sel;
    wire [80:0] vt_data;
    lsv_vgrid_rom u_rom (.clk(clk), .addr(vrom_addr), .q(vrom));
    lsv_builder dut (
        .clk(clk), .rst(1'b0), .p_s2(PAR[0]), .p_kth(PAR[1]), .p_kap(PAR[2]), .p_rx(PAR[3]),
        .seg_e(seg_e), .seg_mdt(seg_mdt), .seg_thm(seg_thm), .seg_bwd(seg_bwd), .start_v(start_v),
        .start_seg(start_seg),
        .busy(busy), .done(done), .err(err), .err_clear(1'b0), .vrom_addr(vrom_addr), .vrom(vrom),
        .ct_we(ct_we), .ct_addr(ct_addr), .ct_data(ct_data), .st_we(st_we), .st_addr(st_addr), .st_data(st_data),
        .vt_we(vt_we), .vt_sel(vt_sel), .vt_j(vt_j), .vt_data(vt_data));
    integer fd, s, cyc, t0;
    initial cyc = 0;
    always @(posedge clk) begin
        cyc <= cyc + 1;
        if (cyc == 2000000) begin
            $display("tb_builder: timeout (state %0d)", dut.state);
            $fdisplay(fd, "timeout");
            $fclose(fd);
            $finish;
        end
    end
    always @(posedge clk) begin
        if (ct_we) $fdisplay(fd, "ct %0d %0d %h", s, ct_addr, ct_data);
        if (st_we) $fdisplay(fd, "st %0d %0d %h", s, st_addr, st_data);
        if (vt_we) $fdisplay(fd, "vt %0d %0d %0d %h", s, vt_sel, vt_j, vt_data);
    end
    initial begin
        $readmemh("build/bd_par.hex", PAR);
        $readmemh("build/bd_seg.hex", SEG);
        $readmemh("build/bd_n.hex", NSEG);
        fd = $fopen("build/bd_out.txt", "w");
        s = -1;
        repeat (3) @(posedge clk);
        t0 = cyc;
        start_v <= 1'b1;
        @(posedge clk) start_v <= 1'b0;
        @(posedge clk);
        while (!done) @(posedge clk);
        $fdisplay(fd, "err -1 %0d %0d", err, cyc - t0);
        for (s = 0; s < NSEG[0]; s = s + 1) begin
            seg_e   <= SEG[s][58:54];
            seg_mdt <= SEG[s][53:27];
            seg_thm <= SEG[s][26:0];
            seg_bwd <= SEG[s][63];
            @(posedge clk);
            t0 = cyc;
            start_seg <= 1'b1;
            @(posedge clk) start_seg <= 1'b0;
            @(posedge clk);
            while (!done) @(posedge clk);
            @(posedge clk);
            $fdisplay(fd, "err %0d %0d %0d", s, err, cyc - t0);
        end
        $fclose(fd);
        $finish;
    end
endmodule
`default_nettype wire
