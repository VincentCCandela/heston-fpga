"""The figures of the further checks (tools/correctness_more.py's data): error bars from refinement, the PDE
engine's identities, greeks two ways, American bounds, the filter's calibration, Monte Carlo health, and the
models' quality on recorded data.  Drawn by tools/correctness.py plot with the others."""
from __future__ import annotations

import datetime as dt
import math
import os
import sys

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import FuncFormatter
from scipy.stats import chi2, kstest, norm

from correctness_plots import (HAIR, LINE, PX, ROOT, Fig, arr, day_text, days_axis, dot_handle, dots,
                               header_height, line_handle, load, when_text)

DOT6 = 6.5 * PX


def logfmt(ax, which="y"):
    """Plain powers of ten (1e-4) on a log axis: no maths text, whose minus sign the fonts here lack."""
    from matplotlib.ticker import FuncFormatter, LogLocator, NullLocator
    axis = ax.yaxis if which == "y" else ax.xaxis
    axis.set_major_locator(LogLocator(base=10.0))
    axis.set_major_formatter(FuncFormatter(lambda v, _: f"1e{int(round(math.log10(v)))}" if v > 0 else ""))
    axis.set_minor_locator(NullLocator())


def _faint(ax, x, y, color, size=5 * PX, alpha=0.35, zorder=2):
    ax.scatter(x, y, s=size ** 2, c=color, alpha=alpha, linewidths=0, zorder=zorder)


def _iv(rec, key):
    v = rec.get(key)
    return None if v is None else arr(v)


# ----------------------------------------------------------------------------------------------------------------
# helpers on the data

def filter_scores(f: dict, run: dict, nodes: int = 40):
    """The filter's one-step-ahead predictive distribution of each return (the posterior on l = -log2(v)/2 before
    it, a normal mixture over it): PIT u, standardised return z, log density.  The first from the prior."""
    r, dts = arr(f["returns"]), arr(f["dts"])
    v_hat, sd = arr(run["v_hat"]), arr(run["sd_l"])
    m_post = -np.log2(v_hat) / 2.0
    m_prev = np.concatenate([[-math.log2(run["prior"][0]) / 2.0], m_post[:-1]])
    s_prev = np.concatenate([[run["prior"][1]], sd[:-1]])
    xg, wg = np.polynomial.hermite_e.hermegauss(nodes)
    wg = wg / wg.sum()
    lj = m_prev[:, None] + s_prev[:, None] * xg[None, :]
    vj = 2.0 ** (-2.0 * lj) * dts[:, None]
    zj = (r[:, None] + 0.5 * vj) / np.sqrt(vj)
    u = np.sum(wg * norm.cdf(zj), axis=1)
    dens = np.sum(wg * norm.pdf(zj) / np.sqrt(vj), axis=1)
    vbar = np.sum(wg * vj, axis=1)
    z = (r + 0.5 * vbar) / np.sqrt(vbar)
    return u, z, np.log(dens)


def ljung_box(x: np.ndarray, lags: int = 10):
    x = np.asarray(x, dtype=np.float64) - np.mean(x)
    n = len(x)
    c0 = np.sum(x * x)
    rho = np.array([np.sum(x[k:] * x[:-k]) / c0 for k in range(1, lags + 1)])
    q = n * (n + 2) * np.sum(rho ** 2 / (n - np.arange(1, lags + 1)))
    return rho, float(q), float(chi2.sf(q, lags))


def black_fwd(k, w, call):
    """Undiscounted Black price in units of the forward, k = ln(K/F), w = sigma^2 T."""
    s = np.sqrt(w)
    d1 = -k / s + 0.5 * s
    d2 = d1 - s
    c = norm.cdf(d1) - np.exp(k) * norm.cdf(d2)
    return np.where(call, c, c - 1.0 + np.exp(k)), np.where(call, norm.cdf(d1), norm.cdf(d1) - 1.0)


def hedging_cycles(d: dict) -> list:
    """The recorded cycles' hedging inputs: lsv_hedging.json.gz (tools/correctness_more.py save_hedging)."""
    import gzip
    import json
    path = os.path.join(ROOT, "docs", "correctness", "lsv_hedging.json.gz")
    if "hedging" in d:
        return d["hedging"]
    with gzip.open(path, "rt") as f:
        return json.load(f)["cycles"]


def hedging(d: dict, max_gap_s: float = 600.0):
    """Delta-hedged P&L from one recorded cycle to the next: every quote in both, valued at Deribit's mark
    (Black at mark_iv on its expiry's forward), hedged with that forward.  Per hedge: the errors, and the
    unhedged changes; with each option's expiry."""
    cyc = hedging_cycles(d)
    cols = cyc[0].get("columns", ["name", "T", "K", "F", "mark_iv", "call", "lsv_model", "bs_desk"])
    lsv_cols = [c for c in cols if c.startswith("lsv_")]
    out = {"none": [], "mark": [], "desk": [], "T": [], **{c: [] for c in lsv_cols}}
    for a, b in zip(cyc[:-1], cyc[1:]):
        ta = dt.datetime.fromisoformat(a["snapshot"])
        tb = dt.datetime.fromisoformat(b["snapshot"])
        gap = (tb - ta).total_seconds()
        if gap <= 0 or gap > max_gap_s:
            continue
        nb = {q[0]: dict(zip(cols, q)) for q in b["quotes"]}
        for q in a["quotes"]:
            if q[0] not in nb:
                continue
            q = dict(zip(cols, q))
            T, K, F, iv, call = q["T"], q["K"], q["F"], q["mark_iv"], q["call"]
            q2 = nb[q["name"]]
            T2, F2, iv2 = q2["T"], q2["F"], q2["mark_iv"]
            v1, d_mark = black_fwd(math.log(K / F), iv * iv * T, call)
            v2, _ = black_fwd(math.log(K / F2), iv2 * iv2 * T2, call)
            dv = float(v2) * F2 - float(v1) * F
            df = F2 - F
            out["none"].append(dv)
            out["mark"].append(dv - float(d_mark) * df)
            out["desk"].append(dv - q["bs_desk"] * df)
            for c in lsv_cols:
                out[c].append(dv - q[c] * df)
            out["T"].append(T)
    return {k: np.array(v) for k, v in out.items()}


