`timescale 1ns / 1ps
// Live quotes over JTAG: no ARM, no UART, no board pins.
// Same setup as pricer_top.v: internal oscillator clock + a VIO the laptop
// talks to through Vivado. Create the VIO with create_quote_vio_ip.tcl.
// The laptop finds the probes by these wire names, so keep them as they are.
module quote_vio_top ();

    // ---- Clock: internal oscillator (~65 MHz), same as the pricer ----
    wire cfgmclk, clk;
    STARTUPE2 #(.PROG_USR("FALSE"), .SIM_CCLK_FREQ(0.0)) startup_i (
        .CFGCLK(), .CFGMCLK(cfgmclk), .EOS(), .PREQ(),
        .CLK(1'b0), .GSR(1'b0), .GTS(1'b0), .KEYCLEARB(1'b1), .PACK(1'b0),
        .USRCCLKO(1'b0), .USRCCLKTS(1'b1), .USRDONEO(1'b1), .USRDONETS(1'b1)
    );
    BUFG clk_buf (.I(cfgmclk), .O(clk));

    // ---- From the laptop ----
    wire signed [31:0] qctl_s, qctl_s_ref, qctl_c_ref;   // Q16.16
    wire signed [31:0] qctl_delta, qctl_gamma;           // Q8.24
    wire        [15:0] qctl_tag;

    // ---- To the laptop ----
    wire signed [31:0] qst_c_now;
    wire        [15:0] qst_tag;
    wire        [31:0] qst_id = 32'h5155_4F54;           // "QUOT"

    quote_core core_i (
        .clk(clk), .S(qctl_s), .S_ref(qctl_s_ref), .C_ref(qctl_c_ref),
        .delta(qctl_delta), .gamma(qctl_gamma), .tag_in(qctl_tag),
        .C_now(qst_c_now), .tag_out(qst_tag)
    );

    vio_quote vio_i (
        .clk        (clk),
        .probe_in0  (qst_c_now),    // 32
        .probe_in1  (qst_tag),      // 16
        .probe_in2  (qst_id),       // 32
        .probe_out0 (qctl_s),       // 32
        .probe_out1 (qctl_s_ref),   // 32
        .probe_out2 (qctl_c_ref),   // 32
        .probe_out3 (qctl_delta),   // 32
        .probe_out4 (qctl_gamma),   // 32
        .probe_out5 (qctl_tag)      // 16
    );
endmodule
