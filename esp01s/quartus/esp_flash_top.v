// The C5G as nothing but the way to the ESP-01S, for flashing the module from the computer with nobody at the board
// (esp01s/scripts/flash_remote.py): what SW1 does, without SW1.
//
//   BOOT 1   the USB socket (FT232R) wired straight to the module, which is restarted into its ROM bootloader once the
//            FPGA is configured (esp_link.v with SW1 up)
//   BOOT 0   the module restarted normally, 80 ms after the FPGA is configured; its lines idle
//
// LEDG6 the passthrough, LEDG0 a heartbeat, LEDR-less: every other pin of the board is left an input.
`default_nettype none
module esp_flash_top #(
    parameter BOOT = 1
) (
    input  wire       CLOCK_50_B5B,
    input  wire       UART_RX,
    output wire       UART_TX,
    input  wire       ESP_RX,
    output wire       ESP_TX,
    input  wire       ESP_RUN_n,
    inout  wire       ESP_GPIO0,
    output wire       ESP_RST_n,
    output wire [7:0] LEDG
);
    wire clk = CLOCK_50_B5B;
    reg [23:0] up = 24'd0;                       // clocks since the configuration, up to 168 ms
    reg [25:0] beat = 26'd0;
    always @(posedge clk) begin
        if (!up[23]) up <= up + 1'b1;
        beat <= beat + 1'b1;
    end
    wire key_reset_n = (BOOT != 0) | ~(up[23:22] == 2'b01);      // "KEY1" pressed from 84 ms to 168 ms
    wire gpio0_low, rst_low, sel_pass;
    esp_link #(.DEBOUNCE(500000), .RUN_FILTER(1000), .RST_LOW(1000000), .BOOT_HOLD(2500000)) u_link (
        .clk(clk), .rst(1'b0), .sw_esp(1'b0), .sw_pass(BOOT != 0), .key_boot_n(1'b1), .key_reset_n(key_reset_n),
        .usb_rxd(UART_RX), .usb_txd(UART_TX), .esp_rxd(ESP_RX), .esp_txd(ESP_TX), .esp_run_n(ESP_RUN_n),
        .esp_gpio0(ESP_GPIO0), .esp_gpio0_low(gpio0_low), .esp_rst_low(rst_low),
        .core_rst(), .core_rxd(), .core_txd(1'b1), .core_tx_hold(), .sel_esp(), .sel_pass(sel_pass), .esp_run(),
        .esp_hold());
    assign ESP_GPIO0 = gpio0_low ? 1'b0 : 1'bz;
    assign ESP_RST_n = rst_low ? 1'b0 : 1'bz;
    assign LEDG = {1'b0, sel_pass, 5'd0, beat[25]};
endmodule
`default_nettype wire
