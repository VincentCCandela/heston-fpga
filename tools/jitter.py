#!/usr/bin/env python3
"""How steady the engines' timing is: one computation repeated many times, on the board and on this computer.

    python3 tools/jitter.py --port tcp:hft-c5g.local    # the build the board runs, then the same jobs on the computer
    python3 tools/jitter.py --port /dev/ttyUSB0         # over USB (SW0 down)
    python3 tools/jitter.py --build lsv                 # no board: the computer's side of one build's jobs
    python3 tools/jitter.py --no-board --build all      # the computer's side of every build's jobs
    python3 tools/jitter.py --report jitter_runs --plot jitter.png     # every saved run, side by side

A job is one unit of an engine's work, with the same inputs every time:

    bates, heston  pf      one particle-filter observation (the fast path: a trade in, the variance out)
                   heston  one Heston solve of the short-dated sample chain (every quote of every expiry)
                   bates   one Bates solve of it (Bates build)
    rbergomi       rb      one calibration solve of that chain: 16 512 paths, every expiry
    lsv            fine    the fine march of BTC 11 Oct (120 steps: the expiries up to 30 days)
                   coarse  its coarse march (200 steps: the expiries beyond)

Each job is timed in several ways:

    board, engine          the engine's CYCLES register: the clocks the job took, counted by the engine itself
    board, there and back  the computer's clock around the job's transfer: the inputs out, the engine, the
                           results back (what a program on the computer waits)
    board, other inputs    the job with other parameters every time: the clocks do not depend on them
    board alone            the job on the board's own processor and engine, the computer out of it (its processor's
                           clock-cycle counter around the job): tools/jitter_alone.py, the processor builds
    link alone             one register read there and back: what the link takes by itself
    computer               the same job on the computer, in a process of its own: in C by default
                           (tools/cjobs.c, one core, -O3 -march=native; each job checked against its float64
                           model before it is timed, and the timed loop itself in C), or with --impl numpy the
                           float64 models (the references the engines are checked against), under these
                           conditions (C leaves blas1_busy out: it has no BLAS):
        default            as the tools run: any core, normal priority, numpy's threads as installed
        tuned              pinned to one P-core thread, SCHED_FIFO priority 49, the garbage collector off,
                           one BLAS thread: the best this computer does without a kernel set up for it
        busy               default, with every core of the computer kept busy by other processes
        blas1_busy         busy, with numpy's BLAS on one thread (OPENBLAS_NUM_THREADS=1) and nothing else changed
        tuned_busy         tuned, with every core busy (the job's own core whenever the job waits)
        reserved_busy      tuned, with the job's physical core (both its threads) kept free of the load and
                           every other core busy: what isolating a core (isolcpus) would leave - the shared
                           L3 cache, the memory and the power budget

The board's side is timed again while the computer is busy: the engine cannot notice, the link's end can.
Every run's results are hashed as well: the same inputs must give the same bits every time.

The computer's runs are separated by a pause of 15 % of the last run (at least 1 ms), so that a job at
real-time priority stays inside the kernel's budget for real-time work (95 % of every second) and is never
throttled.  The busy load is one process per CPU, each streaming through 16 MB and computing in turn.
Raw samples go to --out (one JSON file per run), and --report prints any set of them side by side.
"""
from __future__ import annotations

import argparse
import ctypes
import gc
import glob
import hashlib
import json
import math
import os
import platform
import resource
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = os.path.join(ROOT, "host")
CHAIN_SHORT = os.path.join(HOST, "data", "deribit_btc_options_2026-10-06_short.csv")
LSV_SURFACE = "surface_btc_2026-10-11.json"
ID_HST, ID_RB, ID_LSV = 0x48535431, 0x52424732, 0x4C535633
BUILDS = ("bates", "heston", "rbergomi", "lsv")
CONDITIONS = ("default", "tuned", "busy", "blas1_busy", "tuned_busy", "reserved_busy")
RT_PRIORITY = 49            # SCHED_FIFO: above every normal process, below the kernel's interrupt threads
GAP_MIN, GAP_SHARE = 0.001, 0.15
HOG_BYTES = 16 << 20        # what each busy process streams through, between bursts of arithmetic


# ----------------------------------------------------------------------------------------------------
# paths: each build's host package and models, one build per process (their model directories share names)
# ----------------------------------------------------------------------------------------------------
def use_build(build: str):
    if HOST not in sys.path:
        sys.path.insert(0, HOST)
    if build == "rbergomi":
        sys.path.insert(0, os.path.join(ROOT, "rbergomi", "host"))
        import rbfpga  # noqa: F401  (rbergomi/model first on the path)
    elif build == "lsv":
        sys.path.insert(0, os.path.join(ROOT, "lsv", "host"))
        import lsvfpga  # noqa: F401  (lsv/model first on the path)
    else:
        import hestonfpga  # noqa: F401  (model/ on the path)


def digest(*parts) -> str:
    """A short hash of results (arrays, lists of ints): equal results, equal hashes."""
    import numpy as np
    h = hashlib.blake2b(digest_size=8)
    for p in parts:
        h.update(np.ascontiguousarray(np.asarray(p)).tobytes())
    return h.hexdigest()


# ----------------------------------------------------------------------------------------------------
# the jobs: each sets itself up once on the board or on the computer and returns a function that runs it once
# ----------------------------------------------------------------------------------------------------
class Job:
    name = ""
    label = ""
    n_board = 200            # runs on the board, computer idle (and half of it with the computer busy)
    n_varied = 30            # runs on the board with other parameters
    n_cpu = 100              # runs on the computer, per condition

    def board(self, L, info) -> Callable[[], tuple]:
        """run() -> (clocks, digest of the results)."""
        raise NotImplementedError

    def varied(self, L, info, n: int) -> Optional[Callable[[int], tuple]]:
        """run(i) -> (clocks, digest) with the i-th of n other parameter sets (prepared before it is timed);
        None when the job's inputs differ every time anyway."""
        return None

    def cpu(self) -> Callable[[], Optional[str]]:
        """run() -> digest of the results (None: they differ by design), the float64 model of the job."""
        raise NotImplementedError


class PfJob(Job):
    name = "pf"
    n_board, n_varied, n_cpu = 3000, 0, 5000
    PAR = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.2)

    def __init__(self, build: str, particles: Optional[int] = None):
        self.particles = particles or (2048 if build == "bates" else 4096)
        self.label = f"one particle-filter observation ({self.particles} particles)"

    def _returns(self):
        import numpy as np
        from hestonfpga import bars
        dt = 0.3 / bars.YEAR_SECONDS                    # a trade every 0.3 s, as in host/board_check.py
        rng = np.random.default_rng(4)
        sd = 0.6 * math.sqrt(dt)
        return dt, (lambda: float(rng.standard_normal()) * sd)

    def board(self, L, info):
        from hestonfpga import pf
        self.particles = info["pf_p"] << info["pf_lnp"]
        self.label = f"one particle-filter observation ({info['pf_p']} x {1 << info['pf_lnp']} particles)"
        f = pf.PfClient(L)
        f.set_model(**self.PAR)
        f.init(0.4, seed=1)
        dt, nxt = self._returns()

        def run():
            f.run([nxt()], [dt])
            return f.last_cycles, None                  # a new return every time: the results differ
        return run

    def cpu(self):
        from pf_float import FloatPF
        flt = FloatPF(self.particles, **self.PAR, seed=2)
        flt.init(0.4, 0.35)
        dt, nxt = self._returns()

        def run():
            flt.step(nxt(), dt)
            return None
        return run


class PdeJob(Job):
    SET = dict(kappa=3.0, theta=0.45, sigma=1.6, rho=-0.20, v0=0.36)
    JUMPS = dict(lam=6.4, mu_j=-0.013, delta=0.086)    # what the short-dated chain calibrates to
    LAM_MAX = 100.0

    def __init__(self, build: str, jumps: bool):
        self.jumps = jumps
        self.name = "bates" if jumps else "heston"
        self.n_board, self.n_varied, self.n_cpu = (150, 30, 150) if jumps else (300, 40, 300)
        self.label = f"one {'Bates' if jumps else 'Heston'} solve of the short-dated sample chain"

    def _client(self, L):
        from hestonfpga import market, pde
        rows, now = market.read_snapshot(CHAIN_SHORT)
        cs = market.build_calib_set(rows, now, min_days=0.5)
        cl = pde.PdeClient(L)
        cl.load_chain(cs.expiries, cs.x, cs.expiry_index, lam_max=self.LAM_MAX if self.jumps else 0.0)
        self.label = (f"one {'Bates' if self.jumps else 'Heston'} solve of the short-dated sample chain "
                      f"({len(cs.expiries)} expiries, {cl.steps} steps, {cl.nq} quotes, {cl.g.name} grid)")
        return cl

    def _solve(self, cl, kw):
        p, dp = cl.solve(**kw)
        return cl.last_cycles, digest(p, dp)

    def board(self, L, info):
        cl = self._client(L)
        kw = dict(self.SET, **(self.JUMPS if self.jumps else {}))
        return lambda: self._solve(cl, kw)

    def varied(self, L, info, n):
        import numpy as np
        cl = self._client(L)
        rng = np.random.default_rng(7)
        sets = []
        for _ in range(n):
            s = dict(kappa=rng.uniform(0.5, 10.0), theta=rng.uniform(0.02, 0.5), sigma=rng.uniform(0.2, 2.5),
                     rho=rng.uniform(-0.9, 0.3), v0=rng.uniform(0.02, 0.5))
            if self.jumps:
                s.update(lam=rng.uniform(0.5, 60.0), mu_j=rng.uniform(-0.15, 0.05), delta=rng.uniform(0.02, 0.2))
            sets.append(s)
        return lambda i: self._solve(cl, sets[i])

    def cpu(self):
        from hestonfpga import session
        import adi_float as af
        import bates_float as bj
        L, _ = session.connect(None, build="bates")    # the simulator: only for the chain's grid and schedule
        cl = self._client(L)
        g, sched = cl.g, cl.schedule
        s = self.SET
        p = af.Params(kappa=s["kappa"], theta=s["theta"], sigma=s["sigma"], rho=s["rho"])
        if self.jumps:
            jp = bj.Jumps(lam=self.JUMPS["lam"], mu=self.JUMPS["mu_j"], delta=self.JUMPS["delta"])
            return lambda: digest(*bj.solve(g, p, sched, jumps=jp)[1])
        return lambda: digest(*af.solve(g, p, sched)[1])


