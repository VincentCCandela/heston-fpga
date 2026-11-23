"""The figures of README *Correctness*, drawn from docs/correctness/*.json (tools/correctness.py
writes those on the board) and lsv/docs/products_validation.txt.

    python3 -s tools/correctness.py plot [--only pde_closed_form,lsv_vs_market]

Every figure in two themes: docs/correctness/NAME.png and NAME-dark.png.  Layout in pixels of
an 880-pixel-wide figure, saved at twice that.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
import textwrap

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.ticker import FixedLocator, FuncFormatter, NullLocator  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "correctness")
sys.path.insert(0, os.path.join(ROOT, "model"))

W = 880                     # figure width, pixels (100 to the inch)
PX = 0.72                   # one pixel in points
LINE, HAIR, RING = 2 * PX, 1 * PX, 2 * PX
DOT = 8 * PX                # marker diameter, points

THEMES = {
    "light": dict(surface="#fcfcfb", ink="#0b0b0b", ink2="#52514e", muted="#898781", grid="#e1e0d9",
                  axis="#c3c2b7", s1="#2a78d6", s2="#eb6834", s3="#1baf7a", band="#e9e8e2",
                  ramp=["#86b6ef", "#5598e7", "#2a78d6", "#1c5cab", "#104281", "#0d366b"]),
    "dark": dict(surface="#1a1a19", ink="#f0efec", ink2="#c3c2b7", muted="#898781", grid="#2c2c2a",
                 axis="#383835", s1="#3987e5", s2="#d95926", s3="#199e70", band="#2e2e2c",
                 ramp=["#184f95", "#1c5cab", "#2a78d6", "#5598e7", "#86b6ef", "#cde2fb"]),
}


def load(name: str):
    with open(os.path.join(OUT, name)) as f:
        return json.load(f)


def arr(v) -> np.ndarray:
    return np.array([np.nan if x is None else x for x in v], dtype=np.float64)


def style(th: dict):
    plt.rcParams.update({
        "figure.facecolor": th["surface"], "axes.facecolor": th["surface"], "savefig.facecolor": th["surface"],
        "font.family": ["Noto Sans", "DejaVu Sans"], "font.size": 9.0,
        "text.color": th["ink"], "axes.labelcolor": th["ink2"], "axes.edgecolor": th["axis"],
        "axes.linewidth": HAIR, "axes.grid": True, "axes.axisbelow": True,
        "grid.color": th["grid"], "grid.linewidth": HAIR, "grid.linestyle": "-",
        "axes.spines.top": False, "axes.spines.right": False,
        "xtick.color": th["axis"], "ytick.color": th["axis"], "xtick.labelcolor": th["muted"],
        "ytick.labelcolor": th["muted"], "xtick.labelsize": 8.2, "ytick.labelsize": 8.2,
        "xtick.major.width": HAIR, "ytick.major.width": 0, "xtick.major.size": 3, "ytick.major.size": 0,
        "xtick.major.pad": 3, "ytick.major.pad": 4, "xtick.minor.size": 0, "ytick.minor.size": 0,
        "axes.labelsize": 8.6, "axes.titlesize": 9.0, "axes.titlelocation": "left", "axes.titleweight": "normal",
        "axes.titlecolor": th["ink"], "axes.titlepad": 7,
        "legend.frameon": False, "legend.fontsize": 8.4, "legend.handlelength": 1.6, "legend.labelcolor": th["ink2"],
        "legend.borderaxespad": 0.0, "legend.borderpad": 0.0, "legend.handletextpad": 0.5,
    })


class Fig:
    """A figure laid out in pixels from its top-left corner."""

    def __init__(self, th: dict, height: int):
        self.th, self.H = th, height
        self.f = plt.figure(figsize=(W / 100.0, height / 100.0))

    def ax(self, x, y, w, h, **kw):
        return self.f.add_axes([x / W, 1 - (y + h) / self.H, w / W, h / self.H], **kw)

    def text(self, x, y, s, size=8.8, color=None, weight="normal", ha="left", va="top", **kw):
        return self.f.text(x / W, 1 - y / self.H, s, fontsize=size, color=color or self.th["ink2"],
                           fontweight=weight, ha=ha, va=va, **kw)

    def header(self, title: str, subtitle: str, wrap: int = 122) -> int:
        """Title and subtitle at the top left; returns the pixel row below them."""
        self.text(16, 14, title, size=12, color=self.th["ink"], weight="bold")
        lines = textwrap.wrap(subtitle, wrap)
        for i, line in enumerate(lines):
            self.text(16, 40 + 16 * i, line)
        return 40 + 16 * len(lines)

    def legend(self, x, y, handles, labels, ncol=None, **kw):
        return self.f.legend(handles, labels, loc="upper left", bbox_to_anchor=(x / W, 1 - y / self.H),
                             ncol=ncol or len(labels), columnspacing=2.2, **kw)

    def footer(self, text: str, wrap: int = 140):
        lines = textwrap.wrap(text, wrap)
        for i, line in enumerate(reversed(lines)):
            self.text(16, self.H - 10 - 14 * i, line, size=7.8, color=self.th["muted"], va="bottom")

    def save(self, name: str, theme: str):
        path = os.path.join(OUT, name + ("" if theme == "light" else "-dark") + ".png")
        self.f.savefig(path, dpi=200)
        plt.close(self.f)
        print(f"wrote {os.path.relpath(path, ROOT)}")


def header_height(subtitle: str, wrap: int = 122) -> int:
    """The pixel row below Fig.header's title and subtitle."""
    return 40 + 16 * len(textwrap.wrap(subtitle, wrap))


