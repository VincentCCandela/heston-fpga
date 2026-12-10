# Creates (or re-creates) the VIO and ILA used by pricer_top.v.
# In the Vivado Tcl console, with the project open:
#     source create_ips.tcl
# The probe widths here must match pricer_top.v.

foreach ip {vio_pricer ila_paths} {
    if {[llength [get_ips -quiet $ip]] > 0} {
        export_ip_user_files -of_objects [get_files -quiet $ip.xci] -no_script -reset -force -quiet
        remove_files -quiet [get_files -quiet $ip.xci]
    }
}

# ---- VIO: 6 inputs (results), 10 outputs (parameters)
create_ip -name vio -vendor xilinx.com -library ip -module_name vio_pricer
set_property -dict [list \
    CONFIG.C_NUM_PROBE_IN     {6}  \
    CONFIG.C_NUM_PROBE_OUT    {10} \
    CONFIG.C_PROBE_IN0_WIDTH  {64} \
    CONFIG.C_PROBE_IN1_WIDTH  {32} \
    CONFIG.C_PROBE_IN2_WIDTH  {64} \
    CONFIG.C_PROBE_IN3_WIDTH  {64} \
    CONFIG.C_PROBE_IN4_WIDTH  {3}  \
    CONFIG.C_PROBE_IN5_WIDTH  {32} \
    CONFIG.C_PROBE_OUT0_WIDTH {1}  \
    CONFIG.C_PROBE_OUT1_WIDTH {32} \
    CONFIG.C_PROBE_OUT2_WIDTH {32} \
    CONFIG.C_PROBE_OUT3_WIDTH {32} \
    CONFIG.C_PROBE_OUT4_WIDTH {32} \
    CONFIG.C_PROBE_OUT5_WIDTH {32} \
    CONFIG.C_PROBE_OUT6_WIDTH {32} \
    CONFIG.C_PROBE_OUT7_WIDTH {16} \
    CONFIG.C_PROBE_OUT8_WIDTH {32} \
    CONFIG.C_PROBE_OUT9_WIDTH {16} \
] [get_ips vio_pricer]

# ---- ILA: path trace. Capture control (storage qualification) is on so only
#      samples with trace_valid = 1 are stored; that needs 2 comparators per probe.
create_ip -name ila -vendor xilinx.com -library ip -module_name ila_paths
set_property -dict [list \
    CONFIG.C_NUM_OF_PROBES {4}     \
    CONFIG.C_DATA_DEPTH    {16384} \
    CONFIG.C_EN_STRG_QUAL  {1}     \
    CONFIG.C_PROBE0_WIDTH  {1}     \
    CONFIG.C_PROBE1_WIDTH  {16}    \
    CONFIG.C_PROBE2_WIDTH  {16}    \
    CONFIG.C_PROBE3_WIDTH  {32}    \
    CONFIG.C_PROBE0_MU_CNT {2}     \
    CONFIG.C_PROBE1_MU_CNT {2}     \
    CONFIG.C_PROBE2_MU_CNT {2}     \
    CONFIG.C_PROBE3_MU_CNT {2}     \
] [get_ips ila_paths]

generate_target all [get_ips {vio_pricer ila_paths}]
puts "vio_pricer and ila_paths created"
