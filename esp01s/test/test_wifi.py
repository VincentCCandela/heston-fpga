#!/usr/bin/env python3
"""The module's Wi-Fi on the PC (esp01s/test/test_wifi.c: main/wifi.c and main/status.c against a pretend driver and
a pretend world of networks, the timings shortened: 3 s of trying before the setup network, a look every 2 s):

  home         a saved home network in range is joined; the status page as before; /setup from the joined network
               takes the setup password, and saving there keeps every other setting
  eduroam      a saved eduroam login is joined with PEAP's settings (login, password, the USERTrust roots, no date check)
  setup        a wrong eduroam password: after 3 s the setup network (HFT-C5G-SETUP, password c5g-1116d9 from the
               module's address), whose page any address opens (a Mac's hotspot-detect.html); the reason shown;
               the password fixed there, and the module joins
  nocheck      the login server's certificate not from the USERTrust roots: refused until "do not check" is ticked
  duo          a login server holding its answer for a Duo request: waited for past the driver's own limit (stopped
               when the login begins; left running, the login is hung up), one try and one request; denied or
               never answered, the setup network with the reason; the page says to approve the request
  keys         the Alpaca keys on the setup page: a hint of the key ID only, checks, saved with every other setting
               kept and the module restarted; refused by Alpaca or none: the setup network, kept open for them
  refusals     what the page refuses: no login for a network that needs one, a login without @ on eduroam, a short
               home password, no name, the setup password wrong (from the joined network)
  lost         the network lost: back to it if it returns at once; else the setup network, left by itself when
               the network is seen again with nobody on the setup network (and not while someone is on it)
  blank        no settings at all: the setup network at once; a network saved on a blank flash makes a fresh
               settings text; forgetting one; five saved keep the last four; the restart after 15 s with nobody on it
  portal       main/portal.c: the setup network's DNS answers (every name the module: 192.168.4.1), read back by
               dnspython and by dig from a small server on this computer; the form's fields; Content-Length; HTML

    python3 esp01s/test/test_wifi.py [--keep]
"""
import argparse
import ctypes
import html.parser
import http.client
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(os.path.dirname(HERE), "main")
SETUP_PW = "c5g-1116d9"                     # the stub's module address 4c:11:ae:11:16:d9
BASE = ("host=hft-c5g\nport=8266\nfetch=1\nevery=15\nsymbols=SOFI,F,AMC,INTC,PFE,T\napca_key=PKTESTKEY\n"
        "apca_secret=testsecret\nfuture_key=kept\n")
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)


class Forms(html.parser.HTMLParser):
    """The page's forms: action -> the names of their inputs and buttons."""
    def __init__(self):
        super().__init__()
        self.forms, self.cur, self.text = {}, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.cur = a.get("action")
            self.forms.setdefault(self.cur, [])
        elif tag in ("input", "button") and self.cur is not None and a.get("name"):
            self.forms[self.cur].append(a["name"])

    def handle_endtag(self, tag):
        if tag == "form":
            self.cur = None

    def handle_data(self, data):
        self.text.append(data)


def page(body):
    f = Forms()
    f.feed(body)
    return f.forms, " ".join(" ".join(f.text).split())