# ----------------------------------------------------------------------------------------------------------------

def fig_refinement(th: dict, theme: str):
    pde = load("pde_more.json")
    lsv = load("lsv_more.json")
    rb = load("rb_more.json")
    days = np.array(pde["refine"][0]["T"]) * 365
    worst = {k: np.zeros(len(days)) for k in ("short", "wide", "gap", "steps_s", "steps_w")}
    for rec in pde["refine"]:
        k = np.array(rec["k"])
        tab = np.isin(np.array(rec["m"]), (-2.0, -1.0, 0.0, 1.0, 2.0))
        ivc = arr(rec["iv_closed"])
        es = np.abs(arr(rec["iv_short_50"]) - ivc) * 100
        ew = np.abs(arr(rec["iv_wide_50"]) - ivc) * 100
        gap = np.abs(arr(rec["iv_short_50"]) - arr(rec["iv_wide_50"])) * 100
        ss = np.abs(arr(rec["iv_short_100"]) - arr(rec["iv_short_50"])) * 100
        sw = np.abs(arr(rec["iv_wide_100"]) - arr(rec["iv_wide_50"])) * 100
        for n in range(len(days)):
            sel = tab & (k == n)
            for key, v in (("short", es), ("wide", ew), ("gap", gap), ("steps_s", ss), ("steps_w", sw)):
                worst[key][n] = max(worst[key][n], np.nanmax(v[sel]))
    # LSV: the gap from doubling the steps
    lsv_pts = []
    for rec in lsv["refinement"]:
        for n, T in enumerate(rec["T"]):
            g = np.abs(arr(rec["iv2"][n]) - arr(rec["iv"][n])) * 100
            lsv_pts.append((rec["name"], T * 365, g[np.isfinite(g)]))
    # rough Bergomi: 64 against 32 steps per expiry, against the Monte Carlo's noise
    r = rb["refine"]
    i32, i64 = np.array(r["iv_32"]), np.array(r["iv_64"])
    ns = r["seeds"]
    rgap = (i64.mean(0) - i32.mean(0)) * 100
    rse = np.sqrt(i64.var(0, ddof=1) / ns + i32.var(0, ddof=1) / ns) * 100
    rT = np.array(r["T"])[np.array(r["seg"])] * 365
    ok = np.isfinite(rgap) & np.isfinite(rse)
    within = int(np.sum(np.abs(rgap[ok]) <= 2 * rse[ok]))
    med_rb = float(np.nanmedian(np.abs(rgap)))
    sub = ("Each price computed twice at different resolutions: the gap estimates its numerical error with nothing "
           "to compare against. Where the closed form says how big the error really is, the PDE engine's two grids "
           "differ by about the worse grid's error, and doubling the time steps shows where time matters (the "
           "shortest expiries, on the short grid). LSV moves by at most 0.03 vol points. Rough Bergomi at its fitted "
           f"H of 0.01 moves by {med_rb:.2f} at the median, far beyond its Monte Carlo noise: there the time step is "
           f"the main error. On the board, {when_text(pde['when'])}.")
    F = Fig(th, header_height(sub) + 40 + 210 + 70 + 200 + 92)
    y = F.header("Error bars without a reference: each price computed twice", sub)
    top = y + 40
    ax = F.ax(66, top, 798, 210)
    ax.plot(days, worst["wide"], color=th["s2"], lw=LINE, zorder=3)
    dots(ax, days, worst["wide"], th["s2"], th, zorder=4)
    ax.plot(days, worst["short"], color=th["s1"], lw=LINE, zorder=3)
    dots(ax, days, worst["short"], th["s1"], th, zorder=4)
    ax.plot(days, worst["gap"], color=th["ink2"], lw=LINE, zorder=2)
    ax.plot(days, np.maximum(worst["steps_s"], worst["steps_w"]), color=th["muted"], lw=LINE, zorder=2)
    days_axis(ax)
    ax.set_xlim(0.75, 520)
    ax.set_ylim(0, None)
    ax.set_ylabel("worst |error|, vol points")
    ax.set_title("PDE engine, Heston and Bates, 3 parameter sets: the worst at each expiry")
    ax.legend([dot_handle(th["s1"], th), dot_handle(th["s2"], th), line_handle(th["ink2"]), line_handle(th["muted"])],
              ["short grid against the closed form", "wide grid against the closed form",
               "short grid against wide grid (no reference)", "50 against 100 time steps (no reference)"],
              loc="upper right", ncol=2, columnspacing=1.8)
    top2 = top + 210 + 70
    ax = F.ax(66, top2, 384, 200)
    colors = {"btc": th["s1"], "eth": th["s2"], "spy": th["ink2"]}
    for name, d_, g in lsv_pts:
        key = name.split("_")[1]
        _faint(ax, np.full(len(g), d_) * (1.0 + 0.05 * ("btc", "eth", "spy").index(key) - 0.05), g, colors[key])
    for key in ("btc", "eth", "spy"):
        pts = [(d_, np.max(g)) for nm, d_, g in lsv_pts if nm.split("_")[1] == key and len(g)]
        pts.sort()
        ax.plot([p_[0] for p_ in pts], [p_[1] for p_ in pts], color=colors[key], lw=LINE, zorder=3)
    days_axis(ax)
    ax.set_xlim(2, 520)
    ax.set_ylim(0, None)
    ax.set_ylabel("|iv(2 x steps) − iv|, vol points")
    ax.set_title("LSV: twice the time steps")
    ax.legend([line_handle(colors[k]) for k in ("btc", "eth", "spy")], ["BTC 11 Oct", "ETH 11 Oct", "SPY 16 Oct"],
              loc="upper right")
    ax = F.ax(530, top2, 334, 200)
    _faint(ax, rT, np.abs(rgap), th["s1"], size=DOT6, alpha=0.6, zorder=3)
    _faint(ax, rT, 2 * rse, th["muted"], size=DOT6, alpha=0.6, zorder=2)
    days_axis(ax)
    ax.set_xlim(0.75, 520)
    ax.set_ylim(0, None)
    ax.set_ylabel("vol points")
    ax.set_title(f"rough Bergomi: 64 against 32 steps per expiry")
    ax.legend([Line2D([], [], ls="none", marker="o", ms=DOT6, mfc=th["s1"], mew=0, alpha=0.6),
               Line2D([], [], ls="none", marker="o", ms=DOT6, mfc=th["muted"], mew=0, alpha=0.6)],
              [f"|gap|, {within} of {int(ok.sum())} within 2 se", "2 se of the gap, from 4 seeds each"],
              loc="upper left")
    F.footer("Data: docs/correctness/pde_more.json, lsv_more.json, rb_more.json, from tools/correctness.py "
             "pde-more, lsv-more and rb-more.")
    F.save("refinement", theme)


