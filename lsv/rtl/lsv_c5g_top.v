// Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7) wrapper of the LSV build: the same board, pins and
// serial link as the Heston/Bates and rough Bergomi builds, another bitstream.
//
// Clock: the 50 MHz oscillator on bank 5B.
//
// Serial link, 8N1, chosen with SW0 as in the other builds (rtl/top/esp_link.v):
//   SW0 down  the on-board FT232R (UART-to-USB), 2 Mbaud (the other builds run at 1 Mbaud; 2 Mbaud halves this
//             build's upload, and 50 MHz / 2 MHz = 25 is an exact divider)
//   SW0 up    the ESP-01S Wi-Fi module on header JP9 (esp01s/README.md).  The module talks 1 Mbaud to every
//             build, so lsv/rtl/esp_rate.v converts between its 1 Mbaud and the engines' 2 Mbaud
//   SW1 up    neither: the FT232R is connected straight through to the ESP-01S, for flashing it
//   KEY1      restarts the ESP-01S; KEY0 (with SW1 up) restarts it into its bootloader
// JP9's pins as in rtl/top/c5g_top.v.
//
// LEDs: LEDG0 heartbeat, LEDG1 engine busy, LEDG3 bytes waiting in the receive FIFO, LEDG4 SW0: the ESP-01S is
//       the link, LEDG5 the ESP-01S has a client (its RUN_n), LEDG6 SW1: passthrough to the ESP-01S, LEDG7 the
//       ESP-01S asked for a pause (stretched so that a short one shows); LEDR0 receive FIFO overflow, LEDR1 the
//       ESP-01S is being restarted, LEDR2 the rate converter dropped a byte (never expected; sticky until the
//       next client).  With the board's processor (WITH_SOC) none of them is ever on.
//
// WITH_SOC (revision lsv_soc_c5g, docs/all_on_board.md): the board's own processor and its SRAM; the USB link is
// the computer's at 2 Mbaud (SW0 is not read), the ESP-01S the processor's at its 1 Mbaud (no rate converter); SW1
// up still joins the USB socket to the module, for flashing it.  FWD_ONLY: the engine without the backward march
// and the second density (lsv/rtl/lsv_engine.v), the room for the processor.
//
// HDMI (WITH_HDMI, revision lsv_soc_c5g): the status screen, the engine's state and CYCLES register
// (rtl/top/hdmi_monitor.v).
`default_nettype none
module lsv_c5g_top #(
    parameter FWD_ONLY = 0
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
    localparam CLK_HZ   = 50000000;
    localparam BAUD     = 2000000;
    localparam ESP_BAUD = 1000000;           // the module's rate (esp01s/main/hft.h)
    wire clk = CLOCK_50_B5B;

    // reset: asynchronous assert, synchronous release
    reg [3:0] rst_sr = 4'hF;
    always @(posedge clk or negedge CPU_RESET_n) begin
        if (!CPU_RESET_n) rst_sr <= 4'hF;
        else              rst_sr <= {rst_sr[2:0], 1'b0};
    end
    wire rst = rst_sr[3];

    // link switch and the ESP-01S
    wire core_rst, link_rxd, link_txd, link_hold, gpio0_low, esp_rst_low;
    wire sel_esp, sel_pass, esp_run, esp_hold;
`ifdef WITH_SOC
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
        .core_rst(core_rst), .core_rxd(link_rxd), .core_txd(link_txd), .core_tx_hold(link_hold),
        .sel_esp(sel_esp), .sel_pass(sel_pass), .esp_run(esp_run), .esp_hold(esp_hold));
    assign ESP_GPIO0 = gpio0_low   ? 1'b0 : 1'bz;
    assign ESP_RST_n = esp_rst_low ? 1'b0 : 1'bz;

    // the module's 1 Mbaud <-> the engines' 2 Mbaud (wires while the FT232R is the link)
    wire core_rxd, core_txd, rate_hold, rate_lost;
`ifdef WITH_SOC
    assign core_rxd = link_rxd;               // the USB link alone: no rate to convert
    assign link_txd = core_txd;
    assign rate_hold = 1'b0;
    assign rate_lost = 1'b0;
    wire [15:0] sram_dq_out;
    wire        scr_we;                 // the status screen's: the program's bytes for its text, and what it counts
    wire [10:0] scr_addr;
    wire [7:0]  scr_data;
    wire [4:0]  ev;
    wire        sram_dq_oe;
    assign SRAM_D = sram_dq_oe ? sram_dq_out : 16'bz;
`else
    esp_rate #(.CORE_DIV(CLK_HZ / BAUD), .LINK_DIV(CLK_HZ / ESP_BAUD)) u_rate (
        .clk(clk), .rst(core_rst), .on(sel_esp & ~sel_pass),
        .link_rxd(link_rxd), .core_rxd(core_rxd), .core_txd(core_txd), .link_txd(link_txd),
        .link_hold(esp_hold), .hold(rate_hold), .lost(rate_lost));
`endif

    wire busy, rx_overflow, rx_activity;
    wire [31:0] eng_cycles;
    lsv_top #(.CLK_HZ(CLK_HZ), .BAUD(BAUD), .SOC_BAUD(ESP_BAUD), .FWD_ONLY(FWD_ONLY)) u_top (
        .clk(clk), .rst(core_rst), .uart_rxd(core_rxd), .uart_txd(core_txd), .tx_hold(link_hold | rate_hold),
        .busy(busy), .eng_cycles(eng_cycles), .rx_overflow(rx_overflow), .rx_activity(rx_activity)
`ifdef WITH_SOC
        , .sram_addr(SRAM_A), .sram_dq_out(sram_dq_out), .sram_dq_oe(sram_dq_oe), .sram_dq_in(SRAM_D),
        .sram_ce_n(SRAM_CE_n), .sram_oe_n(SRAM_OE_n), .sram_we_n(SRAM_WE_n), .sram_lb_n(SRAM_LB_n),
        .sram_ub_n(SRAM_UB_n), .esp_rxd(ESP_RX), .esp_txd(soc_esp_txd),
        .scr_we(scr_we), .scr_addr(scr_addr), .scr_data(scr_data), .ev(ev)
`endif
        );

`ifdef WITH_HDMI
    // the status screen: the LSV engine; lean: page 0 and the strategy's pages only (the build has no logic to spare)
    wire hdmi_pix;
    assign HDMI_TX_D = {24{hdmi_pix}};
    hdmi_monitor #(.LEAN(1), .N(1), .NAME0("LSV")) u_hdmi (
        .clk(clk), .rst(rst), .busy({1'b0, busy}), .cycles({32'd0, eng_cycles}),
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

    assign LEDG = {hold_led != 0, sel_pass, esp_run, sel_esp, rx_activity, 1'b0, busy, beat[25]};
    assign LEDR = {7'd0, rate_lost, esp_rst_low | gpio0_low, rx_overflow};
`endif
endmodule
`default_nettype wire