def dots(ax, x, y, color, th, size=DOT, zorder=3, **kw):
    return ax.scatter(x, y, s=size ** 2, c=color, edgecolors=th["surface"], linewidths=RING, zorder=zorder, **kw)


def dot_handle(color, th, size=DOT):
    return Line2D([], [], ls="none", marker="o", ms=size, mfc=color, mec=th["surface"], mew=RING)


def line_handle(color, lw=LINE, alpha=1.0):
    return Line2D([], [], color=color, lw=lw, alpha=alpha, solid_capstyle="round")


def days_axis(ax, ticks=(1, 7, 30, 91, 364), labels=("1 day", "1 week", "1 month", "3 months", "1 year")):
    ax.set_xscale("log")
    ax.xaxis.set_major_locator(FixedLocator(ticks))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: dict(zip(ticks, labels)).get(round(v), "")))
    ax.xaxis.set_minor_locator(NullLocator())


def day_text(d: float) -> str:
    if d < 1.5:
        return f"{d:.1f} days" if abs(d - 1.0) > 0.05 else "1 day"
    return f"{d:.0f} days" if d >= 9.5 or abs(d - round(d)) < 0.05 else f"{d:.1f} days"


def when_text(s: str) -> str:
    """'2026-11-23 03:52 UTC' -> '23 November 2026'."""
    d = dt.datetime.strptime(s[:10], "%Y-%m-%d")
    return f"{d.day} {d:%B %Y}"


# ----------------------------------------------------------------------------------------------------------------

def market_half_spread():
    """Median half bid-ask spread per expiry, vol points: Deribit BTC 11 Oct (lsv.json)."""
    c = load("lsv.json")["chains"][0]
    out = []
    for n, T in enumerate(c["T"]):
        b, a = arr(c["bid"][n]), arr(c["ask"][n])
        ok = np.isfinite(b) & np.isfinite(a)
        if ok.sum() >= 3:
            out.append((T * 365.0, float(np.median((a[ok] - b[ok]) / 2.0)) * 100.0))
    return out


