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
