#!/usr/bin/env bash
# Builds the ESP-01S firmware.
#
#   esp01s/scripts/build.sh [idf.py target ...]      (default: build)
#
# The images land in esp01s/build/: bootloader/bootloader.bin,
# partition_table/partition-table.bin and hft_esp01s.bin, which
# esp01s/scripts/flash.py writes.  The SDK's settings file is kept there too
# (build/sdkconfig, made from sdkconfig.defaults); `build.sh menuconfig`
# changes it, `rm -r esp01s/build` starts over.  Set ESP8266_DIR if
# setup_esp8266.sh put the SDK somewhere other than ~/esp8266.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
ESP=${ESP8266_DIR:-$HOME/esp8266}
[ -d "$ESP/ESP8266_RTOS_SDK" ] || { echo "no SDK in $ESP: run esp01s/scripts/setup_esp8266.sh first" >&2; exit 1; }
export IDF_PATH=$ESP/ESP8266_RTOS_SDK
export PATH=$ESP/xtensa-lx106-elf/bin:$ESP/venv/bin:$PATH
unset PYTHONPATH

mkdir -p "$HERE/build"
[ -f "$HERE/build/sdkconfig" ] || : > "$HERE/build/sdkconfig"
cd "$HERE"
# The SDK (2021) has CMake files that ask for versions CMake 4 no longer emulates by default.
exec python "$IDF_PATH/tools/idf.py" -B "$HERE/build" -D SDKCONFIG="$HERE/build/sdkconfig" \
    -D CMAKE_POLICY_VERSION_MINIMUM=3.5 "${@:-build}"
