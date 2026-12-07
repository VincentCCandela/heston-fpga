#!/usr/bin/env python3
"""Writes the ESP-01S: its firmware (esp01s/build/, from scripts/build.sh)
and its settings - the Wi-Fi network and password, the module's name.

    esp01s/scripts/flash.py --ssid MyNetwork                    # firmware and settings; asks for the password
    esp01s/scripts/flash.py --ssid OtherNetwork --settings-only # another network, same firmware
    esp01s/scripts/flash.py --firmware-only                     # new firmware, the settings kept
    esp01s/scripts/flash.py --ssid MyNetwork --dry-run          # what it would do, without a module
    esp01s/scripts/flash.py --ssid MyNetwork --fetch SOFI,F,AMC,INTC,PFE,T              # the stock fetcher (Alpaca keys)
    esp01s/scripts/flash.py --ssid MyNetwork --fetch --build esp01s/build_btc           # the bitcoin fetcher (no keys)

With the module's USB adapter (a CH340 stick with a Flash Boot / Download
switch, such as the Inland one Micro Center sells it with):
  1. The module in the adapter the right way round (esp01s/README.md).
  2. Switch on Download, then plug the adapter into the computer.
  3. Run this.  It finds the adapter by itself (or give --port).
  4. Switch on Flash Boot, unplug the adapter and plug it in again: the
     module starts what was written.

Through the C5G, with the module wired to it (the bitstream must be this
repository's, with the ESP-01S link: rtl/top/esp_link.v):
  1. Flip SW1 up.  The C5G restarts the module into its bootloader and joins
     the board's UART-to-USB socket straight to it (LEDG6 lights).
  2. Run this.  It finds the C5G's FT232R by itself (or give --port).
  3. Flip SW1 down: the module restarts with what was written.

Either way its blue LED then says how Wi-Fi is doing (esp01s/README.md); as the
board's fetcher (--fetch) it stays off.
With any other 3.3 V USB-serial adapter: hold GPIO0 low while the module
powers up, then run this with --port; one that wires DTR and RTS to GPIO0
and RST does that by itself with --before default_reset.

The password comes from --password, from $HFT_WIFI_PASSWORD, or is asked
for.  It goes only to the module, through a temporary file that is deleted
again - never into the repository or the build.  So do the Alpaca keys, from
~/.config/lsv/alpaca.env, the environment, or asked for.

On a Mac (or any computer without the SDK), --settings-only through the C5G
needs only Python 3 and esptool from pip:

    python3 -m venv ~/hft-venv
    ~/hft-venv/bin/pip install "esptool<5" pyserial
    ~/hft-venv/bin/python esp01s/scripts/flash.py --settings-only --ssid eduroam \
        --user yourname@bu.edu --fetch SOFI,F,AMC,INTC,PFE,T
"""
from __future__ import annotations

import argparse
import csv
import getpass
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ESP01S = os.path.dirname(HERE)
BUILD = os.path.join(ESP01S, "build")
FT232R = (0x0403, 0x6001)       # the C5G's UART-to-USB socket: flashing through the board (SW1 up)
CH340 = (0x1a86, 0x7523)        # the module's own USB adapter
WHAT = {FT232R: "the C5G's UART-to-USB socket (FT232R)", CH340: "a CH340, the module's USB adapter"}
SETTINGS_SIZE = 4096
DEFAULT_HOST, DEFAULT_PORT = "hft-c5g", 8266


ALPACA_ENV = os.path.expanduser("~/.config/lsv/alpaca.env")


