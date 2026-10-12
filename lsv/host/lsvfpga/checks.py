"""Checks of the products the engine prices (lsvfpga/products.py), for a service that prices them unattended.

    probs = sanity(res, prev, held)                   # every cycle: cheap, from the result itself
    job = deep_check_job(surf, sv, opt, steps, res)   # now and then, in another process (minutes): the same option
    probs = deep_check(job)                           # from the float64 model and a Monte Carlo of the model

Each problem is (level, message), level "alert" or "warn".

sanity(), per option:
  - prices inside their static bounds before anything clips them: 0 <= knock-out <= vanilla, the no-touch in
    [0, 1] (beyond CLIP_TOL);
  - the control variate's correction no larger than the march's monitoring error can be (CV_MAX_NT, CV_MAX_KO;
    validated corrections are a third of these at 400 steps): a larger one means the control variate is off;
  - against the last check: a jump of the no-touch or of a knock-out (JUMP_NT, JUMP_KO) while the stochastic part
    was held and the spot moved less than JUMP_SPOT is not the market's.
deep_check(), for one option:
  - the engine's marches against float64's marches of the same plan (products.float_second, the twin of every
    corner): they agree to ENGINE_TOL unless a word was lost on the link or the device misbehaves;
  - the engine's knock-outs and no-touch against a Monte Carlo of the model with the march's leverage
    (lsv/model/mc_lsv.py, the Brownian bridge or the fixings): within MC_TOL_KO, MC_TOL_NT (about three times the
    differences lsv/docs/products_validation.txt reports at 400 steps).
"""
from __future__ import annotations

import math
from typing import List, Optional, Tuple

import numpy as np

from . import _MODEL  # noqa: F401  (model path)
from . import products as prd

import lsv_float as lf  # noqa: E402
import mc_lsv as mc  # noqa: E402
import products as pm  # noqa: E402

CLIP_TOL = 1e-4
CV_MAX_NT, CV_MAX_KO = 0.04, 0.004
JUMP_NT, JUMP_KO, JUMP_SPOT = 0.03, 0.15, 0.005    # no-touch: absolute; knock-out: relative; spot: relative
ENGINE_TOL = 2e-5
MC_TOL_KO, MC_TOL_NT = 0.0010, 0.012
MC_PATHS, MC_STEPS_PER_DAY = 200000, 48

Problem = Tuple[str, str]


def summary(name: str, res: "prd.BarrierResult") -> dict:
    """What a service keeps of a priced option."""
    return dict(name=name, T_days=round(res.option.T * 365.0, 4), lo=res.option.lo, hi=res.option.hi,
                strikes=list(res.option.strikes), calls=[bool(c) for c in res.option.calls],
                monitor=res.option.monitor, spot=res.S0, forward=res.F, vanilla=[float(v) for v in res.vanilla],
                ko=[float(v) for v in res.ko], ki=[float(v) for v in res.ki], no_touch=float(res.survival),
                raw_ko=[float(v) for v in res.raw_ko], raw_no_touch=float(res.raw_survival),
                cv_ko=None if res.cv_ko is None else [float(v) for v in res.cv_ko],
                cv_march_ko=None if res.cv_march_ko is None else [float(v) for v in res.cv_march_ko],
                cv_exact_no_touch=res.cv_exact_survival, cv_march_no_touch=res.cv_march_survival,
                marches=len(res.runs), seconds=round(sum(r.seconds for r in res.runs), 3))


def _unclipped(s: dict):
    """The knock-outs and the no-touch before price_barrier clips them."""
    ko = np.array(s["raw_ko"])
    nt = s["raw_no_touch"]
    if s["cv_ko"] is not None:
        ko = ko + (np.array(s["cv_ko"]) - np.array(s["cv_march_ko"]))
        nt = nt + (s["cv_exact_no_touch"] - s["cv_march_no_touch"])
    return ko, nt


def sanity(s: dict, prev: Optional[dict] = None, held: bool = True) -> List[Problem]:
    """Problems of one priced option (summary()), against the last check of the same option (prev)."""
    out: List[Problem] = []
    ko, nt = _unclipped(s)
    van = np.array(s["vanilla"])
    if (ko < -CLIP_TOL).any() or (ko > van + CLIP_TOL).any():
        out.append(("alert", f"{s['name']}: a knock-out outside [0, vanilla] before clipping: "
                             + ", ".join(f"{a:.5f} (vanilla {b:.5f})" for a, b in zip(ko, van))))
    if not -CLIP_TOL <= nt <= 1.0 + CLIP_TOL:
        out.append(("alert", f"{s['name']}: the no-touch {nt:.4f} outside [0, 1] before clipping"))
    if s["cv_ko"] is not None:
        dnt = abs(s["no_touch"] - s["raw_no_touch"])
        dko = float(np.max(np.abs(np.array(s["ko"]) - np.array(s["raw_ko"]))))
        if dnt > CV_MAX_NT or dko > CV_MAX_KO:
            out.append(("warn", f"{s['name']}: the control variate moves the no-touch by {dnt:.4f} and a knock-out by "
                                f"{dko:.5f} (at most {CV_MAX_NT:g}, {CV_MAX_KO:g} expected)"))
    if prev is not None and held:
        ds = abs(s["spot"] / prev["spot"] - 1.0)
        jnt = abs(s["no_touch"] - prev["no_touch"])
        jko = max((abs(a - b) / max(b, 1e-4) for a, b in zip(s["ko"], prev["ko"])), default=0.0)
        if ds < JUMP_SPOT and (jnt > JUMP_NT or jko > JUMP_KO):
            out.append(("warn", f"{s['name']}: moved since the last check (no-touch {prev['no_touch']:.4f} -> "
                                f"{s['no_touch']:.4f}, knock-outs by up to {100 * jko:.1f} %) with the spot {100 * ds:.2f} % "
                                "away and the stochastic part held"))
    return out