class Module:
    def __init__(self, exe, settings, work, name):
        self.path = os.path.join(work, name + ".bin")
        with open(self.path, "wb") as f:
            f.write(settings)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.log = open(os.path.join(work, name + ".log"), "w")
        env = dict(os.environ, ASAN_OPTIONS="detect_leaks=0")
        self.p = subprocess.Popen([exe, self.path, str(self.port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self.log, text=True, env=env)
        self.logpath = self.log.name

    def cmd(self, line):
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return self.p.stdout.readline().strip()

    def state(self):
        out = self.cmd("state").split()
        d = {"state": out[1]}
        for kv in out[2:]:
            k, v = kv.split("=", 1)
            d[k] = v
        return d

    def text(self):
        h = self.cmd("settings").split(" ", 1)
        return bytes.fromhex(h[1]).decode() if len(h) > 1 else ""

    def http(self, method, path, fields=None, lan=False):
        c = http.client.HTTPConnection("127.0.0.2" if lan else "127.0.0.1", self.port, timeout=10)
        body = urllib.parse.urlencode(fields) if fields is not None else None
        headers = {"Host": "captive.apple.com", "User-Agent": "CaptiveNetworkSupport-481.0.1 wispr"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
        c.close()
        return r.status, r.getheader("Content-Type", ""), data

    def close(self):
        try:
            self.cmd("quit")
        except (BrokenPipeError, OSError):
            pass
        self.p.wait(timeout=10)
        self.log.close()
        with open(self.logpath) as f:
            log = f.read()
        bad = [line for line in log.splitlines() if "AddressSanitizer" in line or "runtime error" in line]
        return bad


def settings_bytes(text):
    return ("HFTCFG 1\n" + text + "end\n").encode() + b"\0"


def kept(text):
    """every setting but the networks, in order"""
    return [line for line in text.splitlines()[1:] if line != "end" and line.split("=")[0].rstrip("0123")
            not in ("ssid", "psk", "user", "anon", "nocheck") and not line.startswith("setup_psk=")]


def home(exe, work):
    m = Module(exe, settings_bytes("ssid=HomeNet\npsk=homepass1\n" + BASE), work, "home")
    m.cmd("world HomeNet psk homepass1 - 1 -55 1")
    m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 1")
    m.cmd("start")
    w = m.cmd("wait UP 3000")
    st = m.state()
    check("home: the saved home network is joined", w.startswith("ok") and st["ssid"] == "HomeNet" and
          st["ent"] == "0" and st["mode"] == "1" and st["sta_auth"] == "2", f"{w} ms, {st['ssid']}, WPA2-Enterprise "
          f"{'on' if st['ent'] == '1' else 'off'}, threshold {st['sta_auth']} (WPA_PSK)")
    code, ctype, body = m.http("GET", "/")
    check("home: any other address is the plain-text status page, as before", code == 200 and
          ctype.startswith("text/plain") and 'Wi-Fi     "HomeNet", channel 6' in body, body.splitlines()[3][:70])
    code, ctype, body = m.http("GET", "/setup")
    forms, text = page(body)
    check("home: /setup on the joined network is the setup page, asking for the setup password",
          code == 200 and ctype.startswith("text/html") and "setup" in forms.get("/save", []) and
          "setup" in forms.get("/forget", []) and "Joined HomeNet" in text, f"forms {forms}")
    before = m.text()
    code, _, body = m.http("POST", "/save", {"ssid": "eduroam", "user": "me@bu.edu", "psk": "Secret!23",
                                             "setup": "c5g-000000"})
    _, text = page(body)
    check("home: saving from the joined network with a wrong setup password is refused, nothing written",
          "Not saved: the setup password is not right" in text and m.text() == before)
    code, _, body = m.http("POST", "/save", {"ssid": "eduroam", "user": "me@bu.edu", "psk": "Secret!23",
                                             "setup": SETUP_PW})
    _, text = page(body)
    after = m.text()
    st = m.state()
    lines = after.splitlines()
    check("home: with the setup password it is saved first, the home network second, every other setting kept",
          'Saved "eduroam"' in text and [x for x in lines if x not in kept(after)][1:-1] ==
          ["ssid=eduroam", "psk=Secret!23", "user=me@bu.edu", "ssid1=HomeNet", "psk1=homepass1"] and
          kept(after) == kept(before) and
          st["state"] == "UP" and st["ssid"] == "HomeNet",
          f"{len(lines)} lines, {len(kept(after))} others kept in order; still on {st['ssid']}")
    check("home: the page never shows a saved password", "homepass1" not in body and "Secret!23" not in body)
    bad = m.close()
    check("home: no memory errors (AddressSanitizer, UBSan)", not bad, "; ".join(bad)[:200])
    return after


def eduroam(exe, work, text):
    m = Module(exe, text.encode() + b"\0", work, "eduroam")
    m.cmd("world HomeNet psk homepass1 - 0 -55 1")
    m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 1")
    m.cmd("start")
    w = m.cmd("wait UP 3000")
    st = m.state()
    check("eduroam: away from home, the saved eduroam login is joined", w.startswith("ok") and
          st["ssid"] == "eduroam" and st["ent"] == "1" and st["ca"] == "1" and st["tcoff"] == "1" and
          st["pmf"] == "1" and st["id"] == "me@bu.edu", f"{w} ms; PEAP: identity {st['id']}, roots "
          f"{'set' if st['ca'] == '1' else 'NOT set'}, date check {'off' if st['tcoff'] == '1' else 'ON'}, "
          f"PMF {'capable' if st['pmf'] == '1' else 'off'}")
    m.cmd("sleep 300")
    st = m.state()
    check("eduroam: joined, the joining task has ended (its 2.5 KB free for the fetch); WPA2-Enterprise left on",
          st["tasks"] == "0" and st["entoff"] == "0" and st["ent"] == "1",
          f"{st['tasks']} joining tasks; switched off while joined {st['entoff']} times")
    scans = int(st["scans"])
    m.cmd("drop")
    time.sleep(0.3)
    w = m.cmd("wait UP 3000")
    m.cmd("sleep 300")
    st = m.state()
    check("eduroam: lost and logged in again; the task ended again; still never switched off while joined",
          w.startswith("ok") and int(st["scans"]) == scans + 1 and st["tasks"] == "0" and st["entoff"] == "0" and
          st["ssid"] == "eduroam", f"{w} ms after the loss was seen, {int(st['scans']) - scans} new look around, "
          f"{st['tasks']} joining tasks after")
    bad = m.close()
    check("eduroam: no memory errors", not bad, "; ".join(bad)[:200])


def setup(exe, work):
    m = Module(exe, settings_bytes("ssid=eduroam\npsk=WrongPass\nuser=me@bu.edu\nssid1=HomeNet\npsk1=homepass1\n"
                                   + BASE), work, "setup")
    m.cmd("world HomeNet psk homepass1 - 0 -55 1")
    m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 1")
    m.cmd("world PhoneHotspot psk phonepass - 1 -48 1")
    t0 = time.time()
    m.cmd("start")
    w = m.cmd("wait SETUP 8000")
    st = m.state()
    check("setup: a refused login leads to the setup network after the 3 s of trying",
          w.startswith("ok") and st["mode"] == "3" and st["ap"] == f"HFT-C5G-SETUP,{SETUP_PW},3,6",
          f"{w} ms; mode {st['mode']} (APSTA); network {st['ap']} (name, password, WPA2-PSK, channel)")
    code, ctype, body = m.http("GET", "/hotspot-detect.html")
    forms, text = page(body)
    check("setup: a Mac's captive-portal address gets the setup page, no setup password asked on it",
          code == 200 and ctype.startswith("text/html") and forms.get("/save") == ["ssid", "user", "psk", "nocheck"]
          and "None of the saved networks could be joined" in text, f"forms {forms}")
    check("setup: the page says why eduroam failed, and lists the networks in range strongest first",
          "eduroam (login) last try 0 min ago: the login was refused: the login or the password, or the server's "
          "certificate" in text and text.index("PhoneHotspot -48 dBm password") < text.index("eduroam -63 dBm login"),
          text[text.find("Saved networks"):][:230])
    code, _, body = m.http("GET", "/status")
    check("setup: /status is still the status page", code == 200 and "setup network HFT-C5G-SETUP is open" in body)
    outs = []
    for name, t in (("captive.apple.com", "A"), ("www.bu.edu", "A"), ("captive.apple.com", "AAAA")):
        r = subprocess.run(["dig", "+tries=1", "+time=2", "@127.0.0.1", "-p", str(m.port + 1), name, t, "+short"],
                           capture_output=True, text=True)
        outs.append(r.stdout.strip())
    check("setup: the module's own name server (main/wifi.c) answers every name with the module", 
          outs == ["192.168.4.1", "192.168.4.1", ""], f"dig: {outs}")
    code, _, body = m.http("POST", "/save", {"ssid": "eduroam", "user": "me@bu.edu", "psk": "Secret!23"})
    _, text = page(body)
    w = m.cmd("wait UP 8000")
    st = m.state()
    after = m.text()
    check("setup: the right password saved on the page; the setup network closes and eduroam is joined",
          'Saved "eduroam". The module now closes this setup network' in text and w.startswith("ok") and
          st["ssid"] == "eduroam" and st["mode"] == "1" and after.count("ssid") == 2 and
          "psk=Secret!23" in after and "WrongPass" not in after, f"joined {w} after saving; {after.count('ssid')} "
          "networks saved")
    bad = m.close()
    check("setup: no memory errors", not bad, "; ".join(bad)[:200])


def nocheck(exe, work):
    m = Module(exe, settings_bytes("ssid=eduroam\npsk=Secret!23\nuser=me@bu.edu\n" + BASE), work, "nocheck")
    m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 0")
    m.cmd("start")
    w = m.cmd("wait SETUP 8000")
    code, _, body = m.http("POST", "/save", {"ssid": "eduroam", "user": "me@bu.edu", "psk": "Secret!23",
                                             "nocheck": "1"})
    w2 = m.cmd("wait UP 8000")
    st = m.state()
    check("nocheck: a server certificate from other roots is refused; with \"do not check\" ticked, joined",
          w.startswith("ok") and w2.startswith("ok") and st["ca"] == "0" and "nocheck=1" in m.text(),
          f"setup after {w.split()[-1]} ms; joined {w2.split()[-1]} ms after saving, roots {st['ca']}")
    bad = m.close()
    check("nocheck: no memory errors", not bad, "; ".join(bad)[:200])


def duo(exe, work):
    """test_wifi.c's driver hangs up a login 1.5 s after reaching the access point (for libnet80211's 30 s) unless
    main/wifi.c stops that; a try on a network with a login lasts 5 s here (LOGIN_MS, 90 s on the module)."""
    text = settings_bytes("ssid=eduroam\npsk=Secret!23\nuser=me@bu.edu\n" + BASE)
    bad = []

    def module(name, hold, answer, goodbye, nodisarm=False):
        m = Module(exe, text, work, name)
        m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 1")
        m.cmd(f"duo eduroam {hold} {answer} {goodbye}")
        if nodisarm:
            m.cmd("nodisarm 1")
        m.cmd("start")
        return m

    def ms(w):
        return int(w.split()[1]) if w.startswith("ok") else -1

    m = module("duo_held", 3000, "approved", 1)
    w = m.cmd("wait UP 9000")
    st = m.state()
    check("duo: a login held 3 s for a Duo request is waited for and joined, past the driver's own limit (1.5 s "
          "here): one try, so one request on the phone", ms(w) >= 3000 and st["connects"] == "1" and
          st["hangups"] == "0" and int(st["disarms"]) >= 1 and st["ssid"] == "eduroam",
          f"joined {w} ms after the start; {st['connects']} try; the driver's limit stopped {st['disarms']} times, "
          f"hung up {st['hangups']}")
    bad += m.close()
    m = module("duo_limit", 3000, "approved", 1, nodisarm=True)
    w = m.cmd("wait SETUP 12000")
    st = m.state()
    check("duo: the same login with the driver's limit left running (as before): hung up at the limit, try after "
          "try, and the setup network instead", w.startswith("ok") and int(st["hangups"]) >= 2 and
          st["state"] == "SETUP", f"hung up {st['hangups']} times in {st['connects']} tries; reason {st['reason']}")
    bad += m.close()
    m = module("duo_denied", 500, "denied", 1)
    w = m.cmd("wait SETUP 8000")
    st = m.state()
    _, _, body = m.http("GET", "/hotspot-detect.html")
    _, page_text = page(body)
    check("duo: the request denied: no second try (no second request), the setup network at once, the reason on "
          "its page", 0 <= ms(w) < 2000 and st["connects"] == "1" and "eduroam (login) last try 0 min ago: the login "
          "was refused: the login or the password, or the server's certificate, or a Duo request denied or not "
          "approved in time" in page_text, f"setup network {w} ms after the start; {st['connects']} try")
    m.cmd("duo eduroam 2500 approved 1")
    _, _, body = m.http("POST", "/save", {"ssid": "eduroam", "user": "me@bu.edu", "psk": "Secret!23"})
    _, page_text = page(body)
    w = m.cmd("wait UP 12000")
    st = m.state()
    check("duo: saved again, the page says to approve the request and that the module waits 90 s for it; approved "
          "2.5 s on, joined", "If a Duo request comes to your phone, approve it: the module waits up to 90 s for it. "
          "If it cannot, the setup network comes back within about 3 minutes" in page_text and w.startswith("ok") and
          st["connects"] == "2" and st["hangups"] == "0", f"joined {w} ms after saving")
    bad += m.close()
    m = module("duo_quiet_ap", 500, "denied", 0)
    w = m.cmd("wait SETUP 8000")
    st = m.state()
    check("duo: refused and the access point says nothing: the module hangs up itself (0.3 s on here, 3 s on the "
          "module), not after the whole try", 0 <= ms(w) < 2000 and st["connects"] == "1" and st["reason"] == "23",
          f"setup network {w} ms after the start; reason {st['reason']}")
    bad += m.close()
    m = module("duo_silent", 0, "silent", 1)
    w = m.cmd("wait SETUP 20000")
    st = m.state()
    _, _, body = m.http("GET", "/hotspot-detect.html")
    _, page_text = page(body)
    check("duo: never answered: each try lasts the whole LOGIN_MS (5 s here, 90 s on the module), not the 2 s of a "
          "network without a login; two tries, then the setup network", ms(w) >= 9500 and st["connects"] == "2" and
          st["hangups"] == "0" and "eduroam (login) last try 0 min ago: no answer in 90 s" in page_text,
          f"setup network {w} ms after the start; {st['connects']} tries")
    bad += m.close()
    check("duo: no memory errors", not bad, "; ".join(bad)[:200])


def keys(exe, work):
    """The Alpaca keys on the setup page: the key ID only as a hint, the secret never; new ones saved with every other
    setting kept, and the module restarted to use them (3 s on); when Alpaca refuses them (main/fetch.c), or there are
    none, the network left for the setup network, kept open for them."""
    bad = []
    home_text = settings_bytes("ssid=HomeNet\npsk=homepass1\n" + BASE)

    def restarted_within(m, s):
        t0 = time.time()
        st = m.state()
        while st["restarted"] == "0" and time.time() - t0 < s:
            time.sleep(0.2)
            st = m.state()
        return st["restarted"] == "1", time.time() - t0

    m = Module(exe, home_text, work, "keys_home")
    m.cmd("world HomeNet psk homepass1 - 1 -55 1")
    m.cmd("start")
    m.cmd("wait UP 3000")
    _, _, body = m.http("GET", "/setup", lan=True)
    forms, text = page(body)
    check("keys: on /setup from the joined network, the keys' form behind the setup password; the key ID only as "
          "PK...TKEY, the secret never", forms.get("/keys") == ["key", "secret", "setup"] and
          "Saved: key ID PK...TKEY" in text and "PKTESTKEY" not in body and "testsecret" not in body, f"forms {forms}")
    before = m.text()
    _, _, body = m.http("POST", "/keys", {"key": "PKNEWKEY00000000001", "secret": "newSecret1234567890abcdef",
                                          "setup": "c5g-000000"}, lan=True)
    _, text = page(body)
    check("keys: with a wrong setup password: refused, nothing written",
          "Keys not saved: the setup password is not right" in text and m.text() == before)
    cases = [({"key": "PK NEW", "secret": "abc"}, "the key ID must be 1 to 64 characters, with no spaces"),
             ({"key": "PKNEW", "secret": ""}, "the secret key must be 1 to 96 characters, with no spaces"),
             ({"key": "P" * 65, "secret": "abc"}, "the key ID must be 1 to 64 characters"),
             ({"key": "P" * 80, "secret": "abc"}, "the key ID or the secret key is too long"),
             ({"key": "PKNEW\nX", "secret": "abc"}, "the key ID or the secret key is too long, or has a line break")]
    got = []
    for fields, want in cases:
        _, _, body = m.http("POST", "/keys", dict(fields, setup=SETUP_PW), lan=True)
        got.append(f"Keys not saved: {want}" in page(body)[1])
    check("keys: what Alpaca could not take is refused with its reason, nothing written",
          all(got) and m.text() == before, f"{sum(got)} of {len(got)} refused")
    _, _, body = m.http("POST", "/keys", {"key": " PKNEWKEY00000000001  ", "secret": "newSecret1234567890abcdef ",
                                          "setup": SETUP_PW}, lan=True)
    _, text = page(body)
    after = m.text()
    ok, s = restarted_within(m, 8)
    lines, old = after.splitlines(), before.splitlines()
    check("keys: new ones saved (the spaces a paste can bring dropped), every other setting kept, the module "
          "restarted to use them", "Saved the Alpaca keys (key ID PK...0001). The module restarts in a few seconds "
          "to use them." in text and "apca_key=PKNEWKEY00000000001" in lines and
          "apca_secret=newSecret1234567890abcdef" in lines and not any("PKTESTKEY" in x or "testsecret" in x
                                                                       for x in lines) and
          [x for x in lines if not x.startswith("apca_")] == [x for x in old if not x.startswith("apca_")] and ok,
          f"restarted {s:.1f} s after saving; {len(lines)} lines")
    check("keys: the answer never shows the secret", "newSecret" not in body)
    bad += m.close()

    m = Module(exe, home_text, work, "keys_refused")
    m.cmd("world HomeNet psk homepass1 - 1 -55 1")
    m.cmd("start")
    m.cmd("wait UP 3000")
    m.cmd("sleep 300")
    m.cmd("keysrefused 403")
    w = m.cmd("wait SETUP 4000")
    st = m.state()
    check("keys: Alpaca refuses them, joined: the module leaves the network for the setup network",
          w.startswith("ok") and st["mode"] == "3" and st["keys"] == "1" and st["tasks"] == "1",
          f"{w} ms; {st['tasks']} joining task")
    m.cmd("sleep 6000")
    st = m.state()
    _, _, body = m.http("GET", "/hotspot-detect.html")
    forms, text = page(body)
    check("keys: nobody on it and the saved network in range, it stays open (3 looks' time); it says why, and asks "
          "for the keys without the setup password", st["state"] == "SETUP" and
          "Alpaca refused the module's API keys (HTTP 403)" in text and forms.get("/keys") == ["key", "secret"],
          f"{st['state']} after 6 s")
    m.cmd("apjoin")
    _, _, body = m.http("POST", "/save", {"ssid": "HomeNet", "user": "", "psk": "homepass1"})
    _, text = page(body)
    m.cmd("sleep 4000")
    st = m.state()
    check("keys: a network saved meanwhile: the setup network stays open for the keys",
          "Now the Alpaca keys below" in text and st["state"] == "SETUP", st["state"])
    _, _, body = m.http("POST", "/keys", {"key": "PKNEWKEY00000000002", "secret": "anotherSecret000000000000"})
    _, text = page(body)
    ok, s = restarted_within(m, 8)
    check("keys: new ones saved there: the module restarts to use them, and joins",
          "Saved the Alpaca keys (key ID PK...0002). The module restarts in a few seconds to use them, and joins your "
          "network." in text and ok and "apca_key=PKNEWKEY00000000002" in m.text(), f"restarted {s:.1f} s after saving")
    bad += m.close()

    m = Module(exe, settings_bytes("ssid=HomeNet\npsk=homepass1\nhost=hft-c5g\nport=8266\nfetch=1\nevery=15\n"
                                   "symbols=SOFI,F,AMC,INTC,PFE,T\n"), work, "keys_none")
    m.cmd("world HomeNet psk homepass1 - 1 -55 1")
    m.cmd("start")
    m.cmd("keysrefused -1")                                 # as the fetcher at the start, the module still joining
    w = m.cmd("wait SETUP 4000")
    st = m.state()
    _, _, body = m.http("GET", "/hotspot-detect.html")
    _, text = page(body)
    check("keys: none saved: once joined the module goes on to the setup network (one task), which asks for them",
          w.startswith("ok") and st["tasks"] == "1" and "The module has no Alpaca API keys" in text and
          "None saved." in text, f"{w} ms; {st['tasks']} joining task")
    bad += m.close()
    check("keys: no memory errors", not bad, "; ".join(bad)[:200])


def refusals(exe, work):
    m = Module(exe, settings_bytes("ssid=Nowhere\npsk=nowhere123\n" + BASE), work, "refusals")
    m.cmd("world eduroam ent Secret!23 me@bu.edu 1 -63 1")
    m.cmd("world PhoneHotspot psk phonepass - 1 -48 1")
    m.cmd("start")
    m.cmd("wait SETUP 8000")
    before = m.text()
    cases = [({"ssid": "eduroam", "user": "", "psk": "Secret!23"}, "this network needs a login"),
             ({"ssid": "eduroam", "user": "me", "psk": "Secret!23"}, "on eduroam the login is your full address"),
             ({"ssid": "PhoneHotspot", "user": "", "psk": "short"}, "psk must be 8 to 63 characters"),
             ({"ssid": "", "user": "", "psk": "whatever1"}, "the network's name is missing"),
             ({"ssid": "x" * 33, "user": "", "psk": "whatever1"}, "the network's name is missing, or longer than 32"),
             ({"ssid": "eduroam", "user": "me@bu.edu", "psk": "p" * 97}, "the login or the password is too long")]
    got = []
    for fields, want in cases:
        _, _, body = m.http("POST", "/save", fields)
        _, text = page(body)
        got.append(f"Not saved: {want}" in text)
    st = m.state()
    check("refusals: the page refuses what the module could not use, and writes nothing", all(got) and
          m.text() == before and st["state"] == "SETUP", f"{sum(got)} of {len(got)} refused with their reason")
    # forms sent by a browser: a newline in a value, and the order of fields
    _, _, body = m.http("POST", "/save", {"psk": "phone pass", "user": "", "ssid": "PhoneHotspot"})
    m.cmd("world PhoneHotspot psk phone_pass - 1 -48 1")
    w = m.cmd("wait UP 9000")
    st = m.state()
    check("refusals: a password with a space, fields in any order: saved as typed (here the wrong one, so not joined)",
          "psk=phone pass" in m.text() and not w.startswith("ok"), f"{w}")
    bad = m.close()
    check("refusals: no memory errors", not bad, "; ".join(bad)[:200])


def lost(exe, work):
    m = Module(exe, settings_bytes("ssid=HomeNet\npsk=homepass1\n" + BASE), work, "lost")
    m.cmd("world HomeNet psk homepass1 - 1 -55 1")
    m.cmd("start")
    m.cmd("wait UP 3000")
    m.cmd("drop")
    time.sleep(0.3)
    w = m.cmd("wait UP 3000")
    check("lost: a network lost and there again is joined again at once", w.startswith("ok"), f"{w} ms")
    m.cmd("failcreates 2")
    m.cmd("drop")
    time.sleep(0.3)
    w = m.cmd("wait UP 5000")
    m.cmd("sleep 300")
    st = m.state()
    check("lost: no memory for the joining task at first: tried again each second, then joined",
          w.startswith("ok") and st["timers"] == "2" and st["tasks"] == "0",
          f"{w} ms, {st['timers']} retries, {st['tasks']} joining tasks after")
    m.cmd("range HomeNet 0")
    m.cmd("drop")
    w = m.cmd("wait SETUP 12000")
    check("lost: a network gone for good: the setup network, after the quick tries and the 3 s",
          w.startswith("ok"), w)
    m.cmd("apjoin")
    m.cmd("range HomeNet 1")
    m.cmd("sleep 5000")
    st = m.state()
    check("lost: with someone on the setup network the module stays on it, though the network is back",
          st["state"] == "SETUP", f"{st['state']} after 5 s, {st['apclients']} on it")
    m.cmd("apleave")
    w = m.cmd("wait UP 9000")
    st = m.state()
    check("lost: nobody on the setup network: within a look or two the module leaves it and joins the network",
          w.startswith("ok") and st["mode"] == "1", f"{w} ms after the last one left")
    bad = m.close()
    check("lost: no memory errors", not bad, "; ".join(bad)[:200])


def blank(exe, work):
    m = Module(exe, b"\xff" * 4096, work, "blank")
    m.cmd("world PhoneHotspot psk phonepass - 1 -48 1")
    m.cmd("start")
    w = m.cmd("wait SETUP 2000")
    check("blank: no settings: the setup network at once", w.startswith("ok"), f"{w} ms")
    _, _, body = m.http("POST", "/save", {"ssid": "PhoneHotspot", "user": "", "psk": "phonepass"})
    w = m.cmd("wait UP 9000")
    text = m.text()
    check("blank: a network saved on a blank flash makes a fresh settings text, and is joined",
          text == "HFTCFG 1\nssid=PhoneHotspot\npsk=phonepass\nend\n" and w.startswith("ok"), repr(text))
    bad = m.close()
    m = Module(exe, settings_bytes("ssid=A1\npsk=aaaaaaaa\nssid1=B2\npsk1=bbbbbbbb\nssid2=C3\npsk2=cccccccc\n"
                                   "ssid3=D4\npsk3=dddddddd\n" + BASE), work, "full")
    m.cmd("world E5 psk eeeeeeee - 1 -40 1")
    m.cmd("start")
    m.cmd("wait SETUP 12000")
    _, _, body = m.http("POST", "/forget", {"ssid": "B2"})
    _, text = page(body)
    t1 = m.text()
    _, _, body = m.http("POST", "/save", {"ssid": "E5", "user": "", "psk": "eeeeeeee"})
    m.cmd("wait UP 9000")
    t2 = m.text()
    names = [line.split("=", 1)[1] for line in t2.splitlines() if line.split("=")[0] in ("ssid", "ssid1", "ssid2",
                                                                                         "ssid3")]
    check("blank: forgetting one, then saving with the list full: the new one first, the others in order",
          'Forgot "B2"' in text and "B2" not in t1 and names == ["E5", "A1", "C3", "D4"], f"{names}")
    m.cmd("range E5 0")
    m.cmd("drop")
    m.cmd("wait SETUP 15000")
    t0 = time.time()
    st = m.state()
    while st["restarted"] == "0" and time.time() - t0 < 25:
        time.sleep(0.5)
        st = m.state()
    check("blank: the setup network open 15 s with nobody on it and no saved network seen: a restart",
          st["restarted"] == "1", f"after {time.time() - t0:.0f} s")
    bad += m.close()
    check("blank: no memory errors", not bad, "; ".join(bad)[:200])


def portal(work):
    lib = os.path.join(work, "libportal.so")
    subprocess.run(["gcc", "-shared", "-fPIC", "-O1", "-Wall", "-Wextra", "-Werror", "-o", lib,
                    os.path.join(MAIN, "portal.c")], check=True)
    so = ctypes.CDLL(lib)
    so.portal_dns_answer.restype = ctypes.c_size_t
    so.portal_dns_answer.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_char_p]
    so.portal_form_field.restype = ctypes.c_int
    so.portal_form_field.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_char_p,
                                     ctypes.c_size_t]
    so.portal_content_length.restype = ctypes.c_long
    so.portal_content_length.argtypes = [ctypes.c_char_p]
    so.portal_html.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p]
    ip = bytes([192, 168, 4, 1])

    def answer(q):
        b = ctypes.create_string_buffer(q, 512)
        n = so.portal_dns_answer(b, len(q), 512, ip)
        return b.raw[:n]

    import dns.flags
    import dns.message
    import dns.rdatatype
    import dns.query
    ok, notes = True, []
    for name, rdtype, edns in (("captive.apple.com", "A", True), ("www.apple.com", "A", False),
                               ("captive.apple.com", "AAAA", True), ("captive.apple.com", "HTTPS", True),
                               ("connectivitycheck.gstatic.com", "A", True), ("hft-c5g.local", "A", False)):
        q = dns.message.make_query(name, rdtype, use_edns=0 if edns else None)
        q.flags |= dns.flags.RD
        r = dns.message.from_wire(answer(q.to_wire()))
        addrs = [rr.address for rrs in r.answer for rr in rrs]
        want = ["192.168.4.1"] if rdtype == "A" else []
        good = r.id == q.id and r.rcode() == 0 and r.flags & dns.flags.QR and r.flags & dns.flags.AA and \
            r.flags & dns.flags.RD and addrs == want and r.question == q.question
        ok &= bool(good)
        notes.append(f"{name} {rdtype}: {addrs or 'no answer'}")
    weird = [b"", b"\x00" * 11, dns.message.make_response(dns.message.make_query("a.b", "A")).to_wire(),
             b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x05apple",             # cut off in the name
             b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\xc0\x0c\x00\x01\x00\x01",  # a pointer
             b"\x12\x34\x01\x00\x00\x02\x00\x00\x00\x00\x00\x00\x01a\x00\x00\x01\x00\x01"]  # two questions
    quiet = [answer(w) == b"" for w in weird]
    check("portal: every name looked up on the setup network is the module (read back by dnspython)",
          ok and all(quiet), "; ".join(notes[:3]) + f"; {sum(quiet)} of {len(quiet)} broken queries left unanswered")
    # dig, from a tiny server with the same function
    srv = os.path.join(work, "dns_srv.c")
    with open(srv, "w") as f:
        f.write("""#include <arpa/inet.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include "portal.h"
int main(int argc, char **argv)
{
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons((uint16_t)atoi(argv[1])),
                            .sin_addr.s_addr = inet_addr("127.0.0.1")};
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0) return 1;
    printf("ready\\n");
    fflush(stdout);
    const uint8_t ip[4] = {192, 168, 4, 1};
    for (int k = 0; k < 3; k++) {
        uint8_t b[512];
        struct sockaddr_in from;
        socklen_t fl = sizeof from;
        int n = (int)recvfrom(s, b, sizeof b, 0, (struct sockaddr *)&from, &fl);
        size_t len = n > 0 ? portal_dns_answer(b, (size_t)n, sizeof b, ip) : 0;
        if (len) sendto(s, b, len, 0, (struct sockaddr *)&from, fl);
    }
    return 0;
}
""")
    exe = os.path.join(work, "dns_srv")
    subprocess.run(["gcc", "-O1", "-I", MAIN, "-o", exe, srv, os.path.join(MAIN, "portal.c")], check=True)
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sk.bind(("127.0.0.1", 0))
    port = sk.getsockname()[1]
    sk.close()
    p = subprocess.Popen([exe, str(port)], stdout=subprocess.PIPE, text=True)
    p.stdout.readline()
    outs = []
    for name, t in (("captive.apple.com", "A"), ("captive.apple.com", "AAAA"), ("example.org", "A")):
        r = subprocess.run(["dig", "+tries=1", "+time=2", f"@127.0.0.1", "-p", str(port), name, t, "+short"],
                           capture_output=True, text=True)
        outs.append(r.stdout.strip())
    p.wait(timeout=5)
    check("portal: dig gets the same answers from a server using it", outs == ["192.168.4.1", "", "192.168.4.1"],
          f"{outs}")
    body = b"ssid=My+Caf%C3%A9&user=me%40bu.edu&psk=p%26ss%3Dw+rd%21&nocheck=1&xssid=no&empty="

    def field(name, cap=100, data=body):
        b = ctypes.create_string_buffer(cap)
        n = so.portal_form_field(data, len(data), name.encode(), b, cap)
        return n, b.value.decode("utf-8", "replace") if n >= 0 else None
    got = [field("ssid"), field("user"), field("psk"), field("nocheck"), field("empty"), field("missing"),
           field("psk", cap=5), field("x", data=b"x=%0A"), field("x", data=b"x=%G1"), field("x", data=b"x=%4"),
           field("x", data=b"x=a%00b")]
    want = [(8, "My Café"), (9, "me@bu.edu"), (10, "p&ss=w rd!"), (1, "1"), (0, ""), (-1, None), (-2, None),
            (-2, None), (-2, None), (-2, None), (-2, None)]
    check("portal: the form's fields decoded (+, %-escapes, UTF-8), and bad ones refused", got == want,
          f"{sum(g == w for g, w in zip(got, want))} of {len(want)} as expected")
    cls = [so.portal_content_length(h) for h in (b"POST /save HTTP/1.1\r\nHost: x\r\nContent-Length: 42\r\n\r\n",
                                                 b"POST / HTTP/1.1\r\ncontent-length:7\r\n\r\n",
                                                 b"POST / HTTP/1.1\r\nHost: x\r\n\r\n",
                                                 b"POST / HTTP/1.1\r\nContent-Length: abc\r\n\r\n",
                                                 b"POST / HTTP/1.1\r\nX-Content-Length: 5\r\n\r\n")]
    check("portal: Content-Length read in any case, and none when missing or not a number", cls == [42, 7, -1, -1, -1],
          f"{cls}")
    b = ctypes.create_string_buffer(80)
    n = ctypes.c_int(0)
    so.portal_html(b, 80, ctypes.byref(n), "<a href=\"x\">Tom's & Jerry's</a>".encode())
    s1 = (b.value.decode(), n.value)
    b = ctypes.create_string_buffer(8)
    n = ctypes.c_int(0)
    so.portal_html(b, 8, ctypes.byref(n), b"a&b<c>d")
    s2 = (b.value.decode(), n.value)
    check("portal: names written into the page with & < > \" ' escaped, cut off safely when long",
          s1 == ("&lt;a href=&quot;x&quot;&gt;Tom&#39;s &amp; Jerry&#39;s&lt;/a&gt;", 65) and s2 == ("a&amp;b", 17),
          f"{s1[0][:40]}...; {s2}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--keep", action="store_true", help="keep the work folder (the logs)")
    a = ap.parse_args()
    work = tempfile.mkdtemp(prefix="esp01s-wifi-")
    exe = os.path.join(work, "test_wifi")
    subprocess.run(["gcc", "-std=gnu99", "-O1", "-g", "-Wall", "-Wextra", "-Wno-unused-parameter", "-Wno-sign-compare",
                    "-Wno-format-truncation", "-Werror", "-fsanitize=address,undefined", "-I",
                    os.path.join(HERE, "stub_wifi"), "-I", MAIN, "-o", exe, os.path.join(HERE, "test_wifi.c"),
                    os.path.join(MAIN, "config.c"), os.path.join(MAIN, "portal.c"), "-lpthread"], check=True)
    portal(work)
    text = home(exe, work)
    eduroam(exe, work, text)
    setup(exe, work)
    nocheck(exe, work)
    duo(exe, work)
    keys(exe, work)
    refusals(exe, work)
    lost(exe, work)
    blank(exe, work)
    print(f"{sum(results)} of {len(results)} passed" + (f"; logs in {work}" if a.keep or not all(results) else ""))
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