def alpaca_keys(required=True):
    """The Alpaca keys as lsv/host/lsvfpga/alpaca.py reads them: the file's KEY=VALUE lines, then the
    environment's over them, as (key, secret).  Never printed.  None when they are not there and not required."""
    cfg = {}
    if os.path.exists(ALPACA_ENV):
        if os.stat(ALPACA_ENV).st_mode & 0o077:
            sys.exit(f"{ALPACA_ENV} can be read by others: chmod 600 {ALPACA_ENV}")
        with open(ALPACA_ENV) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    for k in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    if not cfg.get("ALPACA_KEY_ID") or not cfg.get("ALPACA_SECRET_KEY"):
        if not required:
            return None
        if sys.stdin.isatty():
            key = input("Alpaca API key ID: ").strip()
            secret = getpass.getpass("Alpaca secret key (not shown): ").strip()
            if key and secret:
                return key, secret
        sys.exit(f"--fetch needs the Alpaca keys: ALPACA_KEY_ID and ALPACA_SECRET_KEY in {ALPACA_ENV} or the "
                 "environment, or typed when asked")
    return cfg["ALPACA_KEY_ID"], cfg["ALPACA_SECRET_KEY"]


def build_feed(build: str) -> str:
    """The market a firmware build fetches: 'btc' for the bitcoin build (HFT_FEED=btc scripts/build.sh), else
    'stocks', from the build's CMake cache."""
    try:
        with open(os.path.join(build, "CMakeCache.txt")) as f:
            for line in f:
                m = re.match(r"HFT_FEED(?::\w+)?=(\w+)", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return "stocks"


def settings_image(ssid: str, psk: str, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, fetch=None,
                   user: str | None = None, anon: str | None = None, nocheck: bool = False) -> bytes:
    """The settings partition (esp01s/main/config.h); raises ValueError for
    values the module would refuse.  fetch: (symbols, minutes, key, secret) for the board's fetcher; the bitcoin
    firmware reads only fetch=1, so its symbols may be empty and its key and secret None (nothing written).
    user: a WPA2-Enterprise network's login (eduroam: yourname@bu.edu), psk then its password; anon its outer
    identity; nocheck: the login server's certificate not checked (main/wifi.c)."""
    s = ssid.encode("utf-8")
    printable = lambda v: all(32 <= ord(c) < 127 for c in v)    # noqa: E731
    if not 1 <= len(s) <= 32 or b"\n" in s or b"\0" in s:
        raise ValueError("the network name must be 1 to 32 bytes, without a newline")
    if user:
        if not (len(user) <= 64 and printable(user)) or (anon and not (len(anon) <= 64 and printable(anon))):
            raise ValueError("the login (and the outer identity) must be 1 to 64 printable ASCII characters")
        if not (1 <= len(psk) <= 96 and printable(psk)):
            raise ValueError("the login's password must be 1 to 96 printable ASCII characters")
    elif anon or nocheck:
        raise ValueError("--anon and --no-cert-check go with --user (a network with a login)")
    elif psk and not (8 <= len(psk) <= 63 and printable(psk)) and not re.fullmatch(r"[0-9a-fA-F]{64}", psk):
        raise ValueError("a Wi-Fi password is 8 to 63 printable ASCII characters (or the 64-hex-digit key); "
                         "leave it empty for an open network")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,29}[a-z0-9])?", host):
        raise ValueError("the name must be 1 to 31 of a-z, 0-9 and '-', not starting or ending with '-'")
    if not 1 <= port <= 65535 or port == 80:
        raise ValueError("the link port must be 1 to 65535, and not 80 (the status page)")
    extra = b""
    if fetch is not None:
        syms, every, key, secret = fetch
        if syms and (len(syms) > 6 or not all(re.fullmatch(r"[A-Z.]{1,7}", x) for x in syms)):
            raise ValueError("--fetch: 1 to 6 symbols of 1 to 7 capital letters, comma-separated")
        if not 1 <= every <= 240:
            raise ValueError("--every: 1 to 240 minutes")
        if (key is None) != (secret is None):
            raise ValueError("the Alpaca key and secret go together")
        for name, v, n in (("key", key, 64), ("secret", secret, 96)):
            if v is not None and (not 1 <= len(v) <= n or not all(32 < ord(c) < 127 for c in v)):
                raise ValueError(f"the Alpaca {name} is not 1 to {n} printable characters")
        extra = b"fetch=1\nevery=" + str(every).encode() + b"\n"
        if syms:
            extra += b"symbols=" + ",".join(syms).encode() + b"\n"
        if key is not None:
            extra += b"apca_key=" + key.encode() + b"\napca_secret=" + secret.encode() + b"\n"
    login = b""
    if user:
        login = b"user=" + user.encode() + b"\n" + (b"anon=" + anon.encode() + b"\n" if anon else b"") \
            + (b"nocheck=1\n" if nocheck else b"")
    text = b"HFTCFG 1\nssid=" + s + b"\npsk=" + psk.encode("ascii") + b"\n" + login + b"host=" + host.encode() \
        + b"\nport=" + str(port).encode() + b"\n" + extra + b"end\n\0"
    return text + b"\xff" * (SETTINGS_SIZE - len(text))


