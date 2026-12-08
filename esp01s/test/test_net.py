#!/usr/bin/env python3
"""The module's network code (main/https.c and httpr.c over the SDK's TLS and mbedTLS: sim_sdk.py) and its fetcher against
a hostile server on this computer: the sources' responses cut into every kind of chunk and TLS record - the records the module
makes must be the same, byte for byte - and every way a response can fail - noticed, the cycle finished, the chain
marked as cut, nothing left on the heap.

    python3 esp01s/test/test_net.py          # from the repository's root, after esp01s/scripts/build.sh
    python3 esp01s/test/test_net.py --asan   # the same, under the address and undefined-behaviour sanitizers
    python3 esp01s/test/test_net.py --memory # memory refused at every point, under the address and undefined-behaviour
                                             #   sanitizers (some minutes)
"""
import datetime as dt
import json
import os
import random
import socket
import ssl
import struct
import subprocess
import re
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
import sim_sdk  # noqa: E402

NOW = "2026-11-24T14:20:37"
rng = random.Random(5)


def option(root, i):
    return f"{root}27{i % 12 + 1:02d}{8 + 7 * (i // 600 % 3):02d}{'CP'[i & 1]}{5000 + 250 * (i % 120):08d}"


def content(path):
    """The sources' responses: their bodies, the same at every run."""
    r = random.Random(path.split("&page_token")[0])
    if path.startswith("/v2/assets/"):                              # F's options trade early and late, SOFI's not
        sym = path.split("/v2/assets/")[1]
        return json.dumps({"id": "b0b6dd9d", "class": "us_equity", "exchange": "NYSE", "symbol": sym, "status": "active",
                           "tradable": True, "attributes": ["fractional_eh_enabled", "has_options"]
                           + (["has_options_extended_hours"] if sym in ("F", "INTC", "PFE") else []) + ["overnight_tradable"]})
    if path.startswith("/v2/clock"):
        return json.dumps({"timestamp": NOW + ".264-05:00", "is_open": True, "next_open": "2026-11-25T09:30:00-05:00",
                           "next_close": "2026-11-24T16:00:00-05:00"})
    if "daily-treasury" in path:
        rows = ["Date,\"1 Mo\",\"2 Mo\",\"3 Mo\",\"6 Mo\",\"1 Yr\",\"2 Yr\",\"10 Yr\",\"30 Yr\""]
        rows += [f"11/{23 - i}/2026," + ",".join(f"{4 + r.random():.2f}" for _ in range(8)) for i in range(20)]
        return "\n".join(rows)                                        # no newline at the end
    if "/snapshot?" in path:
        return json.dumps({"latestTrade": {"t": NOW + "Z", "p": 13.08}, "latestQuote": {"bp": 13.07, "ap": 13.09},
                           "dailyBar": {"c": 13.0}})
    if "/bars?" in path:
        return json.dumps({"bars": [{"c": round(12 + r.random(), 4), "t": f"2026-{9 + i // 28:02d}-{i % 28 + 1:02d}T04:00:00Z"}
                                    for i in range(42)], "next_page_token": None})
    if "corporate-actions" in path:
        return json.dumps({"corporate_actions": {"cash_dividends": [
            {"ex_date": f"2026-{m:02d}-10", "rate": 0.15, "special": False, "foreign": False} for m in (2, 5, 8, 11)]}})
    if "/options/snapshots/" in path:
        root = path.split("/snapshots/")[1].split("?")[0]
        page = 1 if "page_token=" in path else 0
        sn = {option(root, i + 900 * page): {"latestQuote": {"ap": round(1 + r.random(), 2), "as": r.randrange(99), "bp": round(r.random(), 2),
              "bs": r.randrange(99), "t": NOW + f".{r.randrange(10 ** 6):06d}Z"}, "greeks": {"delta": r.random()},
              "latestTrade": {"p": 1.0, "t": NOW + "Z"}} for i in range(900)}
        return json.dumps({"next_page_token": None if page else "U09GSTI2MTIxOFAwMDAxMA==", "snapshots": sn})
    if "/options/contracts?" in path:
        root = path.split("underlying_symbols=")[1].split("&")[0]
        return json.dumps({"option_contracts": [{"id": "x" * 36, "symbol": option(root, i), "open_interest": None if i % 5 == 0 else str(i),
                                                 "name": "n" * 30} for i in range(1800)], "next_page_token": None})
    return None


