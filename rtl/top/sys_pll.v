// 50 MHz -> 100 MHz for the USE_PLL build of c5g_top.
//
// STATUS: unverified.  This is a direct instantiation of the Cyclone V
// altera_pll primitive, written to match what the Quartus IP catalogue
// generates for "Altera PLL, reference 50 MHz, one output of 100 MHz, direct
// mode".  It has not been compiled.  If Quartus objects, generate that PLL
// from the IP catalogue under the module name sys_pll with the ports below
// and use the generated file instead of this one.
//
// Not used in simulation (no testbench defines USE_PLL).
`timescale 1ns/10ps
`default_nettype none
module sys_pll (
    input  wire refclk,
    input  wire rst,
    output wire outclk_0,
    output wire locked
);
    altera_pll #(
        .fractional_vco_multiplier ("false"),
        .reference_clock_frequency ("50.0 MHz"),
        .operation_mode            ("direct"),
        .number_of_clocks          (1),
        .output_clock_frequency0   ("100.000000 MHz"),
        .phase_shift0              ("0 ps"),
        .duty_cycle0               (50),
        .pll_type                  ("General"),
        .pll_subtype               ("General")
    ) altera_pll_i (
        .rst      (rst),
        .outclk   ({outclk_0}),
        .locked   (locked),
        .fboutclk (),
        .fbclk    (1'b0),
        .refclk   (refclk)
    );
endmodule
`default_nettype wire