class RbJob(Job):
    name = "rb"
    n_board, n_varied, n_cpu = 300, 30, 150
    PAR = dict(H=0.1, eta=2.5, rho=-0.6)
    NPATHS = 1 << 14                                    # the calibration's count (16 512 after the batches)

    def __init__(self, build: str):
        self.label = "one rough Bergomi calibration solve of the short-dated sample chain"

    def _chain(self):
        from rbfpga import calib, chain
        rows, now = chain.read_snapshot(CHAIN_SHORT)
        q = chain.build_quotes(rows, now)
        return q, calib.bootstrap_xi0(q)

    def board(self, L, info):
        from rbfpga import client
        from rb_float import RbParams
        q, xi0 = self._chain()
        cl = client.RbClient(L, info)
        sch = cl.schedule(q.expiries)
        hist = client.plan_hist(sch, xi0, q.k, q.ei)
        p = RbParams(xi0=xi0, **self.PAR)
        self.label = (f"one rough Bergomi calibration solve of the short-dated sample chain ({sch.nseg} expiries, "
                      f"{sch.nstep} steps, {self._paths(cl.cfg)} paths, {len(q.k)} quotes)")

        def run():
            r = cl.solve(sch, p, self.NPATHS, k=q.k, seg=q.ei, call=q.is_call, hist=hist)
            return r.cycles, digest(r.cnt, r.s1)
        return run

    def _paths(self, cfg) -> int:
        return -(-self.NPATHS // cfg.batch) * cfg.batch

    def varied(self, L, info, n):
        import numpy as np
        from rbfpga import client
        from rb_float import RbParams
        q, xi0 = self._chain()
        cl = client.RbClient(L, info)
        sch = cl.schedule(q.expiries)
        hist = client.plan_hist(sch, xi0, q.k, q.ei)
        rng = np.random.default_rng(7)
        sets = [(RbParams(H=rng.uniform(0.02, 0.3), eta=rng.uniform(0.8, 3.0), rho=rng.uniform(-0.95, -0.1), xi0=xi0),
                 int(rng.integers(1, 1 << 31))) for _ in range(n)]

        def run(i):
            p, seed = sets[i]
            r = cl.solve(sch, p, self.NPATHS, k=q.k, seg=q.ei, call=q.is_call, hist=hist, seed=seed)
            return r.cycles, digest(r.cnt, r.s1)
        return run

    def cpu(self):
        import numpy as np
        import rb_fixed as rf
        import rb_float as rfl
        from kernel import make_schedule
        q, xi0 = self._chain()
        cfg = rf.RbConfig()
        sch = make_schedule(q.expiries, per_expiry=32, min_steps=max(cfg.P, 4))
        p = rfl.RbParams(xi0=xi0, **self.PAR)
        npaths = self._paths(cfg)
        ks = [q.k[q.ei == s] for s in range(sch.nseg)]
        self.label = (f"one rough Bergomi calibration solve of the short-dated sample chain ({sch.nseg} expiries, "
                      f"{sch.nstep} steps, {npaths} paths, {len(q.k)} quotes)")

        def run():
            rng = np.random.default_rng(0x5EED1234)    # the engine draws its own numbers: so does this
            xi1, xi2, xi3 = rfl.gaussians(npaths, sch.nstep, rng, antithetic=True)
            X = rfl.simulate_soe(sch, p, xi1, xi2, xi3, nf=cfg.NF)
            return digest(*[rfl.mc_otm(X[:, s], ks[s]) for s in range(sch.nseg)])
        return run


class LsvJob(Job):
    def __init__(self, build: str, which: str):
        self.which = which
        self.name = which
        self.n_board, self.n_varied, self.n_cpu = (200, 30, 100) if which == "fine" else (150, 30, 60)
        self.label = f"the {which} LSV march of BTC 11 Oct"

    def _setup(self):
        import lsv_fixed as fx
        import lsv_float as lf
        import smiles
        from lsvfpga.chain import programs, quotes_of
        surf = smiles.load(os.path.join(ROOT, "lsv", "data", LSV_SURFACE))
        sv = lf.SURFACES[LSV_SURFACE]
        mr, prog = [mp for mp in programs(surf, sv, True) if mp[0].name == self.which][0]
        ks, cs = quotes_of(surf)[:2]
        nq = sum(len(ks[n]) for n in mr.expiries)
        self.label = (f"the {self.which} LSV march of BTC 11 Oct ({sum(s.nsteps for s in mr.sched)} steps, "
                      f"{len(mr.expiries)} expiries, {nq} quotes, {mr.profile} grid)")
        return fx, lf, surf, sv, mr, prog, ks, cs

    def board(self, L, info):
        from lsvfpga.client import LsvClient
        fx, lf, surf, sv, mr, prog, ks, cs = self._setup()
        cl = LsvClient(L, info)
        cl.run(prog, rows=False, reuse=False)          # every word once; then each run is the start, the
                                                       # march and its prices back

        def run():
            r = cl.run(prog, rows=False, reuse=True)
            return r.cycles, digest(*r.prices)
        return run

    def varied(self, L, info, n):
        import dataclasses
        import numpy as np
        from lsvfpga.client import LsvClient
        fx, lf, surf, sv, mr, prog, ks, cs = self._setup()
        g = lf.make_grid(mr.profile)
        quotes = [[fx.make_quote(g, k, c) for k, c in zip(ks[e], cs[e])] for e in mr.expiries]
        rng = np.random.default_rng(7)
        progs = []
        for _ in range(n):                              # other Heston parts on the same schedule
            s = dataclasses.replace(sv, kappa=sv.kappa * rng.uniform(0.7, 1.4), theta=sv.theta * rng.uniform(0.8, 1.25),
                                    xi=sv.xi * rng.uniform(0.7, 1.2), rho=float(np.clip(sv.rho + rng.uniform(-0.2, 0.2),
                                                                                       -0.95, 0.5)),
                                    v0=sv.v0 * rng.uniform(0.75, 1.0))
            progs.append(fx.march_program(mr, s, surf, quotes, leverage=True))
        cl = LsvClient(L, info)
        cl.run(progs[0], rows=False, reuse=False)

        def run(i):
            r = cl.run(progs[i], rows=False, reuse=True)
            return r.cycles, digest(*r.prices)
        return run

    def cpu(self):
        fx, lf, surf, sv, mr, prog, ks, cs = self._setup()
        g = lf.make_grid(mr.profile)
        sub = surf.after(mr.first)

        def run():
            res = lf.march(g, sv, mr.sched, slices=sub.slices(g.x), extrapolate=mr.extrapolate)
            out = []
            for e in mr.expiries:
                C, P = lf.node_prices(g, res.snaps[e - mr.first])
                out.append(lf.quote_prices(g, C, P, ks[e], cs[e]))
            return digest(*out)
        return run


def jobs_of(build: str) -> List[Job]:
    if build == "bates":
        return [PfJob(build), PdeJob(build, False), PdeJob(build, True)]
    if build == "heston":
        return [PfJob(build), PdeJob(build, False)]
    if build == "rbergomi":
        return [RbJob(build)]
    return [LsvJob(build, "fine"), LsvJob(build, "coarse")]


# ----------------------------------------------------------------------------------------------------
# the computer: its cores, the busy load, and one job's runs in a process of its own
# ----------------------------------------------------------------------------------------------------
def cpu_list(path: str) -> List[int]:
    """'0-3,6-15' -> [0, 1, 2, 3, 6, ...]; [] if the file is not there."""
    try:
        text = open(path).read().strip()
    except OSError:
        return []
    out = []
    for part in text.split(","):
        if part:
            a, _, b = part.partition("-")
            out += list(range(int(a), int(b or a) + 1))
    return out


def core_types() -> Dict[int, str]:
    """CPU -> "P" or "E" on a hybrid Intel processor (empty otherwise)."""
    t = {c: "P" for c in cpu_list("/sys/devices/cpu_core/cpus")}
    t.update({c: "E" for c in cpu_list("/sys/devices/cpu_atom/cpus")})
    return t


def siblings(cpu: int) -> List[int]:
    """The CPUs of cpu's physical core (its hyperthreads)."""
    return cpu_list(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list") or [cpu]


def tuned_cpu() -> int:
    """The tuned runs' CPU: the first thread of the last P-core (or the last CPU on other processors)."""
    allowed = sorted(os.sched_getaffinity(0))
    p = [c for c in allowed if core_types().get(c) == "P"] or allowed
    last = p[-1]
    sib = cpu_list(f"/sys/devices/system/cpu/cpu{last}/topology/thread_siblings_list")
    return min(sib) if sib else last


def host_state() -> dict:
    """What the computer is doing: the load, the CPU shares of its five busiest processes (no names: a note says
    what was open), its frequency policy and the idle states of its cores."""
    def read(p):
        try:
            return open(p).read().strip()
        except OSError:
            return None
    try:
        top = [float(t) for t in subprocess.run(["ps", "-eo", "pcpu", "--sort=-pcpu", "--no-headers"],
                                                capture_output=True, text=True, timeout=5).stdout.split()[:5]]
    except (OSError, subprocess.SubprocessError, ValueError):
        top = []
    idle = []
    for d in sorted(glob.glob("/sys/devices/system/cpu/cpu0/cpuidle/state*")):
        idle.append(f"{read(d + '/name')}: exit latency {read(d + '/latency')} us")
    model = ""
    try:
        for line in open("/proc/cpuinfo"):
            if line.startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return dict(loadavg=os.getloadavg(), top_cpu_pct=top, idle_states=idle, cpu=model,
                cpus=len(os.sched_getaffinity(0)), kernel=platform.release(),
                governor=read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
                epp=read("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
                no_turbo=read("/sys/devices/system/cpu/intel_pstate/no_turbo"),
                max_khz=read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"), python=platform.python_version())


class Busy:
    """One process per CPU, each pinned to its CPU, streaming through HOG_BYTES and computing in turn, for at
    most `seconds` (each also stops when its parent goes away)."""
    def __init__(self, seconds: float, spare=()):
        self.seconds = seconds
        self.spare = set(spare)                         # CPUs left alone
        self.procs: List[subprocess.Popen] = []

    def __enter__(self):
        for c in sorted(set(os.sched_getaffinity(0)) - self.spare):
            self.procs.append(subprocess.Popen([sys.executable, os.path.abspath(__file__), "--worker", "hog",
                                                "--cpu", str(c), "--seconds", str(self.seconds)],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(2.0)                                 # numpy imported, every core busy
        return self

    def __exit__(self, *exc):
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs = []


def hog(cpu: int, seconds: float):
    os.sched_setaffinity(0, {cpu})
    signal.signal(signal.SIGALRM, lambda *a: os._exit(0))
    signal.alarm(int(seconds) + 2)
    import numpy as np
    a = np.ones(HOG_BYTES // 8)
    b = np.ones(512)
    parent = os.getppid()
    end = time.monotonic() + seconds
    while time.monotonic() < end and os.getppid() == parent:
        a *= 1.0000001                                  # memory traffic
        for _ in range(200):                            # arithmetic out of the L1 cache
            b = np.sqrt(b * b + 1.0)


def cpu_worker(build: str, job_name: str, condition: str, n: int, cpu: int, out: str, impl: str = "numpy",
               budget: float = 20.0):
    """One job's runs on the computer under one condition, in this process: the samples to `out` (JSON).
    impl "c": the job in C (tools/cjobs.c), warm-up and timed runs inside C, for `budget` seconds (at most n runs);
    "numpy": its float64 model, n runs timed from Python."""
    note = {}
    tuned = condition.startswith(("tuned", "reserved"))
    if tuned:
        os.sched_setaffinity(0, {cpu})
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(RT_PRIORITY))
            note["sched"] = f"SCHED_FIFO {RT_PRIORITY}"
        except PermissionError:
            note["sched"] = "SCHED_OTHER (real-time priority refused: ulimit -r)"
    use_build(build)
    if impl == "c":
        import cjobs
        cj = cjobs.make(build, job_name)
        if tuned:
            gc.collect()
            gc.disable()
        s = cjobs.series(cj, budget=budget, nmin=20, nmax=n, warm=1.0, gap_min=GAP_MIN, gap_share=GAP_SHARE)
        s.update(job=job_name, label=cj.label, where="computer", impl="c", condition=condition, note=note,
                 cpu=cpu if tuned else None, blas_threads="none (no BLAS in the C jobs)")
        cj.close()
        with open(out, "w") as f:
            json.dump(s, f)
        return
    job = [j for j in jobs_of(build) if j.name == job_name][0]
    run = job.cpu()
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    getcpu = libc.sched_getcpu
    rt = resource.RUSAGE_THREAD
    t_end = time.monotonic() + 1.0                      # warming up: a second's worth, at least three runs
    k = 0
    while k < 3 or time.monotonic() < t_end:
        t0 = time.perf_counter()
        run()
        time.sleep(max(GAP_MIN, GAP_SHARE * (time.perf_counter() - t0)))
        k += 1
    if tuned:
        gc.collect()
        gc.freeze()
        gc.disable()
    s = {key: [] for key in ("wall_ns", "cpu_ns", "cpu0", "cpu1", "nivcsw", "nvcsw", "minflt")}
    digests = {}
    for _ in range(n):
        c0 = getcpu()
        r0 = resource.getrusage(rt)
        k0 = time.thread_time_ns()
        t0 = time.perf_counter_ns()
        d = run()
        t1 = time.perf_counter_ns()
        k1 = time.thread_time_ns()
        r1 = resource.getrusage(rt)
        c1 = getcpu()
        s["wall_ns"].append(t1 - t0)
        s["cpu_ns"].append(k1 - k0)
        s["cpu0"].append(c0)
        s["cpu1"].append(c1)
        s["nivcsw"].append(r1.ru_nivcsw - r0.ru_nivcsw)
        s["nvcsw"].append(r1.ru_nvcsw - r0.ru_nvcsw)
        s["minflt"].append(r1.ru_minflt - r0.ru_minflt)
        if d is not None:
            digests[d] = digests.get(d, 0) + 1
        time.sleep(max(GAP_MIN, GAP_SHARE * (t1 - t0) / 1e9))
    s.update(job=job_name, label=job.label, where="computer", impl="numpy", condition=condition, note=note,
             digests=digests,
             cpu=cpu if tuned else None, blas_threads=os.environ.get("OPENBLAS_NUM_THREADS", "as installed"))
    with open(out, "w") as f:
        json.dump(s, f)


PAUSES = (0.0, 0.0001, 0.001, 0.01)        # seconds between two runs of the pause experiment


def pause_worker(cpu: int, out: str, seconds: float):
    """The filter step in C, pinned to `cpu` at real-time priority, for `seconds` with each pause in PAUSES
    between its runs: what a core's idle states do to a short job (samples to `out`)."""
    os.sched_setaffinity(0, {cpu})
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(RT_PRIORITY))
        sched = f"SCHED_FIFO {RT_PRIORITY}"
    except PermissionError:
        sched = "SCHED_OTHER (real-time priority refused: ulimit -r)"
    use_build("bates")
    import cjobs
    series = []
    for g in PAUSES:
        cj = cjobs.make("bates", "pf")
        s = cjobs.series(cj, budget=seconds, warm=0.5, gap_min=g, gap_share=0.0)
        cj.close()
        s.update(pause_s=g, label=cj.label)
        series.append(s)
    with open(out, "w") as f:
        json.dump(dict(cpu=cpu, sched=sched, series=series), f)


def run_cpu(build: str, job: Job, condition: str, n: int, cpu: int, impl: str = "numpy",
            budget: float = 20.0) -> dict:
    env = dict(os.environ)
    if condition.startswith(("tuned", "blas1", "reserved")):
        for v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            env[v] = "1"
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    cmd = [sys.executable] + (["-s"] if sys.flags.no_user_site else []) + [
        os.path.abspath(__file__), "--worker", "cpu", "--build", build, "--job", job.name,
        "--condition", condition, "--n", str(n), "--cpu", str(cpu), "--out", out, "--impl", impl,
        "--budget", str(budget)]
    try:
        subprocess.run(cmd, env=env, check=True)
        with open(out) as f:
            return json.load(f)
    finally:
        os.unlink(out)


# ----------------------------------------------------------------------------------------------------
# the board
# ----------------------------------------------------------------------------------------------------
def identify(port: str) -> Optional[tuple]:
    """(build, port) of the board at `port` ("auto": the first FT232R that answers), or None."""
    use_build("bates")
    from hestonfpga import link as lk, session as hs
    ports = lk.find_ports() if port == "auto" else [port]
    for p in ports:
        for baud in ([None] if p.startswith("tcp:") else [1000000, 2000000]):
            try:
                t = hs.open_tcp(p, 5.0) if baud is None else lk.SerialTransport(p, baud, 2.0)
            except Exception:
                continue
            try:
                L = lk.Link(t)
                L.sync(first_wait=0.5)
                idw, clk, cfg, flags = L.read(0xC000, 4)
            except (IOError, TimeoutError):
                continue
            finally:
                t.close()
            if idw == ID_HST:
                return ("bates" if (cfg >> 8) & 0xF else "heston"), p
            if idw == ID_RB:
                return "rbergomi", p
            if idw == ID_LSV:
                return "lsv", p
    return None


def open_board(build: str, port: str):
    use_build(build)
    if build == "rbergomi":
        from rbfpga import session
    elif build == "lsv":
        from lsvfpga import session
    else:
        from hestonfpga import session
    from hestonfpga import link as lk
    t0 = time.monotonic()
    while True:                                         # the ESP-01S may still be letting go of identify()
        try:
            return session.connect(port)
        except lk.LinkBusy:
            if time.monotonic() - t0 > 15.0:
                raise
            time.sleep(0.5)


def close_board(L):
    t = getattr(L, "t", None)
    if t is not None and hasattr(t, "close"):
        t.close()
    fd = getattr(L, "board_lock", None)
    if fd is not None:
        os.close(fd)


class Stamped:
    """A link's transport that notes when a job's first byte went out and its last byte came in: the time
    between is the link's and the engine's, the rest of the job's time the computer's own work (the words
    built, the replies unpacked)."""
    def __init__(self, t):
        self._t = t
        self.first = self.last = None

    def send(self, data):
        if self.first is None:
            self.first = time.perf_counter_ns()
        self._t.send(data)

    def recv(self, n):
        data = self._t.recv(n)
        self.last = time.perf_counter_ns()
        return data

    def __getattr__(self, name):
        return getattr(self._t, name)


def time_board(L, run, n: int, condition: str, varied: bool = False, warm: int = 5) -> dict:
    for i in range(min(warm, n)):
        run(i) if varied else run()
    s = {key: [] for key in ("wall_ns", "xfer_ns", "cycles", "tx", "rx")}
    digests = {}
    st = Stamped(L.t)
    L.t = st
    try:
        for i in range(n):
            b0, r0 = L.bytes_tx, L.bytes_rx
            st.first = st.last = None
            t0 = time.perf_counter_ns()
            cyc, d = run(i) if varied else run()
            t1 = time.perf_counter_ns()
            s["wall_ns"].append(t1 - t0)
            s["xfer_ns"].append(st.last - st.first if st.first is not None and st.last is not None else t1 - t0)
            s["cycles"].append(int(cyc))
            s["tx"].append(L.bytes_tx - b0)
            s["rx"].append(L.bytes_rx - r0)
            if d is not None:
                digests[d] = digests.get(d, 0) + 1
    finally:
        L.t = st._t
    s.update(where="board", condition=condition, digests=digests)
    return s


def time_link(L, n: int, condition: str) -> dict:
    """One register read (the build's identification) there and back, n times."""
    for _ in range(20):
        L.read(0xC000, 1)
    wall = []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        L.read(0xC000, 1)
        wall.append(time.perf_counter_ns() - t0)
    return dict(job="link", label="one register read there and back", where="board", condition=condition,
                wall_ns=wall, tx=[5] * n, rx=[4] * n)


def board_phase(build: str, port: str, scale: float, names, say) -> tuple:
    L, info = open_board(build, port)
    series = []
    try:
        clk = info["clk_hz"]
        say(f"board: {build} build on {port}, clock {clk / 1e6:.0f} MHz")
        jobs = [j for j in jobs_of(build) if j.name in names]
        busy_s = 0.0
        for j in jobs:
            run = j.board(L, info)
            n = max(10, int(j.n_board * scale))
            say(f"  {j.name}: {j.label}: {n} runs")
            s = time_board(L, run, n, "idle")
            s.update(job=j.name, label=j.label)
            series.append(s)
            e = sorted(set(s["cycles"]))
            busy_s += 0.5 * n * float(sum(s["wall_ns"])) / len(s["wall_ns"]) / 1e9
            say(f"     clocks: {', '.join(f'{c:,}' for c in e[:4])}{' ...' if len(e) > 4 else ''}; "
                f"median there and back {sorted(s['wall_ns'])[n // 2] / 1e6:.3f} ms")
            nv = int(j.n_varied * max(scale, 0.34))
            vr = j.varied(L, info, nv) if nv else None
            if vr is not None:
                s = time_board(L, vr, nv, "varied", varied=True, warm=0)
                s.update(job=j.name, label=j.label)
                series.append(s)
                say(f"     {nv} runs with other parameters: clocks {', '.join(f'{c:,}' for c in sorted(set(s['cycles'])))}")
        nl = max(50, int(2000 * scale))
        series.append(time_link(L, nl, "idle"))
        say(f"  link: {nl} register reads, median {sorted(series[-1]['wall_ns'])[nl // 2] / 1e6:.3f} ms")
        say(f"  again with every core of the computer busy ({len(os.sched_getaffinity(0))} processes)")
        with Busy(busy_s + 60.0 + 30.0 * len(jobs)):
            for j in jobs:
                run = j.board(L, info)
                n = max(10, int(j.n_board * scale / 2))
                s = time_board(L, run, n, "busy")
                s.update(job=j.name, label=j.label)
                series.append(s)
                say(f"  {j.name}: clocks {', '.join(f'{c:,}' for c in sorted(set(s['cycles']))[:4])}; "
                    f"median there and back {sorted(s['wall_ns'])[n // 2] / 1e6:.3f} ms")
            series.append(time_link(L, nl // 2, "busy"))
        meta = dict(clk_hz=clk, port=port, link="wifi" if port.startswith("tcp:") else "usb",
                    baud=2000000 if (build == "lsv" and not port.startswith("tcp:")) else 1000000)
    finally:
        close_board(L)
    return series, meta


# ----------------------------------------------------------------------------------------------------
# statistics and the report
# ----------------------------------------------------------------------------------------------------
def pct(v, q: float) -> float:
    """Percentile q of sorted v, linear between neighbours."""
    if len(v) == 1:
        return float(v[0])
    x = q / 100.0 * (len(v) - 1)
    i = int(math.floor(x))
    return float(v[i]) if i + 1 >= len(v) else float(v[i] + (v[i + 1] - v[i]) * (x - i))


def stats(ns) -> dict:
    v = sorted(ns)
    n = len(v)
    p50 = pct(v, 50)
    mean = sum(v) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in v) / max(n - 1, 1))
    return dict(n=n, min=v[0], p50=p50, mean=mean, sd=sd, p90=pct(v, 90), p99=pct(v, 99) if n >= 100 else None,
                p999=pct(v, 99.9) if n >= 1000 else None, max=v[-1],
                over=sum(1 for x in v if x > 1.5 * p50), over2=sum(1 for x in v if x > 2.0 * p50))


def series_name(s: dict, link: str, types: Dict[int, str]) -> str:
    if s["where"] == "alone":
        return "board alone" + (", the computer busy" if s["condition"] == "busy" else "")
    if s["where"] == "board":
        if s.get("clock_series"):
            return "board, engine clocks" + {"varied": ", other parameters", "busy": ", computer busy"}.get(
                s["condition"], "")
        if s["job"] == "link":
            return f"link alone ({link})" + (", computer busy" if s["condition"] == "busy" else "")
        return f"board, there and back ({link})" + (", computer busy" if s["condition"] == "busy" else "")
    c = s["condition"]
    where = f"CPU {s['cpu']}" if s.get("cpu") is not None else ""
    who = "computer, C" if s.get("impl") == "c" else "computer, numpy"
    return who + {"default": ", default", "tuned": f", tuned ({where}, {s['note'].get('sched', '')})",
                  "busy": ", every core busy", "blas1_busy": ", every core busy, one BLAS thread",
                  "tuned_busy": ", tuned, every core busy", "reserved_busy": ", core reserved, others busy"}[c]


def fmt(x, unit: float) -> str:
    if x is None:
        return "-"
    v = x / unit
    return f"{v:.4g}" if v < 1000 else f"{v:,.0f}"


JOB_NAMES = {"pf": "filter observation", "heston": "Heston solve", "bates": "Bates solve", "rb": "rough Bergomi solve",
             "rb_fit": "  of it the kernel's fit", "fine": "LSV fine march", "coarse": "LSV coarse march"}


def job_order(k):
    return BUILDS.index(k[0]) if k[0] in BUILDS else 9, list(JOB_NAMES).index(k[1]) if k[1] in JOB_NAMES else 9


def tfmt(ns) -> str:
    if ns is None:
        return "-"
    if ns < 1e6:
        return f"{ns / 1e3:.4g} us"
    return f"{ns / 1e6:.4g} ms" if ns < 1e9 else f"{ns / 1e9:.4g} s"


IMPL_NAMES = {"c": "C (tools/cjobs.c, one core)", "numpy": "Python and numpy (the float64 models)"}


def summary(runs: List[dict], say=print):
    """The comparison: each job's engine on the board - its own count of its clocks from start to end, kept on the
    board, which neither the link nor the computer touches (the job there and back, and its parts: sd_table) -
    against the same job on the computer
    alone, timed on the computer: in C, and in Python with numpy (one table each)."""
    board, by_impl = {}, {}
    for r in runs:
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            if s["job"] == "link" or s["where"] == "alone":
                continue
            key = (r["build"], s["job"])
            if s["where"] == "board":
                b = board.setdefault(key, dict(cycles=[], clk=clk))
                b["cycles"] += s["cycles"]
            else:
                by_impl.setdefault(s.get("impl", "numpy"), {}).setdefault(key, {})[s["condition"]] = sorted(s["wall_ns"])
    say("Each job again and again with the same inputs: on the board (here its engine alone: its own count of its")
    say("clocks, start to end, on the board; the job there and back with its parts follows below) and on the")
    say("computer alone.  Under 'every core busy' and 'its core reserved', the factor is the run's time over the")
    say("quiet computer's median.")
    for impl in [i for i in ("c", "numpy") if i in by_impl] or [None]:
        say("")
        say(f"  the computer's version: {IMPL_NAMES.get(impl, '-')}")
        _summary_table(board, by_impl.get(impl, {}), say)


def _summary_table(board: dict, comp: dict, say):
    w = 16
    say(f"  {'':20s}  {'board, the engine':<29s}  {'computer alone':<s}")
    say(f"  {'':20s}  {'':29s}  {'quiet':<32s}  {'every core busy':<{2 * w + 1}s}  its core reserved, others busy")
    say(f"  {'job':20s}  {'runs':>5s} {'every run':>11s} {'spread':>11s}  {'median':>10s} {'p99':>10s} {'worst':>10s}"
        f"  {'median':>{w}s} {'worst':>{w}s}  {'median':>{w}s} {'worst':>{w}s}")
    for key in sorted(set(board) | set(comp), key=job_order):
        b = board.get(key)
        if b:
            lo, hi = min(b["cycles"]), max(b["cycles"])
            t = hi / b["clk"]
            every = f"{t * 1e6:.5g} us" if t < 1e-3 else f"{t * 1e3:.5g} ms"
            bcol = f"{len(b['cycles']):5d} {every:>11s} {f'{hi - lo} clocks':>11s}"
        else:
            bcol = f"{'-':>5s} {'-':>11s} {'-':>11s}"
        c = comp.get(key, {})
        quiet = c.get("default") or c.get("tuned")
        q50 = pct(quiet, 50) if quiet else None
        if quiet:
            p99 = tfmt(pct(quiet, 99)) if len(quiet) >= 100 else "-"
            qcol = f"{tfmt(q50):>10s} {p99:>10s} {tfmt(quiet[-1]):>10s}"
        else:
            qcol = f"{'-':>10s} {'-':>10s} {'-':>10s}"

        def rel(v):
            return f"{tfmt(v):>9s} {v / q50:5.1f}x" if v is not None and q50 else "-"
        busy, res = c.get("busy"), c.get("reserved_busy")
        say(f"  {JOB_NAMES.get(key[1], key[1]):20s}  {bcol}  {qcol}"
            f"  {rel(pct(busy, 50) if busy else None):>{w}s} {rel(busy[-1] if busy else None):>{w}s}"
            f"  {rel(pct(res, 50) if res else None):>{w}s} {rel(res[-1] if res else None):>{w}s}")


def pm(mean: float, sd: float) -> str:
    """mean +- standard deviation, in the mean's unit (ns in, us / ms / s out)."""
    unit, f = ("us", 1e3) if mean < 1e6 else (("ms", 1e6) if mean < 1e9 else ("s", 1e9))
    return f"{mean / f:.4g} +- {sd / f:.3g} {unit}" if sd else f"{mean / f:.5g} +- 0 {unit}"


PARTS = (("overall", "there and back"), ("computer", "the computer's work"), ("link", "the link"),
         ("engine", "the engine"))
ALONE_PARTS = (("overall", "the whole job"), ("processor", "its processor's work"), ("engine", "the engine"))
LINK_NAMES = {"wifi": "Wi-Fi", "usb": "USB"}


def alone_parts(runs: List[dict]) -> Dict[tuple, dict]:
    """Per (build, job) and condition, the board alone (tools/jitter_alone.py): the whole job by its processor's
    clock-cycle counter (overall), the engine (its own clock count), and the rest, the processor's work: the words made
    and written over the on-chip bus, the results read and turned into prices.  {"overall": [ns], ...}."""
    out: Dict[tuple, dict] = {}
    for r in runs:
        clk = r.get("alone", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            if s["where"] != "alone":
                continue
            eng = [c * 1e9 / clk for c in s["cycles"]]
            d = out.setdefault((r["build"], s["job"]), {}).setdefault(
                s["condition"], dict(overall=[], processor=[], engine=[], label=s["label"],
                                     bitstream=r["alone"]["bitstream"], date=r["date"][:10]))
            d["overall"] += list(s["wall_ns"])
            d["processor"] += [w - e for w, e in zip(s["wall_ns"], eng)]
            d["engine"] += eng
    return out


def alone_table(runs: List[dict], say=print):
    """The board alone: every job's mean and standard deviation, with its parts."""
    alone = alone_parts(runs)
    if not alone:
        return
    say("")
    say("The board alone, its own processor (PicoRV32 with a floating-point unit, 50 MHz) in the computer's place: mean +-")
    say("standard deviation (n - 1) of the job by the processor's clock-cycle counter, from the first word made to the last")
    say("result had; the engine's own clock count; and the rest, the processor's work: the words made and written over the")
    say("on-chip bus, the results read and turned into prices.  No computer and no link are in it.")
    for cond in ("idle", "busy"):
        rows_ = [(k, v[cond]) for k, v in sorted(alone.items(), key=lambda kv: job_order(kv[0])) if cond in v]
        if not rows_:
            continue
        say("")
        say("  the board alone" + (", every core of the computer busy" if cond == "busy" else ""))
        say(f"  {'job':28s} {'runs':>6s}" + "".join(f" {label:>26s}" for _, label in ALONE_PARTS) + f" {'spread':>10s}")
        for key, d in rows_:
            def cell(v):
                return f"{tfmt(sum(v) / len(v))} +- {tfmt(stats(v)['sd'])}" if any(v) else "-"
            say(f"  {JOB_NAMES.get(key[1], key[1]):28s} {len(d['overall']):>6,d}" + "".join(
                f" {cell(d[p]):>26s}" for p, _ in ALONE_PARTS)
                + f" {tfmt(max(d['overall']) - min(d['overall'])):>10s}")


def board_parts(runs: List[dict]) -> Dict[tuple, dict]:
    """Per (build, job) and board condition: the job there and back as the computer timed it (overall), and its
    parts - the computer's own work (building the words before the first byte goes out, reading the reply after
    the last one comes in), the link (from the first byte out to the last byte back, less the engine: the wire
    and the USB bridge), the engine (its own clock count).  {"overall": [ns], ..., "link_name": "USB"}."""
    out: Dict[tuple, dict] = {}
    for r in runs:
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        name = LINK_NAMES.get(r.get("board", {}).get("link", ""), "")
        for s in r["series"]:
            if s["where"] != "board" or s["job"] == "link" or not s.get("xfer_ns"):
                continue
            eng = [c * 1e9 / clk for c in s["cycles"]]
            d = out.setdefault((r["build"], s["job"]), {}).setdefault(
                s["condition"], dict(overall=[], computer=[], link=[], engine=[], link_name=name))
            d["overall"] += list(s["wall_ns"])
            d["computer"] += [w - x for w, x in zip(s["wall_ns"], s["xfer_ns"])]
            d["link"] += [x - e for x, e in zip(s["xfer_ns"], eng)]
            d["engine"] += eng
    return out


def sd_table(runs: List[dict], say=print):
    """The standard deviation of the run times (and their mean) for every job: the board alone (its clock count:
    every run of a job alike), and the computer under each condition, one table per version of its jobs."""
    board, by_impl = {}, {}
    for r in runs:
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            if s["job"] == "link" or s["where"] == "alone":
                continue
            key = (r["build"], s["job"])
            if s["where"] == "board":
                board.setdefault(key, []).extend(c * 1e9 / clk for c in s["cycles"])
            else:
                by_impl.setdefault(s.get("impl", "numpy"), {}).setdefault(key, {})[s["condition"]] = s["wall_ns"]
    names = {"default": "quiet", "tuned": "tuned", "busy": "every core busy", "blas1_busy": "one BLAS thread",
             "tuned_busy": "tuned, busy", "reserved_busy": "core reserved"}
    parts = board_parts(runs)
    if parts:
        say("")
        say("The board's jobs there and back, as the computer timed them, and their parts: mean +- standard")
        say("deviation (n - 1).  The computer's work: the words built before the first byte goes out and the reply")
        say("read after the last one comes in; the link: the rest of the round trip but the engine; the engine: its")
        say("own clock count.  'idle': the computer driving the board did nothing else; 'busy': every core busy.")
        for cond in ("idle", "busy"):
            rows_ = [(k, v[cond]) for k, v in sorted(parts.items(), key=lambda kv: job_order(kv[0])) if cond in v]
            if not rows_:
                continue
            say("")
            say(f"  the board over {rows_[0][1]['link_name'] or 'its link'}, the computer {cond}")
            say(f"  {'job':20s}" + "".join(f" {label:>24s}" for _, label in PARTS))
            for key, d in rows_:
                say(f"  {JOB_NAMES.get(key[1], key[1]):20s}" + "".join(
                    f" {pm(sum(d[p]) / len(d[p]), stats(d[p])['sd']):>24s}" for p, _ in PARTS))
    alone_table(runs, say)
    say("")
    say("Standard deviation of the run times: mean +- standard deviation of all runs (the sample's, n - 1).  The")
    say("board's engine: its clock count, the same in every run of a job, so 0; the computer alone, per condition.")
    for impl in [i for i in ("c", "numpy") if i in by_impl]:
        comp = by_impl[impl]
        conds = [c for c in CONDITIONS if any(c in v for v in comp.values())]
        say("")
        say(f"  the computer's version: {IMPL_NAMES[impl]}")
        say(f"  {'job':20s} {'board, the engine':>20s}" + "".join(f" {names[c]:>21s}" for c in conds))
        for key in sorted(set(board) | set(comp), key=job_order):
            b = board.get(key)
            cell = pm(sum(b) / len(b), stats(b)["sd"]) if b else "-"
            line = f"  {JOB_NAMES.get(key[1], key[1]):20s} {cell:>20s}"
            for c in conds:
                w = comp.get(key, {}).get(c)
                if w:
                    st = stats(w)
                    line += f" {pm(st['mean'], st['sd']):>21s}"
                else:
                    line += f" {'-':>21s}"
            say(line)
        say("  the standard deviation as a share of the mean:")
        for key in sorted(set(board) | set(comp), key=job_order):
            line = f"  {JOB_NAMES.get(key[1], key[1]):20s} {'0 %' if key in board else '-':>20s}"
            for c in conds:
                w = comp.get(key, {}).get(c)
                if w:
                    st = stats(w)
                    line += f" {100.0 * st['sd'] / st['mean']:>19.2f} %"
                else:
                    line += f" {'-':>21s}"
            say(line)


def over_board_table(runs: List[dict], say=print):
    """How often a run on the computer took longer than the board takes every time, per job and condition."""
    board, by_impl = {}, {}
    for r in runs:
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            if s["job"] == "link" or s["where"] == "alone":
                continue
            key = (r["build"], s["job"])
            if s["where"] == "board":
                board[key] = max(board.get(key, 0.0), max(s["cycles"]) * 1e9 / clk)
            else:
                by_impl.setdefault(s.get("impl", "numpy"), {}).setdefault(key, {})[s["condition"]] = s["wall_ns"]
    names = {"default": "quiet", "tuned": "tuned", "busy": "every core busy", "blas1_busy": "one BLAS thread",
             "tuned_busy": "tuned, busy", "reserved_busy": "core reserved"}
    for impl in [i for i in ("c", "numpy") if i in by_impl]:
        comp = by_impl[impl]
        conds = [c for c in CONDITIONS if any(c in v for v in comp.values())]
        keys = [k for k in sorted(comp, key=job_order) if k in board]
        if not keys:
            continue
        say("")
        say(f"How often a run on the computer took longer than the board's fixed time: {IMPL_NAMES[impl]}")
        say(f"  {'job':20s} {'board':>11s}" + "".join(f" {names[c]:>16s}" for c in conds))
        for key in keys:
            t = board[key]
            line = f"  {JOB_NAMES.get(key[1], key[1]):20s} {tfmt(t):>11s}"
            for c in conds:
                w = comp[key].get(c)
                line += f" {100.0 * sum(1 for x in w if x > t) / len(w):>14.1f} %" if w else f" {'-':>16s}"
            say(line)


def pause_table(runs: List[dict], say=print):
    """The pause experiment (--pauses): the filter step in C with different pauses between its runs."""
    for r in runs:
        res = r.get("pauses")
        if not res:
            continue
        say("")
        say(f"The filter step in C and the cores' idle states ({r['date'][:16]}): pinned to CPU {res['cpu']} at "
            f"{res['sched']}, the same job")
        say(f"with a pause between its runs; idle states {', '.join(r['host'].get('idle_states', [])) or '-'}")
        say(f"  {'pause':>8s} {'runs':>8s} {'median':>10s} {'p90':>10s} {'p99':>10s} {'worst':>10s} {'sd':>10s}"
            f" {'over 1.5 x the median':>22s}")
        for s in res["series"]:
            v = sorted(s["wall_ns"])
            st = stats(v)
            over = 100.0 * sum(1 for x in v if x > 1.5 * st["p50"]) / len(v)
            g = s["pause_s"]
            say(f"  {('none' if g == 0 else f'{g * 1e3:g} ms'):>8s} {len(v):8d} {tfmt(st['p50']):>10s} "
                f"{tfmt(st['p90']):>10s} {tfmt(pct(v, 99)):>10s} {tfmt(v[-1]):>10s} {tfmt(st['sd']):>10s} "
                f"{over:>20.1f} %")


COND_NAMES = {"default": "quiet", "tuned": "quiet, pinned to a P-core at real-time priority",
              "busy": "every core busy", "blas1_busy": "every core busy, one BLAS thread",
              "tuned_busy": "every core busy, pinned at real-time priority",
              "reserved_busy": "its physical core reserved, every other core busy"}


def summary_rows(runs: List[dict]) -> List[dict]:
    """One row per job and place: the board (all its runs of the job), the board alone and the computer under each
    condition, in C and in numpy: runs, mean, standard deviation (n - 1), min, median, p99, max, all in seconds."""
    board, comp, labels = {}, {}, {}
    for r in runs:
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            if s["job"] == "link" or s["where"] == "alone":
                continue
            key = (r["build"], s["job"])
            if s["where"] == "board":
                board.setdefault(key, []).extend(c * 1e9 / clk for c in s["cycles"])
                labels[key] = s.get("label", labels.get(key, ""))
            else:
                comp.setdefault(key, {})[(s.get("impl", "numpy"), s["condition"])] = s["wall_ns"]
                labels.setdefault(key, s.get("label", ""))
    parts = board_parts(runs)
    alone = alone_parts(runs)
    rows = []

    def row(key, where, impl, cond, v, part="overall", label=None):
        st = stats(v)
        rows.append(dict(job=JOB_NAMES.get(key[1], key[1]).strip(), build=key[0], label=label or labels.get(key, ""),
                         where=where, implementation=impl, condition=cond, part=part, runs=st["n"],
                         mean_s=st["mean"] / 1e9, sd_s=st["sd"] / 1e9, min_s=st["min"] / 1e9, median_s=st["p50"] / 1e9,
                         p99_s=(pct(sorted(v), 99) / 1e9) if st["n"] >= 100 else None, max_s=st["max"] / 1e9))
    for key in sorted(set(board) | set(comp) | set(alone), key=job_order):
        for cond in ("idle", "busy"):
            d = parts.get(key, {}).get(cond)
            if d:
                for p, _ in PARTS:
                    row(key, "board", f"FPGA engine over {d['link_name']}", cond, d[p], p)
        if key in board:
            row(key, "board", "FPGA engine", "any", board[key], "engine, every run")
        for cond in ("idle", "busy"):
            d = alone.get(key, {}).get(cond)
            if d:
                for p, _ in ALONE_PARTS:
                    if any(d[p]):
                        row(key, "board alone", "the board's processor and engine", cond, d[p], p, d["label"])
        for impl in ("c", "numpy"):
            for c in CONDITIONS:
                v = comp.get(key, {}).get((impl, c))
                if v:
                    row(key, "computer", "C" if impl == "c" else "numpy", c, v)
    return rows


def write_csv(runs: List[dict], path: str):
    import csv
    rows = summary_rows(runs)
    cols = ["job", "build", "where", "implementation", "condition", "part", "runs", "mean_s", "sd_s", "min_s",
            "median_s", "p99_s", "max_s"]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow(["" if r[c] is None else (f"{r[c]:.9g}" if isinstance(r[c], float) else r[c]) for c in cols])


def write_markdown(runs: List[dict], path: str):
    """docs/timing.md: mean and standard deviation of the run times, the board against the computer, as tables: the
    board's jobs there and back over its link with their parts (the computer's work, the link, the engine), and the
    computer alone."""
    rows = summary_rows(runs)
    jobs = list(dict.fromkeys(r["job"] for r in rows if r["where"] != "board alone"))
    link = next((r["implementation"].split(" over ")[-1] for r in rows
                 if r["where"] == "board" and " over " in r["implementation"]), "its link")
    days = sorted({r_["date"][:10] for r_ in runs if r_.get("board", {}).get("link")})

    def num(x, digits=4):
        if x is None:
            return "-"
        if x == 0:
            return "0"
        u, f = ("µs", 1e6) if x < 1e-3 else (("ms", 1e3) if x < 1.0 else ("s", 1.0))
        return f"{x * f:.{digits}g} {u}"

    def pmc(r, digits=4):
        return f"{num(r['mean_s'], digits)} ± {num(r['sd_s'], 3)}" if r else "-"

    def get(job, where, impl=None, cond=None, part="overall"):
        for r in rows:
            if r["job"] == job and r["where"] == where and (impl is None or r["implementation"] == impl) and \
                    (cond is None or r["condition"] == cond) and r["part"] == part:
                return r
        return None

    def board(job, cond, part):
        return next((r for r in rows if r["job"] == job and r["where"] == "board" and r["condition"] == cond
                     and r["part"] == part), None)

    def alone(job, cond, part):
        return next((r for r in rows if r["job"] == job and r["where"] == "board alone" and r["condition"] == cond
                     and r["part"] == part), None)

    L = ["# Timing: the board against the computer", "",
         f"Each engine's job run again and again with the same inputs. **The board** ({', '.join(days)}): the job there "
         f"and back over {link} as the computer timed it, from the first word built to the last word of the reply "
         "read, and its parts: **the computer's work** (building the words before the first byte goes out, reading "
         "the reply after the last one comes in), **the link** (the rest of the round trip but the engine: the bytes "
         "on the wire, at 1 Mbaud or the LSV build's 2 Mbaud, and the USB bridge) and **the engine** (its own count "
         "of its clock cycles from start to end, at 50 MHz). **The computer**: the same job alone, in C on one core of an Intel Core i9-14900K "
         "(P-cores held at 4.5 GHz), timed on the computer (`tools/cjobs.c`, checked against the float64 models to "
         "1e-15), on 22 November with no other programs open. Mean ± standard deviation over all runs. The full "
         "report: [jitter_report.txt](jitter_report.txt); the samples: [jitter_runs/](../jitter_runs/); every number "
         "here: `python3 tools/jitter.py --report jitter_runs --markdown docs/timing.md --csv docs/timing.csv` "
         "([timing.csv](timing.csv) has them all in seconds).", "",
         f"## The board over {link} against the computer, unloaded", "",
         "| job | board, there and back | the computer's work | the link | the engine | computer alone (C), unloaded |",
         "|---|---|---|---|---|---|"]
    for job in jobs:
        cells = [pmc(board(job, "idle", p), 5 if p == "engine" else 4) for p, _ in PARTS]
        cells.append(pmc(get(job, "computer", "C", "default")))
        L.append(f"| {job} | " + " | ".join(cells) + " |")
    L += ["", "The engine's standard deviation is zero: every run of a job took the same number of clock cycles, "
          "with other parameters and with the computer busy. What varies on the board's side is the link and the "
          "computer's own work around it.", "",
          "## With every core of the computer busy", "",
          "| job | board, there and back | the computer's work | the link | the engine | computer alone (C), every core "
          "busy | computer alone (C), its core reserved |",
          "|---|---|---|---|---|---|---|"]
    for job in jobs:
        cells = [pmc(board(job, "busy", p), 5 if p == "engine" else 4) for p, _ in PARTS]
        cells += [pmc(get(job, "computer", "C", "busy")), pmc(get(job, "computer", "C", "reserved_busy"))]
        L.append(f"| {job} | " + " | ".join(cells) + " |")
    L.append("")
    alone_jobs = list(dict.fromkeys(r["job"] for r in rows if r["where"] == "board alone"))
    if alone_jobs:
        days_ = sorted({r_["date"][:10] for r_ in runs if r_.get("alone")})
        L += ["## The board alone", "",
              f"The same jobs with neither the computer nor the link in them ({', '.join(days_)}; "
              "`tools/jitter_alone.py`, `sw/timing.c`): the board's own processor (a 50 MHz RISC-V with a floating-point "
              "unit, [all_on_board.md](all_on_board.md)) makes the job's words, drives the engine on the on-chip register "
              "bus, reads the results and turns them into prices. **The board alone**: its processor's clock-cycle "
              "counter, from the first word made to the last result had; **the engine**: its own count, as above; **its "
              "processor's work**: the rest. The computer only loads and starts the program and reads the samples out "
              "once every run is done.", "",
              "| job | board alone | its processor's work | the engine | computer and board, there and back | computer "
              "alone (C), unloaded |", "|---|---|---|---|---|---|"]
        for job in alone_jobs:
            cells = [pmc(alone(job, "idle", p), 5 if p == "engine" else 4) for p, _ in ALONE_PARTS]
            cells += [pmc(board(job, "idle", "overall")), pmc(get(job, "computer", "C", "default"))]
            L.append(f"| {job} | " + " | ".join(cells) + " |")
        if any(r["where"] == "board alone" and r["condition"] == "busy" for r in rows):
            L += ["", "With every core of the computer busy:", "",
                  "| job | board alone, the computer idle | every core of the computer busy | computer and board, every core "
                  "busy | computer alone (C), every core busy |", "|---|---|---|---|---|"]
            for job in alone_jobs:
                cells = [pmc(alone(job, c, "overall")) for c in ("idle", "busy")]
                cells += [pmc(board(job, "busy", "overall")), pmc(get(job, "computer", "C", "busy"))]
                L.append(f"| {job} | " + " | ".join(cells) + " |")
        fit, whole = alone("of it the kernel's fit", "idle", "overall"), alone("rough Bergomi solve", "idle", "overall")
        L += ["", "What differs from the jobs above:", "",
              "- **filter observation**: the filter of the Heston processor build, 4 x 1024 particles (the Bates processor "
              "build has no filter; the other columns are its 2 x 1024, the engine's time the same: its lanes run side by "
              "side).",
              "- **rough Bergomi solve**: the processor fits the kernel's exponentials for every solve"
              + (f" ({100.0 * fit['mean_s'] / whole['mean_s']:.0f} % of its time)" if fit and whole else "")
              + ", on fewer samples than the computer (`sw/lib/rb.c`), and inverts the quotes' implied vols. The computer "
              "alone's column is the simulation only, without the fit and the vols, which the two others have.",
              "- **LSV marches**: the processor makes and writes every word of the march each time (over the link they "
              "were on the board already: only the start went out), from the smiles' raw SVI: its surface has no "
              "correction, so the engine has no correction pieces to walk (2,250 and 3,942 clocks fewer). Its engine is the "
              "forward-only one (`lsv/quartus/lsv_soc_c5g`), whose forward marches take the full one's clocks.", ""]
    names = dict(PARTS)
    anames = dict(ALONE_PARTS)
    for impl, title in (("C", "Every condition: the computer in C"),
                        ("numpy", "Every condition: the computer in Python and numpy (the float64 models; measured "
                                  "earlier the same day, with other programs open)")):
        if not any(r["implementation"] == impl for r in rows):
            continue
        L += [f"## {title}", "",
              "| job | where | runs | mean | standard deviation | sd / mean | median | 99th percentile | slowest run |",
              "|---|---|---|---|---|---|---|---|---|"]
        for job in jobs:
            sel = [r for r in rows if r["job"] == job and r["where"] == "board" and r["part"] != "engine, every run"
                   and (r["condition"] == "idle" or r["part"] == "overall")]
            sel += [r for r in rows if r["job"] == job and r["where"] == "board alone"
                    and (r["condition"] == "idle" or r["part"] == "overall")]
            sel += [r for r in rows if r["job"] == job and r["where"] == "computer" and r["implementation"] == impl]
            for k, r in enumerate(sel):
                if r["where"] == "board":
                    where = (f"board over {link}, " + ("the computer idle" if r["condition"] == "idle" else
                                                        "every core of the computer busy") + f": {names[r['part']]}")
                elif r["where"] == "board alone":
                    where = "board alone" + ("" if r["condition"] == "idle" else
                                             ", every core of the computer busy") + f": {anames[r['part']]}"
                else:
                    where = f"computer, {COND_NAMES[r['condition']]}"
                d = 5 if r["part"] == "engine" else 4
                L.append(f"| {job if k == 0 else ''} | {where} | {r['runs']:,} | {num(r['mean_s'], d)} | "
                         f"{num(r['sd_s'], 3)} | {100.0 * r['sd_s'] / r['mean_s']:.2f} % | {num(r['median_s'], d)} | "
                         f"{num(r['p99_s'], d)} | {num(r['max_s'], d)} |")
        L.append("")
    L += ["## The jobs and the conditions", ""]
    for job in jobs:
        lab = next((r["label"] for r in rows if r["job"] == job and r["where"] == "board"), "")
        L.append(f"- **{job}**: {lab}")
    L += ["", "- **unloaded / quiet**: as the tools run, on any core at normal priority; nothing else open for the C "
          "runs, a Java program and a web browser for the numpy runs",
          "- **pinned at real-time priority**: on one P-core thread (CPU 14), SCHED_FIFO 49",
          "- **every core busy**: one more process per CPU (30), each streaming through 16 MB and computing in turn",
          "- **its physical core reserved**: pinned at real-time priority, both threads of its core left free of the "
          "load, every other core busy", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))


def report(runs: List[dict], say=print, network: bool = False):
    """summary(), then every series of every job; network: the board's jobs there and back through the link and
    the link alone as well (the computer's clock around the transfer: the link, the network and the computer's own
    work are in those)."""
    runs = sorted(runs, key=lambda r: bool(r.get("alone")))        # the board alone after the others
    runs_ = [r for r in runs if r.get("build") != "pauses"]
    summary(runs_, say)
    sd_table(runs_, say)
    over_board_table(runs_, say)
    pause_table(runs, say)
    runs = runs_
    types = {}
    for r in runs:
        types.update({int(k): v for k, v in r.get("core_types", {}).items()})
    by_job: Dict[tuple, list] = {}
    labels = {}
    for r in runs:
        link = {"wifi": "Wi-Fi", "usb": "USB"}.get(r.get("board", {}).get("link", ""), "")
        clk = r.get("board", {}).get("clk_hz", 50_000_000)
        for s in r["series"]:
            key = (r["build"], s["job"])
            if s["job"] == "link" and not network:
                continue
            labels.setdefault(key, s.get("label", s["job"]))
            if s["where"] == "board" and s["job"] != "link":
                eng = dict(s, clock_series=True, wall_ns=[c * 1e9 / clk for c in s["cycles"]])
                by_job.setdefault(key, []).append((series_name(eng, link, types), eng, r))
                if s["condition"] == "varied" or not network:
                    continue
            by_job.setdefault(key, []).append((series_name(s, link, types), s, r))
    for key in sorted(by_job, key=lambda k: (job_order(k), k[1] == "link")):
        rows = by_job[key]
        p50s = [stats(s["wall_ns"])["p50"] for _, s, _ in rows]
        unit, uname = (1e3, "us") if min(p50s) < 2e6 else (1e6, "ms")
        say("")
        say(f"{key[0]} / {key[1]}: {labels[key]}   (times in {uname})")
        say(f"  {'':44s} {'n':>6s} {'min':>8s} {'p50':>8s} {'p90':>8s} {'p99':>8s} {'p99.9':>8s} {'max':>8s}"
            f" {'p99/p50':>8s} {'max/p50':>8s} {'>1.5x':>6s}")
        for name, s, r in rows:
            st = stats(s["wall_ns"])
            p99 = st["p99"]
            say(f"  {name[:44]:44s} {st['n']:6d} {fmt(st['min'], unit):>8s} {fmt(st['p50'], unit):>8s} "
                f"{fmt(st['p90'], unit):>8s} {fmt(p99, unit):>8s} {fmt(st['p999'], unit):>8s} "
                f"{fmt(st['max'], unit):>8s} {(p99 / st['p50'] if p99 else float('nan')):8.3f} "
                f"{st['max'] / st['p50']:8.3f} {st['over']:6d}")
            extra = []
            if s.get("clock_series"):
                cs = sorted(set(s["cycles"]))
                extra.append(f"{cs[0]:,} clocks every run" if len(cs) == 1 else
                             f"{len(cs)} different counts, {cs[0]:,} to {cs[-1]:,} clocks (spread {cs[-1] - cs[0]})")
            if s.get("digests") and s["condition"] != "varied":
                nd = len(s["digests"])
                extra.append("the same results every run" if nd == 1 else f"{nd} different results")
            if s["where"] == "board" and not s.get("clock_series") and s.get("xfer_ns"):
                clk = r.get("board", {}).get("clk_hz", 50_000_000)
                eng = [c * 1e9 / clk for c in s["cycles"]]
                link_ = sorted(x - e for x, e in zip(s["xfer_ns"], eng))
                own = sorted(w - x for w, x in zip(s["wall_ns"], s["xfer_ns"]))
                extra.append(f"of it the link: median {fmt(pct(link_, 50), unit)}, p99 "
                             f"{fmt(pct(link_, 99), unit)}, longest {fmt(link_[-1], unit)}; the computer's own "
                             f"work: median {fmt(pct(own, 50), unit)}, p99 {fmt(pct(own, 99), unit)}, "
                             f"longest {fmt(own[-1], unit)}; {pct(sorted(s['tx']), 50):,.0f} bytes out, "
                             f"{pct(sorted(s['rx']), 50):,.0f} back")
            if s["where"] == "computer":
                n = len(s["cpu0"])
                ty = [types.get(c, "?") for c in s["cpu0"]]
                if types and s.get("cpu") is None:
                    extra.append(f"{ty.count('E') * 100 // n} % of runs on E-cores")
                mig = sum(1 for a, b in zip(s["cpu0"], s["cpu1"]) if a != b)
                if mig:
                    extra.append(f"{mig} runs moved to another CPU")
                inv = sum(s["nivcsw"])
                if inv:
                    extra.append(f"{inv} preemptions in {sum(1 for x in s['nivcsw'] if x)} runs")
                off = [max(w - c, 0) for w, c in zip(s["wall_ns"], s["cpu_ns"])]
                extra.append(f"off the CPU: median {fmt(pct(sorted(off), 50), unit)}, longest {fmt(max(off), unit)}")
            if extra:
                say(f"  {'':44s} " + "; ".join(extra))


def plot(runs: List[dict], path: str, network: bool = False, impl: Optional[str] = None):
    """The tails of every job: the board alone and the computer's runs under each condition; impl: the computer's
    version drawn (default: C where there are C runs, numpy otherwise)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    keys = []
    for r in runs:
        for s in r["series"]:
            k = (r["build"], s["job"])
            if s["job"] != "link" and s["where"] != "alone" and k not in keys:
                keys.append(k)
    keys.sort(key=job_order)
    if impl is None:
        impl = "c" if any(s.get("impl") == "c" for r in runs for s in r["series"]) else "numpy"
    from matplotlib.ticker import FixedLocator, FuncFormatter, NullLocator
    cols = 2
    fig, axes = plt.subplots(-(-len(keys) // cols), cols, figsize=(13, 4.4 * -(-len(keys) // cols)), squeeze=False)
    quiet = {}                                          # per job: the quiet computer's median, the yardstick
    for r in runs:
        for s in r["series"]:
            if s["where"] == "computer" and s.get("impl", "numpy") == impl and s["condition"] in ("default", "tuned"):
                k = (r["build"], s["job"])
                if s["condition"] == "default" or k not in quiet:
                    quiet[k] = pct(sorted(s["wall_ns"]), 50)
    for ax, k in zip(axes.ravel(), keys):
        top = 1.0
        for r in runs:
            if r["build"] != k[0]:
                continue
            link = {"wifi": "Wi-Fi", "usb": "USB"}.get(r.get("board", {}).get("link", ""), "")
            clk = r.get("board", {}).get("clk_hz", 50_000_000)
            for s in r["series"]:
                if s["job"] != k[1] or s["condition"] == "varied" or s["where"] == "alone":
                    continue
                if s["where"] == "computer" and s.get("impl", "numpy") != impl:
                    continue
                curves = []
                if s["where"] == "board":
                    if s["condition"] == "idle":
                        curves.append(("board, the engine (its clocks)", [c * 1e9 / clk for c in s["cycles"]],
                                       "k", "-", 2.2))
                    if network:
                        curves.append((f"board, there and back ({link})"
                                       + (", computer busy" if s["condition"] == "busy" else ""), s["wall_ns"],
                                       "tab:blue" if link != "USB" else "tab:purple",
                                       "-" if s["condition"] == "idle" else "--", 1.4))
                else:
                    style = {"default": ("tab:orange", "-"), "tuned": ("tab:green", "-"),
                             "busy": ("tab:red", "-"), "blas1_busy": ("tab:red", ":"),
                             "tuned_busy": ("tab:green", "--"), "reserved_busy": ("tab:olive", "-.")}[s["condition"]]
                    names = {"default": "quiet", "tuned": "quiet, tuned", "busy": "every core busy",
                             "blas1_busy": "every core busy, one BLAS thread", "tuned_busy": "tuned, every core busy",
                             "reserved_busy": "tuned, its core reserved, others busy"}
                    curves.append((f"computer ({'C' if impl == 'c' else 'numpy'}), {names[s['condition']]}",
                                   s["wall_ns"]) + style + (1.4,))
                for name, v, color, ls, lw in curves:
                    v = sorted(v)
                    n = len(v)
                    med = pct(v, 50)
                    ref = quiet.get(k, med) if name.startswith("computer") else med
                    rel = [x / ref for x in v]
                    top = max(top, rel[-1])
                    lab = f"{name}: median {med / 1e6:.4g} ms" if med >= 1e6 else f"{name}: median {med / 1e3:.4g} us"
                    ax.step(rel + [rel[-1]], [1.0 - i / n for i in range(n)] + [0.5 / n], where="post", color=color,
                            ls=ls, lw=lw, label=lab)
        ax.set_xscale("log")
        ax.set_yscale("log")
        hi = max(1.3, top * 1.15)
        ax.set_xlim(0.85, hi)
        steps = (0.9, 1, 1.1, 1.25, 1.5, 2, 3) if hi < 4 else (1, 1.5, 2, 3, 5, 10, 20, 50, 100)
        ticks = [t for t in steps if 0.85 <= t <= hi]
        ax.xaxis.set_major_locator(FixedLocator(ticks))
        ax.xaxis.set_minor_locator(NullLocator())
        ax.xaxis.set_major_formatter(FuncFormatter(lambda t, _: f"{t:g}x"))
        ax.set_xlabel("time of one run / the quiet computer's median (the board: / its own time)")
        ax.set_ylabel("share of runs at least this slow")
        ax.set_title(f"{JOB_NAMES.get(k[1], k[1])} ({k[0]} build)", fontsize=10)
        ax.grid(True, which="both", alpha=0.25)
        ax.legend(fontsize=6.5, loc="lower left", framealpha=0.85)
    for ax in axes.ravel()[len(keys):]:
        ax.axis("off")
    fig.tight_layout()
    fig.savefig(path, dpi=110)


# ----------------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="auto", help="the board: auto (USB), /dev/ttyUSB0, tcp:HOST; sim or none: no "
                                                   "board (then --build names the jobs)")
    ap.add_argument("--build", choices=BUILDS + ("all",),
                    help="whose jobs to run on the computer when there is no board; all: the Bates, rough Bergomi "
                         "and LSV builds' jobs, each build in a process of its own")
    ap.add_argument("--jobs", help="a comma-separated subset of the build's jobs")
    ap.add_argument("--conditions", help="the computer's conditions to run (default: all; for C all but blas1_busy)")
    ap.add_argument("--impl", choices=("c", "numpy"), default="c",
                    help="the computer's version of the jobs: c (tools/cjobs.c, default) or numpy (their float64 models)")
    ap.add_argument("--cpu-seconds", type=float, default=20.0,
                    help="C: seconds of timed runs per job and condition (default %(default)s)")
    ap.add_argument("--no-board", action="store_true", help="the computer's side only")
    ap.add_argument("--no-cpu", action="store_true", help="the board's side only")
    ap.add_argument("--scale", type=float, default=1.0, help="more (or fewer) runs of everything")
    ap.add_argument("--cpu-scale", type=float, default=1.0, help="and of the computer's runs on top of that")
    ap.add_argument("--cpu", type=int, help="the tuned runs' CPU (default: the first thread of the last P-core)")
    ap.add_argument("--out", default="jitter_runs", help="directory for the samples (default %(default)s)")
    ap.add_argument("--note", help="what else the computer was doing (kept with the run)")
    ap.add_argument("--pauses", action="store_true",
                    help="instead: the filter step in C with 0, 0.1, 1 and 10 ms between runs (--cpu-seconds each), "
                         "pinned at real-time priority: what the cores' idle states do to a short job")
    ap.add_argument("--report", metavar="DIR", help="print the runs saved in DIR (or one file) instead")
    ap.add_argument("--plot", metavar="PNG", help="with --report: the runs' tail distributions as a picture")
    ap.add_argument("--markdown", metavar="MD", help="with --report: the means and standard deviations as Markdown tables")
    ap.add_argument("--csv", metavar="CSV", help="with --report: the same numbers, in seconds, as a CSV file")
    ap.add_argument("--network", action="store_true", help="with --report: the board's jobs there and back through "
                                                           "the link and the network as well")
    ap.add_argument("--worker", choices=("cpu", "hog", "pauses"), help=argparse.SUPPRESS)
    ap.add_argument("--job", help=argparse.SUPPRESS)
    ap.add_argument("--condition", help=argparse.SUPPRESS)
    ap.add_argument("--n", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--seconds", type=float, help=argparse.SUPPRESS)
    ap.add_argument("--budget", type=float, default=20.0, help=argparse.SUPPRESS)
    a = ap.parse_args()

    if a.worker == "hog":
        return hog(a.cpu, a.seconds)
    if a.worker == "cpu":
        return cpu_worker(a.build, a.job, a.condition, a.n, a.cpu, a.out, a.impl, a.budget)
    if a.worker == "pauses":
        return pause_worker(a.cpu, a.out, a.budget)
    if a.pauses:
        cpu = a.cpu if a.cpu is not None else tuned_cpu()
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            subprocess.run([sys.executable] + (["-s"] if sys.flags.no_user_site else []) + [
                os.path.abspath(__file__), "--worker", "pauses", "--cpu", str(cpu), "--budget", str(a.cpu_seconds),
                "--out", tmp], check=True)
            with open(tmp) as f:
                res = json.load(f)
        finally:
            os.unlink(tmp)
        run = dict(build="pauses", date=time.strftime("%Y-%m-%dT%H:%M:%S%z"), host=host_state(), note=a.note,
                   core_types={str(k): v for k, v in core_types().items()}, series=[], pauses=res)
        os.makedirs(a.out, exist_ok=True)
        path = os.path.join(a.out, f"pauses_c_{time.strftime('%Y%m%d-%H%M%S')}.json")
        with open(path, "w") as f:
            json.dump(run, f)
        pause_table([run])
        print(f"\nsamples: {path}")
        return
    if a.report:
        files = sorted(glob.glob(os.path.join(a.report, "*.json"))) if os.path.isdir(a.report) else [a.report]
        runs = [json.load(open(f)) for f in files]
        if not runs:
            sys.exit(f"no runs in {a.report}")
        report(runs, network=a.network)
        if a.markdown:
            write_markdown([r for r in runs if r.get("build") != "pauses"], a.markdown)
            print(f"\nthe tables: {a.markdown}")
        if a.csv:
            write_csv([r for r in runs if r.get("build") != "pauses"], a.csv)
            print(f"the numbers: {a.csv}")
        if a.plot:
            plot(runs, a.plot, network=a.network)
            print(f"\nthe tails: {a.plot}")
        return

    if a.build == "all":
        if not (a.no_board or a.port in ("sim", "none")):
            sys.exit("--build all is for the computer's side only (--no-board): the board runs one build at a time")
        for b in ("bates", "rbergomi", "lsv"):
            cmd = [sys.executable] + (["-s"] if sys.flags.no_user_site else []) + [
                os.path.abspath(__file__), "--no-board", "--build", b, "--impl", a.impl, "--cpu-seconds",
                str(a.cpu_seconds), "--scale", str(a.scale), "--cpu-scale", str(a.cpu_scale), "--out", a.out]
            for opt, val in (("--conditions", a.conditions), ("--cpu", a.cpu), ("--jobs", a.jobs)):
                if val is not None:
                    cmd += [opt, str(val)]
            subprocess.run(cmd, check=True)
        print(f"\nevery build done: python3 tools/jitter.py --report {a.out} --plot docs/jitter.png")
        return
    build, port = a.build, None
    if not a.no_board and a.port not in ("sim", "none"):
        found = identify(a.port)
        if found is None:
            if a.port != "auto":
                sys.exit(f"nothing on {a.port} answers as one of this repository's builds")
            print("no board found on USB: the computer's side only")
        else:
            if a.build and a.build != found[0]:
                sys.exit(f"the board runs the {found[0]} build, not {a.build}")
            build, port = found
    if build is None:
        sys.exit("no board: name the jobs with --build " + "|".join(BUILDS))
    names = [j.name for j in jobs_of(build)]
    if a.jobs:
        names = [n for n in a.jobs.split(",") if n in names]
    if a.conditions:
        conditions = [c for c in a.conditions.split(",") if c in CONDITIONS]
    else:
        conditions = [c for c in CONDITIONS if not (a.impl == "c" and c == "blas1_busy")]
    cpu = a.cpu if a.cpu is not None else tuned_cpu()
    run = dict(build=build, date=time.strftime("%Y-%m-%dT%H:%M:%S%z"), host=host_state(), note=a.note,
               core_types={str(k): v for k, v in core_types().items()}, series=[])
    say = lambda m: print(m, flush=True)                # noqa: E731
    if port is not None:
        series, meta = board_phase(build, port, a.scale, names, say)
        run["series"] += series
        run["board"] = meta
    if not a.no_cpu:
        jobs = [j for j in jobs_of(build) if j.name in names]
        say(f"computer: {run['host']['cpu']}, {run['host']['cpus']} CPUs; tuned runs on CPU {cpu} "
            f"({core_types().get(cpu, '?')}-core); load average {run['host']['loadavg'][0]:.2f}")
        if a.impl == "c":
            use_build(build)
            import cjobs
            cjobs.build()
            run["checks"] = {}
            say(f"the C jobs (tools/cjobs.c, cc {' '.join(cjobs.CFLAGS)}) against their float64 models:")
            for j in jobs:
                line = cjobs.check(build, j.name)
                run["checks"][j.name] = line
                say(f"  {j.name}: {line}")
        for j in jobs:
            n = 200_000 if a.impl == "c" else max(10, int(j.n_cpu * a.scale * a.cpu_scale))
            budget = a.cpu_seconds * a.scale * a.cpu_scale
            for c in conditions:
                t0 = time.time()
                if c.endswith("busy"):
                    spare = siblings(cpu) if c == "reserved_busy" else ()
                    with Busy(3600.0, spare):
                        s = run_cpu(build, j, c, n, cpu, a.impl, budget)
                else:
                    s = run_cpu(build, j, c, n, cpu, a.impl, budget)
                run["series"].append(s)
                m = len(s["wall_ns"])
                say(f"  {j.name}, {c}: {m} runs, median {sorted(s['wall_ns'])[m // 2] / 1e6:.4f} ms "
                    f"({time.time() - t0:.0f} s)")
    os.makedirs(a.out, exist_ok=True)
    link = run.get("board", {}).get("link", "cpu")
    tag = link if link != "cpu" else ("c" if a.impl == "c" else "cpu")
    path = os.path.join(a.out, f"{build}_{tag}_{time.strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w") as f:
        json.dump(run, f)
    report([run])
    print(f"\nsamples: {path}")


if __name__ == "__main__":
    main()
