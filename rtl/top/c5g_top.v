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
// Serial link, 1 Mbaud 8N1, chosen with SW0 (rtl/top/esp_link.v):
//   SW0 down  the on-board FT232R (UART-to-USB)
//   SW0 up    the ESP-01S Wi-Fi module on header JP9 (esp01s/README.md)
//   SW1 up    neither: the FT232R is connected straight through to the ESP-01S, for flashing it
//   KEY1      restarts the ESP-01S; KEY0 (with SW1 up) restarts it into its bootloader
//
// JP9, the ESP-01S (each line through 1 kOhm; names are from the FPGA's side):
//   pin 1   GPIO[0]   ESP_GPIO0  in/out  the module's GPIO0: low asks for a pause; pulled low
//                                        from here only to start its bootloader
//   pin 2   GPIO[1]   ESP_RX     input   the module's TX
//   pin 3   GPIO[2]   ESP_RUN_n  input   the module's GPIO2: low while a client is connected
//   pin 22  GPIO[19]  ESP_TX     output  the module's RX
//   pin 23  GPIO[20]  ESP_RST_n  output  the module's RST, pulled low only (open drain)
//   pin 29  3.3 V, pin 30  GND           the module's power (the header gives up to 1.5 A)
// (the module's GPIO0 and GPIO2 are on the C5G's GPIO[0] and GPIO[2], to make them hard to mix up)
//
// LEDs: LEDG0 heartbeat, LEDG1 PDE engine busy, LEDG2 particle filter busy,
//       LEDG3 bytes waiting in the receive FIFO, LEDG4 SW0: the ESP-01S is the link,
//       LEDG5 the ESP-01S has a client (its RUN_n), LEDG6 SW1: passthrough to the ESP-01S,
//       LEDG7 the ESP-01S asked for a pause (stretched so that a short one shows);
//       LEDR0 receive FIFO overflow, LEDR1 the ESP-01S is being restarted.
//       With the board's processor (WITH_SOC) none of them is ever on.
//
// HDMI (WITH_HDMI, the revisions with the board's processor): the status screen, each engine's state and CYCLES
// register (rtl/top/hdmi_monitor.v).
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
`ifdef WITH_HDMI
    input  wire [4:0] SW,               // SW4..SW2 pick the status screen's page (rtl/top/hdmi_monitor.v)
`else
    input  wire [1:0] SW,
`endif
    input  wire [1:0] KEY,
    input  wire       ESP_RX,
    output wire       ESP_TX,
    input  wire       ESP_RUN_n,
    inout  wire       ESP_GPIO0,
    output wire       ESP_RST_n,
    output wire [7:0] LEDG,
    output wire [9:0] LEDR
`ifdef WITH_SOC
    ,                                   // the board's processor's SRAM (rtl/soc/sram_ctrl.v)
    output wire [17:0] SRAM_A,
    inout  wire [15:0] SRAM_D,
    output wire        SRAM_CE_n,
    output wire        SRAM_OE_n,
    output wire        SRAM_WE_n,
    output wire        SRAM_LB_n,
    output wire        SRAM_UB_n
`endif
`ifdef WITH_HDMI
    ,                                   // the board's HDMI transmitter, an ADV7513 (rtl/top/hdmi_monitor.v)
    output wire        HDMI_TX_CLK,
    output wire        HDMI_TX_DE,
    output wire        HDMI_TX_HS,
    output wire        HDMI_TX_VS,
    output wire [23:0] HDMI_TX_D,
    input  wire        HDMI_TX_INT,
    inout  wire        I2C_SCL,
    inout  wire        I2C_SDA
