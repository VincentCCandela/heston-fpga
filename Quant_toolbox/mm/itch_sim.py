"""
NASDAQ TotalView-ITCH 5.0 messages for the FPGA market maker.

  - encode the messages the order book uses (A F E C X D U P, plus R and S)
  - generate a synthetic but realistic order flow for one stock, with another
    stock's messages mixed in (the FPGA has to filter them out)
  - read NASDAQ's real ITCH files and keep one stock
  - write itch_replay.mem for the FPGA replay ROM

Real data: NASDAQ publishes full-day ITCH 5.0 files at
https://emi.nasdaq.com/ITCH/Nasdaq%20ITCH/  (several GB each, gzip). Use
read_nasdaq_file() to cut one stock out of one.

The byte format everywhere is NASDAQ's file format: a 2-byte big-endian length,
then the message. Prices are integers in 1/10000 dollar.
"""

import gzip
import math
import random
import struct

TICK = 100                       # one cent in ITCH price units


# --------------------------------------------------------------------------- #
# Encoding
# --------------------------------------------------------------------------- #
def _sym(symbol):
    return symbol.encode().ljust(8)[:8]


def _ts(ns):
    return (ns & ((1 << 48) - 1)).to_bytes(6, "big")


def frame(msg):
    return struct.pack(">H", len(msg)) + msg


def msg_S(ts, event=b"O"):
    return struct.pack(">cHH6sc", b"S", 0, 0, _ts(ts), event)


def msg_R(locate, symbol, ts):
    return struct.pack(">cHH6s8sccIcc2scccccIc", b"R", locate, 0, _ts(ts), _sym(symbol),
                       b"Q", b"N", 100, b"N", b"C", b"Z ", b"P", b"N", b"N", b"1", b"N", 0, b"N")


def msg_A(locate, ts, ref, buy, shares, symbol, price):
    return struct.pack(">cHH6sQcI8sI", b"A", locate, 0, _ts(ts), ref,
                       b"B" if buy else b"S", shares, _sym(symbol), price)


def msg_F(locate, ts, ref, buy, shares, symbol, price, mpid=b"FPGA"):
    return msg_A(locate, ts, ref, buy, shares, symbol, price).replace(b"A", b"F", 1) + mpid


def msg_E(locate, ts, ref, shares, match):
    return struct.pack(">cHH6sQIQ", b"E", locate, 0, _ts(ts), ref, shares, match)


def msg_C(locate, ts, ref, shares, match, price):
    return struct.pack(">cHH6sQIQcI", b"C", locate, 0, _ts(ts), ref, shares, match, b"Y", price)


def msg_X(locate, ts, ref, shares):
    return struct.pack(">cHH6sQI", b"X", locate, 0, _ts(ts), ref, shares)


def msg_D(locate, ts, ref):
    return struct.pack(">cHH6sQ", b"D", locate, 0, _ts(ts), ref)


def msg_U(locate, ts, ref, new_ref, shares, price):
    return struct.pack(">cHH6sQQII", b"U", locate, 0, _ts(ts), ref, new_ref, shares, price)


def msg_P(locate, ts, ref, buy, shares, symbol, price, match):
    return struct.pack(">cHH6sQcI8sIQ", b"P", locate, 0, _ts(ts), ref,
                       b"B" if buy else b"S", shares, _sym(symbol), price, match)


EXPECTED_LEN = {b"A": 36, b"F": 40, b"E": 31, b"C": 36, b"X": 23, b"D": 19,
                b"U": 35, b"P": 44, b"R": 39, b"S": 12}


