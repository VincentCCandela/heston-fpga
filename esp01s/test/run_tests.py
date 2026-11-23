#!/usr/bin/env python3
"""The ESP-01S's settings, on the PC: the firmware's own parser
(esp01s/main/config.c, compiled here with gcc) against what
esp01s/scripts/flash.py writes, and against partitions that are wrong in
every way the parser checks for.

    python3 esp01s/test/run_tests.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ESP01S = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ESP01S, "scripts"))

from flash import SETTINGS_SIZE, settings_image   # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


def raw(text: bytes) -> bytes:
    return (text + b"\xff" * SETTINGS_SIZE)[:SETTINGS_SIZE]


def main():
    work = tempfile.mkdtemp(prefix="esp01s-test-")
    exe = os.path.join(work, "parse_config")
    subprocess.run(["gcc", "-std=c99", "-Wall", "-Wextra", "-Werror", "-O1", "-I", os.path.join(ESP01S, "main"),
                    "-o", exe, os.path.join(HERE, "parse_config.c"), os.path.join(ESP01S, "main", "config.c")],
                   check=True)

    def parse(img: bytes):
        path = os.path.join(work, "img.bin")
        with open(path, "wb") as f:
            f.write(img)
        out = subprocess.run([exe, path], capture_output=True, text=True).stdout.strip()
        if not out.startswith("OK"):
            return ("ERR", out[4:])
        fields = dict(kv.split("=", 1) for kv in out.split()[1:])
        return ("OK", bytes.fromhex(fields["ssid"]).decode("utf-8"), bytes.fromhex(fields["psk"]).decode("ascii"),
                fields["host"], int(fields["port"]))

    # 1. what flash.py writes, read back exactly
    cases = [("My Network", "pa=ss word!", "hft-c5g", 8266),
             ("Café ☕ 2.4G", "0123456789abcdefABCDEF0123456789abcdef0123456789abcdef0123456789", "c5g", 9000),
             ("x" * 32, "", "a", 1),
             ("  spaces at both ends  ", " a password with spaces ", "lab-2", 65535),
             ("=", "=" * 63, "z9-z9", 8266)]
    ok = True
    for ssid, psk, host, port in cases:
        got = parse(settings_image(ssid, psk, host, port))
        ok &= got == ("OK", ssid, psk, host, port)
    check("settings written by flash.py are read back exactly", ok,
          f"{len(cases)} sets: spaces and '=' in values, UTF-8 network names, a hex key, an open network, "
          "the longest name, ports 1 and 65535")

    # 2. partitions the module must refuse, each with its own reason
    good = b"HFTCFG 1\nssid=net\npsk=password1\nhost=hft-c5g\nport=8266\nend\n\0"
    bad = {
        "erased flash": (b"\xff" * SETTINGS_SIZE, "empty"),
        "another format": (raw(b"HFTCFG 2\nssid=net\nend\n\0"), "does not start"),
        "no NUL anywhere": (b"HFTCFG 1\nssid=net\nend\n" + b"x" * (SETTINGS_SIZE - 22), "NUL"),
        "cut off before end": (raw(b"HFTCFG 1\nssid=net\npsk=password1\n\0"), "end"),
        "last line without newline": (raw(b"HFTCFG 1\nssid=net\nend\0"), "newline"),
        "no ssid": (raw(b"HFTCFG 1\npsk=password1\nend\n\0"), "no ssid"),
        "33-byte ssid": (raw(b"HFTCFG 1\nssid=" + b"x" * 33 + b"\nend\n\0"), "ssid"),
        "7-character password": (raw(b"HFTCFG 1\nssid=net\npsk=1234567\nend\n\0"), "psk"),
        "64 characters, not hex": (raw(b"HFTCFG 1\nssid=net\npsk=" + b"g" * 64 + b"\nend\n\0"), "hex"),
        "65-character password": (raw(b"HFTCFG 1\nssid=net\npsk=" + b"a" * 65 + b"\nend\n\0"), "psk"),
        "upper case in the name": (raw(b"HFTCFG 1\nssid=net\nhost=HFT\nend\n\0"), "host"),
        "name ending in '-'": (raw(b"HFTCFG 1\nssid=net\nhost=hft-\nend\n\0"), "host"),
        "port 80": (raw(b"HFTCFG 1\nssid=net\nport=80\nend\n\0"), "port"),
        "port 0": (raw(b"HFTCFG 1\nssid=net\nport=0\nend\n\0"), "port"),
        "port 65536": (raw(b"HFTCFG 1\nssid=net\nport=65536\nend\n\0"), "port"),
        "port with a letter": (raw(b"HFTCFG 1\nssid=net\nport=82a6\nend\n\0"), "port"),
    }
    msgs = {}
    ok = parse(raw(good))[0] == "OK"
    for what, (img, want) in bad.items():
        got = parse(img)
        msgs[what] = got[1] if got[0] == "ERR" else "(accepted)"
        ok &= got[0] == "ERR" and want in got[1]
    check("partitions the module must refuse are refused, each for its own reason", ok,
          f"{len(bad)} kinds, e.g. erased flash: {msgs['erased flash'][:40]}...; port 80: {msgs['port 80'][:40]}...")

    # 3. what the parser lets pass: defaults, unknown keys, lines without '='
    got = parse(raw(b"HFTCFG 1\nssid=net\nfuture=1\njust a remark\nend\n\0"))
    check("defaults, and keys this firmware does not know, are fine", got == ("OK", "net", "", "hft-c5g", 8266),
          f"{got}")

    # 4. flash.py refuses what the module would refuse, before anything is written
    refused = []
    for args in (("a\nb", "password1"), ("net", "short"), ("net", "pässword1"), ("", "password1"),
                 ("net", "password1", "Bad_Name"), ("net", "password1", "hft", 80), ("x" * 33, "password1")):
        try:
            settings_image(*args)
            refused.append(False)
        except ValueError:
            refused.append(True)
    check("flash.py refuses bad settings before writing anything", all(refused),
          f"{sum(refused)} of {len(refused)}: a newline, short or non-ASCII password, empty or long network, "
          "bad name, port 80")

    print(f"\n{sum(results)} of {len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
