create_clock -name clk50 -period 20.000 [get_ports CLOCK_50_B5B]
derive_clock_uncertainty
set_false_path -from [get_ports {UART_RX ESP_RX ESP_RUN_n ESP_GPIO0}]
set_false_path -to [get_ports {UART_TX ESP_TX ESP_GPIO0 ESP_RST_n LEDG[*]}]
