transcript off
onbreak {quit -force}
onerror {quit -force}
transcript on

vlib work
vlib riviera/xil_defaultlib

vmap xil_defaultlib riviera/xil_defaultlib

vlog -work xil_defaultlib  -incr -v2k5 "+incdir+../../../../../../../../../2026.1/data/rsb/busdef" "+incdir+../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/hdl/verilog" "+incdir+../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/hdl" -l xil_defaultlib \
"../../../../RandomNumberGenerator.gen/sources_1/ip/vio_0/sim/vio_0.v" \


vlog -work xil_defaultlib \
"glbl.v"