class Server:
    """mode(path) -> (framing, failure): how the next response is framed, what goes wrong with it."""
    def __init__(self, tmp):
        def ossl(*a):
            subprocess.run(["openssl"] + list(a), check=True, capture_output=True, cwd=tmp)
        ossl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=test root")
        ossl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "s.key", "-out", "s.csr", "-subj", "/CN=test server")
        with open(os.path.join(tmp, "ext"), "w") as f:
            f.write("subjectAltName=DNS:data.alpaca.markets,DNS:paper-api.alpaca.markets,DNS:home.treasury.gov\n")
        ossl("x509", "-req", "-in", "s.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "s.pem", "-days", "2", "-extfile", "ext")
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(os.path.join(tmp, "s.pem"), os.path.join(tmp, "s.key"))
        self.roots = os.path.join(tmp, "ca.pem")
        self.lis = socket.create_server(("127.0.0.1", 0), backlog=16)
        self.port = self.lis.getsockname()[1]
        self.mode, self.seen, self.headers = None, [], []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            c, _ = self.lis.accept()
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        try:
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s = self.ctx.wrap_socket(c, server_side=True)
            req = b""
            while b"\r\n\r\n" not in req:
                b = s.recv(4096)
                if not b:
                    return
                req += b
            path = req.split(b" ")[1].decode()
            self.seen.append(path)
            self.headers.append(req.decode())
            framing, failure = self.mode(path)
            self.respond(s, path, framing, failure)
            time.sleep(0.005)
            try:
                s.unwrap()
            except (OSError, ssl.SSLError, ValueError):
                pass
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            c.close()

    def respond(self, s, path, framing, failure):
        body = content(path).encode()
        r = random.Random(hash((path, framing)) & 0xFFFFFFFF if framing != "random" else rng.random())
        status = "200 OK"
        if isinstance(failure, int):
            status, body = f"{failure} X", b'{"message":"no"}'
        if failure == "malformed":
            body = body[:len(body) // 2] + b'}}]]"' + body[len(body) // 2:]
        head = f"HTTP/1.1 {status}\r\nDate: Tue, 24 Nov 2026 19:20:37 GMT\r\nContent-Type: application/json\r\n"
        head += "X-Request-Id: " + "a" * 60 + "\r\nStrict-Transport-Security: " + "b" * 200 + "\r\n"
        if failure == "long headers":
            head += "X-Filler: " + "c" * 3000 + "\r\n"
        if failure == "moved":
            head = head.replace("200 OK", "301 Moved") + "Location: https://elsewhere/\r\n"
        if framing == "length":
            data = [(head + f"Content-Length: {len(body)}\r\n\r\n").encode() + body]
        elif framing == "close":
            data = [(head + "Connection: close\r\n\r\n").encode() + body]
        else:
            sizes = {"tiny first": [r.randrange(1, 200)], "ones": [1] * 300, "random": [], "big": []}[framing]
            out, p, k = b"", 0, 0
            while p < len(body):
                n = sizes[k] if k < len(sizes) else (16000 if framing == "big" else r.choice([1, 2, 7, 50, 300, 1100, 4096, 8192]))
                n = min(n, len(body) - p)
                out += f"{n:x}\r\n".encode() + body[p:p + n] + b"\r\n"
                p += n
                k += 1
            out += b"0\r\n\r\n"
            data = [(head + "Transfer-Encoding: chunked\r\n\r\n").encode() + out]
        raw = b"".join(data)
        cut = None
        if failure in ("stall", "drop", "reset"):
            start = raw.index(b"\r\n\r\n") + 4
            cut = start + (len(raw) - start) // 2                      # half way through the body
        if failure == "no answer":
            time.sleep(1.2)
            return
        if failure == "stall in the headers":
            cut = len(head) // 2
        p = 0                                                          # the TLS records
        end = cut if cut is not None else len(raw)
        while p < end:
            n = {"length": 16384, "close": 5000, "big": 16384}.get(framing) or r.choice([1, 30, 500, 1024, 1460, 4096, 9000, 16384])
            s.sendall(raw[p:min(p + n, end)])
            p += n
        if failure in ("stall", "stall in the headers"):
            time.sleep(1.2)                                            # longer than the module's wait (NET_FAST)
        if failure == "reset":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        if failure in ("drop", "reset"):
            socket.socket.close(s)


def run(exe, srv, out, fast=60):
    env = dict(os.environ, SIM_ROOTS=srv.roots, NET_PORT=str(srv.port), NET_FAST=str(fast), ASAN_OPTIONS="detect_leaks=0")
    r = subprocess.run([exe, out, "SOFI,F"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
    if "AddressSanitizer" in r.stderr or "runtime error" in r.stderr:
        return r, -1, b"a wrong access"
    left = [ln for ln in r.stdout.splitlines() if ln.startswith("heap:")]
    heap_left = int(left[0].split(" bytes, ")[1].split(" left")[0]) if left else -1
    return r, heap_left, open(out, "rb").read() if os.path.exists(out) else b""


def chain_ends(data):
    """sym -> the spot of its REC_CHAIN_END (0: cut), and the records' types in order."""
    p, out, types = 0, {}, []
    while p + 4 <= len(data):
        t, z, n = struct.unpack_from("<BBH", data, p)
        types.append(t)
        if t == 4:
            out[data[p + 4:p + 12].rstrip(b"\0").decode()] = struct.unpack_from("<q", data, p + 20)[0]
        p += 4 + n
    return out, types


def hours(data):
    """sym -> its REC_HOURS: (open, until, close)."""
    p, out = 0, {}
    while p + 4 <= len(data):
        t, z, n = struct.unpack_from("<BBH", data, p)
        if t == 13:
            out[data[p + 4:p + 12].rstrip(b"\0").decode()] = struct.unpack_from("<3q", data, p + 12)
        p += 4 + n
    return out


def at(h, m):
    """NOW's day, h:m in New York (UTC seconds)."""
    return int(dt.datetime(2026, 11, 24, h, m, tzinfo=dt.timezone(dt.timedelta(hours=-5))).timestamp())


def memory():
    """Every way memory can run out: no crash, no wrong access, nothing left on the heap, no socket open, and a cycle that
    began ends (or is refused whole)."""
    from concurrent.futures import ThreadPoolExecutor
    exe = sim_sdk.build(asan=True)
    bad, kinds = [], {"whole": 0, "part": 0, "no clock": 0}
    with tempfile.TemporaryDirectory() as tmp:
        srv = Server(tmp)
        srv.mode = lambda path: ("random", None)

        def one(job):
            name, val = job
            out = os.path.join(tmp, f"o_{name}_{val}.bin")
            env = dict(os.environ, SIM_ROOTS=srv.roots, NET_PORT=str(srv.port), NET_FAST="60", ASAN_OPTIONS="detect_leaks=0")
            env[name] = str(val)
            r = subprocess.run([exe, out, "SOFI"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
            left = re.search(r"heap: peak \d+ bytes, (\d+) left", r.stdout)
            socks = re.search(r"sockets left open: (\d+)", r.stdout)
            data = open(out, "rb").read() if os.path.exists(out) else b""
            if os.path.exists(out):
                os.unlink(out)
            why = ""
            if "AddressSanitizer" in r.stderr or "runtime error" in r.stderr:
                why = "a wrong access: " + (re.search(r"(ERROR: AddressSanitizer.*|.*runtime error.*)", r.stderr).group(1)[:160])
            elif r.returncode < 0 or r.returncode > 1:
                why = f"exit {r.returncode}"
            elif not left or int(left.group(1)):
                why = f"heap left: {left.group(1) if left else '?'}"
            elif not socks or int(socks.group(1)):
                why = f"sockets left: {socks.group(1) if socks else '?'}"
            elif "no clock" not in r.stdout and chain_ends(data)[1][-1:] != [15]:
                why = "the cycle has no end"
            kind = "no clock" if "no clock" in r.stdout else "whole" if r.returncode == 0 else "part"
            return job, why, kind, r.stdout
        base = one(("HEAP_LIMIT", 0))
        n = int(re.search(r"(\d+) allocations", base[3]).group(1))
        first = int(re.search(r"first request: (\d+)", base[3]).group(1))
        r = random.Random(11)
        jobs = [("HEAP_FAIL", i) for i in range(1, 401)] + [("HEAP_FAIL", r.randrange(401, first)) for _ in range(1200)]
        jobs += [("HEAP_FAIL", r.randrange(first, n)) for _ in range(400)] + [("HEAP_LIMIT", x) for x in range(16000, 36500, 250)]
        with ThreadPoolExecutor(8) as ex:
            for job, why, kind, _ in ex.map(one, jobs):
                kinds[kind] += 1
                if why:
                    bad.append((job, why))
    print(f"{len(jobs)} runs with memory refused (one allocation of {n}, or a limit on them all): {kinds['whole']} cycles whole all the "
          f"same, {kinds['part']} with something missing, {kinds['no clock']} without a clock; {len(bad)} bad"
          + "".join(f"\n   {j}: {w}" for j, w in bad[:12]))
    sys.exit(1 if bad else 0)


def main():
    if "--memory" in sys.argv:
        memory()
    exe = sim_sdk.build("--asan" in sys.argv)                    # ... under the sanitizers
    results = []

    def check(name, ok, detail=""):
        results.append(bool(ok))
        print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        srv = Server(tmp)
        out = os.path.join(tmp, "out.bin")
        srv.mode = lambda path: ("length", None)
        r, left, ref = run(exe, srv, out)
        ends, types = chain_ends(ref)
        check("plain responses (Content-Length): a whole cycle", r.returncode == 0 and left == 0 and types[-1:] == [15] and all(ends.values()),
              f"{len(ref)} bytes of records, {types.count(3)} of quotes, {types.count(12)} of open interest, {left} bytes of heap left"
              + ("" if r.returncode == 0 else "; " + (r.stdout + r.stderr)[-400:]))
        hr = hours(ref)
        check("each name's hours (REC_HOURS): F's options 07:30 to 16:15 (its asset says they trade early and late), SOFI's "
              "09:30 to 16:00", hr == {"SOFI": (at(9, 30), at(16, 0), at(16, 0)), "F": (at(7, 30), at(16, 15), at(16, 15))},
              str(hr))
        keys = [h for h in srv.headers if "APCA-API-KEY-ID: key" in h]
        check("the request's headers", len(keys) == len([p for p in srv.seen if "treasury" not in p]) and all(
            "Accept-Encoding: identity" in h and "Host: " in h and "User-Agent: " in h for h in srv.headers)
            and not any("APCA" in h for h in srv.headers if "treasury" in h), f"{len(srv.headers)} requests; the keys to Alpaca only")
        for framing in ("close", "big", "tiny first", "ones"):
            srv.mode = lambda path, f=framing: (f, None)
            r, left, got = run(exe, srv, out)
            ok = r.returncode == 0 and got == ref and left == 0
            if framing == "close":                                     # nothing says it is whole: refused, or whole
                check("a body that only the connection's end ends (no source does): refused or whole, never a part",
                      r.returncode != 0 or got == ref, "refused" if r.returncode else "whole")
                continue
            check(f"chunked, {framing}", ok, f"{'the same' if got == ref else 'DIFFERENT'} records; {left} bytes of heap left"
                  + ("" if r.returncode == 0 else "; " + r.stderr[-300:]))
        same = 0
        for i in range(25):
            srv.mode = lambda path: ("random", None)
            r, left, got = run(exe, srv, out)
            same += r.returncode == 0 and got == ref and left == 0
        check("chunks and TLS records of random sizes, 25 cycles", same == 25, f"{same} give the same records and leave no heap")
        for failure in ("stall", "drop", "reset", "malformed", "stall in the headers", "no answer", 429, 500, 503, 401, "moved"):
            srv.mode = lambda path, f=failure: ("random" if f not in ("stall in the headers",) else "length",
                                                f if "/options/snapshots/SOFI" in path else None)
            r, left, got = run(exe, srv, out)
            ends, types = chain_ends(got)
            check(f"SOFI's chain: {failure}", types[-1:] == [15] and ends.get("SOFI") == 0 and ends.get("F", 0) > 0 and left == 0,
                  f"its chain marked as cut, F's whole, the cycle ended; {left} bytes of heap left"
                  if ends.get("SOFI") == 0 else f"SOFI's spot {ends.get('SOFI')}, the types' end {types[-3:]}; {(r.stdout + r.stderr)[-300:]}")
        for failure in ("stall", "drop", "malformed", 500):
            srv.mode = lambda path, f=failure: ("random", f if "/options/snapshots/SOFI" in path and "page_token" in path else None)
            r, left, got = run(exe, srv, out)
            ends, types = chain_ends(got)
            check(f"SOFI's chain, its second page: {failure}", types[-1:] == [15] and ends.get("SOFI") == 0 and left == 0, f"marked as cut; {left} bytes left")
        for what, sub in (("the open interest", "/options/contracts?underlying_symbols=SOFI"), ("the bars", "/stocks/SOFI/bars"),
                          ("the dividends", "corporate-actions?symbols=SOFI"), ("the Treasury's curve", "daily-treasury")):
            res = []
            for failure in ("stall", "drop", "malformed", 500):
                srv.mode = lambda path, f=failure, x=sub: ("random", f if x in path else None)
                r, left, got = run(exe, srv, out)
                ends, types = chain_ends(got)
                p, n6, n7, n8 = 0, None, None, None
                while p + 4 <= len(got):
                    t, z, n = struct.unpack_from("<BBH", got, p)
                    if t == 6 and got[p + 4:p + 8] == b"SOFI": n6 = struct.unpack_from("<H", got, p + 12)[0]
                    if t == 7 and got[p + 4:p + 8] == b"SOFI": n7 = struct.unpack_from("<H", got, p + 12)[0]
                    p += 4 + n
                ok = types[-1:] == [15] and all(ends.values()) and left == 0
                if what == "the bars": ok = ok and n6 == 0
                if what == "the dividends": ok = ok and n7 == 0
                res.append(ok)
            check(f"{what} failing (stall, drop, malformed, 500)", all(res), "the cycle goes on with none of it" if all(res) else str(res))
        res = []
        for failure in ("stall", "drop", "malformed", 500):
            srv.mode = lambda path, f=failure: ("random", f if path.endswith("/v2/assets/F") else None)
            r, left, got = run(exe, srv, out)
            ends, types = chain_ends(got)
            res.append(types[-1:] == [15] and all(ends.values()) and left == 0
                       and hours(got).get("F") == (at(9, 30), at(16, 0), at(16, 0)))
        check("F's asset failing (stall, drop, malformed, 500)", all(res),
              "the cycle goes on, F's options with the regular session's hours" if all(res) else str(res))
        srv.mode = lambda path: ("random", 500 if "/stocks/SOFI/snapshot" in path else None)
        r, left, got = run(exe, srv, out)
        ends, types = chain_ends(got)
        check("SOFI's stock failing (500)", types[-1:] == [15] and "SOFI" not in ends and ends.get("F", 0) > 0 and left == 0, "SOFI left out, F whole")
        srv.mode = lambda path: ("random", "long headers")
        r, left, got = run(exe, srv, out)
        check("headers of 3.4 KB", r.returncode == 0 and got == ref and left == 0, "the same records")
        env = dict(os.environ, NET_PORT=str(srv.port), NET_FAST="60")
        r = subprocess.run([exe, out, "SOFI"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        check("a server whose certificate no ISRG root signed is refused", r.returncode != 0 and "clock could not be read" in r.stderr)
    print(f"{sum(results)} of {len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