def fig_pde_closed_form(th: dict, theme: str):
    from heston_cf import implied_vol, puts_bates
    d = load("pde.json")
    runs = d["runs"]
    n_prices = sum(len(r["board"]) for r in runs)
    n_same = sum(r["identical"] for r in runs)
    sub = (f"Heston and Bates prices of one chain from 1 day to 1 year, each model solved in one march of 50 time "
           f"steps on the board's Bates build, {when_text(d['when'])}: three parameter sets, both models, both x "
           f"grids, {n_prices:,} prices. Every one of them is identical to the bit-accurate simulator's, bit for bit "
           f"({n_same:,} of {n_prices:,}).")
    F = Fig(th, header_height(sub) + 14 + 52 + 190 + 54 + 78 + 190 + 100)
    y = F.header("The PDE engine on the board against the closed form", sub)
    # the smiles: the btc set under Bates on the short grid (the one the host takes for a chain with a 1-day expiry)
    r = next(r for r in runs if r["set"] == "btc" and r["model"] == "bates" and r["grid"] == "short")
    T, k, x = np.array(r["T"]), np.array(r["k"]), np.array(r["x"])
    ivb, ivc = np.array(r["iv_board"]), np.array(r["iv_closed"])
    par = r["params"]
    y += 14
    F.text(16, y, "Smiles of the first parameter set under Bates, short grid", size=9, color=th["ink"],
           weight="bold")
    F.legend(470, y + 1, [line_handle(th["ink2"], lw=6 * PX, alpha=0.28), dot_handle(th["s1"], th)],
             ["the closed form (Lewis's integral)", "the board"])
    top = y + 52
    for j, n in enumerate((0, 5, 8)):
        ax = F.ax(66 + j * 276, top, 232, 190)
        sel = k == n
        xd = np.linspace(x[sel].min(), x[sel].max(), 61)
        pd = puts_bates(xd, T[n], **par)
        ivd = np.array([implied_vol(p, xx, T[n]) for p, xx in zip(pd, xd)]) * 100
        ax.plot(-xd, ivd, color=th["ink2"], lw=6 * PX, alpha=0.28, solid_capstyle="round", zorder=2)
        ax.plot(-xd, ivd, color=th["ink2"], lw=HAIR, zorder=2)
        dots(ax, -x[sel], ivb[sel] * 100, th["s1"], th, size=6.5 * PX, zorder=3)
        worst = np.max(np.abs(ivb[sel] - ivc[sel])) * 100
        ax.set_title(f"{day_text(T[n] * 365)}: at most {worst:.2f} vol points apart")
        ax.set_xlabel("ln(K/F)", labelpad=2)
        if j == 0:
            ax.set_ylabel("implied vol, %")
    # the errors at every expiry
    y = top + 190 + 54
    F.text(16, y, "At every expiry: |board − closed form| at strikes 0, ±1 and ±2 standard deviations out, "
                  "3 parameter sets × 2 models", size=9, color=th["ink"], weight="bold")
    spread = market_half_spread()
    top = y + 78
    axes = []
    for j, (grid, what) in enumerate((("short", "short grid: chains with an expiry under 10 days"),
                                      ("wide", "wide grid: the others"))):
        ax = F.ax(66 + j * 414, top, 384, 190, sharey=axes[0] if axes else None)
        axes.append(ax)
        worst = np.zeros(11)
        days = None
        for i, rr in enumerate([rr for rr in runs if rr["grid"] == grid]):
            T2, k2, m2 = np.array(rr["T"]), np.array(rr["k"]), np.array(rr["m"])
            e = np.abs(np.array(rr["iv_board"]) - np.array(rr["iv_closed"])) * 100
            tab = np.isin(m2, (-2.0, -1.0, 0.0, 1.0, 2.0))
            days = T2 * 365
            ax.scatter(days[k2[tab]] * (1.0 + 0.045 * (i - 2.5)), e[tab], s=(5 * PX) ** 2, c=th["s1"], alpha=0.30,
                       linewidths=0, zorder=2)
            for n in range(11):
                worst[n] = max(worst[n], e[tab & (k2 == n)].max())
        sd, sh = zip(*spread)
        ax.plot(sd, sh, color=th["muted"], lw=LINE, zorder=1, solid_capstyle="round")
        ax.plot(days, worst, color=th["s1"], lw=LINE, zorder=3, solid_capstyle="round")
        dots(ax, days, worst, th["s1"], th, zorder=4)
        ax.annotate(f"{worst[0]:.2f}", (days[0], worst[0]), xytext=(8, 2), textcoords="offset points",
                    fontsize=8.4, color=th["ink"], va="bottom")
        ax.annotate(f"{worst[-1]:.2f}", (days[-1], worst[-1]), xytext=(0, 9), textcoords="offset points",
                    fontsize=8.4, color=th["ink"], ha="center", va="bottom")
        days_axis(ax)
        ax.set_xlim(0.75, 520)
        ax.set_title(what)
        if j == 0:
            ax.set_ylabel("|error|, implied-vol points")
        else:
            plt.setp(ax.get_yticklabels(), visible=False)
    axes[0].set_ylim(0, 2.15)
    F.legend(16, y + 24, [dot_handle(th["s1"], th), Line2D([], [], ls="none", marker="o", ms=5 * PX, mfc=th["s1"],
                                                            mew=0, alpha=0.4), line_handle(th["muted"])],
             ["the worst at each expiry", "each price",
              "for scale: half the market's bid-ask spread, Deribit BTC 11 Oct (median)"])
    F.footer("Implied vols inverted exactly. The tables in Numbers measure the error to first order (price error over "
             "vega); on this data that measure gives them digit for digit, 2.4 and 0.7 at one day. "
             "Data: docs/correctness/pde.json, from tools/correctness.py pde.")
    F.save("pde_closed_form", theme)


