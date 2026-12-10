# build_signals.tcl - add the signals engine to your working Zynq project and build it.
#
#   vivado -mode batch -source build_signals.tcl -tclargs <path to your callQuotes .xpr>
#
# Your project is copied first (to vivado/signals/), so the original isn't touched.
# The copy keeps your PS settings (DDR, UART, clocks) and your existing quote_axi;
# signals_axi is added next to it on M_AXI_GP0.
#
# Outputs:
#   vivado/signals.xsa       hardware for the ARM program (includes the bitstream)
#   vivado/signals.bit       the bitstream on its own
#   sw/signals_addr.h        the address Vivado gave signals_axi, for signals_app.c

if {[llength $argv] < 1} {
    puts "usage: vivado -mode batch -source build_signals.tcl -tclargs <your_zynq_project.xpr>"
    exit 1
}
set src_xpr [file normalize [lindex $argv 0]]
set here    [file dirname [file normalize [info script]]]
set out     $here/vivado
file mkdir $out

# ---- copy the project ----
open_project $src_xpr
save_project_as signals $out/signals -force

# ---- add the RTL and the 1/x table ----
add_files -norecurse [glob $here/rtl/*.v]
add_files -norecurse $here/rtl/recip_rom.mem
update_compile_order -fileset sources_1

# ---- block design: add signals_axi and connect it to the PS ----
set bd_file [lindex [get_files -filter {FILE_TYPE == "Block Designs"}] 0]
if {$bd_file eq ""} { error "no block design in $src_xpr" }
open_bd_design $bd_file

set ps [get_bd_cells -filter {VLNV =~ "*processing_system7*"}]
if {$ps eq ""} { error "no Zynq processing system in $bd_file" }
set_property CONFIG.PCW_USE_M_AXI_GP0 1 $ps

if {[get_bd_cells -quiet signals_axi_0] eq ""} {
    create_bd_cell -type module -reference signals_axi signals_axi_0
}
apply_bd_automation -rule xilinx.com:bd_rule:axi4 -config [list \
    Clk_master {Auto} Clk_slave {Auto} Clk_xbar {Auto} \
    Master "$ps/M_AXI_GP0" Slave {/signals_axi_0/s_axi} \
    ddr_seg {Auto} intc_ip {Auto} master_apm {0}] \
    [get_bd_intf_pins signals_axi_0/s_axi]

assign_bd_address
set seg [get_bd_addr_segs -of_objects [get_bd_addr_spaces $ps/Data] -filter {NAME =~ "*signals_axi*"}]
set base [get_property OFFSET $seg]
puts "signals_axi is at $base"

validate_bd_design
save_bd_design
generate_target all [get_files $bd_file]

# ---- address header for the ARM program ----
file mkdir $here/sw
set fh [open $here/sw/signals_addr.h w]
puts $fh "/* Written by build_signals.tcl: where Vivado put signals_axi. */"
puts $fh "#define SIGNALS_BASE $base"
close $fh

# ---- build ----
reset_run synth_1
launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] ne "100%"} {
    error "implementation failed: see $out/signals/signals.runs/impl_1"
}
set bit [lindex [glob [get_property DIRECTORY [get_runs impl_1]]/*.bit] 0]
file copy -force $bit $out/signals.bit
write_hw_platform -fixed -include_bit -force $out/signals.xsa

set wns [get_property STATS.WNS [get_runs impl_1]]
puts "Worst negative slack: $wns ns"
if {$wns < 0} {
    puts "WARNING: timing not met at the current FCLK_CLK0. Lower FCLK_CLK0 (e.g. 50 MHz)"
    puts "         in the PS settings of your project and run this again."
}
puts "Done: $out/signals.xsa, $out/signals.bit, $here/sw/signals_addr.h"
