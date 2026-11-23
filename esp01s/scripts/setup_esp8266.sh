#!/usr/bin/env bash
# Sets up what the ESP-01S firmware builds with: Espressif's ESP8266_RTOS_SDK,
# its compiler (xtensa-lx106-elf, GCC 8.4.0) and a Python for the SDK's tools.
# Safe to run again: steps that are done already are skipped.
#
#   esp01s/scripts/setup_esp8266.sh [DIR]        (default: ~/esp8266, about 1 GB)
#
# The SDK's Python tools date from 2021 (they want pyparsing < 2.4), so they
# get a Python 3.8 of their own, from uv (sudo snap install astral-uv
# --classic) or, failing that, the system's python3.
set -euo pipefail

SDK_REV=v3.4
SDK_URL=https://github.com/espressif/ESP8266_RTOS_SDK.git
TOOLCHAIN=xtensa-lx106-elf-gcc8_4_0-esp-2020r3-linux-amd64.tar.gz
TOOLCHAIN_URL=https://dl.espressif.com/dl/$TOOLCHAIN
# The hash of the file as downloaded on 2026-11-21.
TOOLCHAIN_SHA256=0a1804b5e2231c6db8b72af6bc2a0f9a5b6994cfba29956d412651109f13fe7e
DIR=${1:-$HOME/esp8266}

mkdir -p "$DIR"

# Only the SDK's own submodules, not theirs: libcoap's tinydtls points at a
# server that no longer exists, and nothing here uses CoAP.
if [ ! -d "$DIR/ESP8266_RTOS_SDK/.git" ]; then
    git clone --branch "$SDK_REV" --depth 1 "$SDK_URL" "$DIR/ESP8266_RTOS_SDK"
fi
git -C "$DIR/ESP8266_RTOS_SDK" submodule update --init --depth 1

# An SDK bug, still in its release/v3.4 and master branches (checked 2026-11-21): with the
# console set to "None", the bootloader sets the console's baud rate from a setting that then does
# not exist, and does not compile.  The firmware needs "None" (UART0 is the FPGA's line), so the
# bootloader is made to leave the rate alone in that case.
BOOT_INIT=$DIR/ESP8266_RTOS_SDK/components/bootloader_support/src/bootloader_init.c
if grep -q '^#if ESP8266_MODIFY_UART_BAUDRATE$' "$BOOT_INIT"; then
    sed -i 's|^#if ESP8266_MODIFY_UART_BAUDRATE$|#if ESP8266_MODIFY_UART_BAUDRATE \&\& !defined(CONFIG_ESP_CONSOLE_UART_NONE)  /* hft_fpga esp01s */|' "$BOOT_INIT"
fi

if [ ! -x "$DIR/xtensa-lx106-elf/bin/xtensa-lx106-elf-gcc" ]; then
    curl -fL --retry 3 -o "$DIR/$TOOLCHAIN" "$TOOLCHAIN_URL"
    got=$(sha256sum "$DIR/$TOOLCHAIN" | cut -d' ' -f1)
    if [ -n "$TOOLCHAIN_SHA256" ] && [ "$got" != "$TOOLCHAIN_SHA256" ]; then
        echo "$TOOLCHAIN: SHA-256 $got, expected $TOOLCHAIN_SHA256" >&2
        rm -f "$DIR/$TOOLCHAIN"
        exit 1
    fi
    echo "$TOOLCHAIN: SHA-256 $got"
    tar -xzf "$DIR/$TOOLCHAIN" -C "$DIR"
    rm -f "$DIR/$TOOLCHAIN"
fi

if [ ! -x "$DIR/venv/bin/python" ]; then
    if command -v uv >/dev/null; then
        uv venv --python 3.8 "$DIR/venv"
    else
        python3 -m venv "$DIR/venv"
    fi
fi
if command -v uv >/dev/null; then
    uv pip install --quiet --python "$DIR/venv/bin/python" -r "$DIR/ESP8266_RTOS_SDK/requirements.txt"
else
    "$DIR/venv/bin/python" -m pip install --quiet -r "$DIR/ESP8266_RTOS_SDK/requirements.txt"
fi

"$DIR/xtensa-lx106-elf/bin/xtensa-lx106-elf-gcc" --version | head -1
echo "ESP8266_RTOS_SDK $SDK_REV is ready in $DIR.  esp01s/scripts/build.sh builds the firmware."