def fig_pde_error_budget(th: dict, theme: str):
    d = load("pde.json")
    runs = d["runs"]
    fx = np.concatenate([np.abs(np.array(r["board"]) - np.array(r["float64"])) for r in runs])
    sc = np.concatenate([np.abs(np.array(r["float64"]) - np.array(r["closed"])) for r in runs])
    n = len(fx)
    sub = (f"The same {n:,} prices, each an undiscounted put in units of its strike: the board's integer arithmetic "
           f"against float64 on the same grid and schedule, then float64 against the closed form. The board against "
           f"the simulator is not shown: no difference at all.")
    F = Fig(th, header_height(sub) + 64 + 210 + 92)
    y = F.header("Where the PDE engine's error comes from", sub)
    F.legend(66, y + 14, [line_handle(th["s1"]), line_handle(th["s2"])],
             [f"the board's fixed point: board − float64, largest {fx.max():.1e}",
              f"the grid and the time steps: float64 − closed form, largest {sc.max():.1e}"], ncol=1)
    top = y + 64
    ax = F.ax(66, top, 798, 210)
    bins = np.logspace(-12, -2, 61)
    for v, color in ((fx, th["s1"]), (sc, th["s2"])):
        h, _ = np.histogram(np.clip(v, 1.01e-12, None), bins=bins)
        ax.stairs(h, bins, color=color, lw=LINE, zorder=3)
        ax.stairs(h, bins, color=color, alpha=0.10, fill=True, zorder=2)
    ax.axvline(2e-6, color=th["ink2"], lw=HAIR, zorder=4)
    ax.text(1.75e-6, ax.get_ylim()[1] * 0.98, "the README's bound for fixed point, 2e-6", fontsize=8.2,
            color=th["ink2"], ha="right", va="top")
    ax.set_xscale("log")
    ax.set_xlim(1e-12, 1e-2)
    ax.xaxis.set_major_locator(FixedLocator([1e-12, 1e-10, 1e-8, 1e-6, 1e-4, 1e-2]))
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"1e{int(round(math.log10(v)))}"))
    ax.xaxis.set_minor_locator(NullLocator())
    ax.set_xlabel("|difference| in price, units of the strike", labelpad=4)
    ax.set_ylabel("prices")
    F.footer("Data: docs/correctness/pde.json: the board, the simulator, float64 (model/bates_float.py) and the closed "
             "form (model/heston_cf.py), from tools/correctness.py pde.")
    F.save("pde_error_budget", theme)


