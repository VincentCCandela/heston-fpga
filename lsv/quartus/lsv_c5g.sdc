# Timing constraints for lsv_c5g (the LSV build).  One clock domain: the 50 MHz oscillator (20 ns).
create_clock -name clk50 -period 20.000 [get_ports CLOCK_50_B5B]
derive_clock_uncertainty

# Asynchronous inputs: the reset button goes through a reset synchroniser,
# the UART receive pin through a two-flop synchroniser.
set_false_path -from [get_ports CPU_RESET_n]
set_false_path -from [get_ports UART_RX]

# Slow outputs: 1 Mbaud serial data and LEDs.
set_false_path -to [get_ports UART_TX]
set_false_path -to [get_ports {LEDG[*] LEDR[*]}]
