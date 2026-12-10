`timescale 1ns / 1ps
// Top level: Monte Carlo option pricer on the Zynq-7020.
//   internal oscillator -> clock (~65 MHz nominal; the laptop measures the real rate)
//   ring-oscillator TRNG -> seeds every random number generator
//   mc_core              -> NUM_LANES path lanes, one path-step per lane per clock
//   VIO                  -> parameters in, results out (laptop <-> FPGA over JTAG)
//   ILA                  -> streams the first few paths, step by step, to the laptop
//
// Create the VIO and ILA with  tcl/create_ips.tcl  (the probe widths must match).
// The laptop finds the probes by these wire names, so keep them as they are.
module pricer_top ();

    localparam NUM_LANES   = 4;       // try 8 if timing/DSPs allow (power of 2)
    localparam TRACE_DEPTH = 16384;   // must match the ILA depth and fpga_link.py

    // ---- Clock: internal oscillator ----
    wire cfgmclk;
    wire clk;

    STARTUPE2 #(
        .PROG_USR("FALSE"),
        .SIM_CCLK_FREQ(0.0)
    ) startup_i (
        .CFGCLK(), .CFGMCLK(cfgmclk), .EOS(), .PREQ(),
        .CLK(1'b0), .GSR(1'b0), .GTS(1'b0), .KEYCLEARB(1'b1), .PACK(1'b0),
        .USRCCLKO(1'b0), .USRCCLKTS(1'b1), .USRDONEO(1'b1), .USRDONETS(1'b1)
    );

    BUFG clk_buf (.I(cfgmclk), .O(clk));

    // ---- True random bits from the ring oscillators ----
    wire raw_bit, raw_valid;

    trng trng_i (
        .clk       (clk),
        .enb       (1'b1),
        .raw_bit   (raw_bit),
        .raw_valid (raw_valid)
    );

    // ---- Inputs from the laptop (VIO outputs) ----
    wire               ctl_run;
    wire signed [31:0] ctl_s0, ctl_k;                        // Q16.16
    wire signed [31:0] ctl_mu, ctl_sigma, ctl_p, ctl_nu;     // Q8.24
    wire        [15:0] ctl_steps;
    wire        [31:0] ctl_paths;
    wire        [15:0] ctl_trace;

    // ---- Results to the laptop (VIO inputs) ----
    wire signed [63:0] st_payoff_sum;
    wire        [31:0] st_path_count;
    wire        [63:0] st_cycles;
    wire        [63:0] st_ticks;
    wire        [2:0]  st_status;
    wire        [31:0] st_seed;

    // ---- Path trace (ILA) ----
    wire               trace_valid;
    wire        [15:0] trace_id, trace_step;
    wire signed [31:0] trace_x;

    mc_core #(
        .NUM_LANES(NUM_LANES),
        .TRACE_DEPTH(TRACE_DEPTH)
    ) core_i (
        .clk(clk), .raw_bit(raw_bit), .raw_valid(raw_valid),
        .run(ctl_run), .S0(ctl_s0), .K(ctl_k),
        .mu(ctl_mu), .sigma(ctl_sigma), .p(ctl_p), .nu(ctl_nu),
        .n_steps(ctl_steps), .num_paths(ctl_paths), .trace_paths(ctl_trace),
        .payoff_sum(st_payoff_sum), .path_count(st_path_count),
        .cycles(st_cycles), .ticks(st_ticks), .status(st_status), .seed(st_seed),
        .trace_valid(trace_valid), .trace_id(trace_id),
        .trace_step(trace_step), .trace_x(trace_x)
    );

    // ---- Link to the laptop ----
    vio_pricer vio_i (
        .clk        (clk),
        .probe_in0  (st_payoff_sum),    // 64
        .probe_in1  (st_path_count),    // 32
        .probe_in2  (st_cycles),        // 64
        .probe_in3  (st_ticks),         // 64
        .probe_in4  (st_status),        // 3  {done, busy, ready}
        .probe_in5  (st_seed),          // 32
        .probe_out0 (ctl_run),          // 1
        .probe_out1 (ctl_s0),           // 32
        .probe_out2 (ctl_k),            // 32
        .probe_out3 (ctl_mu),           // 32
        .probe_out4 (ctl_sigma),        // 32
        .probe_out5 (ctl_p),            // 32
        .probe_out6 (ctl_nu),           // 32
        .probe_out7 (ctl_steps),        // 16
        .probe_out8 (ctl_paths),        // 32
        .probe_out9 (ctl_trace)         // 16
    );

    ila_paths ila_i (
        .clk    (clk),
        .probe0 (trace_valid),          // 1
        .probe1 (trace_id),             // 16
        .probe2 (trace_step),           // 16
        .probe3 (trace_x)               // 32
    );

endmodule