def partitions() -> dict:
    """name -> (offset, size), from esp01s/partitions.csv."""
    out = {}
    with open(os.path.join(ESP01S, "partitions.csv")) as f:
        for row in csv.reader(l for l in f if l.strip() and not l.lstrip().startswith("#")):
            row = [c.strip() for c in row]
            out[row[0]] = (int(row[3], 0), int(row[4], 0))
    return out


def build_images(build=BUILD):
    """(esptool's flash options, [(offset, path)]) from the build's flash_project_args."""
    path = os.path.join(build, "flash_project_args")
    if not os.path.exists(path):
        sys.exit(f"no firmware in {build}: run esp01s/scripts/build.sh first")
    opts, images = [], []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if parts and parts[0].startswith("--"):
                opts += parts
            elif len(parts) == 2:
                images.append((int(parts[0], 0), os.path.join(build, parts[1])))
    for _, p in images:
        if not os.path.exists(p):
            sys.exit(f"{p} is missing: run esp01s/scripts/build.sh")
    return opts, sorted(images)


def comports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    return list_ports.comports()


def port_kind(device: str):
    """FT232R, CH340 or None for the port `device` (a /dev/serial/by-id/ link is fine)."""
    ports = comports() or []
    real = os.path.realpath(device)
    for p in ports:
        if os.path.realpath(p.device) == real and (p.vid, p.pid) in WHAT:
            return (p.vid, p.pid)
    return None


def find_port() -> str:
    ports = comports()
    if ports is None:
        sys.exit("pyserial is missing (python3 -m pip install pyserial; Ubuntu: sudo apt install python3-serial), "
                 "so give the port with --port")
    cands = sorted((p.device, (p.vid, p.pid)) for p in ports if (p.vid, p.pid) in WHAT)
    others = sorted(f"{p.device} ({p.vid:04x}:{p.pid:04x})" for p in ports
                    if p.vid is not None and (p.vid, p.pid) not in WHAT)
    if len(cands) == 1:
        dev, kind = cands[0]
        print(f"port: {dev}, {WHAT[kind]}")
        return dev
    if not cands:
        sys.exit("neither the module's USB adapter (a CH340) nor the C5G's UART-to-USB socket (an FT232R) is on USB"
                 + (f"; other serial ports, named with --port: {', '.join(others)}" if others else ""))
    sys.exit("more than one way to the module is plugged in: " + "; ".join(f"{d} is {WHAT[k]}" for d, k in cands)
             + ".  Name the one to use with --port")