def fig_lsv_vs_market(th: dict, theme: str):
    d = load("lsv.json")
    c = d["chains"][0]
    stats = []
    for ch in d["chains"]:
        iv = np.concatenate([arr(v) for v in ch["iv"]])
        dk = np.concatenate([arr(v) for v in ch["desk"]])
        b = np.concatenate([arr(v) for v in ch["bid"]])
        a = np.concatenate([arr(v) for v in ch["ask"]])
        r = (iv - dk) * 100
        ok = np.isfinite(r)
        two = np.isfinite(b) & np.isfinite(a)
        stats.append(dict(rms=float(np.sqrt(np.mean(r[ok] ** 2))), n=int(ok.sum()), two=int(two.sum()),
                          inside=int(np.sum(two & (iv >= b) & (iv <= a)))))
    btc, eth = stats
    sub = (f"Deribit BTC options, 11 October 2026, priced on the board's LSV build ({when_text(d['when'])}): "
           f"{btc['n']} quotes in {len(c['T'])} expiries, three shown. The engine reprices the desk's marks to "
           f"{btc['rms']:.3f} vol points rms and prices {btc['inside']} of the {btc['two']} two-sided quotes inside "
           f"the market's spread (ETH the same day: {eth['rms']:.3f}, {eth['inside']} of {eth['two']}).")
    F = Fig(th, header_height(sub) + 66 + 200 + 52 + 190 + 92)
    y = F.header("LSV on the board against the market", sub)
    F.legend(66, y + 14, [line_handle(th["muted"], lw=3 * PX, alpha=0.6), line_handle(th["s2"]),
                          dot_handle(th["s1"], th, size=6.5 * PX)],
             ["the market's bid to ask", "the desk's marks (what the leverage is fitted to)", "LSV on the board"])
    top = y + 66
    pick = (0, 5, 8)
    tops = []
    for j, n in enumerate(pick):
        k, iv, dk = arr(c["k"][n]), arr(c["iv"][n]) * 100, arr(c["desk"][n]) * 100
        b, a = arr(c["bid"][n]) * 100, arr(c["ask"][n]) * 100
        o = np.argsort(k)
        k, iv, dk, b, a = k[o], iv[o], dk[o], b[o], a[o]
        two = np.isfinite(b) & np.isfinite(a)
        ax = F.ax(66 + j * 276, top, 232, 200)
        ax.vlines(k[two], b[two], a[two], color=th["muted"], lw=3 * PX, alpha=0.6, zorder=1)
        ax.plot(k, dk, color=th["s2"], lw=LINE, zorder=2, solid_capstyle="round")
        dots(ax, k, iv, th["s1"], th, size=6.5 * PX)
        ax.set_title(f"{day_text(c['T'][n] * 365)}: {len(k)} quotes")
        if j == 0:
            ax.set_ylabel("implied vol, %")
        plt.setp(ax.get_xticklabels(), visible=False)
        tops.append(ax)
        # the same quotes against the market's mid
        ax2 = F.ax(66 + j * 276, top + 200 + 52, 232, 190, sharex=ax)
        mid, hs = (a + b) / 2, (a - b) / 2
        ax2.vlines(k[two], -hs[two], hs[two], color=th["muted"], lw=3 * PX, alpha=0.6, zorder=1)
        ax2.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
        dots(ax2, k[two], (iv - mid)[two], th["s1"], th, size=6.5 * PX)
        lim = np.nanpercentile(hs[two], 90) * 1.25
        ax2.set_ylim(-lim, lim)
        inside = int(np.sum((iv >= b) & (iv <= a) & two))
        ax2.set_title(f"against the mid: {inside} of {int(two.sum())} inside")
        ax2.set_xlabel("ln(K/F)", labelpad=2)
        if j == 0:
            ax2.set_ylabel("vol points from the mid")
    F.footer("One-sided quotes (an ask without a bid) are in the smiles' rms, not in the spread counts. "
             "Data: docs/correctness/lsv.json, from tools/correctness.py lsv; the chain: lsv/data/surface_btc_2026-10-11.json.")
    F.save("lsv_vs_market", theme)