def fig_pde_identities(th: dict, theme: str):
    pde = load("pde_more.json")
    days = np.array(pde["refine"][0]["T"]) * 365
    sym = {g: np.zeros(len(days)) for g in ("short", "wide")}
    allpts = {g: ([], []) for g in ("short", "wide")}
    for rec in pde["refine"]:
        k = np.array(rec["k"])
        for g in ("short", "wide"):
            if rec.get(f"iv_mirror_{g}") is None:
                continue
            e = np.abs(arr(rec[f"iv_mirror_{g}"]) - arr(rec[f"iv_{g}_50"])) * 100
            for n in range(len(days)):
                sel = k == n
                if np.isfinite(e[sel]).any():
                    sym[g][n] = max(sym[g][n], np.nanmax(e[sel]))
            allpts[g][0].extend(days[k])
            allpts[g][1].extend(e)
    var = pde["variance"]
    arb = pde["arbitrage"]
    sub = ("Identities of the models, not their prices: put-call symmetry (each price also from the mirrored solve, "
           "the model seen in the share measure, back through parity), the expected variance (the out-of-the-money "
           "prices over all strikes against the model's one-line formula), and static arbitrage in chains fitted on "
           f"the board. Bates build, {when_text(pde['when'])}.")
    F = Fig(th, header_height(sub) + 40 + 210 + 76 + 34 * len(arb) + 20 + 76)
    y = F.header("The PDE engine against identities of its models", sub)
    top = y + 40
    ax = F.ax(66, top, 384, 210)
    for g, color in (("short", th["s1"]), ("wide", th["s2"])):
        _faint(ax, np.array(allpts[g][0]) * (0.96 if g == "short" else 1.04), allpts[g][1], color)
        ax.plot(days, sym[g], color=color, lw=LINE, zorder=3)
        dots(ax, days, sym[g], color, th, zorder=4)
    days_axis(ax)
    ax.set_xlim(0.75, 520)
    ax.set_ylim(0, None)
    ax.set_ylabel("|direct − mirrored|, vol points")
    ax.set_title("put-call symmetry: two solves, one price")
    ax.legend([dot_handle(th["s1"], th), dot_handle(th["s2"], th)], ["short grid, the worst", "wide grid, the worst"],
              loc="upper right")
    ax = F.ax(530, top, 334, 210)
    labels, yb, yc = [], [], []
    for i, rrow in enumerate(var):
        labels.append(f"{rrow['set']} {rrow['model']} {rrow['T'] * 365:.0f} d")
        yb.append((rrow["board"] / rrow["theory"] - 1.0) * 100)
        yc.append((rrow["closed"] / rrow["theory"] - 1.0) * 100)
    xs = np.arange(len(var))
    ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
    dots(ax, xs, yb, th["s1"], th, size=DOT6, zorder=3)
    ax.scatter(xs, yc, s=(DOT6) ** 2, facecolors="none", edgecolors=th["ink2"], linewidths=1.0 * PX, zorder=4)
    ax.set_xticks([])
    ax.grid(axis="x", visible=False)
    ax.set_ylabel("replicated / expected − 1, %")
    ax.set_title(f"expected variance: {len(var)} expiries")
    lim = max(0.5, np.nanmax(np.abs(yb)) * 1.25)
    ax.set_ylim(-lim, lim)
    ax.legend([dot_handle(th["s1"], th, size=DOT6),
               Line2D([], [], ls="none", marker="o", ms=DOT6, mfc="none", mec=th["ink2"], mew=1.0 * PX)],
              ["the board's prices", "closed-form prices, same strikes"], loc="lower left", ncol=1)
    ax.set_xlabel("3 sets × Heston, Bates × 7, 30, 91, 182 days", labelpad=4)
    top2 = top + 210 + 76
    ax = F.ax(300, top2, 564, 34 * len(arb) + 20)
    names = [f"{a_['chain'].split('_')[1].upper()} 11 Oct, {a_['model'].capitalize()}" for a_ in arb]
    checks = (("bounds", "price bounds"), ("monotone", "call spreads"), ("convex", "butterflies"),
              ("parity", "put-call parity"), ("calendar", "calendar spreads"))
    ax.set_xlim(-0.5, len(checks) - 0.5)
    ax.set_ylim(-0.5, len(arb) - 0.5)
    ax.invert_yaxis()
    ax.grid(False)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_xticks(range(len(checks)))
    ax.set_xticklabels([c[1] for c in checks], color=th["ink2"], fontsize=8.4)
    ax.xaxis.tick_top()
    ax.tick_params(axis="x", length=0)
    ax.set_yticks(range(len(arb)))
    ax.set_yticklabels([f"{n}: rms {a_['rms']:.2f} vol pts" for n, a_ in zip(names, arb)], color=th["ink2"],
                       fontsize=8.4)
    for i, a_ in enumerate(arb):
        for j, (key, _) in enumerate(checks):
            c = a_["checks"][key]
            txt = f"{c['count']} of {c['checked']}" if c["checked"] else "—"
            ax.text(j, i, txt, ha="center", va="center", fontsize=8.6,
                    color=th["ink"] if c["count"] == 0 else th["s2"])
    ax.set_title("static arbitrage in chains fitted on the board, violations beyond 1e-6 of the forward", pad=26,
                 x=-0.42)
    F.footer("Data: docs/correctness/pde_more.json, from tools/correctness.py pde-more; host/price.py and host/live.py "
             "now print the same checks for every chain they price (hestonfpga/pricing.py reference_free).")
    F.save("pde_identities", theme)