# --------------------------------------------------------------------------- #
# Synthetic market
# --------------------------------------------------------------------------- #
class SyntheticMarket:
    """
    Order flow for one stock: limit orders arrive near the touch, get partly
    cancelled, deleted, replaced, or executed at the touch. Executions eat the
    best level, new orders refill it from the other side's price, so the mid
    wanders like a real one. A second stock's messages are mixed in.

    Timestamps advance ~mean_dt_ms per message (used by the fill simulator).
    """

    def __init__(self, symbol="AAPL", locate=7, price=230.00, seed=1,
                 other_symbol="MSFT", other_locate=13, mean_dt_ms=5.0):
        self.rng = random.Random(seed)
        self.symbol, self.locate = symbol, locate
        self.other_symbol, self.other_locate = other_symbol, other_locate
        self.mid = int(round(price * 10000 / TICK)) * TICK
        self.fv = float(self.mid)                # latent "true" price
        self.ts = 34_200_000_000_000          # 9:30:00 in ns since midnight
        self.mean_dt = mean_dt_ms * 1e6
        self.next_ref = 1_000_000
        self.match = 1
        self.orders = {}                       # ref -> [buy, price, shares]
        self.other_orders = []

    # ---- helpers
    def _tick_time(self):
        self.ts += max(1, int(self.rng.expovariate(1 / self.mean_dt)))
        return self.ts

    def _new_ref(self):
        self.next_ref += self.rng.randint(1, 3)
        return self.next_ref

    def _best(self, buy):
        prices = [p for b, p, s in self.orders.values() if b == buy]
        if not prices:
            return None
        return max(prices) if buy else min(prices)

    def _add_price(self, buy):
        """A few ticks from the true price, never crossing the other side."""
        k = min(int(self.rng.expovariate(0.3)), 30)
        if buy:
            p = int(self.fv // TICK) * TICK - k * TICK
        else:
            p = -int(-self.fv // TICK) * TICK + k * TICK
        opp = self._best(not buy)
        if opp is not None:
            p = min(p, opp - TICK) if buy else max(p, opp + TICK)
        return max(p, TICK)

    def _shares(self):
        return 100 * self.rng.randint(1, 5)

    def _at_touch(self, buy):
        best = self._best(buy)
        refs = [r for r, (b, p, s) in self.orders.items() if b == buy and p == best]
        return refs[0] if refs else None       # oldest first (dict keeps insertion order)

    # ---- one message
    def step(self):
        ts = self._tick_time()
        rng = self.rng

        if rng.random() < 0.15:                # the other stock
            if self.other_orders and rng.random() < 0.45:
                ref = self.other_orders.pop(rng.randrange(len(self.other_orders)))
                return msg_D(self.other_locate, ts, ref)
            ref = self._new_ref()
            self.other_orders.append(ref)
            return msg_A(self.other_locate, ts, ref, rng.random() < 0.5, self._shares(),
                         self.other_symbol, 4_200_000 + TICK * rng.randint(-50, 50))

        loc = self.locate
        r = rng.random()
        live = list(self.orders)

        # The "true" price wanders; resting orders on the wrong side of it get
        # taken out, which is what moves the touch.
        self.fv += rng.gauss(0, 0.35 * TICK)
        bb, ba = self._best(True), self._best(False)
        stale_ask = ba is not None and ba < self.fv - TICK / 2
        stale_bid = bb is not None and bb > self.fv + TICK / 2
        if (stale_ask or stale_bid) and rng.random() < 0.6:
            buy = stale_bid                                 # the side being hit
            ref = self._at_touch(buy)
            o = self.orders.pop(ref)
            self.match += 1
            return msg_E(loc, ts, ref, o[2], self.match)

        if len(live) > 140:
            r = 0.6                                         # too many orders: delete one

        if len(live) < 30 or r < 0.40:                     # add
            buy = rng.random() < 0.5
            price, shares, ref = self._add_price(buy), self._shares(), self._new_ref()
            self.orders[ref] = [buy, price, shares]
            if rng.random() < 0.1:
                return msg_F(loc, ts, ref, buy, shares, self.symbol, price)
            return msg_A(loc, ts, ref, buy, shares, self.symbol, price)

        if r < 0.52:                                       # partial cancel
            ref = rng.choice(live)
            o = self.orders[ref]
            n = rng.randint(1, o[2])
            o[2] -= n
            if o[2] == 0:
                del self.orders[ref]
            return msg_X(loc, ts, ref, n)

        if r < 0.70:                                       # delete
            ref = rng.choice(live)
            del self.orders[ref]
            return msg_D(loc, ts, ref)

        if r < 0.86:                                       # execution at the touch
            buy = rng.random() < 0.5
            ref = self._at_touch(buy)
            if ref is None:
                return msg_D(loc, ts, rng.randint(1, 10**6))   # unknown ref: a miss
            o = self.orders[ref]
            n = o[2] if rng.random() < 0.5 else rng.randint(1, o[2])
            o[2] -= n
            price = o[1]
            if o[2] == 0:
                del self.orders[ref]
            self.match += 1
            if rng.random() < 0.15:
                return msg_C(loc, ts, ref, n, self.match, price)
            return msg_E(loc, ts, ref, n, self.match)

        if r < 0.95:                                       # replace
            ref = rng.choice(live)
            buy, price, _ = self.orders.pop(ref)
            new_ref, shares = self._new_ref(), self._shares()
            opp = self._best(not buy)
            new_price = price + TICK * rng.randint(-3, 3)
            if opp is not None:
                new_price = min(new_price, opp - TICK) if buy else max(new_price, opp + TICK)
            new_price = max(new_price, TICK)
            self.orders[new_ref] = [buy, new_price, shares]
            return msg_U(loc, ts, ref, new_ref, shares, new_price)

        if r < 0.99:                                       # hidden order traded
            b, a = self._best(True), self._best(False)
            price = (b + a) // 2 if b and a else self.mid
            self.match += 1
            return msg_P(loc, ts, 0, rng.random() < 0.5, self._shares(), self.symbol,
                         price, self.match)

        return msg_D(loc, ts, rng.randint(1, 10**6))       # unknown ref: a miss

    def messages(self, max_bytes):
        """Framed bytes (S + R + order flow) up to max_bytes, plus the messages' end offsets."""
        out = [frame(msg_S(self.ts)),
               frame(msg_R(self.other_locate, self.other_symbol, self.ts)),
               frame(msg_R(self.locate, self.symbol, self.ts))]
        size = sum(map(len, out))
        while True:
            m = frame(self.step())
            if size + len(m) > max_bytes:
                break
            out.append(m)
            size += len(m)
        return out


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def split_frames(data):
    """bytes of [len][msg][len][msg]... -> list of framed messages"""
    out, i = [], 0
    while i + 2 <= len(data):
        n = struct.unpack_from(">H", data, i)[0]
        out.append(data[i:i + 2 + n])
        i += 2 + n
    return out


def read_nasdaq_file(path, symbol, max_bytes=60_000, keep_other=0.0, skip_msgs=0, seed=0):
    """
    Cut one stock out of a NASDAQ ITCH 5.0 day file (plain or .gz).
    Keeps the system/stock directory messages for the stock, its order messages,
    and a fraction `keep_other` of other stocks' messages (to exercise the
    filter). skip_msgs skips the stock's first messages (e.g. the pre-open).
    """
    rng = random.Random(seed)
    opener = gzip.open if str(path).endswith(".gz") else open
    target, out, size, seen = None, [], 0, 0
    with opener(path, "rb") as f:
        while True:
            head = f.read(2)
            if len(head) < 2:
                break
            n = struct.unpack(">H", head)[0]
            msg = f.read(n)
            t = msg[:1]
            loc = struct.unpack_from(">H", msg, 1)[0] if n >= 3 else 0
            keep = False
            if t == b"R" and msg[11:19] == _sym(symbol):
                target, keep = loc, True
            elif target is not None and loc == target and t in b"AFECXDUP":
                seen += 1
                keep = seen > skip_msgs
            elif target is not None and seen > skip_msgs and t in b"AFECXDUP":
                keep = rng.random() < keep_other
            if keep:
                fr = head + msg
                if size + len(fr) > max_bytes:
                    break
                out.append(fr)
                size += len(fr)
    if target is None:
        raise ValueError(f"{symbol} not found in {path}")
    return out


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #
def write_mem(frames, path="itch_replay.mem"):
    data = b"".join(frames)
    with open(path, "w") as f:
        f.write("\n".join(f"{b:02x}" for b in data) + "\n")
    return data


def write_bin(frames, path="itch_replay.bin"):
    data = b"".join(frames)
    with open(path, "wb") as f:
        f.write(data)
    return data


if __name__ == "__main__":
    frames = SyntheticMarket(seed=1).messages(60_000)
    data = write_mem(frames)
    write_bin(frames)
    print(f"{len(frames)} messages, {len(data)} bytes -> itch_replay.mem / itch_replay.bin")
