# Timing constraints for heston_c5g.  One clock domain.
#
# Default build: the 50 MHz oscillator drives the logic directly (20 ns).
# With USE_PLL the PLL output (100 MHz) is derived automatically.
create_clock -name clk50 -period 20.000 [get_ports CLOCK_50_B5B]
derive_pll_clocks
derive_clock_uncertainty

# Asynchronous inputs: the reset button goes through a reset synchroniser,
# the UART receive pin through a two-flop synchroniser.
set_false_path -from [get_ports CPU_RESET_n]
set_false_path -from [get_ports UART_RX]

# Slow outputs: 1 Mbaud serial data and LEDs.
set_false_path -to [get_ports UART_TX]
set_false_path -to [get_ports {LEDG[*] LEDR[*]}]

# The link switch and the ESP-01S (rtl/top/esp_link.v): the switches, buttons and the module's
# lines are all synchronised on the way in; on the way out there are 1 Mbaud data and restart
# pulses of milliseconds.  The passthrough (SW1 up) is a combinational path from pin to pin
# between UART_RX/ESP_RX and ESP_TX/UART_TX, asynchronous by nature; the lines above and below
# cover it.
set_false_path -from [get_ports {SW[*] KEY[*] ESP_RX ESP_RUN_n ESP_GPIO0}]
set_false_path -to [get_ports {ESP_TX ESP_GPIO0 ESP_RST_n}]