def esptool() -> list:
    """The SDK's esptool (esp01s/scripts/setup_esp8266.sh), else one installed with pip for this Python (a Mac)."""
    esp = os.environ.get("ESP8266_DIR", os.path.expanduser("~/esp8266"))
    py = os.path.join(esp, "venv", "bin", "python")
    tool = os.path.join(esp, "ESP8266_RTOS_SDK", "components", "esptool_py", "esptool", "esptool.py")
    if os.path.exists(py) and os.path.exists(tool):
        return [py, tool]
    try:
        import esptool as _esptool  # noqa: F401
    except ImportError:
        sys.exit(f"no esptool: neither the SDK's in {esp} (esp01s/scripts/setup_esp8266.sh) nor one installed with "
                 "pip (python3 -m pip install \"esptool<5\" pyserial)")
    return [sys.executable, "-m", "esptool"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ssid", help="the Wi-Fi network (2.4 GHz; the ESP8266 has no 5 GHz)")
    ap.add_argument("--password", help="its password (default: $HFT_WIFI_PASSWORD, or asked for)")
    ap.add_argument("--open-network", action="store_true", help="the network has no password")
    ap.add_argument("--user", help="a network with a login (WPA2-Enterprise, e.g. eduroam): the login, e.g. "
                    "yourname@bu.edu; the password is then the login's.  More networks can be added on the module's "
                    "setup page (esp01s/README.md); --ssid replaces those saved there")
    ap.add_argument("--anon", help="with --user: the outer identity, if the network wants one (default the login)")
    ap.add_argument("--no-cert-check", action="store_true", help="with --user: do not check the login server's "
                    "certificate (by default checked against the USERTrust roots, esp01s/main/eap_roots.h)")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"the module's name: <name>.local (default {DEFAULT_HOST})")
    ap.add_argument("--link-port", type=int, default=DEFAULT_PORT, help=f"TCP port of the link (default {DEFAULT_PORT})")
    ap.add_argument("--fetch", metavar="SYMBOLS", nargs="?", const="",
                    help="the board's fetcher (docs/all_on_board.md).  The stock build: these underlyings, "
                    "comma-separated (SOFI,F,AMC,INTC,PFE,T), every --every minutes while the market is open, with the "
                    f"Alpaca keys from {ALPACA_ENV} or the environment (never shown).  The bitcoin build (--build "
                    "esp01s/build_btc): BTC from Deribit, no symbols or keys needed; any found are written too, for the "
                    "stock firmware later")
    ap.add_argument("--every", type=int, default=15, help="the fetcher's minutes between cycles (default 15)")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--settings-only", action="store_true", help="write only the settings")
    what.add_argument("--firmware-only", action="store_true", help="write only the firmware, keep the settings")
    ap.add_argument("--build", default=BUILD, help="the firmware's build folder: esp01s/build, the stock build (the "
                    "default), or esp01s/build_btc, the bitcoin build (HFT_FEED=btc esp01s/scripts/build.sh)")
    ap.add_argument("--port", help="serial port (default: the C5G's FT232R)")
    ap.add_argument("--baud", type=int, default=460800, help="flashing speed (default 460800)")
    ap.add_argument("--before", choices=["no_reset", "default_reset"], default="no_reset",
                    help="no_reset: the module is already in its bootloader (SW1 up on the C5G; default); "
                         "default_reset: an adapter that resets it through DTR and RTS")
    ap.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")
    args = ap.parse_args()

    if not args.firmware_only and not args.ssid:
        ap.error("--ssid is needed (or --firmware-only to keep the settings the module has)")
    parts = partitions()
    writes = []                                   # (offset, path, what)
    opts = []
    if not args.settings_only:
        opts, images = build_images(args.build)
        writes += [(off, p, os.path.relpath(p, ESP01S)) for off, p in images]
    temps = []                                    # files to delete, whatever happens
    try:
        if args.ssid:
            if args.open_network:
                psk = ""
            else:
                psk = args.password if args.password is not None else os.environ.get("HFT_WIFI_PASSWORD")
                if psk is None:
                    who = f" for {args.user}" if args.user else ""
                    psk = "" if args.dry_run else getpass.getpass(f"password of {args.ssid!r}{who} (not shown): ")
            fetch = None
            feed = build_feed(args.build)
            if args.fetch is not None:
                syms = [x.strip().upper() for x in args.fetch.split(",") if x.strip()]
                if feed == "btc":                  # the bitcoin firmware reads only fetch=1 (main/fetch.c fetch_start)
                    keys = alpaca_keys(required=False)
                else:
                    if not syms:
                        sys.exit("--fetch: the stock build needs the symbols, e.g. --fetch SOFI,F,AMC,INTC,PFE,T")
                    keys = alpaca_keys(required=not args.dry_run) or ("PKDRYRUN", "dry-run")
                key, secret = keys if keys else (None, None)
                fetch = (syms, args.every, key, secret)
            try:
                img = settings_image(args.ssid, psk if psk or not args.dry_run or not args.user else "x", args.host,
                                     args.link_port, fetch, args.user, args.anon, args.no_cert_check)
            except ValueError as e:
                sys.exit(f"settings: {e}")
            off, size = parts["hftcfg"]
            fd, tmp = tempfile.mkstemp(prefix="hftcfg-", suffix=".bin")      # readable by this user only
            temps.append(tmp)
            with os.fdopen(fd, "wb") as f:
                f.write(img)
            what = f"settings: network {args.ssid!r}" + (f" (login {args.user})" if args.user else "") \
                + f", name {args.host}, port {args.link_port}"
            if fetch and feed == "btc":
                what += ("; fetching BTC from Deribit (no Alpaca keys needed"
                         + ("; the ones found written too, for the stock firmware, not shown" if fetch[2] else "") + ")")
            elif fetch:
                what += f"; fetching {','.join(fetch[0])} every {fetch[1]} min (the Alpaca keys: not shown)"
            writes.append((off, tmp, what))
        if not args.settings_only and not args.firmware_only:
            # a fresh nvs, so that nothing a previous firmware left there (an AT firmware, say) gets read
            off, size = parts["nvs"]
            fd, blank = tempfile.mkstemp(prefix="nvs-", suffix=".bin")
            temps.append(blank)
            with os.fdopen(fd, "wb") as f:
                f.write(b"\xff" * size)
            writes.append((off, blank, "nvs, blank"))
        writes.sort()
        port = args.port or ("PORT" if args.dry_run else find_port())
        cmd = esptool() + ["--chip", "esp8266", "--port", port, "--baud", str(args.baud), "--before", args.before,
                           "--after", "no_reset", "write_flash"] + (opts or ["--flash_size", "1MB"])
        for off, p, _ in writes:
            cmd += [hex(off), p]

        kind = None if args.dry_run and not args.port else port_kind(port)
        print(f"writing to the ESP-01S on {port}:")
        for off, _, w in writes:
            print(f"  0x{off:05x}  {w}")
        if args.dry_run:
            print("dry run; the command would be:\n  " + " ".join(cmd))
            return
        if args.before == "no_reset":
            print({CH340: "(the module must be in its bootloader: the adapter's switch on Download when it was plugged in)",
                   FT232R: "(the module must be in its bootloader: SW1 up on the C5G, LEDG6 lit)"}.get(
                       kind, "(the module must be in its bootloader: GPIO0 low when it started)"))
        res = subprocess.run(cmd)
        if res.returncode != 0:
            sys.exit("esptool failed.  " + {
                CH340: "With the USB adapter: set its switch on Download, unplug it and plug it in again (the "
                       "module looks at the switch only when it starts), then retry.  Is the module in its socket the "
                       "right way round (esp01s/README.md, The USB adapter)?",
                FT232R: "Through the C5G: is SW1 up (LEDG6 lit) and the bitstream the one with the ESP-01S link?  "
                        "Flip SW1 down and up again to restart the module into its bootloader, then retry.  Is the "
                        "module powered (3.3 V on its 3V3 and EN) and wired as in esp01s/README.md?",
            }.get(kind, "Was the module started with GPIO0 low (its bootloader), and is it powered with 3.3 V?"))
        nxt = {CH340: "Now set the adapter's switch on Flash Boot, unplug it and plug it in again: the module starts "
                      "what was written.",
               FT232R: "Now flip SW1 down: the module restarts with what was written."}.get(
                   kind, "Now restart the module normally (GPIO0 high).")
        print(f"done.  {nxt}\n"
              "Its blue LED then flashes briefly every 2 s once it is on the network (the board's fetcher keeps it off), and\n"
              f"  curl http://{args.host}.local/        shows its status page" +
              ("\nThe board is reached once the module is wired to the C5G (docs/pin_layouts.html, ESP-01S)."
               if kind == CH340 else
               f"\n  python3 host/board_check.py --port tcp:{args.host}.local     checks the board through it (SW0 up)"))
    finally:
        for p in temps:
            try:
                os.remove(p)
            except OSError:
                pass


if __name__ == "__main__":
    main()