def fig_greeks(th: dict, theme: str):
    pde = load("pde_more.json")
    lsv = load("lsv_more.json")
    vg = pde["vega"]
    rel = np.abs(arr(vg["bumped"]) / arr(vg["engine"]) - 1.0)
    vdays = np.array(vg["T"])[np.array(vg["k"])] * 365
    gm = pde["gamma"]
    h = arr(gm["h"])
    sub = ("The PDE engine's vega, which every solve returns, against two solves with the starting variance bumped "
           "by ±1 %. Its gamma by finite differences, the board's against float64's on the same grid: the fixed "
           "point's rounding grows as the bump shrinks, so bumps under about 1e-3 cost precision. LSV's gamma with the "
           "forward bumped by 0.5, 1 and 2 %: the same curve once the expiry's own spread is wider than the bump. "
           f"On the board, {when_text(pde['when'])}.")
    F = Fig(th, header_height(sub) + 40 + 210 + 76 + 210 + 92)
    y = F.header("Greeks two ways", sub)
    top = y + 40
    ax = F.ax(66, top, 360, 210)
    dots(ax, vdays, rel, th["s1"], th, size=DOT6)
    days_axis(ax)
    ax.set_yscale("log")
    logfmt(ax)
    ax.set_xlim(0.75, 520)
    ax.set_ylabel("|bumped / engine − 1|")
    ax.set_title(f"PDE vega: median {np.median(rel):.0e}, largest {np.max(rel):.0e}")
    ax = F.ax(504, top, 360, 210)
    for p_ in gm["points"]:
        b, f = arr(p_["board"]), arr(p_["float64"])
        gb = (b[2::2] - 2 * b[0] + b[1::2]) / h ** 2
        gf = (f[2::2] - 2 * f[0] + f[1::2]) / h ** 2
        dev = np.abs(gb / gf - 1.0)
        color = th["s1"] if p_["T"] * 365 < 30 else th["s2"]
        if p_["m"] == 0.0:
            ax.plot(h, dev, color=color, lw=LINE, zorder=3)
            dots(ax, h, dev, color, th, size=DOT6, zorder=4)
        else:
            ax.plot(h, dev, color=color, lw=LINE * 0.75, alpha=0.35, zorder=2)
    ax.set_xscale("log")
    ax.set_yscale("log")
    logfmt(ax, "x")
    logfmt(ax, "y")
    ax.set_xlabel("bump h in ln(F/K)", labelpad=2)
    ax.set_ylabel("|board gamma / float64 gamma − 1|")
    ax.set_title("PDE gamma by finite differences: the board against float64")
    ax.legend([dot_handle(th["s1"], th, size=DOT6), dot_handle(th["s2"], th, size=DOT6),
               line_handle(th["ink2"], lw=LINE * 0.75, alpha=0.35)],
              ["at the money, 7 days", "at the money, 91 days", "one sd either side"], loc="upper right")
    top2 = top + 210 + 76
    gr = lsv["greeks"]
    pick = [0, 5, 8]
    for j, n in enumerate(pick):
        ax = F.ax(66 + j * 276, top2, 232, 210)
        for g_, color in zip(gr, (th["s1"], th["ink2"], th["s2"])):
            k = arr(g_["k"][n])
            o = np.argsort(k)
            ax.plot(k[o], arr(g_["gamma"][n])[o], color=color, lw=LINE * 0.9, zorder=3,
                    alpha=1.0 if g_["h"] == 0.01 else 0.8)
        d1 = np.abs(arr(gr[0]["delta"][n]) - arr(gr[1]["delta"][n]))
        ax.set_title(f"LSV gamma, BTC {day_text(gr[0]['T'][n] * 365)}: Δ delta ≤ {np.nanmax(d1):.0e}")
        ax.set_xlabel("ln(K/F)", labelpad=2)
        if j == 0:
            ax.set_ylabel("F d²V/dF²")
            ax.legend([line_handle(c) for c in (th["s1"], th["ink2"], th["s2"])],
                      [f"bump {g_['h'] * 100:g} %" for g_ in gr], loc="upper left")
    F.footer("Data: docs/correctness/pde_more.json and lsv_more.json, from tools/correctness.py pde-more and lsv-more.")
    F.save("greeks", theme)