`endif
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

    // link switch and the ESP-01S
    wire core_rst, core_rxd, core_txd, core_tx_hold, gpio0_low, esp_rst_low;
    wire sel_esp, sel_pass, esp_run, esp_hold;
`ifdef WITH_SOC
    // the processor's build: the USB link is the computer's (SW0 is not read), the ESP-01S the processor's;
    // SW1 up still joins the USB socket to the module, for flashing it
    wire link_esp_txd, soc_esp_txd;
    assign ESP_TX = sel_pass ? link_esp_txd : soc_esp_txd;
    esp_link #(.DEBOUNCE(CLK_HZ / 100), .RUN_FILTER(CLK_HZ / 50000), .RST_LOW(CLK_HZ / 50),
               .BOOT_HOLD(CLK_HZ / 20)) u_link (
        .clk(clk), .rst(rst), .sw_esp(1'b0), .sw_pass(SW[1]), .key_boot_n(KEY[0]), .key_reset_n(KEY[1]),
        .usb_rxd(UART_RX), .usb_txd(UART_TX),
        .esp_rxd(ESP_RX), .esp_txd(link_esp_txd), .esp_run_n(ESP_RUN_n), .esp_gpio0(ESP_GPIO0),
`else
    esp_link #(.DEBOUNCE(CLK_HZ / 100), .RUN_FILTER(CLK_HZ / 50000), .RST_LOW(CLK_HZ / 50),
               .BOOT_HOLD(CLK_HZ / 20)) u_link (
        .clk(clk), .rst(rst), .sw_esp(SW[0]), .sw_pass(SW[1]), .key_boot_n(KEY[0]), .key_reset_n(KEY[1]),
        .usb_rxd(UART_RX), .usb_txd(UART_TX),
        .esp_rxd(ESP_RX), .esp_txd(ESP_TX), .esp_run_n(ESP_RUN_n), .esp_gpio0(ESP_GPIO0),
`endif
        .esp_gpio0_low(gpio0_low), .esp_rst_low(esp_rst_low),
        .core_rst(core_rst), .core_rxd(core_rxd), .core_txd(core_txd), .core_tx_hold(core_tx_hold),
        .sel_esp(sel_esp), .sel_pass(sel_pass), .esp_run(esp_run), .esp_hold(esp_hold));
    assign ESP_GPIO0 = gpio0_low   ? 1'b0 : 1'bz;
    assign ESP_RST_n = esp_rst_low ? 1'b0 : 1'bz;

`ifdef WITH_SOC
    wire [15:0] sram_dq_out;
    wire        scr_we;                 // the status screen's: the program's bytes for its text, and what it counts
    wire [10:0] scr_addr;
    wire [7:0]  scr_data;
    wire [4:0]  ev;
    wire        sram_dq_oe;
    assign SRAM_D = sram_dq_oe ? sram_dq_out : 16'bz;
`endif
    wire pde_busy, pf_busy, rx_overflow, rx_activity;
    wire [31:0] pde_cycles, pf_cycles;
    heston_top #(.CLK_HZ(CLK_HZ), .BAUD(1000000), .JUMP_LNL(JUMP_LNL), .PF_P(PF_P), .PF_JUMPS(PF_JUMPS)) u_top (
        .clk(clk), .rst(core_rst), .uart_rxd(core_rxd), .uart_txd(core_txd), .tx_hold(core_tx_hold),
        .pde_busy(pde_busy), .pf_busy(pf_busy), .pde_cycles(pde_cycles), .pf_cycles(pf_cycles),
        .rx_overflow(rx_overflow), .rx_activity(rx_activity)
`ifdef WITH_SOC
        , .sram_addr(SRAM_A), .sram_dq_out(sram_dq_out), .sram_dq_oe(sram_dq_oe), .sram_dq_in(SRAM_D),
        .sram_ce_n(SRAM_CE_n), .sram_oe_n(SRAM_OE_n), .sram_we_n(SRAM_WE_n), .sram_lb_n(SRAM_LB_n),
        .sram_ub_n(SRAM_UB_n), .esp_rxd(ESP_RX), .esp_txd(soc_esp_txd),
        .scr_we(scr_we), .scr_addr(scr_addr), .scr_data(scr_data), .ev(ev)
`endif
        );

`ifdef WITH_HDMI
    // the status screen: the PDE engine and, in the Heston build, the particle filter
    wire hdmi_pix;
    assign HDMI_TX_D = {24{hdmi_pix}};
    hdmi_monitor #(.N(PF_P > 0 ? 2 : 1), .NAME0("PDE"), .NAME1("PF ")) u_hdmi (
        .clk(clk), .rst(rst), .busy({pf_busy, pde_busy}), .cycles({pf_cycles, pde_cycles}),
        .sw(SW[4:2]), .ev(ev), .scr_we(scr_we), .scr_addr(scr_addr), .scr_data(scr_data),
        .hdmi_clk(HDMI_TX_CLK), .hdmi_de(HDMI_TX_DE), .hdmi_hs(HDMI_TX_HS), .hdmi_vs(HDMI_TX_VS),
        .hdmi_pix(hdmi_pix), .hdmi_int(HDMI_TX_INT), .i2c_scl(I2C_SCL), .i2c_sda(I2C_SDA));
`endif

`ifdef WITH_SOC
    assign LEDG = 8'd0;                         // the processor's build runs dark
    assign LEDR = 10'd0;
`else
    reg [25:0] beat = 26'd0;
    always @(posedge clk) beat <= beat + 26'd1;

    reg [21:0] hold_led = 22'd0;                // about 80 ms at 50 MHz after the last pause
    always @(posedge clk)
        if (sel_esp & esp_hold) hold_led <= {22{1'b1}};
        else if (hold_led != 0) hold_led <= hold_led - 1'b1;

    assign LEDG = {hold_led != 0, sel_pass, esp_run, sel_esp, rx_activity, pf_busy, pde_busy, beat[25]};
    assign LEDR = {8'd0, esp_rst_low | gpio0_low, rx_overflow};
`endif
endmodule
`default_nettype wire
