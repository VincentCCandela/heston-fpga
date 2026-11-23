#!/usr/bin/env python3
"""Both engines on a stream of market data.

    fast path   trade -> particle filter              spot variance after every trade
    slow path   option chain -> PDE calibration       (kappa, theta, sigma, rho, v0), with
                                                      --model bates also (lam, mu_j, delta),
                                                      and the desk surface (on the computer)
    saving      everything that goes to disk          on a background thread

The fast path is synchronous: a trade comes off the socket, becomes one
observation, goes down the USB cable, and the filter's answer is back before
the next trade is looked at.  Nothing else is in that loop.  The slow path
runs in a second thread and shares the cable politely - short transfers, and
it never holds the link while the PDE engine works - so a calibration does
not make the filter wait.  Disk writes are queued and done later
(hestonfpga/saver.py).  The summary at the end reports the delays that were
actually seen.

Replay (works without a board and without a network):

    python3 host/live.py                              # the recorded Deribit morning in host/data
    python3 host/live.py --bars FILE --chain FILE
    python3 host/live.py --trades FILE                # time_s,price,size as written by --record
    python3 host/live.py --itch 01302019.NASDAQ_ITCH50.gz --symbol AAPL --bar 1

A replay calibrates only if it is given a chain (--chain); the recorded
morning comes with one.

Live (needs `pip install websockets pyserial`; see hestonfpga/feeds.py for what has been tested):

    python3 host/live.py --venue deribit --save run1  # everything it receives and computes goes to run1/
    python3 host/live.py --venue coinbase --chain-every 60 --model bates --pf-jumps 500,-0.002,0.01
    python3 host/live.py --probe kraken               # just print what the feed sends

Everything runs on the board if one is attached to a USB port, otherwise on
the bit-accurate simulator of the FPGA (same register interface, same bytes
on the wire; --port sim forces it).  Bates - the calibration model, or jumps
in the filter - needs the Bates bitstream; the simulator picks the matching
build by itself (--build overrides).

The filter needs a model for how variance moves (--pf-params
kappa,theta,sigma,rho).  Those are real-world dynamics; the parameters a
calibration to option prices gives describe the pricing measure and are
usually far more violent (see the README), so they are not used unless you
ask for it with --pf-params calibrated.  --pf-jumps lam,mu_j,delta makes
the filter jump-aware: a return the diffusion cannot explain is then put
down to a jump instead of to the variance.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
import time
import warnings

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
warnings.filterwarnings("ignore")

from hestonfpga import bars, calib, feeds, market, pde, pf, pricing, saver, session, surface   # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_BARS = os.path.join(HERE, "data", "deribit_btc_perp_1m_2026-10-04.csv")
SAMPLE_CHAIN = os.path.join(HERE, "data", "deribit_btc_options_2026-10-04.csv")
PF_DEFAULT = dict(kappa=10.0, theta=0.09, sigma=2.0, rho=-0.1)


def hms(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%H:%M:%S") if t > 1e6 \
        else f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"


class Runner:
    """Owns the two clients and everything that is printed or logged."""
    def __init__(self, link, info, args):
        self.info = info
        self.args = args
        self.pf = pf.PfClient(link, burst=min(1 << info["pf_lnb"], 1024))
        # polite: the calibration must never keep the filter waiting for the link
        self.pde = pde.PdeClient(link, grid=args.grid, total_steps=args.steps, polite=True, otm=not args.no_otm)
        self.saver = saver.Saver()
        self.lat_host = []                  # seconds from a trade's arrival here to the filter's answer
        self.lat_venue = []                 # seconds from the venue's time stamp to the filter's answer
        self.clk = info["clk_hz"]
        self.pf_par = dict(PF_DEFAULT)
        self.pf_jumps = None
        self.follow = False
        if args.pf_params == "calibrated":
            self.follow = True
        elif args.pf_params:
            self.pf_par = dict(zip(("kappa", "theta", "sigma", "rho"), (float(v) for v in args.pf_params.split(","))))
        if args.pf_jumps:
            self.pf_jumps = tuple(float(v) for v in args.pf_jumps.split(","))
            if len(self.pf_jumps) != 3:
                raise SystemExit("--pf-jumps takes lam,mu_j,delta")
        self.fit = None                     # last CalibResult
        self.surface = None                 # last desk surface (hestonfpga/surface.py)
        self.n_fits = 0                     # calibrations completed
        self.n_bursts = 0                   # transfers to the filter
        self.n_priced = 0                   # options in the last price table (--prices)
        self.started = False
        self.n_obs = 0
        self.pf_cycles = 0
        self.hist_t, self.hist_v, self.hist_sd, self.hist_r, self.hist_dt, self.hist_p = [], [], [], [], [], []
        if args.log and os.path.exists(args.log):
            os.remove(args.log)             # a log is of one run
        self.last_print = 0.0

    # ---- slow path -----------------------------------------------------
    def calibrate(self, rows, now) -> bool:
        cs = market.build_calib_set(rows, now, min_days=self.args.min_days)
        if len(cs) < 8:
            print(f"chain {now.isoformat(timespec='seconds')}: only {len(cs)} usable quotes, skipped")
            return False
        if not self.args.no_desk:           # the desk's marks first: a fraction of a second, from the last surface
            try:
                self.surface = surface.fit(rows, now, min_days=self.args.desk_min_days, prev=self.surface)
                q = self.surface.quality(rows)["surface"]
                print(f"[chain {now.strftime('%H:%M:%S')}] desk surface: {self.surface.summary()}, "
                      f"{q['between']} of {q['quotes']} quotes between bid and ask")
            except ValueError as e:
                print(f"[chain {now.strftime('%H:%M:%S')}] desk surface: none ({e})")
        # the first calibration searches (Bates: from every jump seed); later ones start from the last fit
        start = self.fit.params if self.fit is not None else None
        clock0 = self.fit.clock if self.fit is not None and self.fit.clock is not None \
            and len(self.fit.clock) == len(cs.expiries) else None
        budget = self.args.calib_solves
        jumps = calib.jump_terms(self.args.jumps, self.pde) if self.args.model == "bates" else "one"
        if jumps != "one" and (start is None or not np.ndim(start.get("lam", 0.0))):
            if start is None:                   # a term structure starts from a one-law fit
                res0 = calib.calibrate(self.pde, cs, None, max_solves=budget, model="bates",
                                       screen_solves=40 if budget is None else min(40, budget),
                                       clock=self.args.clock == "fit")
                start, clock0 = res0.params, res0.clock
        res = calib.calibrate(self.pde, cs, start, max_solves=budget, model=self.args.model,
                              screen_solves=40 if budget is None else min(40, budget),
                              clock=self.args.clock == "fit", clock_start=clock0, jumps=jumps)
        self.fit = res
        self.n_fits += 1
        ms = self.pde.last_cycles / self.clk * 1e3
        print(f"[chain {now.strftime('%H:%M:%S')}] {len(cs)} quotes / {len(cs.expiries)} expiries, "
              f"{self.pde.g.name} grid   " + res.summary())
        print(f"             engine time {res.solves} x {ms:.1f} ms = {res.solves * ms / 1e3:.2f} s")
        table = None
        if self.args.prices:                # every listed option, priced with what was just fitted
            table = pricing.price_rows(self.pde, rows, now, res.params, cs.expiries, fit_names=cs.names,
                                       lam_max=calib.BOX["lam"][1] if self.args.model == "bates" else 0.0,
                                       clock=res.clock)
            if self.surface is not None and self.surface.now == now:
                pricing.add_desk(table, self.surface)
            self.saver.do(pricing.write_csv, self.args.prices, table, [
                f"snapshot {now.isoformat(timespec='seconds')}, model {self.args.model}: "
                + ", ".join(f"{k} {pricing.fmt_param(v)}" for k, v in res.params.items())])
            self.n_priced = len(table.options)
            chk = pricing.reference_free(table)
            print(f"             {len(table.options)} options priced in {table.solves} more "
                  f"solve{'s' if table.solves != 1 else ''}: model IV against market IV rms {table.rms_vol():.2f} "
                  f"vol points -> {self.args.prices}; "
                  + ("no static arbitrage" if chk.clean() else "WARNING, static arbitrage: " + "; ".join(chk.problems())))
        if self.args.history:
            self.saver.append(self.args.history, pricing.history_line(now, res, len(cs), table),
                              header=pricing.HISTORY_HEADER)
        if self.follow:
            p = res.params
            self.pf_par = dict(kappa=p["kappa"], theta=p["theta"], sigma=p["sigma"], rho=p["rho"])
            if self.args.model == "bates" and self.pf.has_jumps:
                self.pf_jumps = (p["lam"], p["mu_j"], p["delta"])
            self.pf.set_model(**self.pf_par, jumps=self.pf_jumps)
        return True

    # ---- fast path -----------------------------------------------------
    def start_filter(self, v_guess: float):
        self.pf.set_model(**self.pf_par, jumps=self.pf_jumps)
        self.pf.init(v_guess, spread=self.args.spread, seed=self.args.seed)
        self.started = True
        print(f"filter started: prior vol {np.sqrt(v_guess) * 100:.1f}% (spread {self.args.spread} in l), model "
              + ", ".join(f"{k} {v:g}" for k, v in self.pf_par.items())
              + ("" if self.pf_jumps is None else
                 "; jumps lam {:g}, mu_j {:g}, delta {:g}".format(*self.pf_jumps)))

    def feed(self, obs, price: float):
        """obs: list of (t_end, r, dt_years)."""
        if not obs:
            return
        if not self.started:
            v0 = self.fit.params["v0"] if self.fit is not None else self.args.v_guess
            self.start_filter(v0)
        t = np.array([o[0] for o in obs])
        r = np.array([o[1] for o in obs])
        d = np.array([o[2] for o in obs])
        v, sd = self.pf.run(r, d)
        self.n_bursts += 1
        self.pf_cycles += self.pf.last_cycles
        self.n_obs += len(obs)
        self.hist_t += list(t); self.hist_v += list(v); self.hist_sd += list(sd)
        self.hist_r += list(r); self.hist_dt += list(d); self.hist_p += [price] * len(obs)
        if self.args.log:
            self.saver.append(self.args.log, "".join(
                f"{t[k]:.3f},{price:.10g},{r[k]:.8e},{d[k]:.8e},{v[k]:.6e},{sd[k]:.4f}\n" for k in range(len(obs))),
                header="time,price,return,dt_years,v_filtered,sd_l\n")
        if t[-1] - self.last_print >= self.args.print_every:
            self.last_print = t[-1]
            n = min(len(self.hist_r), self.args.window)
            rv = np.sqrt(np.sum(np.square(self.hist_r[-n:])) / np.sum(self.hist_dt[-n:]))
            vol = np.sqrt(v[-1])
            line = (f"{hms(t[-1])}  price {price:10.2f}   filtered vol {vol * 100:6.2f}% "
                    f"[{vol * 2 ** -sd[-1] * 100:5.2f}, {vol * 2 ** sd[-1] * 100:5.2f}]   "
                    f"realised({n}) {rv * 100:6.2f}%")
            if self.fit is not None:
                line += f"   implied sqrt(v0) {np.sqrt(self.fit.params['v0']) * 100:5.1f}%"
            print(line, flush=True)

    def finish(self):
        """Wait for the disk, then report."""
        if not self.saver.close(timeout=60.0):
            print("saving: still writing after 60 s, giving up on the rest")
        self.summary()
        if self.saver.written or self.saver.dropped or self.saver.error:
            print("  saving: " + self.saver.summary())

    def delays(self) -> str:
        """The fast path's delays as they were measured in this run."""
        if not self.lat_host:
            return ""
        h = np.array(self.lat_host) * 1e3
        text = (f"  trade arrives -> filter result back: median {np.median(h):.2f} ms, 99 % within "
                f"{np.percentile(h, 99):.2f} ms, longest {h.max():.2f} ms ({len(h)} observations"
                + (", on the SIMULATOR - the board should answer in about 3 ms" if self.info["simulated"] else "") + ")")
        if self.lat_venue:
            text += (f"\n  venue time stamp -> filter result back: median {np.median(self.lat_venue) * 1e3:.0f} ms "
                     f"(the internet, the venue's batching and any difference between its clock and this computer's)")
        return text

    def summary(self):
        if not self.n_obs:
            print("no observations")
            return
        t = np.array(self.hist_t); v = np.array(self.hist_v)
        r = np.array(self.hist_r); d = np.array(self.hist_dt)
        us = self.pf_cycles / self.n_obs / self.clk * 1e6
        print(f"\n{self.n_obs} observations; particle filter {self.pf_cycles / self.n_obs:.0f} clock cycles "
              f"= {us:.0f} us each at {self.clk / 1e6:.0f} MHz ({1e6 / us:.0f} observations/s); "
              f"degenerate steps {self.pf.degenerate}")
        span = t[-1] - t[0]
        nblk = int(min(8, max(1, span // 600)))
        edges = np.linspace(t[0], t[-1] + 1e-6, nblk + 1)
        print("  window      observations   realised vol   filtered vol (mean)")
        for a, b in zip(edges[:-1], edges[1:]):
            m = (t >= a) & (t < b)
            if m.sum() < 2:
                continue
            print(f"  {hms(a)}-{hms(b)}   {m.sum():6d}        {np.sqrt((r[m] ** 2).sum() / d[m].sum()) * 100:6.2f}%        "
                  f"{np.sqrt(v[m].mean()) * 100:6.2f}%")
        print(f"  whole run              realised {np.sqrt((r ** 2).sum() / d.sum()) * 100:.2f}%, "
              f"filtered {np.sqrt(v.mean()) * 100:.2f}%"
              + (f", option-implied sqrt(v0) {np.sqrt(self.fit.params['v0']) * 100:.1f}%" if self.fit else ""))
        if self.delays():
            print(self.delays())
        if self.args.plot:
            self.plot(self.args.plot)

    def plot(self, path: str):
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except ImportError:
            print("matplotlib is not installed: no plot")
            return
        # one surface, ink for text, two categorical hues for the two series, a neutral rule for the
        # reference level; 2 px lines, hairline solid grid, value labels only at the line ends
        SURFACE, INK, INK2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e7e6e2"
        C_FILTER, C_REAL = "#2a78d6", "#eb6834"
        t = np.array(self.hist_t); v = np.array(self.hist_v); sd = np.array(self.hist_sd)
        r = np.array(self.hist_r); d = np.array(self.hist_dt)
        x = (t - t[0]) / 3600.0
        unit, xs = ("hours", x) if x[-1] >= 2.0 else ("minutes", x * 60.0)
        vol = np.sqrt(v) * 100
        n = self.args.window
        c2 = np.concatenate([[0.0], np.cumsum(r * r)]); cd = np.concatenate([[0.0], np.cumsum(d)])
        idx = np.arange(len(r)) + 1
        lo = np.maximum(idx - n, 0)
        rv = np.sqrt((c2[idx] - c2[lo]) / (cd[idx] - cd[lo])) * 100
        fig, ax = plt.subplots(figsize=(10, 4.6), facecolor=SURFACE)
        ax.set_facecolor(SURFACE)
        ax.fill_between(xs, vol * 2.0 ** -sd, vol * 2.0 ** sd, color=C_FILTER, alpha=0.12, linewidth=0,
                        label="filter: one posterior standard deviation")
        ax.plot(xs, rv, color=C_REAL, linewidth=2, solid_joinstyle="round", solid_capstyle="round",
                label=f"realised, trailing {n} observations")
        ax.plot(xs, vol, color=C_FILTER, linewidth=2, solid_joinstyle="round", solid_capstyle="round",
                label="filtered (particle filter)")
        top = max(vol.max(), rv.max())
        ends = [(vol[-1], C_FILTER), (rv[-1], C_REAL)]
        if self.fit is not None:
            iv = np.sqrt(self.fit.params["v0"]) * 100
            top = max(top, iv)
            ax.axhline(iv, color=INK2, linewidth=1)
            ax.annotate(f"option-implied (calibrated v0)  {iv:.1f}%", (xs[-1], iv), xytext=(0, 5),
                        textcoords="offset points", color=INK2, fontsize=9, ha="right", va="bottom")
        gap = 0.045 * top                    # keep the two end labels apart (leader-free: they sit at the ends)
        ys = sorted(ends, key=lambda e: e[0])
        pos = [ys[0][0], max(ys[1][0], ys[0][0] + gap)]
        for (val, col), y in zip(ys, pos):
            ax.plot([xs[-1]], [val], marker="o", markersize=7, color=col, markeredgecolor=SURFACE, markeredgewidth=2)
            ax.annotate(f"{val:.1f}%", (xs[-1], y), xytext=(9, 0), textcoords="offset points", color=INK,
                        fontsize=9, va="center")
        ax.set_xlim(xs[0], xs[-1] + 0.07 * (xs[-1] - xs[0]))
        ax.set_ylim(0, 1.12 * top)
        ax.set_xlabel(f"{unit} from the first observation", color=INK2)
        ax.set_ylabel("annualised volatility, %", color=INK2)
        ax.set_title("Spot volatility: filtered from trades against realised and option-implied", color=INK,
                     fontsize=11, loc="left")
        ax.grid(axis="y", color=GRID, linewidth=1)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(colors=INK2, length=0)
        leg = ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=3, frameon=False, fontsize=9)
        for txt in leg.get_texts():
            txt.set_color(INK2)
        fig.tight_layout()
        fig.savefig(path, dpi=140, facecolor=SURFACE)
        plt.close(fig)
        print(f"plot written to {path}")


# ----------------------------------------------------------------------
# sources
# ----------------------------------------------------------------------
def run_replay(args, runner: Runner):
    sample = not (args.bars or args.trades or args.itch)        # nothing given: the recorded morning
    chain_path = args.chain or (SAMPLE_CHAIN if sample else None)
    chain = None
    if chain_path and not args.no_chain:
        chain = market.read_snapshot(chain_path)
    if args.itch:
        from hestonfpga import itch
        src = ((t, p) for t, p, _ in itch.trades(args.itch, args.symbol or "AAPL"))
        obs_iter = bars.trades_to_observations(src, args.bar, args.min_dt)
        price_of = None
    elif args.trades:
        src = ((t, p) for t, p, _ in feeds.read_trades_csv(args.trades))
        obs_iter = bars.trades_to_observations(src, args.bar, args.min_dt)
        price_of = None
    else:
        t, c = feeds.read_bars_csv(args.bars or SAMPLE_BARS)
        period = t[1] - t[0]
        to, ro, do = bars.observations_from_bars(t, c, period)
        obs_iter = iter(zip(to, ro, do))
        price_of = dict(zip((x + period for x in t), c))
    done_chain = chain is None
    if chain is not None and args.itch:       # ITCH times are seconds since midnight: calibrate up front
        runner.calibrate(*chain)
        done_chain = True
    batch = []
    price = float("nan")
    lp = 0.0                                  # running log-price, for sources without a price column
    for o in obs_iter:
        if not done_chain and o[0] >= chain[1].timestamp():
            runner.feed(batch, price); batch = []
            runner.calibrate(*chain)
            done_chain = True
        lp += o[1]
        price = price_of.get(o[0], price) if price_of is not None else float(np.exp(lp))
        batch.append(o)
        if len(batch) >= args.flush_obs:
            runner.feed(batch, price); batch = []
    runner.feed(batch, price)
    if not done_chain:
        runner.calibrate(*chain)


async def run_live(args, runner: Runner, source=None, fetch_chain=None):
    """The fast path, one trade at a time: off the socket, into an
    observation, to the filter and back - then the next trade.  A
    calibration every --chain-every seconds runs in a worker thread; it shares
    the link in short transfers and the filter's go first.  `source` and
    `fetch_chain` can be replaced for tests."""
    loop = asyncio.get_running_loop()
    live_clock = source is None             # the trades carry the venue's wall-clock time
    if source is None:
        source = feeds.live_trades(args.venue, args.symbol, on_status=print, url=args.ws_url)
    if fetch_chain is None:
        def fetch_chain():
            return feeds.fetch_deribit_chain(args.currency)
    bb = bars.builder(args.bar, args.min_dt)
    sv = runner.saver
    pending = []
    t_start = last_flush = time.time()
    next_chain = 0.0
    chain_job = None
    n_tr = 0
    price = float("nan")

    def fetch_and_calibrate():
        rows, snap = fetch_chain()
        if args.save_chains:
            sv.do(market.save_snapshot, os.path.join(args.save_chains, snap.strftime("chain_%Y%m%dT%H%M%SZ.csv")),
                  rows, snap)
        runner.calibrate(rows, snap)

    async for t, price, size in source:
        t_in = time.time()
        n_tr += 1
        if args.record:
            sv.append(args.record, f"{t:.6f},{price:.10g},{size:.10g}\n", header="time_s,price,size\n")
        pending += bb.add(t, price)
        if args.chain_every > 0 and t_in >= next_chain and (chain_job is None or chain_job.done()):
            if chain_job is not None and chain_job.exception() is not None:
                print(f"chain: {chain_job.exception()!r}")
            next_chain = t_in + args.chain_every
            chain_job = loop.run_in_executor(None, fetch_and_calibrate)
        if pending and (t_in - last_flush >= args.flush or len(pending) >= runner.pf.burst):
            # hold the first burst until a calibration has supplied the prior (at most 30 s)
            if runner.started or runner.fit is not None or args.chain_every <= 0 or t_in - t_start > 30.0:
                n = len(pending)
                runner.feed(pending, price)                 # synchronous: the answer is back when this returns
                done = time.time()
                if n == 1:                                  # one trade, one observation: a clean measurement
                    runner.lat_host.append(done - t_in)
                    if live_clock:
                        runner.lat_venue.append(done - t)
                pending = []
            last_flush = t_in
        if args.max_seconds and t_in - t_start > args.max_seconds:
            break
    if hasattr(source, "aclose"):
        await source.aclose()               # close the socket now, not at garbage collection
    if chain_job is not None:
        try:
            await chain_job
        except Exception as e:              # a failed fetch must not lose the run
            print(f"chain: {e!r}")
    runner.feed(pending + bb.flush(), price)
    print(f"{n_tr} trades received")


async def probe(args):
    n = 0
    t0 = time.time()
    src = feeds.live_trades(args.probe, args.symbol, on_status=print, reconnect=False, url=args.ws_url)
    try:
        async for t, price, size in src:
            n += 1
            if n <= 10 or n % 100 == 0:
                print(f"{n:6d}  {dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec='milliseconds')}  "
                      f"{price:12.2f}  {size:g}   ({n / max(time.time() - t0, 1e-9):.1f} trades/s)")
            if time.time() - t0 > (args.max_seconds or 20):
                break
    except Exception as e:                  # one line, not a traceback: what failed and where
        print(f"{args.probe}: no connection - {type(e).__name__}: {e}")
        print(f"  address tried: {args.ws_url or feeds.VENUES[args.probe]['url'](args.symbol or feeds.VENUES[args.probe]['symbol'])}"
              "  (another one can be given with --ws-url)")
        return
    await src.aclose()
    print(f"{n} trades in {time.time() - t0:.1f} s")


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    session.add_port_argument(ap)
    ap.add_argument("--build", choices=["heston", "bates"],
                    help="simulator only: which bitstream to simulate (default: the one the options need)")
    g = ap.add_argument_group("sources")
    g.add_argument("--venue", choices=sorted(feeds.VENUES), help="live trades from this venue")
    g.add_argument("--symbol", help="venue symbol (default: the venue's BTC market) or ITCH stock")
    g.add_argument("--probe", choices=sorted(feeds.VENUES), help="print the first trades of a feed and exit")
    g.add_argument("--ws-url", help="websocket address instead of the venue's default "
                                    "(e.g. wss://stream.binance.us:9443/ws/btcusdt@trade with --venue binance)")
    g.add_argument("--bars", help="recorded bars: tick_ms,open,high,low,close (default: the sample in host/data)")
    g.add_argument("--trades", help="recorded trades: time_s,price,size")
    g.add_argument("--itch", help="Nasdaq ITCH 5.0 day file (.gz or raw)")
    g.add_argument("--chain", help="saved option chain to calibrate to during a replay")
    g.add_argument("--no-chain", action="store_true", help="replay the sample without its calibration")
    g.add_argument("--currency", default="BTC", help="Deribit option chain to calibrate to when live")
    g.add_argument("--chain-every", type=float, default=120.0, help="live: seconds between calibrations (0: never)")
    g.add_argument("--record", metavar="FILE", help="live: append every trade to this CSV")
    g.add_argument("--save-chains", metavar="DIR", help="live: save every fetched chain here")
    f = ap.add_argument_group("filter")
    f.add_argument("--bar", type=float, default=0.0,
                   help="0: every trade is an observation as it arrives (default); > 0: bars of this many seconds, "
                        "which arrive up to a bar late")
    f.add_argument("--min-dt", type=float, default=0.2,
                   help="with --bar 0: trades closer together than this many seconds are folded into the next "
                        "observation (default 0.2; much less and bid-ask bounce reads as volatility)")
    f.add_argument("--pf-params", help="kappa,theta,sigma,rho of the filter's model, or 'calibrated' "
                                       f"(default {','.join(str(v) for v in PF_DEFAULT.values())})")
    f.add_argument("--pf-jumps", metavar="LAM,MU,DELTA",
                   help="make the filter jump-aware: jumps per year, mean and deviation of the log jump size")
    f.add_argument("--v-guess", type=float, default=0.09, help="prior variance when there is no calibration yet")
    f.add_argument("--spread", type=float, default=0.5, help="prior spread of l = -log2(v)/2 (default 0.5: vol x/ 1.4)")
    f.add_argument("--seed", type=lambda s: int(s, 0), default=0x1234ABCD)
    c = ap.add_argument_group("calibration")
    c.add_argument("--model", choices=["heston", "bates"], default="heston", help="model calibrated to the chain")
    c.add_argument("--grid", choices=["auto", "wide", "short"], default="auto",
                   help="x grid of the PDE engine (auto: short if the first expiry is closer than 10 days)")
    c.add_argument("--min-days", type=float, default=0.5, help="shortest expiry used (default 0.5)")
    c.add_argument("--desk-min-days", type=float, default=surface.MIN_DAYS,
                   help="shortest expiry the desk surface marks (default 15 minutes)")
    c.add_argument("--steps", type=int, default=50, help="time steps per PDE solve")
    calib.add_model_arguments(c, jumps_default="one")
    c.add_argument("--calib-solves", type=int, default=None,
                   help="most PDE solves per calibration (default 150 for Heston, 300 for Bates)")
    o = ap.add_argument_group("output")
    o.add_argument("--print-every", type=float, default=None, help="seconds of data between printed lines")
    o.add_argument("--window", type=int, default=30, help="observations in the realised-vol comparison")
    o.add_argument("--log", metavar="FILE", help="CSV of every observation and estimate")
    o.add_argument("--prices", metavar="FILE",
                   help="after every calibration: price every listed option and write the table here (see host/price.py)")
    o.add_argument("--no-desk", action="store_true", help="no desk surface with the chains (hestonfpga/surface.py)")
    o.add_argument("--history", metavar="FILE", help="one line per calibration: time, fit, parameters")
    o.add_argument("--save", metavar="DIR",
                   help="keep everything in one directory: ticks.csv (--record), filter.csv (--log), prices.csv "
                        "(--prices), fits.csv (--history), chains/ (--save-chains); options given explicitly win")
    o.add_argument("--plot", metavar="FILE", help="PNG of the run (needs matplotlib)")
    o.add_argument("--flush", type=float, default=0.0,
                   help="live: collect observations for this many seconds before sending them (default 0: each at once)")
    o.add_argument("--flush-obs", type=int, default=16, help="replay: observations per filter burst")
    o.add_argument("--max-seconds", type=float, default=0.0, help="live: stop after this long")
    return ap


def main():
    args = make_parser().parse_args()
    if args.save:
        os.makedirs(args.save, exist_ok=True)
        for opt, name in (("record", "ticks.csv"), ("log", "filter.csv"), ("prices", "prices.csv"),
                          ("history", "fits.csv"), ("save_chains", "chains")):
            if not getattr(args, opt):
                setattr(args, opt, os.path.join(args.save, name))
    if args.save_chains:
        os.makedirs(args.save_chains, exist_ok=True)

    if args.probe:
        asyncio.run(probe(args))
        return
    live = args.venue is not None
    if args.print_every is None:
        args.print_every = 10.0 if live else (1800.0 if not (args.trades or args.itch) else 300.0)

    need_bates = args.model == "bates" or bool(args.pf_jumps)
    try:
        link, info = session.connect(args.port, timeout=args.serial_timeout,
                                     build=args.build or ("bates" if need_bates else "heston"))
    except IOError as e:
        sys.exit(str(e))
    print(session.describe(info))
    if args.model == "bates" and not info["jump_lanes"]:
        sys.exit("this bitstream has no jump unit: load the Bates build, or use --model heston")
    if args.pf_jumps and not info["pf_jumps"]:
        sys.exit("the particle filter of this bitstream does not know jumps: load the Bates build")
    # two threads share the interpreter; let the fast one in after half a millisecond, not five
    sys.setswitchinterval(0.0005)
    runner = Runner(link, info, args)
    try:
        if live:
            asyncio.run(run_live(args, runner))
        else:
            run_replay(args, runner)
    except KeyboardInterrupt:
        print("\ninterrupted")
    runner.finish()


if __name__ == "__main__":
    main()
