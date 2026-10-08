// Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7) wrapper.
//
// Two builds, selected by the top-level parameters (each Quartus revision
// in quartus/ sets them, see quartus/README.txt):
//
//   Heston   JUMP_LNL = 0, PF_P = 4, PF_JUMPS = 0   PDE engine without the jump unit,
//                                                   particle filter 4 x 1024
//   Bates    JUMP_LNL = 5, PF_P = 2, PF_JUMPS = 1   PDE engine with a 32-lane jump unit (prices
//                                                   Bates and Heston), jump-aware filter 2 x 1024
//
// Clock: the 50 MHz oscillator on bank 5B, used directly.  Define USE_PLL
// (and add the Quartus-generated PLL, see quartus/README.txt) to run the
// logic at a higher frequency once timing closure has been confirmed.
//
// Serial link: the on-board FT232R (UART-to-USB), 1 Mbaud 8N1.
//
// LEDs: LEDG0 heartbeat, LEDG1 PDE engine busy, LEDG2 particle filter busy,
//       LEDG3 bytes waiting in the receive FIFO; LEDR0 receive FIFO overflow.
`default_nettype none
module c5g_top #(
    parameter JUMP_LNL = 0,
    parameter PF_P     = 4,
    parameter PF_JUMPS = 0
) (
    input  wire       CLOCK_50_B5B,
    input  wire       CPU_RESET_n,
    input  wire       UART_RX,
    output wire       UART_TX,
    output wire [7:0] LEDG,
    output wire [9:0] LEDR
);
`ifdef USE_PLL
    localparam CLK_HZ = 100000000;
    wire clk, pll_locked;
    sys_pll u_pll (.refclk(CLOCK_50_B5B), .rst(~CPU_RESET_n), .outclk_0(clk), .locked(pll_locked));
`else
    localparam CLK_HZ = 50000000;
    wire clk = CLOCK_50_B5B;
    wire pll_locked = 1'b1;
`endif

    // reset: asynchronous assert, synchronous release
    reg [3:0] rst_sr = 4'hF;
    always @(posedge clk or negedge CPU_RESET_n) begin
        if (!CPU_RESET_n) rst_sr <= 4'hF;
        else              rst_sr <= {rst_sr[2:0], ~pll_locked};
    end
    wire rst = rst_sr[3];

    wire pde_busy, pf_busy, rx_overflow, rx_activity;
    heston_top #(.CLK_HZ(CLK_HZ), .BAUD(1000000), .JUMP_LNL(JUMP_LNL), .PF_P(PF_P), .PF_JUMPS(PF_JUMPS)) u_top (
        .clk(clk), .rst(rst), .uart_rxd(UART_RX), .uart_txd(UART_TX),
        .pde_busy(pde_busy), .pf_busy(pf_busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));

    reg [25:0] beat = 26'd0;
    always @(posedge clk) beat <= beat + 26'd1;

    assign LEDG = {4'b0000, rx_activity, pf_busy, pde_busy, beat[25]};
    assign LEDR = {9'd0, rx_overflow};
endmodule
`default_nettype wire
