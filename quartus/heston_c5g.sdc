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

# The board's own processor's SRAM (rtl/soc/sram_ctrl.v; only the revisions with WITH_SOC have these pins).
# Every pin is driven from a register or sampled into one with at least a whole clock of margin on every edge by
# construction: a read samples the data 40 ns after the address changes, against the part's 10 ns and some 20 ns
# of the FPGA's and the board's delays at worst; a write moves WE a clock after the address and data and holds
# them a clock after WE rises.  So the paths to and from these pins are not timed.
if {[get_collection_size [get_ports -nowarn {SRAM_*}]] > 0} {
    set_false_path -to [get_ports {SRAM_*}]
    set_false_path -from [get_ports {SRAM_D[*]}]
}

# The board's own processor's floating-point unit (rtl/soc/fpu.v, only in the revisions with WITH_SOC): a result
# is taken LAT + 1 = 4 clocks after the inputs and the operation are registered (and 4 after the divider's result
# is), so those paths have 4 clocks; the hold check is the clock before.  The unit is kept out of register
# retiming (its revisions' ADV_NETLIST_OPT_ALLOWED), so these are its own registers.
if {[get_collection_size [get_registers -nowarn {*u_fpu|r_r[*]}]] > 0} {
    set fpu_from [get_registers {*u_fpu|a_r* *u_fpu|b_r* *u_fpu|op_r* *u_fpu|ds_r*}]
    set fpu_to [get_registers {*u_fpu|r_r* *u_fpu|pcpi_rd*}]
    set_multicycle_path -setup -end -from $fpu_from -to $fpu_to 4
    set_multicycle_path -hold -end -from $fpu_from -to $fpu_to 3
}

# The status screen on the HDMI port (rtl/top/hdmi_monitor.v; only the revisions with WITH_HDMI have these pins).
# The pixel clock leaves a register and the data, DE and syncs leave registers as it falls, so the transmitter, which
# takes them as it rises, has 20 ns before and after by construction; the interrupt is synchronised and the I2C bus
# runs at about 7.9 kHz.  So the paths to and from these pins are not timed.
if {[get_collection_size [get_ports -nowarn {HDMI_TX_CLK}]] > 0} {
    set_false_path -to [get_ports {HDMI_TX_CLK HDMI_TX_DE HDMI_TX_HS HDMI_TX_VS HDMI_TX_D[*] I2C_SCL I2C_SDA}]
    set_false_path -from [get_ports {HDMI_TX_INT I2C_SDA}]
}
