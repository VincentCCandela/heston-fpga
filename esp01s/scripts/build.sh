#!/usr/bin/env bash
# Builds the ESP-01S firmware: the stock build (Alpaca's quotes for US stocks' options) by default, or the bitcoin
# build (Deribit's BTC options, esp01s/main/feeds_btc.h) with HFT_FEED=btc.
#
#   esp01s/scripts/build.sh [idf.py target ...]                    (default: build)  -> esp01s/build/
#   HFT_FEED=btc esp01s/scripts/build.sh [idf.py target ...]                         -> esp01s/build_btc/
#
# The images land in the build's folder: bootloader/bootloader.bin,
# partition_table/partition-table.bin and hft_esp01s.bin, which
# esp01s/scripts/flash.py writes (--build esp01s/build_btc for the bitcoin
# build).  The SDK's settings file is kept there too (sdkconfig, made from
# sdkconfig.defaults; the bitcoin build starts from the stock build's);
# `build.sh menuconfig` changes it, `rm -r esp01s/build` starts over.  Set
# ESP8266_DIR if setup_esp8266.sh put the SDK somewhere other than ~/esp8266.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
ESP=${ESP8266_DIR:-$HOME/esp8266}
[ -d "$ESP/ESP8266_RTOS_SDK" ] || { echo "no SDK in $ESP: run esp01s/scripts/setup_esp8266.sh first" >&2; exit 1; }
export IDF_PATH=$ESP/ESP8266_RTOS_SDK
export PATH=$ESP/xtensa-lx106-elf/bin:$ESP/venv/bin:$PATH
unset PYTHONPATH

FEED=${HFT_FEED:-stocks}
case "$FEED" in
    stocks) B="$HERE/build" ;;
    btc)    B="$HERE/build_btc" ;;
    *)      echo "HFT_FEED: stocks (the default) or btc" >&2; exit 1 ;;
esac
mkdir -p "$B"
[ -f "$B/sdkconfig" ] || cp "$HERE/build/sdkconfig" "$B/sdkconfig" 2>/dev/null || : > "$B/sdkconfig"
cd "$HERE"
# The SDK (2021) has CMake files that ask for versions CMake 4 no longer emulates by default.
exec python "$IDF_PATH/tools/idf.py" -B "$B" -D SDKCONFIG="$B/sdkconfig" -D HFT_FEED="$FEED" \
    -D CMAKE_POLICY_VERSION_MINIMUM=3.5 "${@:-build}"
