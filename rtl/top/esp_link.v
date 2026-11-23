// The link switch, and the ESP-01S Wi-Fi module on header JP9 (esp01s/).
//
// SW0 chooses where the engines' commands come from:
//   down  the board's UART-to-USB socket (FT232R), as before
//   up    the ESP-01S: its UART (1 Mbaud 8N1, like the FT232R) and two of its pins,
//         RUN_n  (ESP GPIO2)  low while a client is connected to it over Wi-Fi.  High - module
//                off, booting, unplugged or without a client - holds the engines in reset, so
//                its boot messages never reach the command interpreter and every client starts
//                with a freshly reset device.  It must be steady for RUN_FILTER clocks.
//         HOLD_n (ESP GPIO0)  low: the module's receive buffer is nearly full; the byte being
//                sent is finished and the next waits until it rises again (the command
//                interpreter waits with it, as it does for a busy UART).  GPIO0 is also the
//                module's boot-mode pin, which must be high whenever the module restarts: so it
//                is high (pulled up) except during a pause, and this end only reads it, except
//                to start the bootloader (below).
// SW1 up connects the FT232R straight through to the ESP-01S, for flashing the module from the
// PC (esp01s/scripts/flash.py).  The engines are held in reset meanwhile.  On the way in the
// module is restarted into its ROM bootloader: RST low for RST_LOW clocks with GPIO0 held low,
// GPIO0 released BOOT_HOLD clocks after RST.  On the way out it is restarted normally.
// KEY1 restarts the module normally, at any time (in passthrough: to watch its log);
// KEY0 restarts it into its bootloader, in passthrough only.
// Any change of SW0 or SW1 resets the engines, so that no half-received command carries over.
//
// RST and GPIO0 are driven only low, never high (open drain, pull-ups at both ends).
// Nothing here is reset by `rst`: the switch state and the module's restart sequence belong to
// the board, not to the engines, and start from their power-up values.
`default_nettype none
module esp_link #(
    parameter DEBOUNCE   = 500000,     // clocks a switch must be steady (10 ms at 50 MHz)
    parameter RUN_FILTER = 1000,       // clocks RUN_n must be steady (20 us)
    parameter RST_LOW    = 1000000,    // module restart: RST low (20 ms)
    parameter BOOT_HOLD  = 2500000     // bootloader start: GPIO0 still low after RST rises (50 ms)
) (
    input  wire clk,
    input  wire rst,                   // the board's reset (CPU_RESET_n, PLL lock)
    input  wire sw_esp,                // SW0, raw: 1 = ESP-01S
    input  wire sw_pass,               // SW1, raw: 1 = FT232R straight through to the ESP-01S
    input  wire key_boot_n,            // KEY0, debounced on the board, low while pressed
    input  wire key_reset_n,           // KEY1
    input  wire usb_rxd,               // FT232R -> FPGA
    output wire usb_txd,               // FPGA -> FT232R
    input  wire esp_rxd,               // ESP-01S TX -> FPGA
    output wire esp_txd,               // FPGA -> ESP-01S RX
    input  wire esp_run_n,             // ESP-01S GPIO2
    input  wire esp_gpio0,             // ESP-01S GPIO0, as read at the pin: low = pause
    output reg  esp_gpio0_low,         // 1: pull GPIO0 low
    output reg  esp_rst_low,           // 1: pull RST low
    output reg  core_rst,              // reset of heston_top
    output wire core_rxd,              // heston_top's UART receive pin
    input  wire core_txd,              // heston_top's UART transmit pin
    output wire core_tx_hold,          // heston_top: send no new byte
    output wire sel_esp,               // SW0 up (debounced)
    output wire sel_pass,              // SW1 up (debounced)
    output wire esp_run,               // RUN_n low (filtered)
    output wire esp_hold               // GPIO0 low, synchronised (only acted on with SW0 up)
);
    localparam DW = $clog2(DEBOUNCE + 1);
    localparam RW = $clog2(RUN_FILTER + 1);
    localparam SW = $clog2((RST_LOW > BOOT_HOLD ? RST_LOW : BOOT_HOLD) + 1);
    localparam [SW-1:0] RST_LAST  = RST_LOW - 1;     // the restart counter's start values, sized
    localparam [SW-1:0] BOOT_LAST = BOOT_HOLD - 1;

    initial begin core_rst = 1'b1; esp_rst_low = 1'b0; esp_gpio0_low = 1'b0; end

    // ---- switches: synchronise, then accept a new setting once it has been steady ---------------
    reg [1:0] sw_s1 = 2'b00, sw_s2 = 2'b00, sw_last = 2'b00;   // {SW1, SW0}
    reg [1:0] sw_db = 2'b00;                    // debounced
    reg [DW-1:0] sw_cnt = 0;
    always @(posedge clk) begin
        sw_s1   <= {sw_pass, sw_esp};
        sw_s2   <= sw_s1;
        sw_last <= sw_s2;
        if (sw_s2 != sw_last || sw_s2 == sw_db) begin
            sw_cnt <= 0;
        end else if (sw_cnt == DEBOUNCE - 1) begin
            sw_cnt <= 0;
            sw_db  <= sw_s2;
        end else begin
            sw_cnt <= sw_cnt + 1'b1;
        end
    end
    assign sel_esp  = sw_db[0];
    assign sel_pass = sw_db[1];

    // ---- RUN_n: synchronise and filter ---------------------------------------------------------
    reg run_s1 = 1'b1, run_s2 = 1'b1;
    reg run_n_f = 1'b1;
    reg [RW-1:0] run_cnt = 0;
    always @(posedge clk) begin
        run_s1 <= esp_run_n;
        run_s2 <= run_s1;
        if (run_s2 == run_n_f) begin
            run_cnt <= 0;
        end else if (run_cnt == RUN_FILTER - 1) begin
            run_cnt <= 0;
            run_n_f <= run_s2;
        end else begin
            run_cnt <= run_cnt + 1'b1;
        end
    end
    assign esp_run = ~run_n_f;

    // ---- HOLD_n: synchronise only (a spike delays a byte, nothing more) --------------------------
    reg hold_s1 = 1'b1, hold_s2 = 1'b1;
    always @(posedge clk) begin
        hold_s1 <= esp_gpio0;
        hold_s2 <= hold_s1;
    end
    assign esp_hold = ~hold_s2;

    // ---- the engines' reset ----------------------------------------------------------------------
    reg [1:0] mode_q = 2'b00;
    reg [4:0] mode_rst = 5'd0;                  // counts down after a change of SW0 or SW1
    always @(posedge clk) begin
        mode_q <= sw_db;
        if (mode_q != sw_db) mode_rst <= 5'd16;
        else if (mode_rst != 0) mode_rst <= mode_rst - 1'b1;
        core_rst <= rst | (mode_rst != 0) | (mode_q != sw_db) | sel_pass | (sel_esp & run_n_f);
    end

    // ---- data paths (the selects only change while the engines are held in reset) ----------------
    assign core_rxd     = sel_pass ? 1'b1    : sel_esp ? esp_rxd  : usb_rxd;
    assign usb_txd      = sel_pass ? esp_rxd : sel_esp ? 1'b1     : core_txd;
    assign esp_txd      = sel_pass ? usb_rxd : sel_esp ? core_txd : 1'b1;
    assign core_tx_hold = sel_esp & ~sel_pass & esp_hold;

    // ---- restarting the module -------------------------------------------------------------------
    reg pass_q = 1'b0;                          // power-up: SW1 found up counts as moving up
    reg kb_s1 = 1'b1, kb_s2 = 1'b1, kb_q = 1'b1;
    reg kr_s1 = 1'b1, kr_s2 = 1'b1, kr_q = 1'b1;
    reg [1:0] phase = 2'd0;                     // 0 idle, 1 RST low, 2 GPIO0 still low
    reg boot = 1'b0;                            // this restart enters the bootloader
    reg [SW-1:0] cnt = 0;
    wire key_boot  = kb_q & ~kb_s2;             // pressed (falling edge)
    wire key_reset = kr_q & ~kr_s2;
    wire go_boot   = (sel_pass & ~pass_q) | (key_boot & sel_pass);
    wire go_normal = (~sel_pass & pass_q) | key_reset;
    always @(posedge clk) begin
        kb_s1 <= key_boot_n;  kb_s2 <= kb_s1;  kb_q <= kb_s2;
        kr_s1 <= key_reset_n; kr_s2 <= kr_s1;  kr_q <= kr_s2;
        pass_q <= sel_pass;
        if (go_boot | go_normal) begin          // a new request starts the sequence over
            phase <= 2'd1;
            boot  <= go_boot;
            cnt   <= RST_LAST;
        end else if (phase == 2'd1) begin
            if (cnt != 0) cnt <= cnt - 1'b1;
            else if (boot) begin
                phase <= 2'd2;
                cnt   <= BOOT_LAST;
            end else begin
                phase <= 2'd0;
            end
        end else if (phase == 2'd2) begin
            if (cnt != 0) cnt <= cnt - 1'b1;
            else          phase <= 2'd0;
        end
        esp_rst_low   <= go_boot | go_normal | (phase == 2'd1);
        esp_gpio0_low <= (go_boot | go_normal) ? go_boot : (phase != 2'd0) & boot;
    end
endmodule
`default_nettype wire
