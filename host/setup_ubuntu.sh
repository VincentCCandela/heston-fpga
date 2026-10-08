#!/usr/bin/env bash
# One-time set-up of an Ubuntu computer for the board.  Written for Ubuntu 24.04.
#
#   ./host/setup_ubuntu.sh --check     change nothing, report what is there and what is missing
#   ./host/setup_ubuntu.sh             install what is missing (asks for your password where root is needed)
#   ./host/setup_ubuntu.sh --blaster   ... and also allow programming the board without root (Quartus' USB-Blaster)
#
# What it sets up
#   1. Python packages, from Ubuntu's own archive (no pip, no virtual environment):
#        python3-numpy python3-scipy   the models and the calibration
#        python3-serial                the USB link to the board
#        python3-websockets            live trade feeds
#        python3-matplotlib            plots (optional)
#   2. Access to the board's data port.  The board's UART-to-USB socket is an FT232R bridge and
#      shows up as /dev/ttyUSB<n>, which only root and the group "dialout" may open.  A udev rule
#      hands it to whoever sits at the computer, and you are added to "dialout" for remote logins.
#   3. The bridge's latency timer: 1 ms instead of 16 ms.  (The host programs also ask for this
#      every time they open the port; the rule makes it the default.)
#
# The computer is the board's network card: market data comes in over your internet connection,
# goes to the board through this USB port, and the results come back the same way.
set -u

MODE=install
BLASTER=0
for a in "$@"; do
    case "$a" in
        --check)   MODE=check ;;
        --blaster) BLASTER=1 ;;
        -h|--help) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option $a (try --help)"; exit 2 ;;
    esac
done

RULES=/etc/udev/rules.d/60-heston-fpga.rules
todo=0
say()  { printf '%s\n' "$*"; }
ok()   { printf '  ok       %s\n' "$*"; }
miss() { printf '  MISSING  %s\n' "$*"; todo=$((todo + 1)); }
note() { printf '  note     %s\n' "$*"; }

# ---- the system ----------------------------------------------------------------------------
say "System"
if [ -r /etc/os-release ]; then
    . /etc/os-release
    if [ "${ID:-}" = "ubuntu" ] && [ "${VERSION_ID:-}" = "24.04" ]; then
        ok "${PRETTY_NAME}"
    else
        note "${PRETTY_NAME:-unknown system}: this script was written for Ubuntu 24.04; package names may differ"
    fi
fi
PY=$(command -v python3 || true)
if [ -z "$PY" ]; then
    miss "python3"
else
    ok "python3 is $PY ($($PY -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])'))"
    [ "$PY" = /usr/bin/python3 ] || note "that is not Ubuntu's own python3: packages installed with apt are for /usr/bin/python3"
fi

# ---- Python packages -------------------------------------------------------------------------
say "Python packages"
need=""
check_mod() {      # module, apt package, optional?
    if [ -n "$PY" ] && "$PY" -c "import $1" 2>/dev/null; then
        ok "$1 $("$PY" -c "import $1; print(getattr($1, '__version__', ''))" 2>/dev/null)"
    elif [ "${3:-}" = optional ]; then
        note "$1 is not installed (optional, for plots): sudo apt install $2"
    else
        miss "$1  (apt package $2)"
        need="$need $2"
    fi
}
check_mod numpy python3-numpy
check_mod scipy python3-scipy
check_mod serial python3-serial
check_mod websockets python3-websockets
check_mod matplotlib python3-matplotlib optional
if [ -n "$need" ] && [ "$MODE" = install ]; then
    say "  installing:$need"
    sudo apt-get update -qq && sudo apt-get install -y $need && todo=$((todo - $(echo $need | wc -w)))
fi

# ---- access to the serial port ----------------------------------------------------------------
say "Access to the board's data port"
want_rules() {
    cat <<'EOF'
# Terasic Cyclone V GX Starter Kit: the FT232R behind the board's UART-to-USB socket.
# Written by host/setup_ubuntu.sh.
# The port belongs to whoever is logged in at the computer, and to the group dialout.
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", TAG+="uaccess", GROUP="dialout", MODE="0660"
# Replies are handed to the computer after 1 ms instead of 16 ms.
ACTION=="add", SUBSYSTEM=="usb-serial", DRIVER=="ftdi_sio", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", ATTR{latency_timer}="1"
EOF
    if [ "$BLASTER" = 1 ]; then
        cat <<'EOF'
# USB-Blaster and USB-Blaster II (the board's programming socket), as in Intel's notes for Quartus on Linux.
SUBSYSTEM=="usb", ATTR{idVendor}=="09fb", ATTR{idProduct}=="6001", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="09fb", ATTR{idProduct}=="6002", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="09fb", ATTR{idProduct}=="6003", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="09fb", ATTR{idProduct}=="6010", MODE="0666"
SUBSYSTEM=="usb", ATTR{idVendor}=="09fb", ATTR{idProduct}=="6810", MODE="0666"
EOF
    fi
}
if [ -r "$RULES" ] && [ "$(want_rules)" = "$(cat "$RULES")" ]; then
    ok "udev rule $RULES"
