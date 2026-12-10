# Builds the block design: Zynq ARM (with the board's UART, DDR, 100 MHz clock)
# + quote_axi connected over AXI at 0x43C00000.
#
# The project must be created with your BOARD selected (not just the part),
# so "apply_board_preset" sets up the UART pins correctly.
# Add quote_axi.v to the project first, then in the Tcl console:
#     source /full/path/to/create_quote_bd.tcl

create_bd_design "quote_bd"

# ---- ARM processing system, configured from the board preset (UART, DDR, clocks)
create_bd_cell -type ip -vlnv xilinx.com:ip:processing_system7 ps7
apply_bd_automation -rule xilinx.com:bd_rule:processing_system7 \
    -config {make_external "FIXED_IO, DDR" apply_board_preset "1" Master "Disable" Slave "Disable"} \
    [get_bd_cells ps7]

# ---- The quote engine (Verilog module) and its AXI connection
create_bd_cell -type module -reference quote_axi quote_0
apply_bd_automation -rule xilinx.com:bd_rule:axi4 \
    -config {Clk_master {Auto} Clk_slave {Auto} Clk_xbar {Auto} Master {/ps7/M_AXI_GP0} Slave {/quote_0/s_axi} intc_ip {New AXI Interconnect} master_apm {0}} \
    [get_bd_intf_pins quote_0/s_axi]

# ---- Fixed address so main.c's QUOTE_BASE matches
assign_bd_address
set seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces ps7/Data] -filter {NAME =~ "*quote_0*"}]
set_property offset 0x43C00000 $seg
set_property range 4K $seg

validate_bd_design
save_bd_design

# ---- HDL wrapper as the top level
set wrapper [make_wrapper -files [get_files quote_bd.bd] -top]
add_files -norecurse $wrapper
set_property top quote_bd_wrapper [current_fileset]
update_compile_order -fileset sources_1
puts "quote_bd created; quote_bd_wrapper is now the top"
