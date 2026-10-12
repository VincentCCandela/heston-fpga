// Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7) wrapper of the
// rough Bergomi build: the same board, pins and serial link as the
// Heston/Bates builds (rtl/top/c5g_top.v), another bitstream.
//
// Build options (parameters, set by rbergomi/quartus/rbergomi_c5g.qsf)
//   P      path lanes (one path-step per clock each)
//   NF     history factors (exponentials of the kernel's sum)
//   LNM    log2 of the paths each lane keeps in flight (at least 4)
//
// Clock: the 50 MHz oscillator on bank 5B.  Serial link: the on-board
// FT232R (UART-to-USB), 1 Mbaud 8N1.
//
// LEDs: LEDG0 heartbeat, LEDG1 engine busy, LEDG3 bytes waiting in the
//       receive FIFO; LEDR0 receive FIFO overflow.
`default_nettype none
module rb_c5g_top #(
    parameter P   = 6,
    parameter NF  = 8,
    parameter LNM = 5
) (
    input  wire       CLOCK_50_B5B,
    input  wire       CPU_RESET_n,
    input  wire       UART_RX,
    output wire       UART_TX,
    output wire [7:0] LEDG,
    output wire [9:0] LEDR
);
    localparam CLK_HZ = 50000000;
    wire clk = CLOCK_50_B5B;

    // reset: asynchronous assert, synchronous release
    reg [3:0] rst_sr = 4'hF;
    always @(posedge clk or negedge CPU_RESET_n) begin
        if (!CPU_RESET_n) rst_sr <= 4'hF;
        else              rst_sr <= {rst_sr[2:0], 1'b0};
    end
    wire rst = rst_sr[3];

    wire busy, rx_overflow, rx_activity;
    rb_top #(.CLK_HZ(CLK_HZ), .BAUD(1000000), .P(P), .NF(NF), .LNM(LNM)) u_top (
        .clk(clk), .rst(rst), .uart_rxd(UART_RX), .uart_txd(UART_TX),
        .busy(busy), .rx_overflow(rx_overflow), .rx_activity(rx_activity));

    reg [25:0] beat = 26'd0;
    always @(posedge clk) beat <= beat + 26'd1;

    assign LEDG = {4'b0000, rx_activity, 1'b0, busy, beat[25]};
    assign LEDR = {9'd0, rx_overflow};
endmodule
`default_nettype wire
