#!/usr/bin/env python3
"""The ESP-01S's settings, on the PC: the firmware's own parser
(esp01s/main/config.c, compiled here with gcc) against what
esp01s/scripts/flash.py writes, and against partitions that are wrong in
every way the parser checks for; and the fetcher's counts of what the
board's processor has room for (esp01s/main/credit.c) against the
processor's own code (sw/plat_board.c) on a simulated line
(test_credit.c).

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
        parse.fields = {k: (v if k in ("host", "port", "nets", "nocheck") else bytes.fromhex(v).decode("utf-8"))
                        for k, v in fields.items()}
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

    # 1b. the bitcoin fetcher's settings: fetch=1 alone, no symbols and no Alpaca keys (all its firmware reads)
    got = parse(settings_image("net", "password1", fetch=([], 15, None, None)))
    check("the bitcoin fetcher's settings (fetch=1, no symbols or keys) are accepted",
          got == ("OK", "net", "password1", "hft-c5g", 8266), f"{got}")

    # 1c. a network with a login (WPA2-Enterprise: eduroam), as flash.py --user writes it
    got = parse(settings_image("eduroam", "pass word=1", user="me@bu.edu", anon="anonymous@bu.edu", nocheck=True))
    f = getattr(parse, "fields", {})
    check("a network with a login (eduroam) written by flash.py is read back exactly",
          got[0] == "OK" and f.get("ssid") == "eduroam" and f.get("psk") == "pass word=1" and f.get("user") ==
          "me@bu.edu" and f.get("anon") == "anonymous@bu.edu" and f.get("nocheck") == "1", f"{got[0]} {f}")

    # 1d. several networks, as the setup page saves them (ssid=, ssid1= .. ssid3=): in order, a gap closed
    got = parse(raw(b"HFTCFG 1\nssid=home\npsk=password1\nssid2=eduroam\nuser2=me@bu.edu\npsk2=x\nssid3=open net\n"
                    b"setup_psk=mysetup99\nend\n\0"))
    f = getattr(parse, "fields", {})
    check("several networks and the setup network's password are read, in order", got[0] == "OK" and
          f.get("nets") == "3" and f.get("ssid1") == "eduroam" and f.get("ssid2") == "open net" and
          f.get("setup_psk") == "mysetup99", f"{got[0]} nets {f.get('nets')}: {f.get('ssid')}, {f.get('ssid1')}, "
          f"{f.get('ssid2')}")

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
        "anon without a login": (raw(b"HFTCFG 1\nssid=net\npsk=password1\nanon=x@bu.edu\nend\n\0"), "anon"),
        "a password without its network": (raw(b"HFTCFG 1\nssid=net\npsk=password1\npsk2=password2\nend\n\0"),
                                           "with no ssid"),
        "a login without a password": (raw(b"HFTCFG 1\nssid=net\nuser=me@bu.edu\nend\n\0"), "with user"),
        "a login's 97-character password": (raw(b"HFTCFG 1\nssid=net\nuser=me@bu.edu\npsk=" + b"p" * 97 +
                                                b"\nend\n\0"), "psk"),
        "a short setup password": (raw(b"HFTCFG 1\nssid=net\nsetup_psk=short\nend\n\0"), "setup_psk"),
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
    for args, kw in ((("a\nb", "password1"), {}), (("net", "short"), {}), (("net", "pässword1"), {}),
                     (("", "password1"), {}), (("net", "password1", "Bad_Name"), {}),
                     (("net", "password1", "hft", 80), {}), (("x" * 33, "password1"), {}),
                     (("eduroam", ""), {"user": "me@bu.edu"}), (("eduroam", "p" * 97), {"user": "me@bu.edu"}),
                     (("net", "password1"), {"anon": "x@bu.edu"}), (("net", "password1"), {"nocheck": True})):
        try:
            settings_image(*args, **kw)
            refused.append(False)
        except ValueError:
            refused.append(True)
    check("flash.py refuses bad settings before writing anything", all(refused),
          f"{sum(refused)} of {len(refused)}: a newline, short or non-ASCII password, empty or long network, "
          "bad name, port 80, a login without a password or with a 97-character one, --anon or --no-cert-check "
          "without a login")

    # the processor's counts (main/credit.c) against the processor's own code (sw/plat_board.c), simulated
    exe = os.path.join(work, "test_credit")
    subprocess.run(["gcc", "-std=gnu99", "-Wall", "-Wextra", "-Wno-unused-parameter", "-Werror", "-O2", "-I",
                    os.path.join(ESP01S, "main"), "-o", exe, os.path.join(HERE, "test_credit.c"),
                    os.path.join(ESP01S, "main", "credit.c")], check=True)
    r = subprocess.run([exe], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if line.startswith("["):
            check("credit: " + line[7:], line.startswith("[ok"))
    if r.returncode and not any(line.startswith("[FAIL") for line in r.stdout.splitlines()):
        check("credit: the simulation ran", False, r.stdout[-300:] + r.stderr[-300:])

    # the response reader (main/httpr.c): every framing, every cut, and damaged responses, under the sanitizers
    exe = os.path.join(work, "test_httpr")
    subprocess.run(["gcc", "-O1", "-g", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined", "-I", os.path.join(ESP01S, "main"),
                    "-o", exe, os.path.join(HERE, "test_httpr.c"), os.path.join(ESP01S, "main", "httpr.c")], check=True)
    r = subprocess.run([exe], capture_output=True, text=True, timeout=300)
    check("the response reader", r.returncode == 0 and not r.stderr, (r.stderr or r.stdout).strip().splitlines()[-1][:200] if r.stdout or r.stderr else "")

    # the fetcher's task (main/fetch.c fetch_task) through six simulated days, its millisecond clock wrapping or not
    exe = os.path.join(work, "test_schedule")
    subprocess.run(["gcc", "-O2", "-Wall", "-Wno-unused-function", "-Werror", "-I", os.path.join(HERE, "stub"), "-o", exe,
                    os.path.join(HERE, "test_schedule.c")]
                   + [os.path.join(ESP01S, "main", f) for f in ("feeds.c", "jstream.c", "recenc.c", "credit.c")], check=True)
    for arg in ([], ["wrap"], ["again"], ["keys"]):
        r = subprocess.run([exe] + arg, capture_output=True, text=True, timeout=300)
        bad = [line for line in r.stdout.splitlines() if line.startswith("[FAIL")]
        what = {"": "through six days", "wrap": "through six days, the millisecond clock wrapping",
                "again": "with the board asking for the next cycle at each one's end",
                "keys": "with Alpaca refusing the keys from 10:30"}[arg[0] if arg else ""]
        check("the schedule " + what, r.returncode == 0,
              "; ".join(bad) or (r.stdout.splitlines() or [""])[-2])

    # the fetcher itself (main/fetch.c) on this computer: built here; run against the live sources by hand
    # (esp01s/test/sim_fetch.c: it needs the network and the Alpaca keys)
    exe = os.path.join(work, "sim_fetch")
    r = subprocess.run(["gcc", "-O1", "-Wall", "-Wno-unused-function", "-Werror", "-I", os.path.join(HERE, "stub"),
                        "-o", exe, os.path.join(HERE, "sim_fetch.c")]
                       + [os.path.join(ESP01S, "main", f) for f in ("feeds.c", "jstream.c", "recenc.c", "credit.c")],
                       capture_output=True, text=True)
    check("the fetcher (main/fetch.c) builds on this computer for sim_fetch", r.returncode == 0, r.stderr[-300:])

    print(f"\n{sum(results)} of {len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
