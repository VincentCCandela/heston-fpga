"""One solve of the rough Bergomi engine, and prices from it.

    cl = RbClient(link, info)
    res = cl.solve(sch, params, npaths=1 << 15, k=quotes.k, seg=quotes.ei, call=quotes.is_call)
    res.iv, res.price            # per quote: model implied vol, normalised out-of-the-money price

    ps = cl.solve_paths(sch, params, npaths, [PathSpec("fwd", up=1.2), PathSpec("max"), PathSpec("avg")])
    ps.call(0, 1.05, "out")      # an up-and-out call at the first expiry, strike 1.05 F_0, barrier 1.2 F_0
    ps.prob_above(1, 1.1)        # a one-touch at 1.1 F_0 (the maximum's histogram), ps.call(2, 1.0): an Asian

A solve is one batch on the link - registers, segment and step words,
start, wait, status and cycle counter, and the histogram entries the quotes
need - so one USB round trip, two or more for chains with many quotes:
the link has no flow control, and the commands behind the wait must fit
the board's receive FIFO (QUEUE below).

From histogram to prices.  After a solve every histogram holds running sums
from the bottom: entry j of segment s is (number of paths, sum of 2^X) over
bins 0..j, X = log2(F_T/F_0).  For the edge k_j = x0 + j w (log2 units),

    put(k_j)  = (cnt[j-1] - 2^-k_j S[j-1]) / N
    call(k_j) = (2^-k_j (S_tot - S[j-1]) - (N - cnt[j-1])) / N

exactly, for the simulated paths.  A strike between two edges gets the
implied vol interpolated linearly between them (bins are about 1/16 of a
standard deviation wide; rbergomi/host/selftest_rb.py measures the error),
and its price from that vol.  The histogram ranges are planned so that
every quote has an edge on each side (plan_hist).

Jumps (params.lam > 0).  The forward can also jump: F_T = F_T^rB J_T, J_T
= exp(sum of N_T log sizes Y_i ~ N(mu_j, delta^2) - Lam_T kbar), N_T Poisson
with mean Lam_T, independent of the variance - rough Bergomi with Merton
jumps, as Bates is Heston with them.  The jumps keep the forward variance
curve's clock: their rate is proportional to xi0(t), lam on average over the
schedule, so Lam_T = lam T_last W(T) / W(T_last) with W the curve's integral
(a flat curve: lam T).  A weekend with little variance then has few jumps
too.  The engine does not simulate them: a European price is an average
over J_T of the rough Bergomi price, so the host takes it from the
histograms.  With n jumps (probability P_n),

    n = 0     the engine's own price at the strike moved by the jumps'
              compensator, k + Lam_T kbar (edges and interpolation, as above)
    n >= 1    every bin's paths at the bin's mean forward, and the jumps' part
              in closed form: a Black price with total variance n delta^2

A solve with jumps therefore reads every histogram entry (4 KB per expiry),
and a change of lam, mu_j or delta needs no new solve: RbSolve.reprice
prices the same paths again.  Path-dependent payoffs are not priced with
jumps (the jumps would have to be on the paths).

Path-dependent payoffs (solve_paths).  Each expiry's histogram can hold
another statistic of the path over a window instead of the forward (the
running maximum or minimum, the Asian average, the forward-start return),
and paths that reach a barrier go to a second histogram per expiry
(rbergomi/model/rb_fixed.PathSpec, docs/design.md 3.8).  The same running
sums price calls, puts and digitals on the statistic exactly at every edge,
for the surviving paths ("out"), the knocked ones ("in") or all of them; a
strike between two edges takes the bin's paths as a linear density with
the bin's count and mean, which keeps both edge prices exact.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional, Sequence

import numpy as np

from . import _MODEL, simdev  # noqa: F401  (model path)
from hestonfpga import link as lk, reference_free as rfree

import rb_fixed as rf
from kernel import Schedule
from rb_float import RbParams, call_black, put_black, xi0_cells

LN2 = math.log(2.0)
BUSY = 0x01

# The link has no flow control.  While the engine runs (a wait command) and
# while the command interpreter sends a reply, it reads no commands; bytes
# that arrive meanwhile sit in a 512-byte receive FIFO (rbergomi/rtl/rb_top.v,
# host/hestonfpga/link.py), and what does not fit is lost.  A read command
# is 5 bytes and its reply at least 12, so every command sent behind the
# first wait or read of a transfer can be in that FIFO at once.  A solve
# puts at most QUEUE bytes there and sends further reads as further
# transfers of the same size (queued_bytes measures it).
FIFO_BYTES = 512
QUEUE = 320


_NC_H = 1.0 / 64.0
_NC_X = np.arange(-12.0, 12.0 + _NC_H / 2.0, _NC_H)
_NC_P = np.array([0.5 * math.erfc(-v / math.sqrt(2.0)) for v in _NC_X])
_NC_D = np.exp(-0.5 * _NC_X ** 2) / math.sqrt(2.0 * math.pi)


def ncdf(x) -> np.ndarray:
    """The standard normal distribution function, vectorised with numpy alone: cubic Hermite
    interpolation of a table of it and its density (error below 1e-10)."""
    x = np.clip(np.asarray(x, dtype=float), -12.0, 12.0)
    u = (x + 12.0) / _NC_H
    i = np.minimum(u.astype(np.int64), len(_NC_X) - 2)
    t = u - i
    t2, t3 = t * t, t * t * t
    return ((2.0 * t3 - 3.0 * t2 + 1.0) * _NC_P[i] + (t3 - 2.0 * t2 + t) * _NC_H * _NC_D[i]
            + (3.0 * t2 - 2.0 * t3) * _NC_P[i + 1] + (t3 - t2) * _NC_H * _NC_D[i + 1])


def implied_vols(p, k, T, call) -> np.ndarray:
    """Vectorised Black implied vol of normalised prices (puts, or calls where call is true); nan where
    the price is outside the no-arbitrage range."""
    p, k, T, call = np.broadcast_arrays(np.asarray(p, float), np.asarray(k, float), np.asarray(T, float),
                                        np.asarray(call, bool))
    lo_b = np.where(call, 0.0, np.maximum(1.0 - np.exp(-k), 0.0))
    hi_b = np.where(call, np.exp(-k), 1.0)
    ok = (p > lo_b) & (p < hi_b) & np.isfinite(p)
    lo = np.zeros(p.shape)
    hi = np.full(p.shape, 16.0)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        f = np.where(call, call_black(k, mid), put_black(k, mid))
        below = f < p
        lo = np.where(below, mid, lo)
        hi = np.where(below, hi, mid)
    return np.where(ok, np.sqrt(0.5 * (lo + hi) / T), np.nan)


def otm_price(k, w, call) -> np.ndarray:
    return np.where(call, call_black(k, w), put_black(k, w))


def plan_hist(sch: Schedule, xi0, k, seg, sd_lo: float = 9.0, sd_hi: float = 7.0):
    """(sh, x0) per segment: 256 bins wide enough for the bulk of the paths
    ([-sd_lo, +sd_hi] standard deviations around the mean, from xi0) and for
    every quote of the segment with two bins to spare on each side, as fine
    as that allows.  Keep one plan for a whole calibration: the same edges
    for every trial point keep the objective smooth."""
    xi = xi0_cells(sch, xi0)
    tv = np.cumsum(np.bincount(sch.step_seg, weights=xi * sch.step_h, minlength=sch.nseg))
    k = np.asarray(k, float)
    seg = np.asarray(seg, int)
    out = []
    for s in range(sch.nseg):
        sd = math.sqrt(tv[s]) / LN2
        c = -0.5 * tv[s] / LN2
        lo, hi = c - sd_lo * sd, c + sd_hi * sd
        ks = k[seg == s] / LN2
        if len(ks):
            lo, hi = min(lo, ks.min()), max(hi, ks.max())
        span = hi - lo
        sh = max(0, min(15, int(math.floor(math.log2((rf.NB - 6) / span)))))
        w = 2.0 ** -sh
        x0 = math.floor(lo / w) * w - 2 * w
        x0 = max(x0, -float(1 << (rf.XW - rf.XF - 1)))
        out.append((sh, x0))
    return out


@dataclass
class RbSolve:
    status: int
    cycles: int
    expected_cycles: int
    seconds: float                       # wall time of the round trip
    plan: rf.HostPlan
    inp: rf.EngineInput
    npaths: int
    mean_forward: np.ndarray             # E[F_T/F_0] of the simulated paths, per expiry
    price: np.ndarray = None             # per quote: normalised out-of-the-money price (put for k <= 0 ...)
    iv: np.ndarray = None                # per quote: implied vol
    edge_k: np.ndarray = None            # per quote: the two edges, ln(K/F)
    edge_iv: np.ndarray = None
    transfers: int = 1                   # USB round trips the solve took
    extra: dict = field(default_factory=dict)
    cnt: np.ndarray = None               # (nseg, NB) running sums of path counts (entries not read: 0)
    s1: np.ndarray = None                # (nseg, NB) running sums of f, units 2^-FF
    full: bool = False                   # every entry was read: the jumps can be priced
    quotes: tuple = None                 # (k, seg, call) the prices are for

    @property
    def flags(self) -> str:
        return status_flags(self.status)

    def reprice(self, lam: float, mu_j: float = 0.0, delta: float = 0.1):
        """(price, iv) per quote with other jumps on the same paths (no new solve)."""
        if not self.full:
            raise ValueError("this solve read only the entries its quotes need: solve(..., full=True)")
        k, seg, call = self.quotes
        if lam > 0.0:
            price = jump_prices(self.cnt, self.s1, self.plan, k, seg, call, lam, mu_j, delta)
            return price, implied_vols(price, k, self.plan.sch.expiries[seg], call)
        out = edge_interp(self.cnt, self.s1, self.plan, k, seg, call)
        return out[0], out[1]


def edge_interp(cnt, s1, plan: rf.HostPlan, k, seg, call):
    """Out-of-the-money prices at log-strikes k = ln(K/F_0) of expiries seg, from the running sums
    ((nseg, NB) arrays; the entries on both sides of every strike and the last one must be there):
    exact at the edges, the implied vol interpolated linearly between them, and the price from that
    vol (the price itself where an edge has no implied vol).  Returns (price, iv, edge k, edge iv).
    ValueError for a strike outside edges 1 .. NB-2."""
    k = np.asarray(k, float)
    seg = np.asarray(seg, int)
    call = np.asarray(call, bool)
    ff = float(1 << rf.FF)
    j = np.floor((k / LN2 - plan.x0[seg]) / plan.width[seg]).astype(int)
    if ((j < 1) | (j > rf.NB - 2)).any():
        raise ValueError("a quote lies outside its expiry's histogram (plan_hist covers the quotes)")
    T = plan.sch.expiries[seg]
    n_tot = cnt[seg, rf.NB - 1]
    s_tot = s1[seg, rf.NB - 1]
    ke = np.zeros((len(k), 2))
    pe = np.zeros((len(k), 2))
    for side in (0, 1):
        jj = j + side
        c = cnt[seg, jj - 1]
        sj = s1[seg, jj - 1]
        k2 = plan.x0[seg] + jj * plan.width[seg]
        put = (c - 2.0 ** -k2 * sj.astype(float) / ff) / n_tot
        cl = (2.0 ** -k2 * (s_tot - sj).astype(float) / ff - (n_tot - c)) / n_tot
        ke[:, side] = k2 * LN2
        pe[:, side] = np.where(call, cl, put)
    iv_e = implied_vols(pe, ke, T[:, None], call[:, None])
    t = (k - ke[:, 0]) / (ke[:, 1] - ke[:, 0])
    iv = (1.0 - t) * iv_e[:, 0] + t * iv_e[:, 1]
    price = otm_price(k, iv * iv * T, call)
    bad = ~np.isfinite(iv)                              # an edge without an implied vol: interpolate the price
    if bad.any():
        pr = (1.0 - t) * pe[:, 0] + t * pe[:, 1]
        price = np.where(bad, pr, price)
        iv = np.where(bad, implied_vols(pr, k, T, call), iv)
    return price, iv, ke, iv_e


def jump_means(plan: rf.HostPlan, lam: float) -> np.ndarray:
    """Lam_T, the expected number of jumps to every expiry: rate lam on average over the schedule,
    in proportion to the forward variance curve (module docstring)."""
    tv = np.asarray(plan.total_var, dtype=float)
    return lam * float(plan.sch.expiries[-1]) * tv / tv[-1]


def jump_prices(cnt, s1, plan: rf.HostPlan, k, seg, call, lam: float, mu_j: float, delta: float) -> np.ndarray:
    """Out-of-the-money prices with Merton jumps on top of the simulated paths (module docstring), from
    complete histograms.  P_0 times the engine's price at k + Lam kbar, plus for n >= 1 jumps every
    bin's share of the paths at the bin's mean forward F_b, with the jumps' Black price
    E[(1 - e^(L - y))^+] (puts) or E[(e^(L - y) - 1)^+] (calls), y = k - ln F_b, L ~ N(n mu_j - Lam kbar,
    n delta^2).  A strike moved outside the histogram takes the bins for the no-jump term too."""
    k = np.asarray(k, float)
    seg = np.asarray(seg, int)
    call = np.asarray(call, bool)
    ff = float(1 << rf.FF)
    kbar = math.expm1(mu_j + 0.5 * delta * delta)
    means = jump_means(plan, lam)
    price = np.zeros(len(k))
    for s in np.unique(seg):
        m = seg == s
        ks, cs = k[m], call[m]
        lt = float(means[s])
        drift = lt * kbar
        n_tot = float(cnt[s, rf.NB - 1])
        cb = np.diff(np.concatenate([[0], cnt[s]])).astype(float)
        fb = np.diff(np.concatenate([[0], s1[s]])).astype(float) / ff
        nz = cb > 0
        xb = np.log(fb[nz] / cb[nz])                   # each bin's paths at their mean forward
        wb = cb[nz] / n_tot
        e = np.exp(xb[None, :] - (ks + drift)[:, None])
        no_jump = (wb * np.where(cs[:, None], np.maximum(e - 1.0, 0.0), np.maximum(1.0 - e, 0.0))).sum(axis=1)
        j = np.floor(((ks + drift) / LN2 - plan.x0[s]) / plan.width[s]).astype(int)
        inside = (j >= 1) & (j <= rf.NB - 2)
        if inside.any():
            no_jump[inside] = edge_interp(cnt, s1, plan, ks[inside] + drift, np.full(int(inside.sum()), s),
                                          cs[inside])[0]
        out = math.exp(-lt) * no_jump
        nmax = int(lt + 8.0 * math.sqrt(lt) + 10.0)
        n = np.arange(1, nmax + 1, dtype=float)
        pn = np.exp(-lt + n * math.log(max(lt, 1e-300)) - np.array([math.lgamma(v + 1.0) for v in n]))
        y = ks[:, None] - xb[None, :]
        for nn, p_n in zip(n, pn):
            if p_n < 1e-16:
                continue
            sd = math.sqrt(nn) * delta
            mn = nn * mu_j - drift
            d2 = (mn - y) / sd
            d1 = d2 + sd
            F = np.exp(mn + 0.5 * sd * sd - y)
            val = np.where(cs[:, None], F * ncdf(d1) - ncdf(d2), ncdf(-d2) - F * ncdf(-d1))
            out += p_n * (val * wb).sum(axis=1)
        price[m] = out
    return price


def status_flags(status: int) -> str:
    f = []
    if status & 4:
        f.append("datapath saturated")
    if status & 8:
        f.append("histogram overrun")
    if status & 16:
        f.append("paths above 256 F_0")
    if status & 32:
        f.append("a path statistic saturated")
    return ", ".join(f)


class RbClient:
    def __init__(self, link: lk.Link, info: dict):
        self.L = link
        self.cfg = rf.RbConfig(P=info["P"], NF=info["NF"], LNM=info["LNM"])
        self.clk_hz = info["clk_hz"]
        self.solves = 0
        self.engine_seconds = 0.0
        self.rx_overflow = bool(info.get("rx_overflow", 0))   # set before: a new overflow cannot be told apart

    def schedule(self, expiries, per_expiry: int = 32) -> Schedule:
        """Steps for a chain: at least per_expiry steps of each expiry's own scale, at least P per segment."""
        from kernel import make_schedule
        return make_schedule(expiries, per_expiry=per_expiry, min_steps=max(self.cfg.P, 4))

    def solve(self, sch: Schedule, p: RbParams, npaths: int, k=(), seg=(), call=(), seed: int = 0x5EED1234,
              anti: bool = True, lev: float = 1.0, hist=None, full: Optional[bool] = None) -> RbSolve:
        """full: read every histogram entry, not only the ones the quotes need (default: when p has
        jumps, which need them; RbSolve.reprice needs them too)."""
        cfg = self.cfg
        if full is None:
            full = p.lam > 0.0
        k = np.asarray(k, float)
        seg = np.asarray(seg, int)
        call = np.asarray(call, bool) if len(k) else np.zeros(0, bool)
        nbatch = max(1, -(-npaths // cfg.batch))
        if hist is None:
            hist = plan_hist(sch, p.xi0, k, seg)
        inp, plan = rf.make_words(sch, p, cfg, nbatch=nbatch, seed=seed, anti=anti, hist=hist, lev=lev)
        if rf.overrun(cfg, [s.nsteps for s in inp.segs], nbatch):
            raise ValueError(f"a segment is shorter than {cfg.P} steps: the histogram unit would be overrun")
        # which histogram entries the quotes need: the edges on both sides of every strike
        k2 = k / LN2
        j = np.floor((k2 - plan.x0[seg]) / plan.width[seg]).astype(int) if len(k) else np.zeros(0, int)
        if len(k) and ((j < 1) | (j > rf.NB - 2)).any():
            raise ValueError("a quote lies outside its expiry's histogram (plan_hist covers the quotes)")
        need = set()
        for s_, j_ in zip(seg, j):
            need.add(s_ * rf.NB + j_ - 1)
            need.add(s_ * rf.NB + j_)
        for s_ in range(sch.nseg):
            need.add(s_ * rf.NB + rf.NB - 1)
        if full:
            need = set(range(sch.nseg * rf.NB))
        runs = _runs(sorted(need))
        b = engine_words(inp)
        b.write(0x0000, [1])
        b.wait(BUSY)
        b.read(0x0000, 1)
        b.read(0x0007, 1)
        # the entries, then the engine's ID and the top level's flags: a reply out of step (bytes lost)
        # cannot return the ID in its place, and the FIFO's overflow flag is checked as well
        reads = [(0x4000 + 4 * e0, 4 * n - 1) for e0, n in runs] + [(0x0008, 1), (0xC003, 1)]
        batches = [b]
        room = QUEUE // 5 - 2                               # read commands behind the wait, status and cycles
        for addr, n in reads:
            if room == 0:
                batches.append(lk.Batch())
                room = QUEUE // 5
            batches[-1].read(addr, n)
            room -= 1
        t0 = time.time()
        rep = [words for bb in batches for words in self.L.run(bb)]
        el = time.time() - t0
        if rep[-2][0] != simdev.ID_ENGINE:
            raise IOError(f"the device's replies are out of step (engine ID read as {rep[-2][0]:#010x}): bytes "
                          "were lost on the link; this solve's results are void")
        if rep[-1][0] & 1 and not self.rx_overflow:
            self.rx_overflow = True
            raise IOError("the device's receive FIFO overflowed during this solve (0xC003 bit 0): bytes were "
                          "lost and its results are void.  The flag stays set until CPU_RESET")
        status, cycles = rep[0][0], rep[1][0]
        cnt = np.zeros((sch.nseg, rf.NB), dtype=np.int64)
        s1 = np.zeros((sch.nseg, rf.NB), dtype=np.int64)
        for (e0, n), words in zip(runs, rep[2:]):
            w = np.array(words + [0], dtype=np.int64).reshape(n, 4)
            cnt.reshape(-1)[e0:e0 + n] = w[:, 0]
            s1.reshape(-1)[e0:e0 + n] = w[:, 1] | (w[:, 2] << 32)
        expected = rf.solve_cycles(cfg, [s.nsteps for s in inp.segs], nbatch)
        self.solves += 1
        self.engine_seconds += cycles / self.clk_hz
        npaths_done = nbatch * cfg.batch
        ff = float(1 << rf.FF)
        mf = np.array([int(s1[s_, -1]) / ff / max(int(cnt[s_, -1]), 1) for s_ in range(sch.nseg)])
        res = RbSolve(status=status, cycles=cycles, expected_cycles=expected, seconds=el, plan=plan, inp=inp,
                      npaths=npaths_done, mean_forward=mf, transfers=len(batches), cnt=cnt, s1=s1, full=full,
                      quotes=(k, seg, call))
        if len(k):
            if p.lam > 0.0:
                res.price = jump_prices(cnt, s1, plan, k, seg, call, p.lam, p.mu_j, p.delta)
                res.iv = implied_vols(res.price, k, plan.sch.expiries[seg], call)
            else:
                res.price, res.iv, res.edge_k, res.edge_iv = edge_interp(cnt, s1, plan, k, seg, call)
        return res

    def solve_paths(self, sch: Schedule, p: RbParams, npaths: int, path: Sequence[rf.PathSpec], ki: bool = True,
                    seed: int = 0x5EED1234, anti: bool = True, lev: float = 1.0, hist=None) -> "PathSolve":
        """One solve with a statistic per expiry (path: one rb_fixed.PathSpec each), and every histogram
        read back: the surviving paths' and, with ki (at most 8 expiries), the knocked paths'.  hist:
        (sh, x0 in key units) per expiry, else rb_fixed.path_hist_range's."""
        cfg = self.cfg
        if p.lam > 0.0:
            raise ValueError("path-dependent payoffs are priced without jumps (the jumps would have to be on the "
                             "paths): pass the parameters with lam = 0")
        if ki and sch.nseg > rf.NSEG_MAX // 2:
            raise ValueError(f"knocked-path histograms: at most {rf.NSEG_MAX // 2} expiries per solve (ki=False "
                             "leaves the knocked paths out and takes 16)")
        nbatch = max(1, -(-npaths // cfg.batch))
        inp, plan = rf.make_words(sch, p, cfg, nbatch=nbatch, seed=seed, anti=anti, hist=hist, lev=lev, path=path,
                                  ki=ki)
        if rf.overrun(cfg, [s.nsteps for s in inp.segs], nbatch):
            raise ValueError(f"a segment is shorter than {cfg.P} steps: the histogram unit would be overrun")
        b = engine_words(inp)
        b.write(0x0000, [1])
        b.wait(BUSY)
        b.read(0x0000, 1)
        b.read(0x0007, 1)
        # every histogram, one read command each, then the engine's ID and the FIFO's flag (as solve does)
        reads = [(0x4000 + 4 * rf.NB * sl, 4 * rf.NB - 1) for sl in range(inp.nslot)] + [(0x0008, 1), (0xC003, 1)]
        batches = [b]
        room = QUEUE // 5 - 2
        for addr, n in reads:
            if room == 0:
                batches.append(lk.Batch())
                room = QUEUE // 5
            batches[-1].read(addr, n)
            room -= 1
        t0 = time.time()
        rep = [words for bb in batches for words in self.L.run(bb)]
        el = time.time() - t0
        if rep[-2][0] != simdev.ID_ENGINE:
            raise IOError(f"the device's replies are out of step (engine ID read as {rep[-2][0]:#010x}): bytes "
                          "were lost on the link; this solve's results are void")
        if rep[-1][0] & 1 and not self.rx_overflow:
            self.rx_overflow = True
            raise IOError("the device's receive FIFO overflowed during this solve (0xC003 bit 0): bytes were "
                          "lost and its results are void.  The flag stays set until CPU_RESET")
        cnt = np.zeros((inp.nslot, rf.NB), dtype=np.int64)
        s1 = np.zeros((inp.nslot, rf.NB), dtype=np.int64)
        for sl, words in enumerate(rep[2:2 + inp.nslot]):
            w = np.array(words + [0], dtype=np.int64).reshape(rf.NB, 4)
            cnt[sl], s1[sl] = w[:, 0], w[:, 1] | (w[:, 2] << 32)
        self.solves += 1
        status, cycles = rep[0][0], rep[1][0]
        self.engine_seconds += cycles / self.clk_hz
        return PathSolve(status=status, cycles=cycles, seconds=el, plan=plan, inp=inp, npaths=nbatch * cfg.batch,
                         cnt=cnt, s1=s1, transfers=len(batches),
                         expected_cycles=rf.solve_cycles(cfg, [s.nsteps for s in inp.segs], nbatch, ki))


@dataclass
class PathSolve:
    """The histograms of a path solve, and prices from them.  Every price is undiscounted and per unit
    of F_w, the forward at the start of the expiry's window (F_0 without windows); strikes K and levels
    are ratios to F_w.  which: "out" the paths that reached no barrier (all of them without barriers),
    "in" the knocked ones (a solve with ki), "all" both."""
    status: int
    cycles: int
    seconds: float
    plan: rf.HostPlan
    inp: rf.EngineInput
    npaths: int
    cnt: np.ndarray                     # (nslot, NB) running sums of the path counts
    s1: np.ndarray                      # (nslot, NB) running sums of f
    transfers: int = 1
    expected_cycles: int = 0

    @property
    def flags(self) -> str:
        return status_flags(self.status)

    def _sums(self, s: int, which: str):
        """(cnt, sum of the statistic) running sums of expiry s for the chosen paths, as floats."""
        nseg = len(self.inp.segs)
        if which == "out":
            rows = [s]
        elif which in ("in", "all"):
            if not self.inp.ki:
                raise ValueError("the knocked paths were left out of this solve (ki=False)")
            rows = [nseg + s] if which == "in" else [s, nseg + s]
        else:
            raise ValueError("which: 'out', 'in' or 'all'")
        c = sum(self.cnt[r].astype(float) for r in rows)
        y = sum(self.s1[r].astype(float) for r in rows) * self.plan.f_scale(s)
        return c, y

    def _locate(self, s: int, K):
        """For strikes K (ratios): the bin j (1 .. NB-2) with edges E_j <= K < E_{j+1}, and the edges."""
        E = self.plan.edges(s)                          # E[j-1] is edge j = 1 .. NB-1
        K = np.atleast_1d(np.asarray(K, dtype=float))
        j = np.searchsorted(E, K, side="right")         # E[j-1] <= K < E[j]
        if ((j < 1) | (j > rf.NB - 2)).any():
            raise ValueError(f"a strike outside expiry {s}'s histogram ({E[0]:.4g} .. {E[-1]:.4g}); pass hist=")
        return j, E[j - 1], E[j]

    def _bin(self, s: int, K, which: str):
        """Below-edge totals, the bin's count and mean, and where K lies in the bin."""
        c, y = self._sums(s, which)
        j, a, b = self._locate(s, K)
        C0, Y0 = c[j - 1], y[j - 1]                     # paths with the statistic below E_j: bins 0 .. j-1
        cb, yb = c[j] - c[j - 1], y[j] - y[j - 1]       # bin j
        u = (np.atleast_1d(np.asarray(K, dtype=float)) - a) / (b - a)
        mu = np.where(cb > 0, (np.where(cb > 0, yb / np.maximum(cb, 1), a) - a) / (b - a), 0.5)
        g = 6.0 * (mu - 0.5)                            # the linear density with the bin's mean (any slope)
        return C0, Y0, cb, u, g, a, b, c[-1], y[-1]

    def put(self, s: int, K, which: str = "out"):
        """E[(K - R)^+ ; which], R the statistic of expiry s."""
        C0, Y0, cb, u, g, a, b, ct, yt = self._bin(s, K, which)
        K = np.atleast_1d(np.asarray(K, dtype=float))
        v = (K * C0 - Y0 + cb * (b - a) * ((1.0 - g) * u * u / 2.0 + g * u ** 3 / 3.0)) / self.npaths
        return v if v.size > 1 else float(v[0])

    def call(self, s: int, K, which: str = "out"):
        """E[(R - K)^+ ; which]: the put plus E[R - K ; which]."""
        c, y = self._sums(s, which)
        K = np.atleast_1d(np.asarray(K, dtype=float))
        v = np.atleast_1d(self.put(s, K, which)) + (y[-1] - K * c[-1]) / self.npaths
        return v if v.size > 1 else float(v[0])

    def prob_below(self, s: int, K, which: str = "out"):
        """P(R < K ; which)."""
        C0, Y0, cb, u, g, a, b, ct, yt = self._bin(s, K, which)
        v = (C0 + cb * u * (1.0 + g * (u - 1.0))) / self.npaths
        return v if v.size > 1 else float(v[0])

    def prob_above(self, s: int, K, which: str = "out"):
        """P(R >= K ; which): a digital, or with "max" and "min" a one-touch (pays at the expiry)."""
        c, _ = self._sums(s, which)
        v = c[-1] / self.npaths - np.atleast_1d(self.prob_below(s, K, which))
        return v if v.size > 1 else float(v[0])

    def fraction(self, s: int, which: str = "out") -> float:
        """P(which): the share of the paths that reached no barrier ("out"), or one ("in")."""
        c, _ = self._sums(s, which)
        return float(c[-1]) / self.npaths

    def mean(self, s: int, which: str = "out") -> float:
        """E[R ; which]: the forward's is 1 (a martingale), the maximum's prices a lookback."""
        _, y = self._sums(s, which)
        return float(y[-1]) / self.npaths

    def edge_put(self, s: int, which: str = "out"):
        """(edges, E[(E_j - R)^+ ; which]) at the exact edges j = 1 .. NB-1: no interpolation."""
        c, y = self._sums(s, which)
        E = self.plan.edges(s)
        return E, (E * c[:-1] - y[:-1]) / self.npaths


ARB_TOL = 1e-6                      # static arbitrage counted beyond this, in units of the forward
MARTINGALE_Z = 6.0                  # E[F_T/F_0] - 1 beyond this many standard errors is worth a warning (with
                                    # the standard error from 6 repeats, a t with 5 degrees of freedom: 0.2 % per
                                    # expiry by chance)
REPLICATES = 6


def reference_free(cl: "RbClient", sch: Schedule, p: RbParams, npaths: int, k, seg, call, seed: int,
                   replicates: int = REPLICATES, lev: float = 1.0, tol: float = ARB_TOL) -> dict:
    """What needs no reference, for one parameter set (hestonfpga/reference_free.py): no closed form, no
    Black-Scholes, no market.  The solve is repeated with `replicates` independent seeds, the first of them
    `seed` (so the first repeat is the solve being checked, path for path):
      arbitrage   the first solve's prices: bounds, call spreads, butterflies, calendar spreads (ChainChecks)
      forward     per expiry E[F_T/F_0] - 1 of the first solve, its standard error from the repeats' spread,
                  and the two's ratio (a martingale: within a few)
      price_se    per quote, the standard error of the first solve's price from the repeats' spread, in units
                  of the forward, and relative to the price
    One repeat leaves out the standard errors."""
    k, seg, call = np.asarray(k, dtype=np.float64), np.asarray(seg), np.asarray(call, dtype=bool)
    runs = [cl.solve(sch, p, npaths, k=k, seg=seg, call=call, seed=seed + 7919 * j, lev=lev)
            for j in range(max(1, replicates))]
    first = runs[0]
    T = sch.expiries
    arb = rfree.chain(T, [k[seg == s] for s in range(len(T))], [first.price[seg == s] for s in range(len(T))],
                      [call[seg == s] for s in range(len(T))], tol=tol)
    out = dict(arbitrage=arb, forward=first.mean_forward - 1.0, npaths=first.npaths, replicates=len(runs),
               forward_se=None, z=None, price_se=None, rel_se=None)
    if len(runs) >= 2:
        f = rfree.replicates([r.mean_forward for r in runs])
        q = rfree.replicates([r.price for r in runs])
        with np.errstate(divide="ignore", invalid="ignore"):
            out.update(forward_se=f["se"], z=rfree.martingale(first.mean_forward, f["se"]), price_se=q["se"],
                       rel_se=q["se"] / np.abs(first.price))
    return out


def reference_free_summary(r: dict, T) -> str:
    lines = [r["arbitrage"].summary()]
    fw = ", ".join(f"{t * 365:.1f} d {v:+.1e}"
                   + (f" ({z:+.1f} se{' !' if abs(z) > MARTINGALE_Z else ''})" if r["z"] is not None else "")
                   for t, v, z in zip(T, r["forward"], r["z"] if r["z"] is not None else r["forward"]))
    lines.append(f"E[F_T/F_0] - 1 (the martingale; ! beyond {MARTINGALE_Z:g} se): {fw}")
    if r["price_se"] is not None:
        se, rel = r["price_se"], r["rel_se"]
        lines.append(f"Monte Carlo standard error of the prices, from {r['replicates']} independent seeds of "
                     f"{r['npaths']} paths: median {np.nanmedian(se):.1e}, largest {np.nanmax(se):.1e} of the "
                     f"forward; relative to the price: median {np.nanmedian(rel) * 100:.2f} %, largest "
                     f"{np.nanmax(rel) * 100:.1f} %")
    return "\n".join(lines)


def engine_words(inp: rf.EngineInput) -> lk.Batch:
    """A batch that writes a solve's words: the registers, every segment's words, the step words."""
    b = lk.Batch()
    b.write(0x0001, [len(inp.segs), inp.nbatch, inp.seed, int(inp.anti) | (int(inp.ki) << 1), lk.u32(inp.r1),
                     lk.u32(inp.r3)])
    for s_, sw in enumerate(inp.segs):
        base = 0x400 + 64 * s_
        b.write(base, [lk.u32(v) for v in ((sw.sh << 16) | sw.nsteps, sw.x0, sw.c1, sw.c2, sw.mb, sw.cqs,
                                           sw.path_word, sw.bu, sw.bd)])
        b.write(base + 16, [lk.u32(v) for v in sw.d])
        b.write(base + 32, [lk.u32(v) for v in sw.a])
    b.write(0x800, [lk.u32(v) for v in inp.B])
    return b


def queued_bytes(tx: bytes) -> int:
    """Bytes of commands that one transfer sends behind its first wait or
    read: the most that can pile up in the board's receive FIFO (QUEUE).
    Parses the byte stream: W addr count words, R addr count, X mask, ?."""
    pos, first = 0, None
    while pos < len(tx):
        c = tx[pos:pos + 1]
        if c == b"W":
            n = int.from_bytes(tx[pos + 3:pos + 5], "little")
            size = 5 + 4 * n
        elif c == b"R":
            size = 5
        elif c == b"X":
            size = 2
        else:
            size = 1                                    # '?', or a filler byte of sync()
        pos += size
        if first is None and c in (b"R", b"X", b"?"):
            first = pos
    return 0 if first is None else len(tx) - first


def _runs(entries: Sequence[int]):
    """Sorted entry numbers -> (first, count) of the contiguous runs that do not cross a segment."""
    out = []
    for e in entries:
        if out and e == out[-1][0] + out[-1][1] and e // rf.NB == out[-1][0] // rf.NB:
            out[-1] = (out[-1][0], out[-1][1] + 1)
        else:
            out.append((e, 1))
    return out
