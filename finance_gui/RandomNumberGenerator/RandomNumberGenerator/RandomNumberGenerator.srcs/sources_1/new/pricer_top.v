`timescale 1ns / 1ps
//////////////////////////////////////////////////////////////////////////////////
// Company: 
// Engineer: 
// 
// Create Date: 11/19/2026 10:55:50 AM
// Design Name: 
// Module Name: pricer_top
// Project Name: 
// Target Devices: 
// Tool Versions: 
// Description: 
// 
// Dependencies: 
// 
// Revision:
// Revision 0.01 - File Created
// Additional Comments:
// 
//////////////////////////////////////////////////////////////////////////////////


// Top level: Monte Carlo option pricer on the Zynq-7020.
//   internal oscillator -> clock
//   ring-oscillator TRNG -> 32-bit seed
//   xorshift generator   -> one uniform 32-bit word per tick
//   normalGenerator      -> one normal Z every 12 ticks
//   pricer               -> running payoff sum and path count
//   VIO                  -> set inputs and read results from the laptop
module pricer_top ();

    // ---- Clock: internal oscillator (~65 MHz) ----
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

    // ---- Inputs from the laptop (VIO outputs) ----
    wire               run;
    wire signed [31:0] S0, K, drift, diffusion;

    // ---- True random bits from the ring oscillators ----
    wire raw_bit, raw_valid;

    trng trng_i (
        .clk       (clk),
        .enb       (1'b1),              // rings always running
        .raw_bit   (raw_bit),
        .raw_valid (raw_valid)
    );

    // ---- Collect the first 32 true random bits as the seed ----
    reg [31:0] seed_shift = 0;
    reg [5:0]  seed_count = 0;          // counts 0..32
    reg        seeded     = 0;          // 1 once the seed is loaded

    // ---- Xorshift pseudo-random generator: new word every tick ----
    reg  [31:0] rng = 32'h1;
    wire [31:0] t1       = rng ^ (rng << 13);
    wire [31:0] t2       = t1  ^ (t1  >> 17);
    wire [31:0] rng_next = t2  ^ (t2  << 5);

    always @(posedge clk) begin
        if (!seeded) begin
            if (raw_valid) begin
                seed_shift <= {seed_shift[30:0], raw_bit};
                seed_count <= seed_count + 1;
            end
            if (seed_count == 32) begin
                // xorshift must never start at zero, or it stays at zero
                rng    <= (seed_shift == 0) ? 32'h1234_5678 : seed_shift;
                seeded <= 1;
            end
        end else begin
            rng <= rng_next;
        end
    end

    // ---- Normal random numbers ----
    wire signed [31:0] z;
    wire               z_valid;

    normalGenerator ng_i (
        .clk          (clk),
        .uniform_word (rng),
        .z            (z),
        .z_valid      (z_valid)
    );

    // ---- Pricer ----
    wire signed [63:0] payoff_sum;
    wire        [31:0] path_count;

    pricer pricer_i (
        .clk        (clk),
        .run        (run & seeded),     // only count paths once seeded
        .S0         (S0),
        .K          (K),
        .drift      (drift),
        .diffusion  (diffusion),
        .z          (z),
        .z_valid    (z_valid),
        .payoff_sum (payoff_sum),
        .path_count (path_count)
    );

    // ---- Link to the laptop ----
    vio_pricer vio_i (
        .clk        (clk),
        .probe_in0  (payoff_sum),       // 64 bits
        .probe_in1  (path_count),       // 32 bits
        .probe_in2  (seeded),           // 1 bit
        .probe_in3  (seed_shift),       // 32 bits: the seed, for checking
        .probe_out0 (run),              // 1 bit
        .probe_out1 (S0),               // 32 bits
        .probe_out2 (K),                // 32 bits
        .probe_out3 (drift),            // 32 bits
        .probe_out4 (diffusion)         // 32 bits
    );

endmodule