# lsv/host/validate_products.py PRODUCTS: the strikes (units of the spot) and the kind of each product's options
MC_PRODUCTS = {
    "28 d up-and-out calls, H 1.10": ("28 d up-and-out call, H 1.10", ["K 0.95", "K 1.00", "K 1.05"]),
    "28 d down-and-out puts, H 0.90": ("28 d down-and-out put, H 0.90", ["K 1.05", "K 1.00", "K 0.95"]),
    "28 d double 0.88 / 1.12, call and put at the money": ("28 d double 0.88 / 1.12", ["call K 1", "put K 1"]),
    "28 d down-and-out puts, H 0.90, daily": ("28 d down-and-out put, H 0.90, daily", ["K 1.05", "K 1.00", "K 0.95"]),
    "90 d down-and-out calls, H 0.80": ("90 d down-and-out call, H 0.80", ["K 0.90", "K 1.00", "K 1.10"]),
    "90 d up-and-out puts, H 1.25": ("90 d up-and-out put, H 1.25", ["K 1.10", "K 1.00", "K 0.90"]),
}
NUM = r"[+-]?\d+\.\d+"


def products_mc():
    """lsv/docs/products_validation.txt's barrier blocks: per product and step count, the Monte Carlo's knock-out
    prices and no-touch probability with their standard errors, and the procedure's (cv) differences."""
    with open(os.path.join(ROOT, "lsv", "docs", "products_validation.txt")) as f:
        text = f.read()
    out = []
    for m in re.finditer(r"^(\d+ d [^\n]*?), (\d+) steps \([^\n]*\)\n((?:    [^\n]*\n){4})", text, re.M):
        name, steps, body = m.group(1), int(m.group(2)), m.group(3).splitlines()
        if name not in MC_PRODUCTS:
            continue
        ko = re.findall(rf"({NUM})\+-({NUM})", body[1].split("no-touch")[0])
        nt = re.search(rf"no-touch ({NUM})\+-({NUM})", body[1])
        cv = re.findall(NUM, body[3].split("no-touch")[0])
        cvn = re.search(rf"no-touch ({NUM})", body[3])
        out.append(dict(name=name, steps=steps, ko=[float(v) for v, _ in ko], ko_se=[float(s) for _, s in ko],
                        nt=float(nt.group(1)), nt_se=float(nt.group(2)), d_ko=[float(v) for v in cv],
                        d_nt=float(cvn.group(1))))
    return out


def fig_lsv_monte_carlo(th: dict, theme: str):
    blocks = products_mc()
    by = {(b["name"], b["steps"]): b for b in blocks}
    names = list(dict.fromkeys(b["name"] for b in blocks))
    rows = []                                    # (label, product, strike index)
    for nm in names:
        label, strikes = MC_PRODUCTS[nm]
        rows.extend((f"{label}, {s}", nm, i) for i, s in enumerate(strikes))
    worst400 = max(abs(by[(nm, 400)]["d_ko"][i]) for _, nm, i in rows)
    nt400 = max(abs(by[(nm, 400)]["d_nt"]) for nm in names)
    rowh = 22
    sub = (f"BTC 11 October; 600 000 paths with the march's own leverage, the barriers watched continuously "
           f"(Brownian bridge) or daily. At 400 steps every knock-out is within {worst400 * 1e4:.1f} basis points of "
           f"the forward and every no-touch probability within {nt400 * 100:.2f} points; fewer steps miss by more. "
           f"Grey: the Monte Carlo's own ±2 standard errors.")
    F = Fig(th, header_height(sub) + 66 + rowh * len(rows) + 92)
    y = F.header("LSV barrier options against a Monte Carlo of the same model", sub)
    F.legend(304, y + 14, [dot_handle(th["s2"], th, size=6.5 * PX), dot_handle(th["s1"], th, size=6.5 * PX)],
             ["120 time steps", "400 time steps"])
    top = y + 66
    h = rowh * len(rows)
    ax = F.ax(304, top, 340, h)
    ax2 = F.ax(682, top, 182, h, sharey=ax)
    ys = np.arange(len(rows))[::-1]
    for yy, (_, nm, i) in zip(ys, rows):
        se = by[(nm, 400)]["ko_se"][i] * 1e4
        ax.barh(yy, 4 * se, left=-2 * se, height=0.64, color=th["band"], zorder=1, lw=0)
    for steps, color, off in ((120, th["s2"], 0.16), (400, th["s1"], -0.16)):
        dots(ax, [by[(nm, steps)]["d_ko"][i] * 1e4 for _, nm, i in rows], ys + off, color, th, size=6.5 * PX)
    ax.axvline(0, color=th["axis"], lw=HAIR, zorder=1)
    ax.set_yticks(ys)
    ax.set_yticklabels([r[0] for r in rows], fontsize=8.2, color=th["ink2"])
    ax.grid(axis="y", visible=False)
    ax.set_xlabel("procedure − Monte Carlo, basis points of the forward", labelpad=4)
    ax.set_title("knock-out prices")
    for nm in names:
        yy = [y_ for y_, r in zip(ys, rows) if r[1] == nm]
        yc = float(np.mean(yy))
        se = by[(nm, 400)]["nt_se"] * 100
        ax2.barh(yc, 4 * se, left=-2 * se, height=0.64 + (len(yy) - 1), color=th["band"], zorder=1, lw=0)
        for steps, color, off in ((120, th["s2"], 0.16), (400, th["s1"], -0.16)):
            dots(ax2, [by[(nm, steps)]["d_nt"] * 100], [yc + off], color, th, size=6.5 * PX)
    ax2.axvline(0, color=th["axis"], lw=HAIR, zorder=1)
    lim = max(abs(by[(nm, s)]["d_nt"]) for nm in names for s in (120, 400)) * 100 * 1.15
    ax2.set_xlim(-lim, lim)
    ax2.grid(axis="y", visible=False)
    plt.setp(ax2.get_yticklabels(), visible=False)
    ax2.set_xlabel("procedure − Monte Carlo, points", labelpad=4)
    ax2.set_title("no-touch probabilities")
    ax.set_ylim(-0.7, len(rows) - 0.3)
    F.footer("The products' procedure is run with the float64 march in place of the engine, which equals it to 2e-7 in "
             "price (lsv/model/lsv_fixed.py). Recorded 12 October in lsv/docs/products_validation.txt "
             "(lsv/host/validate_products.py).")
    F.save("lsv_monte_carlo", theme)


