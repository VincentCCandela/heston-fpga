vlib modelsim_lib/work
vlib modelsim_lib/msim

vlib modelsim_lib/msim/xil_defaultlib

vmap xil_defaultlib modelsim_lib/msim/xil_defaultlib

vlog -work xil_defaultlib -64 -incr -mfcu  "+incdir+../../../../../../../../../2026.1/data/rsb/busdef" "+incdir+../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/hdl/verilog" "+incdir+../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/hdl" \
"../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/sim/vio_0.v" \


vlog -work xil_defaultlib \
"glbl.v"

