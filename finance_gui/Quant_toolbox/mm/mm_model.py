"""
Bit-exact Python model of the FPGA market maker (rtl/mm_core.v + mm_replay.v).

Same integer arithmetic, same book truncation, same order of events, and the
same clock timing (the risk gate's order-rate limit counts clocks, so the model
counts them too). If the board and this model report the same order hash, they
made exactly the same decisions.

It also generates the option fills: Avellaneda-Stoikov style, a quote at
distance d from fair value gets hit at rate A*exp(-k*d) per second.

Run:
    python mm_model.py                 # synthetic market (itch_sim.py)
    python mm_model.py --itch file.gz --symbol AAPL     # a real NASDAQ day file

Writes:
    itch_replay.mem / .bin   ITCH bytes for the FPGA ROM
    fills.mem / fills.txt    the fills, for the FPGA
    run_config.json          configuration + expected results (for fpga_mm_vio.py)
    model_log.txt            every order the risk gate saw, with its clock and decision
"""

import argparse
import json
import math
import random
import time
from pathlib import Path

from itch_sim import SyntheticMarket, read_nasdaq_file, split_frames, write_bin, write_mem

# Must match the RTL parameters
ORDER_BITS = 12
LEVELS = 16
GAP = 64
CLEAR_CYCLES = 1 << ORDER_BITS
STREAM_START = CLEAR_CYCLES + 1      # risk-clock of the first byte read (measured in tb, see README)
# clocks from "last byte read from ROM" to book_upd, per message type
BOOK_DELAY = {"A": 8, "F": 8, "E": 7, "C": 7, "X": 7, "D": 7, "U": 11}
MM_DELAY = 10                        # book_upd (or fill) -> first order at the risk gate

M32 = 0xFFFFFFFF


def set_sizes(order_bits, levels):
    """Change the book sizes (to match a differently-parameterised RTL build)."""
    global ORDER_BITS, LEVELS, CLEAR_CYCLES, STREAM_START
    ORDER_BITS, LEVELS = order_bits, levels
    CLEAR_CYCLES = 1 << ORDER_BITS
    STREAM_START = CLEAR_CYCLES + 1


def s32(x):
    x &= M32
    return x - (1 << 32) if x & 0x80000000 else x


def q(v, frac):
    return int(round(v * (1 << frac)))


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def bs_call_greeks(S, K, sigma, T, r):
    """Black-Scholes in per-trading-day units, like black_Scholes.py"""
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    vol = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma ** 2 / 2) * T) / vol
    d2 = d1 - vol
    call = S * N(d1) - K * math.exp(-r * T) * N(d2)
    gamma = math.exp(-d1 ** 2 / 2) / math.sqrt(2 * math.pi) / (S * vol)
    return call, N(d1), gamma


def make_config(S_ref, K=None, sigma=0.015, T=20, r=0.04 / 252, symbol="AAPL"):
    K = K or round(S_ref, 2)
    C, delta, gamma = bs_call_greeks(S_ref, K, sigma, T, r)
    return {
        "symbol": symbol, "locate": 0,
        "option": {"S_ref": S_ref, "K": K, "sigma": sigma, "T": T, "r": r,
                   "C_ref": C, "delta": delta, "gamma": gamma},
        "s_ref": q(S_ref, 16), "c_ref": q(C, 16), "delta": q(delta, 24), "gamma": q(gamma, 24),
        "enable": 1,
        "half_spread": q(0.05, 16),      # quote 5 cents either side of the reservation price
        "skew": q(0.004, 16),            # lean 0.4 cent per contract of inventory
        "quote_size": 5,                 # contracts
        "max_inv": 40,
        "hedge_thresh": 300,             # shares of net delta before hedging
        "kill": 0,
        "max_qty_opt": 20, "max_qty_stk": 3000,
        "max_pos_opt": 30,               # tighter than max_inv, so risk sometimes says no
        "max_pos_stk": 4000,
        "band_opt": 5000,                # $0.50 from fair value
        "band_stk": 1000,                # $0.10 from the mid
        "max_notional": 1_000_000 * 10000,
        "burst": 8, "refill": 120,       # 8 orders at once, then 1 per 120 clocks
        # fill simulator (not on the FPGA)
        "fill_A": 30.0, "fill_k": 30.0,  # hits per second at the fair value, decay per $
    }