def fig_reference_free(th: dict, theme: str):
    d = load("lsv.json")
    rb = load("rb.json")
    c = d["chains"][0]
    arb = c["arbitrage"]
    rarb = rb["arbitrage"]
    sub = ("Nothing to compare with: no closed form, no Black-Scholes, no market. A march conserves its mass to the "
           "last bit and keeps the forward a martingale; prices are free of static arbitrage; a Monte Carlo's forward "
           f"averages to 1 within its standard error. On the board, {when_text(d['when'])}.")
    H = header_height(sub) + 44 + 210 + 86 + 220 + 76
    F = Fig(th, H)
    y = F.header("Checks that need no reference", sub)
    top = y + 44
    # (a) the final marginals
    ax = F.ax(66, top, 370, 210)
    hs = []
    for mg, color in zip(c["marginals"], (th["s1"], th["s2"])):
        x, m = np.array(mg["x"]), np.array(mg["density"])
        dens = m / np.gradient(x)
        keep = dens > dens.max() * 1e-4
        lo, hi = np.argmax(keep), len(keep) - np.argmax(keep[::-1])
        ax.plot(x[lo:hi], dens[lo:hi], color=color, lw=LINE, solid_capstyle="round")
        hs.append((line_handle(color), f"{day_text(mg['T_days'])}: mass exact ({mg['mass_bits']} bits off),\n"
                                       f"E[e^x] − 1 = {mg['forward']:.1e}"))
    ax.set_xlim(-1.6, 1.25)
    ax.set_ylim(0, None)
    ax.set_xlabel("ln(S/F) at the march's last expiry", labelpad=2)
    ax.set_ylabel("density")
    ax.set_title("LSV, BTC 11 Oct: each march's final marginal")
    ax.legend(*zip(*hs), loc="upper left", fontsize=7.9, handlelength=1.1, labelspacing=0.9)
    # (b) the call prices
    ax = F.ax(516, top, 348, 210)
    cmap = LinearSegmentedColormap.from_list("expiry", th["ramp"])
    nT = len(c["T"])
    for n in range(nT):
        k, p = arr(c["k"][n]), arr(c["price"][n])
        call = np.array(c["call"][n], dtype=bool)
        cc = np.where(call, p, p + 1.0 - np.exp(k))
        o = np.argsort(k)
        ax.plot(k[o], cc[o], color=cmap(n / (nT - 1)), lw=1.5 * PX, solid_capstyle="round", zorder=2)
    ax.set_xlim(-0.75, 0.75)
    ax.set_ylim(0, 0.6)
    ax.set_xlabel("ln(K/F)", labelpad=2)
    ax.set_ylabel("call, units of the forward")
    ax.set_title("LSV, BTC 11 Oct: the chain's calls")
    ax.text(0.98, 0.98, f"{nT} expiries, {c['T'][0] * 365:.1f} days (lightest)\nto {c['T'][-1] * 365:.0f} days "
            f"(darkest)", transform=ax.transAxes, ha="right", va="top", fontsize=8.0, color=th["ink2"],
            linespacing=1.3)
    ax.text(0.98, 0.72, f"violations beyond 1e-6 of the forward:\nprice bounds {arb['bounds']['count']} of "
            f"{arb['bounds']['checked']}\ncall spreads {arb['monotone']['count']} of {arb['monotone']['checked']}\n"
            f"butterflies {arb['convex']['count']} of {arb['convex']['checked']}\ncalendar spreads "
            f"{arb['calendar']['count']} of {arb['calendar']['checked']}", transform=ax.transAxes, ha="right",
            va="top", fontsize=8.0, color=th["ink2"], linespacing=1.35)
    # (c) rough Bergomi's martingale
    top2 = top + 210 + 86
    ax = F.ax(66, top2, 798, 220)
    T = np.array(rb["T"]) * 365
    f, se, z = np.array(rb["forward"]) * 100, np.array(rb["forward_se"]) * 100, np.array(rb["z"])
    ax.axhline(0, color=th["axis"], lw=HAIR, zorder=1)
    ax.vlines(T, f - 2 * se, f + 2 * se, color=th["s1"], lw=3 * PX, alpha=0.35, zorder=2)
    dots(ax, T, f, th["s1"], th)
    w = int(np.argmax(np.abs(z)))
    ax.annotate(f"{z[w]:+.1f} se", (T[w], f[w]), xytext=(-10, 0), textcoords="offset points",
                fontsize=8.2, color=th["ink"], va="center", ha="right")
    days_axis(ax)
    ax.set_xlim(0.75, 520)
    ax.set_ylabel("% of the forward")
    ax.set_title(f"Rough Bergomi, BTC 9 Oct (H {rb['params']['H']}, eta {rb['params']['eta']}, rho "
                 f"{rb['params']['rho']}): E[F_T/F_0] − 1 at each expiry")
    ax.legend([dot_handle(th["s1"], th), line_handle(th["s1"], lw=3 * PX, alpha=0.35)],
              [f"one solve of {rb['npaths']:,} paths", f"±2 standard errors, from {rb['replicates']} independent "
                                                       f"seeds"], loc="lower left", ncol=2, columnspacing=2.2)
    ax.text(0.01, 0.30, f"every expiry within {np.max(np.abs(z)):.1f} standard errors (se) of 0; a warning at 6;\n"
            f"its {len(rb['k'])} prices: {sum(v['count'] for v in rarb.values())} violations of static arbitrage",
            transform=ax.transAxes, ha="left", va="bottom", fontsize=8.2, color=th["ink2"], linespacing=1.35)
    F.footer("Data: docs/correctness/lsv.json and rb.json, from tools/correctness.py lsv and rb; the checks: "
             "host/hestonfpga/reference_free.py.")
    F.save("reference_free", theme)


FIGURES = {
    "pde_closed_form": fig_pde_closed_form,
    "pde_error_budget": fig_pde_error_budget,
    "lsv_vs_market": fig_lsv_vs_market,
    "lsv_monte_carlo": fig_lsv_monte_carlo,
    "reference_free": fig_reference_free,
}


def main(only=None):
    import correctness_plots_more
    for name, fn in {**FIGURES, **correctness_plots_more.FIGURES}.items():
        if only and name not in only:
            continue
        for theme, th in THEMES.items():
            style(th)
            fn(th, theme)