def float_twin(surf, sv: lf.SvParams, opt: "prd.BarrierOption", steps: int):
    """price_barrier's procedure with float64's marches (products.march_pair) for the engine's; and the
    leverage of its vanilla march (for the Monte Carlo).  Returns (plan, march, raw ko, raw no-touch, cv march ko,
    cv march no-touch)."""
    pl = prd.barrier_plan(surf, sv, opt, steps)
    g, sched, kap = pl["g"], pl["sched"], pl["kap"]
    sub = pl["surf"]
    sl = sub.slices(g.x)
    run = lf.march(g, sv, sched, sl, keep_lam=True)

    def corners(p, slices):
        ko, surv = np.zeros(len(kap)), 0.0
        for wt, rr in prd._corners(pl["rows"]):
            pair = pm.march_pair(g, p, sched, slices, prd.float_second(pl, rr, p.v0))
            C, P = lf.node_prices(g, pair.snaps2[-1])
            ko += wt * lf.quote_prices(g, C, P, np.log(kap), opt.calls)
            surv += wt * float(pair.snaps2[-1].sum())
        return ko, surv
    raw, sraw = corners(sv, sl)
    bm, sbm = corners(pl["pbs"], None)
    return pl, run, raw, sraw, bm, sbm


def deep_check_job(surf, sv: lf.SvParams, opt: "prd.BarrierOption", steps: int, s: dict, seed: int = 7) -> dict:
    """The deep check of one priced option (its summary s); runs for minutes: call it in another process."""
    pl, run, raw, sraw, bm, sbm = float_twin(surf, sv, opt, steps)
    eng = max(float(np.max(np.abs(raw - np.array(s["raw_ko"])))), abs(sraw - s["raw_no_touch"]))
    if s["cv_march_ko"] is not None:
        eng = max(eng, float(np.max(np.abs(bm - np.array(s["cv_march_ko"])))), abs(sbm - s["cv_march_no_touch"]))
    lev = mc.MarchLeverage(pl["g"], run)
    T = float(pl["ends"][-1])
    looks = None
    if opt.monitor == "daily":                   # the option's own fixings: every day from the first, and T
        t1 = prd.first_fixing(surf) if opt.first_look is None else float(opt.first_look)
        looks = [t for t in np.arange(t1, T - 1e-9, prd.DAY)] + [T]
    m = mc.simulate(sv, lev, T, pl["kap"], opt.calls, lo=pl["lv"].get("lo"), hi=pl["lv"].get("hi"),
                    carry=pl["drift"], steps_per_day=MC_STEPS_PER_DAY, paths=MC_PATHS, seed=seed, looks=looks)
    return dict(name=s["name"], engine_vs_float=eng, mc_ko=[float(v) for v in m.ko], mc_ko_se=[float(v) for v in m.ko_se],
                mc_no_touch=m.survival, mc_no_touch_se=m.survival_se, ko=s["ko"], no_touch=s["no_touch"],
                paths=m.paths)


def deep_check(r: dict) -> List[Problem]:
    """Problems found by deep_check_job()."""
    out: List[Problem] = []
    if r["engine_vs_float"] > ENGINE_TOL:
        out.append(("alert", f"{r['name']}: the engine's marches differ from float64's by {r['engine_vs_float']:.1e} "
                             f"(at most {ENGINE_TOL:g}): the device or the link"))
    dko = max(abs(a - b) for a, b in zip(r["ko"], r["mc_ko"]))
    dnt = abs(r["no_touch"] - r["mc_no_touch"])
    if dko > MC_TOL_KO or dnt > MC_TOL_NT:
        out.append(("alert" if (dko > 2 * MC_TOL_KO or dnt > 2 * MC_TOL_NT) else "warn",
                    f"{r['name']}: against a Monte Carlo of the model ({r['paths']} paths) the knock-outs differ by up "
                    f"to {dko:.5f}, the no-touch by {dnt:.4f} (tolerances {MC_TOL_KO:g}, {MC_TOL_NT:g})"))
    return out
