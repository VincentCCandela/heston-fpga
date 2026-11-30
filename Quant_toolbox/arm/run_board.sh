#!/bin/bash
# Programs the FPGA, sets up the ARM, loads quote_app.elf and starts it.
# Run after build_quote_app.py, with the board plugged in and Vivado's
# Hardware Manager closed:
#     ./run_board.sh
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="$HERE/vitis_ws"
BIT="$(ls "$HERE"/quote_hw/*.bit | head -1)"
INIT="$HERE/quote_hw/ps7_init.tcl"
ELF="$WS/quote_app/build/quote_app.elf"

for f in "$BIT" "$INIT" "$ELF"; do
    [ -f "$f" ] || { echo "missing: $f  (run build_quote_app.py first)"; exit 1; }
done

xsdb <<EOF
connect
targets -set -nocase -filter {name =~ "*APU*"}
rst -system
after 1000
fpga -file {$BIT}
targets -set -nocase -filter {name =~ "*APU*"}
source {$INIT}
ps7_init
ps7_post_config
targets -set -nocase -filter {name =~ "*Cortex-A9*#0"}
rst -processor
dow {$ELF}
con
puts "quote_app is running"
disconnect
EOF