def fig_american(th: dict, theme: str):
    lsv = load("lsv_more.json")
    cases = lsv["american"]
    rows_all = [r_ for c in cases for r_ in c["rows"]]
    worst_ex = min(r_["american"] - r_["intrinsic"] for r_ in rows_all)
    worst_prem = min(r_["premium"] for r_ in rows_all)
    sub = ("SPY options, 16 October, on the LSV build's backward march: the American price less the European from "
           "the same march (the early-exercise premium) for calls and puts at 7, 28 and 91 days, under four carries. "
           "Theory, model-free: never negative; zero for calls without dividends (Merton) and for puts at zero rates. "
           f"Across all {len(rows_all)}: the premium never below {min(worst_prem, 0.0):.0e}, the American price never "
           f"more than {max(-worst_ex, 0.0):.0e} below the exercise value, in units of the forward.")
    F = Fig(th, header_height(sub) + 40 + 2 * 200 + 60 + 92)
    y = F.header("American options: bounds that hold in any model", sub)
    top = y + 40
    for i, c in enumerate(cases):
        ax = F.ax(66 + (i % 2) * 414, top + (i // 2) * 260, 384, 200)
        for call, color, off in ((False, th["s1"], -0.006), (True, th["s2"], 0.006)):
            rs = [r_ for r_ in c["rows"] if r_["call"] == call]
            x = np.array([r_["K_over_F"] for r_ in rs]) + off
            yv = np.array([r_["premium"] for r_ in rs]) * 1e4
            dots(ax, x, yv, color, th, size=DOT6)
        ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
        cz = max(abs(r_["premium"]) for r_ in c["rows"] if r_["call"]) * 1e4
        pz = max(abs(r_["premium"]) for r_ in c["rows"] if not r_["call"]) * 1e4
        what = []
        if c["q"] == 0.0:
            what.append(f"calls ≤ {cz:.3f}")
        if c["r"] == 0.0:
            what.append(f"puts ≤ {pz:.3f}")
        ax.set_title(f"r {c['r'] * 100:g} %, dividends {c['q'] * 100:g} %" + (": " + ", ".join(what) +
                                                                              " bp, theory 0" if what else ""))
        ax.set_ylabel("premium, bp of the forward")
        if i // 2 == 1 or len(cases) <= 2:
            ax.set_xlabel("K / F(T)", labelpad=2)
        if i == 0:
            ax.legend([dot_handle(th["s1"], th, size=DOT6), dot_handle(th["s2"], th, size=DOT6)], ["puts", "calls"],
                      loc="upper left")
    F.footer("Data: docs/correctness/lsv_more.json, from tools/correctness.py lsv-more (lsvfpga/american.py "
             "AmericanPricer, FlatCarry); the surface lsv/data/surface_spy_2026-10-16.json.")
    F.save("american_bounds", theme)


def fig_filter(th: dict, theme: str):
    pde = load("pde_more.json")
    f = pde["filter"]
    runs = f["runs"]
    scores = [filter_scores(f, r_) for r_ in runs]
    n = len(f["returns"])
    sub = (f"The particle filter on the board (Bates build) over the recorded 4 October morning: {n} one-minute "
           "BTC-PERPETUAL returns, each scored by the distribution the filter gave it before seeing it. Calibrated, "
           "the probability of a smaller return (PIT) would be uniform, the standardised return normal, and its square "
           "would not predict the next. Neither model passes: most returns are smaller than it expects and a few far "
           "larger, and large moves come in clusters it does not follow. No true volatility is needed for this, only "
           "the returns.")
    F = Fig(th, header_height(sub) + 84 + 210 + 92)
    y = F.header("The particle filter's calibration", sub)
    top = y + 84
    colors = (th["s1"], th["s2"])
    ax = F.ax(66, top, 240, 210)
    bins = np.linspace(0, 1, 11)
    for (u, z, ld), color, r_ in zip(scores, colors, runs):
        hcount, _ = np.histogram(u, bins=bins)
        ax.stairs(hcount / n * 10, bins, color=color, lw=LINE, zorder=3)
    ax.axhline(1.0, color=th["axis"], lw=HAIR, zorder=1)
    band = 2 * math.sqrt(0.1 * 0.9 / n) * 10
    ax.axhspan(1 - band, 1 + band, color=th["band"], zorder=0, lw=0)
    ax.set_xlim(0, 1)
    ax.set_xlabel("PIT", labelpad=2)
    ax.set_ylabel("density")
    pv = [kstest(s_[0], "uniform").pvalue for s_ in scores]
    ax.set_title("PIT histogram")
    ax.text(0.02, 0.97, "KS p: " + ", ".join(f"{p_:.2f}" for p_ in pv), transform=ax.transAxes, fontsize=8.0,
            color=th["ink2"], va="top")
    ax = F.ax(356, top, 240, 210)
    qs = (np.arange(1, n + 1) - 0.5) / n
    for (u, z, ld), color in zip(scores, colors):
        ax.plot(norm.ppf(qs), np.sort(z), color=color, lw=LINE, zorder=3)
    lim = 4.5
    ax.plot([-lim, lim], [-lim, lim], color=th["axis"], lw=HAIR, zorder=1)
    ax.set_xlim(-lim, lim)
    ax.set_ylim(-lim * 1.6, lim * 1.6)
    ax.set_xlabel("normal quantile", labelpad=2)
    ax.set_ylabel("standardised return")
    ax.set_title("standardised returns")
    ax = F.ax(646, top, 218, 210)
    for (u, z, ld), color, off in zip(scores, colors, (-0.12, 0.12)):
        rho, q, p_ = ljung_box(z * z)
        ax.vlines(np.arange(1, 11) + off, 0, rho, color=color, lw=3 * PX, zorder=3)
    ax.axhspan(-2 / math.sqrt(n), 2 / math.sqrt(n), color=th["band"], zorder=0, lw=0)
    ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
    ax.set_xlabel("lag, minutes", labelpad=2)
    ax.set_ylabel("autocorrelation of z²")
    lb = [ljung_box(s_[1] ** 2)[2] for s_ in scores]
    ax.set_title("squares: Ljung–Box p " + ", ".join(f"{p_:.2f}" for p_ in lb))
    F.legend(66, y + 14, [line_handle(c) for c in colors],
             [f"{r_['label']} (kappa {r_['params']['kappa']:g}, theta {r_['params']['theta']:g}, sigma "
              f"{r_['params']['sigma']:g}, rho {r_['params']['rho']:g}): log-likelihood {np.sum(s_[2]):.0f}, "
              f"{r_['degenerate']} degenerate steps" for r_, s_ in zip(runs, scores)], ncol=1)
    F.footer("Grey bands: what 2 standard errors allow for a calibrated filter. Data: docs/correctness/pde_more.json "
             "(the board's posterior after each return), from tools/correctness.py pde-more; the bars: "
             "host/data/deribit_btc_perp_1m_2026-10-04.csv.")
    F.save("filter_calibration", theme)


def fig_monte_carlo(th: dict, theme: str):
    rb = load("rb_more.json")
    sub = ("Rough Bergomi on the board: the standard error against the number of paths (it must fall as one over "
           "the square root), the at-the-money skew against the expiry (it must grow like T^(H−1/2), the signature "
           "of rough volatility), and the expected variance from the prices (it must equal the forward variance "
           "curve's integral). The engine's random numbers and the rough driver come from its bit-accurate model, "
           f"identical to the board's. On the board, {when_text(rb['when'])}.")
    F = Fig(th, header_height(sub) + 40 + 3 * 200 + 2 * 70 + 92)
    y = F.header("Monte Carlo health: rough Bergomi", sub)
    top = y + 40
    # standard error against paths
    ax = F.ax(66, top, 360, 200)
    N = np.array([r_["paths"] for r_ in rb["paths"]], dtype=float)
    med = np.array([np.nanmedian(arr(r_["price_se"])) for r_ in rb["paths"]])
    dots(ax, N, med, th["s1"], th)
    ax.plot(N, med[0] * np.sqrt(N[0] / N), color=th["ink2"], lw=HAIR, zorder=2)
    sl = np.polyfit(np.log(N), np.log(med), 1)[0]
    ax.set_xscale("log", base=2)
    ax.set_yscale("log")
    logfmt(ax)
    ax.set_xlabel("paths per solve", labelpad=2)
    ax.set_ylabel("median price se, forward units")
    ax.set_title(f"standard error: slope {sl:.3f} (−0.5 expected)")
    # skew
    ax = F.ax(504, top, 360, 200)
    for s_, color in zip(rb["skew"], (th["s1"], th["s2"], th["ink2"])):
        T = arr(s_["T"]) * 365
        sk = np.abs(arr(s_["skew"]))
        ax.plot(T, np.abs(arr(s_["first_order"])), color=color, lw=HAIR, alpha=0.8, zorder=2)
        dots(ax, T, sk, color, th, size=DOT6)
    days_axis(ax, ticks=(1, 7, 30, 91), labels=("1 day", "1 week", "1 month", "3 months"))
    ax.set_yscale("log")
    ax.set_yticks([0.1, 0.2, 0.5, 1.0])
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
    ax.set_ylabel("|ATM skew| dσ/dk")
    ax.set_title("the skew's power law")
    ax.legend([dot_handle(c, th, size=DOT6) for c in (th["s1"], th["s2"], th["ink2"])],
              [f"H {s_['H']:g}: slope {s_['slope']:+.2f} ({s_['H'] - 0.5:+.2f})" for s_ in rb["skew"]],
              loc="lower left", fontsize=7.9)
    top2 = top + 200 + 70
    # the driver's variance
    ax = F.ax(66, top2, 360, 200)
    for d_, color in zip(rb["driver"], (th["s1"], th["s2"], th["ink2"])):
        t = arr(d_["t"]) * 365
        ax.plot(t, arr(d_["model"]), color=color, lw=HAIR, zorder=2)
        sel = np.unique(np.round(np.geomspace(1, len(t), 14)).astype(int) - 1)
        dots(ax, t[sel], arr(d_["empirical"])[sel], color, th, size=DOT6)
        sl = np.polyfit(np.log(t[t > t[-1] / 100]), np.log(arr(d_["empirical"])[t > t[-1] / 100]), 1)[0]
        d_["slope"] = sl
    days_axis(ax, ticks=(1, 7, 30, 91, 182), labels=("1 d", "1 w", "1 m", "3 m", "6 m"))
    ax.set_yscale("log")
    ax.set_yticks([0.01, 0.03, 0.1, 0.3, 1.0])
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
    ax.set_ylabel("Var of the rough driver")
    ax.set_title("the paths' roughness: Var Y_t = t^(2H)")
    ax.legend([dot_handle(c, th, size=DOT6) for c in (th["s1"], th["s2"], th["ink2"])],
              [f"H {d_['H']:g}: slope {d_['slope']:.3f} (2H {2 * d_['H']:.2f})" for d_ in rb["driver"]],
              loc="lower right", fontsize=7.9)
    # the draws
    ax = F.ax(504, top2, 360, 200)
    g = rb["rng"]
    m_ = g["moments"]
    nlag = m_["n"] // 3
    lag = np.array(g["lag"])
    cross = np.array(g["cross"])
    ax.bar(np.arange(1, len(lag) + 1), lag, width=0.55, color=th["s1"], zorder=3)
    ax.bar(np.arange(len(lag) + 2, len(lag) + 2 + len(cross)), cross, width=0.55, color=th["s2"], zorder=3)
    band = 2.0 / math.sqrt(nlag)
    ax.axhspan(-band, band, color=th["band"], zorder=0, lw=0)
    ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
    ax.set_xticks(list(range(1, len(lag) + 1)) + list(range(len(lag) + 2, len(lag) + 2 + len(cross))))
    ax.set_xticklabels([str(i) for i in range(1, len(lag) + 1)] + ["1-2", "1-3", "2-3", "paths"], fontsize=7.6)
    ax.grid(axis="x", visible=False)
    ax.set_ylim(-4 * band, 4 * band)
    ax.set_ylabel("correlation")
    ax.set_xlabel("lag along a path (steps); the draws' pairs; neighbouring paths", labelpad=2)
    ax.set_title(f"{m_['n'] / 1e6:.1f} M draws: variance {m_['var']:.4f}, kurtosis {m_['kurt']:.3f}")
    ax.legend([line_handle(th["band"], lw=6 * PX)], ["2 se of a correlation"], loc="upper right", fontsize=7.9)
    top3 = top2 + 200 + 70
    ax = F.ax(66, top3, 798, 200)
    ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
    hs = []
    for v, color, off in zip(rb["variance"], (th["s1"], th["s2"]), (0.97, 1.03)):
        T = np.array([r_["T"] for r_ in v["rows"]]) * 365 * off
        rel = np.array([r_["board"] / r_["theory"] - 1.0 for r_ in v["rows"]]) * 100
        se = np.array([r_["se"] / r_["theory"] for r_ in v["rows"]]) * 100
        ax.vlines(T, rel - 2 * se, rel + 2 * se, color=color, lw=3 * PX, alpha=0.35, zorder=2)
        dots(ax, T, rel, color, th)
        hs.append((dot_handle(color, th), f"H {v['H']}, eta {v['eta']}, rho {v['rho']}"))
    days_axis(ax, ticks=(7, 30, 91), labels=("1 week", "1 month", "3 months"))
    ax.set_xlim(5, 130)
    ax.set_ylabel("replicated / ∫ξ0 − 1, %")
    ax.set_title("expected variance from the prices, strikes to 12 sd, with 2 se from 4 seeds of 2^20 paths")
    ax.legend(*zip(*hs), loc="lower left", ncol=2, columnspacing=2.0)
    F.footer("Data: docs/correctness/rb_more.json, from tools/correctness.py rb-more (the draws and the driver: "
             "rbergomi/model/rb_fixed.py RbEngine with rb_float.py simulate_soe).")
    F.save("monte_carlo", theme)


def fig_model_quality(th: dict, theme: str):
    lsv = load("lsv_more.json")
    pde = load("pde_more.json")
    hg = hedging(lsv)
    T = hg["T"] * 365
    buckets = (("under 7 days", T < 7), ("7 to 60 days", (T >= 7) & (T < 60)), ("60 days and more", T >= 60),
               ("all", np.ones_like(T, dtype=bool)))
    methods = [("mark", "Black-Scholes at Deribit's mark", th["muted"]),
               ("desk", "Black-Scholes at the desk's marks", th["ink2"])]
    names = {"lsv_model": ("LSV, the leverage held in the level", th["s1"]),
             "lsv_sticky_moneyness": ("LSV, sticky moneyness", th["s2"]),
             "lsv_sticky_strike": ("LSV, sticky strike", th["s3"])}
    methods += [(k, *names[k]) for k in hg if k in names]
    left = {key: np.sum(hg[key] ** 2) / np.sum(hg["none"] ** 2) * 100 for key in hg if key not in ("T", "none")}
    sub = ("Not the arithmetic: how good the models are on data they were not fitted to. Delta hedging over the "
           f"{len(hedging_cycles(lsv))} cycles the service recorded on 12 and 13 October, every quote from one cycle to the "
           f"next (5 minutes), valued at Deribit's marks: Black-Scholes at the mark leaves {left['mark']:.2f} % of the "
           f"P&L variance, LSV with sticky strikes {left.get('lsv_sticky_strike', float('nan')):.2f} %, LSV's own "
           f"dynamics {left.get('lsv_model', float('nan')):.2f} %. Valuing at Deribit's own marks favours a delta at "
           "the same vol. And fits carried forward in time against fits made on the spot.")
    F = Fig(th, header_height(sub) + 44 + 210 + 80 + 200 + 92)
    y = F.header("The models on data they were not fitted to", sub)
    top = y + 44
    ax = F.ax(66, top, 798, 210)
    width = 0.8 / len(methods) - 0.015
    for j, (key, label, color) in enumerate(methods):
        vals = []
        for _, sel in buckets:
            vals.append(np.sum(hg[key][sel] ** 2) / np.sum(hg["none"][sel] ** 2))
        xs = np.arange(len(buckets)) + (j - (len(methods) - 1) / 2.0) * (width + 0.015)
        ax.bar(xs, np.array(vals) * 100, width=width, color=color, zorder=3, label=label)
        for xx, vv in zip(xs, vals):
            ax.text(xx, vv * 100 + 0.05, f"{vv * 100:.2f}", ha="center", va="bottom", fontsize=6.8, color=th["ink2"],
                    rotation=90)
    ax.set_xticks(np.arange(len(buckets)))
    ax.set_xticklabels([f"{b[0]} ({int(b[1].sum()):,} hedges)" for b in buckets], color=th["ink2"])
    ax.grid(axis="x", visible=False)
    ax.set_ylim(0, ax.get_ylim()[1] * 1.08)
    ax.set_ylabel("P&L variance left, % of unhedged")
    ax.set_title("delta hedging over 5 minutes: what each delta leaves of the option's P&L variance (less is better)")
    ax.legend(loc="upper right", ncol=2, columnspacing=1.8, fontsize=7.9)
    top2 = top + 210 + 80
    ax = F.ax(66, top2, 384, 200)
    for h_, color in zip(pde["holdout"], (th["s1"], th["s2"])):
        hrs = np.array([r_["hours"] for r_ in h_["rows"]])
        ax.plot(hrs, [r_["held"] for r_ in h_["rows"]], color=color, lw=LINE, zorder=3)
        dots(ax, hrs, [r_["held"] for r_ in h_["rows"]], color, th, size=DOT6, zorder=4)
        ax.plot(hrs, [r_["refit"] for r_ in h_["rows"]], color=color, lw=LINE * 0.75, alpha=0.45, zorder=2)
    ax.set_xlabel("hours after the fit", labelpad=2)
    ax.set_ylabel("rms against the market, vol points")
    ax.set_title("PDE engine: the fit at 22:53 carried forward")
    ax.legend([dot_handle(th["s1"], th, size=DOT6), dot_handle(th["s2"], th, size=DOT6),
               line_handle(th["ink2"], lw=LINE * 0.75, alpha=0.45)],
              ["Heston, carried forward", "Bates, carried forward", "fitted again there"], loc="lower right",
              fontsize=7.9)
    ax.set_ylim(0.8, None)
    ax = F.ax(530, top2, 334, 200)
    held = lsv["held"]
    t0 = dt.datetime.fromisoformat(held[0]["snapshot"])
    xs_, hv, rv = [], [], []
    for r_ in held:
        try:
            a_, b_ = float(r_["held"]), float(r_["refit"])
        except (TypeError, ValueError):
            continue
        xs_.append((dt.datetime.fromisoformat(r_["snapshot"]) - t0).total_seconds() / 3600.0)
        hv.append(a_)
        rv.append(b_)
    xs_, hv, rv = np.array(xs_), np.array(hv), np.array(rv)
    cut = np.where(np.diff(xs_) > 0.5)[0] + 1                 # no line across a gap in the records
    for seg_ in np.split(np.arange(len(xs_)), cut):
        ax.plot(xs_[seg_], hv[seg_], color=th["s1"], lw=LINE, zorder=3)
        ax.plot(xs_[seg_], rv[seg_], color=th["s1"], lw=LINE * 0.75, alpha=0.45, zorder=2)
    ax.set_xlabel("hours", labelpad=2)
    ax.set_ylabel("Heston rms, vol points")
    ax.set_title("LSV service: its Heston part held, and refitted")
    ax.legend([line_handle(th["s1"]), line_handle(th["s1"], lw=LINE * 0.75, alpha=0.45)],
              ["held since the last refit", "fitted again"], loc="upper left", fontsize=7.9)
    F.footer("Data: docs/correctness/lsv_hedging.json.gz (the engine's deltas at every recorded cycle, recomputed on "
             "the board), lsv_more.json and pde_more.json; the service's records: ~/lsv_runs.")
    F.save("model_quality", theme)


FIGURES = {
    "refinement": fig_refinement,
    "pde_identities": fig_pde_identities,
    "greeks": fig_greeks,
    "american_bounds": fig_american,
    "filter_calibration": fig_filter,
    "monte_carlo": fig_monte_carlo,
    "model_quality": fig_model_quality,
}