elif [ "$MODE" = install ]; then
    say "  writing $RULES"
    if want_rules | sudo tee "$RULES" >/dev/null && sudo udevadm control --reload-rules && sudo udevadm trigger; then
        ok "udev rule $RULES (unplug the board's UART-to-USB cable and plug it in again)"
    else
        miss "udev rule $RULES could not be written"
    fi
else
    miss "udev rule $RULES$([ -r "$RULES" ] && echo ' (present, but not what this script writes)')"
fi
ME=${SUDO_USER:-${USER:-$(id -un)}}
if id -nG "$ME" 2>/dev/null | tr ' ' '\n' | grep -qx dialout; then
    ok "$ME is in the group dialout"
elif [ "$ME" = root ]; then
    ok "running as root"
elif [ "$MODE" = install ]; then
    if sudo usermod -aG dialout "$ME"; then
        ok "$ME added to the group dialout - log out and in again for it to take effect"
    else
        miss "$ME could not be added to the group dialout"
    fi
else
    miss "$ME is not in the group dialout  (sudo usermod -aG dialout $ME, then log out and in)"
fi

# ---- what is plugged in ---------------------------------------------------------------------------
say "On USB right now"
bridge=0
blaster=0
for d in /sys/bus/usb/devices/*; do
    [ -r "$d/idVendor" ] || continue
    id="$(cat "$d/idVendor"):$(cat "$d/idProduct")"
    case "$id" in
        0403:6001) bridge=$((bridge + 1)) ;;
        09fb:*)    blaster=$((blaster + 1)) ;;
    esac
done
if [ "$bridge" -gt 0 ]; then
    ok "FT232R bridge (0403:6001): the board's UART-to-USB socket is connected"
else
    note "no FT232R bridge (0403:6001): the board's UART-to-USB socket is not connected to this computer"
fi
[ "$blaster" -gt 0 ] && ok "USB-Blaster (09fb): the board's programming socket is connected"
ports=""
for p in /dev/ttyUSB*; do
    [ -e "$p" ] || continue
    v=$(udevadm info -q property -n "$p" 2>/dev/null | sed -n 's/^ID_VENDOR_ID=//p')
    m=$(udevadm info -q property -n "$p" 2>/dev/null | sed -n 's/^ID_MODEL_ID=//p')
    [ "$v:$m" = "0403:6001" ] || continue
    ports="$ports $p"
    if [ -r "$p" ] && [ -w "$p" ]; then
        lat=""
        l="/sys/bus/usb-serial/devices/$(basename "$p")/latency_timer"
        [ -r "$l" ] && lat=", latency timer $(cat "$l") ms"
        ok "$p can be opened by you$lat"
    else
        miss "$p exists but you may not open it (group dialout / udev rule above; then replug or log in again)"
    fi
done
if [ "$bridge" -gt 0 ] && [ -z "$ports" ]; then
    miss "the bridge is on USB but has no /dev/ttyUSB port"
    note "see what the kernel says:  sudo dmesg | grep -i -e ftdi -e ttyUSB -e brltty"
    if dpkg -s brltty >/dev/null 2>&1; then
        note "the braille service brltty is installed and is known to take USB serial bridges away: sudo apt remove brltty"
    fi
fi

say ""
if [ "$todo" -gt 0 ]; then
    if [ "$MODE" = check ]; then
        say "$todo thing(s) missing.  Run ./host/setup_ubuntu.sh without --check to set them up."
    else
        say "$todo thing(s) still missing - see above."
    fi
    exit 1
fi
say "Ready.  Next:"
say "  python3 host/selftest.py --quick      # the host software on the simulator (two minutes, no board needed)"
say "  python3 host/board_check.py           # the board against the simulator, word for word"
say "  python3 host/price.py                 # fetch an option chain, price it on the board"
exit 0
