"""esp01s/test/sim_fetch.c's HTTPS: one GET, then on stdout its status and length on a line and the body as it
arrives (out of its chunks).

    python3 -I esp01s/test/sim_http.py [--alpaca] URL

--alpaca: with the Alpaca keys, from ALPACA_KEY_ID and ALPACA_SECRET_KEY or ~/.config/lsv/alpaca.env as
esp01s/scripts/flash.py takes them.  They are never printed.
"""
import os
import sys
import urllib.error
import urllib.request

ENV = os.path.expanduser("~/.config/lsv/alpaca.env")


def keys():
    k = {n: os.environ.get(n, "") for n in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")}
    if not all(k.values()) and os.path.exists(ENV):
        for line in open(ENV):
            name, eq, value = line.strip().partition("=")
            if eq and name in k and not k[name]:
                k[name] = value.strip().strip('"').strip("'")
    if not all(k.values()):
        sys.exit("sim_http: no Alpaca keys (ALPACA_KEY_ID and ALPACA_SECRET_KEY, or " + ENV + ")")
    return k


def main():
    alpaca = "--alpaca" in sys.argv[1:-1]
    url = sys.argv[-1]
    head = {"User-Agent": "Mozilla/5.0 (heston-fpga)", "Accept": "application/json"}
    if alpaca:
        k = keys()
        head["APCA-API-KEY-ID"], head["APCA-API-SECRET-KEY"] = k["ALPACA_KEY_ID"], k["ALPACA_SECRET_KEY"]
    out = sys.stdout.buffer
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=head), timeout=30)
    except urllib.error.HTTPError as e:
        out.write(f"{e.code} 0\n".encode())
        return
    except OSError:
        out.write(b"0 0\n")
        return
    out.write(f"{r.status} {r.headers.get('Content-Length') or 0}\n".encode())
    out.flush()
    while True:
        b = r.read1(4096)
        if not b:
            break
        out.write(b)
        out.flush()


if __name__ == "__main__":
    main()