PROFILES = {
    "default": {},
    # tight limits, so every risk check fires at some point
    "tight": {"max_pos_opt": 10, "band_opt": 600, "max_qty_stk": 530,
              "max_notional": 122_500 * 10000, "refill": 60},
    "kill": {"kill": 1},
}


# --------------------------------------------------------------------------- #
# Hardware blocks
# --------------------------------------------------------------------------- #
class BookSide:
    def __init__(self, is_bid):
        self.is_bid, self.lv, self.dropped = is_bid, [], 0     # lv = [[px, qty], ...]

    def op(self, px, delta):
        lv = self.lv
        better = (lambda p: p > px) if self.is_bid else (lambda p: p < px)
        for i, (p, qty) in enumerate(lv):
            if p == px:
                newq = qty + delta
                if newq <= 0:
                    del lv[i]
                else:
                    lv[i][1] = newq
                return
        if delta > 0:
            pos = sum(1 for p, _ in lv if better(p))
            if pos < LEVELS:
                if len(lv) == LEVELS:
                    lv.pop()
                    self.dropped += 1
                lv.insert(pos, [px, delta])
            else:
                self.dropped += 1

    @property
    def top(self):
        return (self.lv[0][0], self.lv[0][1], True) if self.lv else (0, 0, False)


class Pipeline:
    """parser -> book -> market maker -> risk, one message at a time, with clock times"""

    def __init__(self, cfg, log=True):
        self.cfg = cfg
        self.sym = cfg["symbol"].encode().ljust(8)[:8]
        self.learned = 0
        self.n_msgs = self.n_matched = self.n_miss = self.n_collide = self.trades = 0
        self.table = {}
        self.bids, self.asks = BookSide(True), BookSide(False)
        # market maker
        self.inv = self.stock_pos = self.fair = self.delta_now = 0
        self.wb_on = self.wa_on = False
        self.wb_px = self.wa_px = 0
        # risk
        self.opt_pos = self.stk_pos = self.n_acc = self.n_rej = self.rej_seen = 0
        self.tok_v, self.tok_c = cfg["burst"], 0          # tokens at clock tok_c
        # results
        self.hash = 0
        self.lat = []
        self.log = [] if log else None
        self.rej_counts = [0] * 6        # kill, qty, band, position, notional, rate

    # ------------------------------------------------------------ parser + book
    def message(self, msg, c_last):
        """msg: one ITCH message (no length). c_last: clock its last byte was read from ROM."""
        self.n_msgs += 1
        t = chr(msg[0])
        loc = int.from_bytes(msg[1:3], "big")
        if t == "R" and msg[11:19] == self.sym:
            self.learned = loc
        locate = self.cfg["locate"] or self.learned
        if t not in "AFECXDUP" or locate == 0 or loc != locate:
            return
        self.n_matched += 1
        ref = int.from_bytes(msg[11:19], "big")
        u = self.book_event(t, msg, ref)
        if u and self.bids.lv and self.asks.lv:
            self.quote(c_last + BOOK_DELAY[t], trig_clock=c_last, from_fill=False)

    def _slot(self, ref):
        return ref & ((1 << ORDER_BITS) - 1)

    def _level(self, buy, px, delta):
        (self.bids if buy else self.asks).op(px, delta)

    def _add(self, ref, buy, px, sh):
        s = self._slot(ref)
        e = self.table.get(s)
        if e:
            self.n_collide += 1
            self._level(e[0], e[1], -e[2])
        self.table[s] = (buy, px, sh, ref)
        self._level(buy, px, sh)

    def book_event(self, t, m, ref):
        """True if the book was updated (book_upd pulse)"""
        be = lambda a, b: int.from_bytes(m[a:b], "big")
        if t in "AF":
            self._add(ref, m[19] == ord("B"), be(32, 36), be(20, 24))
            return True
        if t == "P":
            self.trades += 1
            return False
        s = self._slot(ref)
        e = self.table.get(s)
        if not e or e[3] != ref:
            self.n_miss += 1
            return False
        buy, px, sh, _ = e
        if t in "ECX":
            n = min(be(19, 23), sh)
            rem = sh - n
            self.table[s] = (buy, px, rem, ref) if rem else None
            if self.table[s] is None:
                del self.table[s]
            self._level(buy, px, -n)
            if t != "X":
                self.trades += 1
            return True
        del self.table[s]
        self._level(buy, px, -sh)
        if t == "U":
            self._add(be(19, 27), buy, be(31, 35), be(27, 31))
        return True

    # ------------------------------------------------------------ market maker
    def quote(self, u, trig_clock, from_fill):
        c = self.cfg
        bid, ask = self.bids.top[0], self.asks.top[0]
        mid = (bid + ask) >> 1
        s_q = s32((mid * 429497) >> 16)
        ds = s32(s_q - c["s_ref"])
        t1 = (c["delta"] * ds) >> 24
        ds2 = (ds * ds) >> 16
        gds = (c["gamma"] * ds) >> 16
        t2 = (c["gamma"] * ds2) >> 25
        self.delta_now = s32(c["delta"] + gds)
        self.fair = s32(s32(c["c_ref"] + t1) + t2)
        res = s32(self.fair - self.inv * c["skew"])
        hn = (self.inv * 100 * self.delta_now) >> 24
        bid_c = ((res - c["half_spread"]) * 100) >> 16
        ask_c = -((-(res + c["half_spread"]) * 100) >> 16)
        fair_e4 = ((self.fair * 10000) >> 16) & M32
        net = hn + self.stock_pos

        want_bid = bool(c["enable"]) and bid_c >= 1 and self.inv < c["max_inv"]
        want_ask = bool(c["enable"]) and ask_c >= 1 and self.inv > -c["max_inv"]
        ask_adj = bid_c + 1 if ask_c <= bid_c else ask_c
        bid_e4, ask_e4 = (bid_c * 100) & M32, (ask_adj * 100) & M32

        orders = []
        if want_bid != self.wb_on or (want_bid and bid_e4 != self.wb_px):
            orders.append((0, 1, bid_e4 if want_bid else 0, c["quote_size"] if want_bid else 0, fair_e4))
        if want_ask != self.wa_on or (want_ask and ask_e4 != self.wa_px):
            orders.append((0, 0, ask_e4 if want_ask else 0, c["quote_size"] if want_ask else 0, fair_e4))
        thr = c["hedge_thresh"]
        if c["enable"] and (net > thr or net < -thr):
            buy = net < 0
            orders.append((1, int(buy), ask if buy else bid, min(abs(net), 65535), mid))

        for k, o in enumerate(orders):
            clk = u + MM_DELAY + k
            self.risk(clk, *o)
            if k == 0:
                self.lat.append(clk + 1 - trig_clock if from_fill else clk - trig_clock)

    # ------------------------------------------------------------ risk gate
    def _tokens_at(self, clk):
        """Token count during clock clk. A token is added at the end of every
        clock n with n % R == R-1 (capped at burst); count those in [tok_c, clk-1]."""
        R = self.cfg["refill"]
        k = clk // R - self.tok_c // R
        return min(self.cfg["burst"], self.tok_v + k)

    def risk(self, clk, instr, buy, px, qty, ref):
        c = self.cfg
        if self.log is not None:
            self.log.append(f"{clk} {instr} {buy} {px} {qty}")
        cancel = qty == 0
        tokens = self._tokens_at(clk)
        pos = self.stk_pos if instr else self.opt_pos
        lim = c["max_pos_stk"] if instr else c["max_pos_opt"]
        after = pos + qty if buy else pos - qty
        reasons = 0
        if not cancel:
            reasons |= 1 if c["kill"] else 0
            reasons |= 2 if qty > (c["max_qty_stk"] if instr else c["max_qty_opt"]) else 0
            reasons |= 4 if abs(px - ref) > (c["band_stk"] if instr else c["band_opt"]) else 0
            reasons |= 8 if (after > lim or after < -lim) else 0
            reasons |= 16 if px * qty * (1 if instr else 100) > c["max_notional"] else 0
            reasons |= 32 if tokens == 0 else 0
        if reasons:
            self.n_rej += 1
            self.rej_seen |= reasons
            for i in range(6):
                self.rej_counts[i] += (reasons >> i) & 1
            if self.log is not None:
                self.log.append(f"  REJ {reasons}")
            return
        self.n_acc += 1
        if self.log is not None:
            self.log.append("  ACC")
        if not cancel:
            R = c["refill"]
            refill_now = 1 if clk % R == R - 1 else 0
            self.tok_v = min(c["burst"], tokens + refill_now) - 1
            self.tok_c = clk + 1
        if instr:
            self.stk_pos += qty if buy else -qty
            self.stock_pos += qty if buy else -qty
        elif buy:
            self.wb_on, self.wb_px = qty != 0, px
        else:
            self.wa_on, self.wa_px = qty != 0, px
        mix = (px ^ (qty << 16) ^ (buy << 1) ^ instr) & M32
        self.hash = (((self.hash << 5) | (self.hash >> 27)) & M32) ^ mix

    # ------------------------------------------------------------ fills
    def fill(self, buy, qty, f_clock):
        self.inv += qty if buy else -qty
        self.opt_pos += qty if buy else -qty
        if self.log is not None:
            self.log.append(f"FILL {f_clock} {int(buy)} {qty}")
        if self.bids.lv and self.asks.lv:
            self.quote(f_clock, trig_clock=f_clock, from_fill=True)

    # ------------------------------------------------------------ results
    def status(self):
        lat = self.lat
        return {
            "msgs": self.n_msgs, "matched": self.n_matched,
            "bid_px": self.bids.top[0], "ask_px": self.asks.top[0],
            "fair": self.fair & M32, "delta_now": self.delta_now & M32,
            "inv": self.inv, "stock_pos": self.stock_pos,
            "opt_pos_risk": self.opt_pos, "stk_pos_risk": self.stk_pos,
            "n_acc": self.n_acc, "n_rej": self.n_rej, "rej_seen": self.rej_seen,
            "n_miss": self.n_miss, "n_collide": self.n_collide,
            "n_dropped": self.bids.dropped + self.asks.dropped,
            "hash": self.hash, "trades": self.trades,
            "lat_min": min(lat) if lat else 0xFFFFFFFF, "lat_max": max(lat) if lat else 0,
            "lat_sum": sum(lat), "lat_count": len(lat),
        }


