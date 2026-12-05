#!/usr/bin/env python3
"""The fetcher on this computer with the module's own network code: esp01s/main/fetch.c (sim_fetch.c), https.c and httpr.c
over the SDK's esp-tls, sockets and mbedTLS 2.16.5 with its dynamic buffers, and tls_mem.c, all on a counted heap
(sim_heap.c), against the live sources.  The processor is sim_fetch.c's stand-in.

    python3 esp01s/test/sim_sdk.py [OUT.bin [SOFI,F,...]]        # from the repository's root, after esp01s/scripts/build.sh
    python3 esp01s/test/sim_sdk.py --btc [OUT.bin]               # the bitcoin build's cycle (Deribit)
    HEAP_LIMIT=40000 NET_SEG=1460 NET_STALL=300000 NET_ONLY=options/snapshots python3 esp01s/test/sim_sdk.py ...

HEAP_LIMIT, NET_*: sim_heap.c.  What it cannot show: lwIP's and Wi-Fi's memory, the module's C library, its timing.
"""
import glob
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MAIN = os.path.join(ROOT, "esp01s", "main")
SDK = os.path.join(os.environ.get("ESP8266_DIR", os.path.expanduser("~/esp8266")), "ESP8266_RTOS_SDK", "components")
OUT = os.path.join(ROOT, "build", "sim_sdk")
STUB = os.path.join(HERE, "stub_sdk")
CONFIG = os.path.join(ROOT, "esp01s", "build", "config")          # the firmware's own sdkconfig.h
M = os.path.join(SDK, "mbedtls")
INC = [STUB, CONFIG, MAIN, HERE] + [os.path.join(SDK, d) for d in (
    "esp-tls", "esp-tls/private_include", "http_parser/include", "mbedtls/port/include", "mbedtls/mbedtls/include")]
WRAP = ("mbedtls_ssl_handshake_client_step mbedtls_ssl_read mbedtls_ssl_write mbedtls_ssl_session_reset "
        "mbedtls_ssl_free mbedtls_ssl_setup mbedtls_ssl_send_alert_message mbedtls_ssl_close_notify").split()


def build(asan=False, btc=False):
    global OUT
    if asan:
        OUT = os.path.join(ROOT, "build", "sim_sdk_asan")
    if btc:
        OUT += "_btc"

    if not os.path.exists(os.path.join(CONFIG, "sdkconfig.h")):
        sys.exit("no esp01s/build/config/sdkconfig.h: esp01s/scripts/build.sh first")
    os.makedirs(OUT, exist_ok=True)
    base = ["gcc", "-O1", "-g", "-w", "-include", os.path.join(CONFIG, "sdkconfig.h"),
            '-DMBEDTLS_CONFIG_FILE="mbedtls/esp_config.h"', '-DMBEDTLS_USER_CONFIG_FILE="user_config.h"',
            "-DCONFIG_SSL_USING_MBEDTLS"] + [f"-I{d}" for d in INC]
    if asan:
        base[1:1] = ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
    shim = ["-include", os.path.join(STUB, "heapshim.h")]
    jobs = [(f, []) for f in sorted(glob.glob(os.path.join(M, "mbedtls", "library", "*.c")))
            if os.path.basename(f) not in ("net_sockets.c", "timing.c")]
    jobs += [(os.path.join(M, "port", "dynamic", f), ["-include", "stdbool.h"])
             for f in ("esp_mbedtls_dynamic_impl.c", "esp_ssl_cli.c", "esp_ssl_tls.c")]
    jobs += [(os.path.join(SDK, f), shim) for f in ("mbedtls/port/net_sockets.c", "esp-tls/esp_tls.c", "esp-tls/esp_tls_mbedtls.c",
                                                  "http_parser/src/http_parser.c")]
    jobs += [(os.path.join(MAIN, f), shim) for f in ("feeds.c", "jstream.c", "recenc.c", "credit.c", "tls_mem.c", "httpr.c",
                                                        "https.c") + (("feeds_btc.c",) if btc else ())]
    jobs += [(os.path.join(HERE, "sim_fetch.c"), shim + ["-DSIM_SDK"] + (["-DHFT_BTC"] if btc else [])),
             (os.path.join(HERE, "sim_heap.c"), [])]
    objs = []

    def one(job):
        src, extra = job
        obj = os.path.join(OUT, os.path.basename(src)[:-2] + ".o")
        objs.append(obj)
        dep = [src, os.path.join(CONFIG, "sdkconfig.h")] + (glob.glob(os.path.join(MAIN, "*")) +
               glob.glob(os.path.join(HERE, "*.[ch]")) + glob.glob(os.path.join(STUB, "**", "*.h"), recursive=True)
               if SDK not in src else glob.glob(os.path.join(STUB, "*.h")))
        if os.path.exists(obj) and all(os.path.getmtime(d) <= os.path.getmtime(obj) for d in dep if os.path.isfile(d)):
            return None
        r = subprocess.run(base + extra + ["-c", src, "-o", obj], capture_output=True, text=True)
        return f"{src}:\n{r.stderr[:1500]}" if r.returncode else None
    with ThreadPoolExecutor(os.cpu_count()) as ex:
        bad = [e for e in ex.map(one, jobs) if e]
    if bad:
        sys.exit("\n".join(bad[:3]))
    exe = os.path.join(OUT, "sim_sdk")
    r = subprocess.run(["gcc", "-o", exe] + sorted(set(objs)) + [f"-Wl,--wrap={w}" for w in WRAP] + ["-lm"]
                       + (["-fsanitize=address,undefined"] if asan else []),
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr[:3000])
    return exe


if __name__ == "__main__":
    asan = "--asan" in sys.argv                    # with the address and undefined-behaviour sanitizers
    if asan:
        sys.argv.remove("--asan")
    btc = "--btc" in sys.argv                      # the bitcoin build's cycle
    if btc:
        sys.argv.remove("--btc")
    exe = build(asan, btc)
    if sys.argv[1:] != ["--build-only"]:
        out = os.path.join(ROOT, "build", "sim_sdk_btc.bin" if btc else "sim_sdk.bin")
        sys.exit(subprocess.run([exe] + (sys.argv[1:] or [out]), cwd=ROOT).returncode)
