"""Cboe's free delayed option chains, read the way its quotes page reads them: headless Chrome loads the page
www.cboe.com/delayed_quotes/<symbol>/quote_table and fetches each chain from it with the page's own request
(www-api.cboe.com/delayed_quote/api/v2/options/<SYMBOL>).  Requests made without a browser are refused here
(Cboe's site has blocked this network's direct requests since 23 November 2026).  The older files the page
also reads for some names (cdn-api.cboe.com/api/global/delayed_quotes/options/<SYMBOL>.json) were days old for
PFE and T on 27 November 2026; this address had all six of the day.

    with CboePages() as cp:
        got = cp.chains(["SOFI", "F"])     # {symbol: the chain's JSON text, or the exception that stopped it}

The chains are 15 minutes old during the session (host/hestonfpga/equity.py: CBOE_DELAY, parse_cboe).  One page
load for every call, so a round of six chains is one visit to the page.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request

import websockets

PAGE = "https://www.cboe.com/delayed_quotes/{sym}/quote_table"
CHAIN = "https://www-api.cboe.com/delayed_quote/api/v2/options/{sym}"


class _Cdp:
    """Chrome's DevTools protocol over one page's websocket: commands, and the events seen meanwhile."""

    def __init__(self, ws):
        self.ws, self.n, self.events = ws, 0, []

    async def call(self, method, timeout=60.0, **params):
        self.n += 1
        i = self.n
        await self.ws.send(json.dumps(dict(id=i, method=method, params=params)))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
            if msg.get("id") == i:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg["method"])

    async def wait_event(self, name, timeout):
        t0 = time.time()
        if name in self.events:
            return True
        while time.time() - t0 < timeout:
            try:
                msg = json.loads(await asyncio.wait_for(self.ws.recv(), max(0.1, timeout - (time.time() - t0))))
            except asyncio.TimeoutError:
                break
            if msg.get("method") == name:
                return True
        return False


class CboePages:
    def __init__(self, chrome: str = "google-chrome", timeout: float = 90.0):
        self.chrome, self.timeout = chrome, timeout
        self.profile = tempfile.mkdtemp(prefix="cboe_chrome_")      # kept between calls: the page's files cached

    def close(self):
        shutil.rmtree(self.profile, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def chains(self, symbols) -> dict:
        symbols = [s.upper() for s in symbols]
        try:
            return asyncio.run(asyncio.wait_for(self._chains(symbols), self.timeout))
        except Exception as e:                                       # no page: every symbol without its chain
            return {s: e for s in symbols}

    def _page_ws(self) -> str:
        port_file = os.path.join(self.profile, "DevToolsActivePort")
        for _ in range(200):
            if os.path.exists(port_file):
                txt = open(port_file).read().split()
                if txt:
                    port = int(txt[0])
                    for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=10)):
                        if t.get("type") == "page":
                            return t["webSocketDebuggerUrl"]
            time.sleep(0.1)
        raise RuntimeError("Chrome did not start")

    async def _chains(self, symbols):
        try:
            os.remove(os.path.join(self.profile, "DevToolsActivePort"))
        except OSError:
            pass
        proc = subprocess.Popen([self.chrome, "--headless=new", "--remote-debugging-port=0",
                                 f"--user-data-dir={self.profile}", "--no-first-run", "--no-default-browser-check",
                                 "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            async with websockets.connect(self._page_ws(), max_size=256 << 20) as ws:
                cdp = _Cdp(ws)
                await cdp.call("Page.enable")
                await cdp.call("Page.navigate", url=PAGE.format(sym=symbols[0].lower()))
                if not await cdp.wait_event("Page.loadEventFired", 45.0):
                    raise RuntimeError("Cboe's page did not load")
                title = (await cdp.call("Runtime.evaluate", expression="document.title",
                                        returnByValue=True)).get("result", {}).get("value", "")
                if "Attention Required" in title or "blocked" in title.lower():
                    raise RuntimeError(f"Cboe's page refused: {title}")
                out = {}
                for s in symbols:
                    expr = ("fetch(%s, {cache: 'no-store'}).then(r => r.ok ? r.text() : "
                            "Promise.reject(new Error('HTTP ' + r.status)))" % json.dumps(CHAIN.format(sym=s)))
                    try:
                        r = await cdp.call("Runtime.evaluate", expression=expr, awaitPromise=True,
                                           returnByValue=True, timeout=60.0)
                        if "exceptionDetails" in r:
                            d = r["exceptionDetails"]
                            raise RuntimeError((d.get("exception") or {}).get("description") or d.get("text"))
                        out[s] = r["result"]["value"]
                    except Exception as e:
                        out[s] = e
                return out
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