# --------------------------------------------------------------------------- #
# Running a replay
# --------------------------------------------------------------------------- #
def run(frames, cfg, fills=None, seed=7, log=True, record=False):
    """
    Replays the frames through the model with the FPGA's clock timing.
    fills=None: generate fills (Avellaneda-Stoikov). Otherwise a list of
    (end_addr, buy, qty) to apply, as on the FPGA.
    record=True keeps, for plotting, one row per message of our stock:
        p.history = [(t_seconds, mid, fair, bid or None, ask or None, inv, stock_pos), ...]
    and the time the model took per message: p.msg_ns, p.order_ns (messages
    that produced an order).
    Returns (pipeline, fills, stream_cycles).
    """
    p = Pipeline(cfg, log)
    p.history, p.msg_ns, p.order_ns = [], [], []
    t_first = None
    clock = time.perf_counter_ns
    rng = random.Random(seed)
    gen = fills is None
    out_fills = [] if gen else list(fills)
    pending = list(fills or [])
    n_fills = 0
    addr = 0
    last_ts = None
    for fr in frames:
        msg = fr[2:]
        end = addr + len(fr) - 1
        c_last = STREAM_START + end + (2 * GAP + 1) * n_fills
        if record:
            seen, matched = p.n_acc + p.n_rej, p.n_matched
            t0 = clock()
            p.message(msg, c_last)
            dt_ns = clock() - t0
            p.msg_ns.append(dt_ns)
            if p.n_acc + p.n_rej != seen:
                p.order_ns.append(dt_ns)
        else:
            p.message(msg, c_last)
        addr = end + 1

        todo = []
        if gen:
            # fills only happen while we're quoting; time from the stock's ITCH timestamps
            if len(msg) >= 11:
                ts = int.from_bytes(msg[5:11], "big")
                dt = 0 if last_ts is None else max(0, ts - last_ts) / 1e9
                last_ts = ts
                fair = p.fair / 65536
                for on, px, buy in ((p.wb_on, p.wb_px, True), (p.wa_on, p.wa_px, False)):
                    if on and dt > 0:
                        d = abs(fair - px / 10000)
                        lam = cfg["fill_A"] * math.exp(-cfg["fill_k"] * d)
                        if rng.random() < 1 - math.exp(-lam * dt):
                            todo.append((end, buy, cfg["quote_size"]))
        else:
            while pending and pending[0][0] == end:
                todo.append(pending.pop(0))

        for k, (e, buy, qty) in enumerate(todo):
            f_clock = c_last + k * (2 * GAP + 1) + GAP + 2
            p.fill(buy, qty, f_clock)
            n_fills += 1
            if gen:
                out_fills.append((e, buy, qty))

        if record and p.n_matched and p.bids.lv and p.asks.lv and len(msg) >= 11:
            ts = int.from_bytes(msg[5:11], "big") / 1e9
            t_first = ts if t_first is None else t_first
            p.history.append((ts - t_first, (p.bids.top[0] + p.asks.top[0]) / 20000,
                              p.fair / 65536,
                              p.wb_px / 10000 if p.wb_on else None,
                              p.wa_px / 10000 if p.wa_on else None,
                              p.inv, p.stock_pos))
    stream_cycles = addr + 1              # clocks spent streaming (the fill gaps aren't counted)
    return p, out_fills, stream_cycles


