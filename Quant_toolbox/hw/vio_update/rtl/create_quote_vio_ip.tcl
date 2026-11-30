# Creates the VIO used by quote_vio_top.v.
# In the Vivado Tcl console, with the project open:
#     source /full/path/to/create_quote_vio_ip.tcl

if {[llength [get_ips -quiet vio_quote]] > 0} {
    remove_files -quiet [get_files -quiet vio_quote.xci]
}

create_ip -name vio -vendor xilinx.com -library ip -module_name vio_quote
set_property -dict [list \
    CONFIG.C_NUM_PROBE_IN     {3}  \
    CONFIG.C_NUM_PROBE_OUT    {6}  \
    CONFIG.C_PROBE_IN0_WIDTH  {32} \
    CONFIG.C_PROBE_IN1_WIDTH  {16} \
    CONFIG.C_PROBE_IN2_WIDTH  {32} \
    CONFIG.C_PROBE_OUT0_WIDTH {32} \
    CONFIG.C_PROBE_OUT1_WIDTH {32} \
    CONFIG.C_PROBE_OUT2_WIDTH {32} \
    CONFIG.C_PROBE_OUT3_WIDTH {32} \
    CONFIG.C_PROBE_OUT4_WIDTH {32} \
    CONFIG.C_PROBE_OUT5_WIDTH {16} \
] [get_ips vio_quote]

generate_target all [get_ips vio_quote]
puts "vio_quote created"