def start_mid(frames, symbol):
    """Mid of the first two-sided book in the replay, in dollars (for S_ref)."""
    probe = make_config(230.0, symbol=symbol)
    probe["enable"] = 0
    p0 = Pipeline(probe, log=False)
    for fr in frames:
        p0.message(fr[2:], 0)
        if p0.bids.lv and p0.asks.lv:
            return (p0.bids.top[0] + p0.asks.top[0]) / 2 / 10000
    return None


def write_outputs(frames, cfg, p, fills, stream_cycles, data, out_dir="."):
    d = Path(out_dir)
    with open(d / "fills.mem", "w") as f:
        for e, buy, qty in fills[:255]:
            f.write(f"{(int(buy) << 49) | (qty << 33) | e:016x}\n")
        f.write("f" * 16 + "\n")
    with open(d / "fills.txt", "w") as f:
        f.write("".join(f"{e} {int(b)} {qty}\n" for e, b, qty in fills))

    expected = p.status()
    expected["stream_cycles"] = stream_cycles
    expected["fills"] = len(fills)
    with open(d / "run_config.json", "w") as f:
        json.dump({"config": cfg, "nbytes": len(data), "expected": expected}, f, indent=1)
    if p.log is not None:
        with open(d / "model_log.txt", "w") as f:
            f.write("\n".join(p.log) + "\n")
    return expected


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--itch", help="NASDAQ ITCH 5.0 file (.gz ok); default: synthetic")
    ap.add_argument("--symbol", default="AAPL")
    ap.add_argument("--bytes", type=int, default=60_000, help="replay size (ROM is 64 KB)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--order-bits", type=int, default=ORDER_BITS, help="must match the RTL parameter")
    ap.add_argument("--levels", type=int, default=LEVELS, help="must match the RTL parameter")
    ap.add_argument("--profile", default="default", choices=list(PROFILES))
    a = ap.parse_args()
    set_sizes(a.order_bits, a.levels)

    if a.itch:
        frames = read_nasdaq_file(a.itch, a.symbol, a.bytes, keep_other=0.02)
    else:
        frames = SyntheticMarket(symbol=a.symbol, seed=a.seed).messages(a.bytes)
    data = write_mem(frames)
    write_bin(frames)

    mid = start_mid(frames, a.symbol)           # S_ref = first two-sided book's mid
    cfg = make_config(mid or 230.0, symbol=a.symbol)
    cfg.update(PROFILES[a.profile])

    t0 = time.perf_counter()
    p, fills, cycles = run(frames, cfg)
    dt = time.perf_counter() - t0
    exp = write_outputs(frames, cfg, p, fills, cycles, data)

    print(f"{len(frames)} messages, {len(data)} bytes, {len(fills)} fills, S_ref = ${mid:.2f}")
    print(f"orders accepted {exp['n_acc']}, rejected {exp['n_rej']} (reasons seen {exp['rej_seen']:06b})")
    print(f"final inventory {exp['inv']} contracts, stock {exp['stock_pos']} shares, "
          f"fair ${exp['fair'] / 65536:.4f}")
    print(f"book: misses {exp['n_miss']}, collisions {exp['n_collide']}, dropped levels {exp['n_dropped']}")
    print(f"tick-to-order latency (FPGA clocks): min {exp['lat_min']} max {exp['lat_max']} "
          f"avg {exp['lat_sum'] / max(1, exp['lat_count']):.1f}")
    print(f"order hash {exp['hash']:08x}")
    print(f"Python model: {dt / len(frames) * 1e6:.1f} us per message (with logging)")


if __name__ == "__main__":
    main()
