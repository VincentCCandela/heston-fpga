"""
GUI for the Monte Carlo option pricer in montecarlo.py

Used to price European call options

Type a ticker (blank -> AAPL). S0 and the daily volatility are pulled from
Alpaca daily bars (IEX feed) using ALPACA_API_KEY / ALPACA_SECRET_KEY (Make your own from ALPACA API and put in bashrc file).
If that fails, the defaults from montecarlo.py are used instead.

Claude was used to help format the plots and general debugging. Wrote helper functions for plotting

Once finished by self, fed into Claude to use standard coding practices and variable names (also got rid of redundant code)
"""

import os
import sys
import time
from math import erf
from datetime import datetime, timedelta, timezone

import numpy as np
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import matplotlib
matplotlib.use("QtAgg")
import matplotlib.patheffects as pe
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

from montecarlo import (
    compute_call_parallel,
    compute_call_price,
    compute_call_vectorprice,
    default_beta,
    default_h_bar,
    default_mu,
    default_n,
    default_nu,
    default_p,
    default_S0,
)
from black_Scholes import black_scholes_call
from fpga_link import make_fpga

DEFAULT_SYMBOL = "AAPL"
HISTORY_DAYS = 120      
SELECTION_POOL = 5000   

BG = "#222222"
INK = "#ffffff"
INK_MUTED = "#a0a0a0"
GRID = "#3a3a3a"
PATH_COLOR = "#7f8fa6"
ITM_COLOR = "#9a9a9a"    
OTM_COLOR = "#4a4a4a" 

MC_IMPLEMENTATIONS = {
    "Standard":   (compute_call_price,       "#3987e5"),   # blue
    "Vectorized": (compute_call_vectorprice, "#d95926"),   # orange
    "Parallel":   (compute_call_parallel,    "#199e70"),   # aqua
}
FPGA_COLOR = "#b36ae2"     

STYLE = """
QWidget {
    background-color: #222222;
    color: #ffffff;
}

QPushButton {
    background-color: #000000;
    color: white;
    border: 1px solid #ffffff;
    padding: 5px;
    border-radius: 5px;
}

QPushButton:disabled {
    color: #777777;
    border: 1px solid #555555;
}

QLineEdit, QSpinBox, QDoubleSpinBox {
    background-color: #000000;
    border: 1px solid #ffffff;
    border-radius: 5px;
    padding: 3px;
}

QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #ffffff;
    border-radius: 3px;
    background-color: #000000;
}

QCheckBox::indicator:checked {
    background-color: #b36ae2;
}
"""


def fmt_time(seconds):
    if seconds >= 1:
        return f"{seconds:.3f} s"
    if seconds >= 1e-3:
        return f"{seconds * 1e3:.1f} ms"
    return f"{seconds * 1e6:.1f} µs"


# Fetching market data to return the last close and the daily standard deviation
def fetch_market(symbol):
    key = os.environ.get("ALPACA_API_KEY")
    secret = os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise RuntimeError("ALPACA_API_KEY / ALPACA_SECRET_KEY are not set")

    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    client = StockHistoricalDataClient(key, secret)
    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame.Day,
        start=datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS),
        feed=DataFeed.IEX,
    )
    df = client.get_stock_bars(request).df
    if df.empty:
        raise RuntimeError(f"No price data returned for {symbol}")

    closes = df["close"].to_numpy(dtype=float)
    if len(closes) < 10:
        raise RuntimeError(f"Not enough history for {symbol}")

    log_returns = np.diff(np.log(closes))
    return {
        "S0": float(closes[-1]),
        "sigma": float(log_returns.std(ddof=1)),
        "source": f"Alpaca (IEX), last {len(closes)} daily closes",
    }

# stochastic volaltility model (Need to review more on this topic)
def simulate_paths(n_paths, S0, mu, h_bar, h0, n, p, nu, rng):
    # Keeps every step
    s = np.empty((n_paths, n + 1))
    s[:, 0] = np.log(S0)
    h = np.full(n_paths, h0, dtype=float)
    for t in range(n):
        s[:, t + 1] = s[:, t] + mu + np.exp(h) * rng.standard_normal(n_paths)
        h = h_bar + p * (h - h_bar) + nu * rng.standard_normal(n_paths)
    return np.exp(s)


def formula_plot_data(params):
    """
    Black-Scholes chart data
    """
    S0, K, T = params["S0"], params["K"], params["n"]
    sigma = np.exp(params["h_bar"])
    r = -np.log(params["beta"])
    vol = sigma * np.sqrt(T)

    lo = min(S0, K) * np.exp(-3.5 * vol)
    hi = max(S0, K) * np.exp(3.5 * vol)
    grid = np.linspace(lo, hi, 200)
    value = np.array([black_scholes_call(S, K, sigma, T, r) for S in grid], dtype=float)
    payoff = np.maximum(grid - K, 0.0)

    data = {"grid": grid, "value": value, "payoff": payoff, "dist": None}

    if vol > 0:
        m = np.log(S0) + (r - sigma**2 / 2) * T
        ST = np.exp(np.linspace(m - 4 * vol, m + 4 * vol, 400))
        pdf = np.exp(-(np.log(ST) - m) ** 2 / (2 * vol**2)) / (ST * vol * np.sqrt(2 * np.pi))
        d2 = (np.log(S0 / K) + (r - sigma**2 / 2) * T) / vol
        p_itm = 0.5 * (1 + erf(d2 / np.sqrt(2)))
        data["dist"] = {"ST": ST, "pdf": pdf, "p_itm": float(p_itm)}

    return data



def monte_carlo(worker, params, M):
    #Runs the three Monte Carlo implementations and times each one, if FPGA is enabled it also times that
    
    runs = []
    total = len(MC_IMPLEMENTATIONS)
    for k, (name, (func, color)) in enumerate(MC_IMPLEMENTATIONS.items(), start=1):
        worker.progress.emit(f"Monte Carlo: running {name} ({k}/{total})...")
        start = time.perf_counter()
        price = float(func(M=M, **params))
        elapsed = time.perf_counter() - start
        runs.append({"name": name, "price": price, "elapsed": elapsed, "color": color,
                     "simulations": M})

    # FPGA calculations
    if worker.fpga is not None:
        worker.fpga_attempted = True
        try:
            fr = worker.fpga.price(params, M, worker.settings["paths"], worker.progress.emit)
            runs.append({"name": worker.fpga.name, "price": fr["price"],
                         "elapsed": fr["onchip_s"], "color": FPGA_COLOR,
                         "simulations": fr["simulations"], "fpga": fr})
        except Exception as e:
            worker.fpga_error = f"{type(e).__name__}: {e}"
    return runs

def black_scholes(worker, params, M = None):
    """Closed-form price"""

    worker.progress.emit("Black-Scholes: computing")

    start = time.perf_counter()
    sigma = np.exp(params["h_bar"])       
    r = -np.log(params["beta"])           
    price = black_scholes_call(params["S0"], params["K"], sigma, params["n"], r)
    elapsed = time.perf_counter() - start

    return [{"name": "Black-Scholes", "price": float(price), "elapsed": elapsed, "color": "#c98500"}]


PRICING_METHODS = {
    "Monte Carlo": monte_carlo,
    "Black-Scholes" : black_scholes
}

# Suggested by Claude to not let the GUI thread freeze
class PricingWorker(QThread):
    finished_ok = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, method, symbol, settings, market_cache, fpga=None):
        super().__init__()
        self.method = method
        self.symbol = symbol
        self.settings = settings
        self.market_cache = market_cache
        self.fpga = fpga                 
        self.fpga_attempted = False
        self.fpga_error = None

    def run(self):
        try:
            self.finished_ok.emit(self._price())
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")

    def _price(self):
        st = self.settings

    
        warning = None
        if self.symbol in self.market_cache:
            market = self.market_cache[self.symbol]
        else:
            self.progress.emit(f"Loading {self.symbol} market data")
            try:
                market = fetch_market(self.symbol)
                self.market_cache[self.symbol] = market
            except Exception as e:
                warning = f"Could not load {self.symbol} ({e}). Using montecarlo.py defaults."
                market = {
                    "S0": float(default_S0),
                    "sigma": float(np.exp(default_h_bar)),
                    "source": "montecarlo.py defaults",
                }
                self.symbol = f"{self.symbol} (defaults)"

        S0 = market["S0"]
        h_bar = np.log(market["sigma"])
        K = st["K"] if st["K"] > 0 else round(S0, 2)   

        params = dict(
            beta=st["beta"], mu=st["mu"], S0=S0, h_bar=h_bar, h0=h_bar,
            K=K, n=st["n"], p=st["p"], nu=st["nu"],
        )

        
        runs = PRICING_METHODS[self.method](self, params, st["M"])

        result = {
            "symbol": self.symbol,
            "method": self.method,
            "runs": runs,
            "M": st["M"],
            "S0": S0,
            "K": K,
            "sigma": market["sigma"],
            "n": st["n"],
            "source": market["source"],
            "warning": warning,
            "fpga_attempted": self.fpga_attempted,
            "fpga_error": self.fpga_error,
            "beta": st["beta"],
        }

        if not any("simulations" in run for run in runs):
            result["mode"] = "formula"
            result["formula"] = formula_plot_data(params)
            return result

        self.progress.emit("Simulating paths for the plot")
        rng = np.random.default_rng()
        pool = simulate_paths(
            max(SELECTION_POOL, st["paths"]), S0, st["mu"], h_bar, h_bar,
            st["n"], st["p"], st["nu"], rng,
        )
        payoffs = st["beta"] ** st["n"] * np.maximum(pool[:, -1] - K, 0.0)
        taken = set()
        for run in runs:
            if "fpga" in run:
                continue                 
            order = np.argsort(np.abs(payoffs - run["price"]))
            best = next(int(i) for i in order if int(i) not in taken)
            taken.add(best)
            run["path"] = best
            run["payoff"] = float(payoffs[best])

        result.update(mode="paths", pool=pool, n_plot=st["paths"])
        return result

# Main chart
class PathCanvas(FigureCanvasQTAgg):
    def __init__(self):
        self.fig = Figure(figsize=(10, 5), facecolor=BG)
        super().__init__(self.fig)
        self._layout(width_ratios=[4, 1], share_y=True)
        self.ax.text(0.5, 0.5, "Pick a pricing method to run the simulation",
                     transform=self.ax.transAxes, ha="center", va="center",
                     color=INK_MUTED, fontsize=14)
        self.hist_ax.set_visible(False)
        self.draw()

    def _layout(self, width_ratios, share_y, wspace=0.04):
        self.fig.clear()
        gs = self.fig.add_gridspec(1, 2, width_ratios=width_ratios, wspace=wspace)
        self.ax = self.fig.add_subplot(gs[0])
        self.hist_ax = self.fig.add_subplot(gs[1], sharey=self.ax if share_y else None)
        self._style_axes()

    def _style_axes(self):
        for a in (self.ax, self.hist_ax):
            a.set_facecolor(BG)
            a.tick_params(colors=INK_MUTED, labelsize=9)
            for spine in a.spines.values():
                spine.set_color(GRID)
            a.spines["top"].set_visible(False)
            a.spines["right"].set_visible(False)
            a.grid(color=GRID, linewidth=0.6, alpha=0.8)
        self.hist_ax.tick_params(labelleft=False)

    def plot(self, r):
        if r["mode"] == "formula":
            self.plot_formula(r)
            return

        self._layout(width_ratios=[4, 1], share_y=True)

        pool, K = r["pool"], r["K"]
        steps = np.arange(pool.shape[1])
        r = dict(r, runs=[run for run in r["runs"] if "fpga" not in run])   

        shown = pool[: r["n_plot"]]
        self.ax.plot(steps, shown.T, color=PATH_COLOR, lw=0.6, alpha=0.18)

        self.ax.axhline(K, color=INK_MUTED, lw=1, ls="--", label=f"Strike  \\${K:,.2f}")

        for run in r["runs"]:
            hp = pool[run["path"]]
            self.ax.plot(
                steps, hp, color=run["color"], lw=2.2,
                path_effects=[pe.Stroke(linewidth=4.5, foreground=BG), pe.Normal()],
                label=(f"{run['name']}:  \\${run['price']:,.4f}  "
                       f"in {fmt_time(run['elapsed'])}"),
            )
            self.ax.plot(steps[-1], hp[-1], "o", ms=8, color=run["color"],
                         markeredgecolor=BG, markeredgewidth=2)

        self.ax.set_xlim(0, steps[-1])

        visible = np.vstack([shown] + [pool[run["path"]] for run in r["runs"]])
        lo, hi = visible.min(), visible.max()
        span = hi - lo
        self.ax.set_ylim(lo - 0.05 * span, hi + 0.75 * span)
        self.ax.set_xlabel("Step (trading days)", color=INK_MUTED)
        self.ax.set_ylabel("Price ($)", color=INK_MUTED)
        sims = [run["simulations"] for run in r["runs"] if "simulations" in run]
        if len(r["runs"]) > 1:
            detail = f"{len(r['runs'])} methods, {sims[0]:,} simulations each" if sims \
                else f"{len(r['runs'])} methods"
        else:
            detail = f"{sims[0]:,} simulations" if sims else "closed-form formula"
        self.ax.set_title(
            f"{r['symbol']}  |  Laptop {r['method']}\n{detail}  ({r['n_plot']:,} paths shown)",
            color=INK, fontsize=12, loc="left",
        )
        leg = self.ax.legend(loc="upper left", fontsize=9, frameon=False,
                             title="Highlighted: path with payoff ≈ that method's price",
                             title_fontsize=9, alignment="left")
        leg.get_title().set_color(INK_MUTED)
        for t in leg.get_texts():
            t.set_color(INK)

        ST = pool[:, -1]
        bins = np.linspace(ST.min(), ST.max(), 50)
        self.hist_ax.hist(ST[ST <= K], bins=bins, orientation="horizontal",
                          color=OTM_COLOR, edgecolor=BG, linewidth=0.5, label="OTM")
        self.hist_ax.hist(ST[ST > K], bins=bins, orientation="horizontal",
                          color=ITM_COLOR, edgecolor=BG, linewidth=0.5, label="ITM")
        self.hist_ax.axhline(K, color=INK_MUTED, lw=1, ls="--")
        self.hist_ax.set_xlabel("Terminal price", color=INK_MUTED)
        self.hist_ax.tick_params(labelleft=False, labelbottom=False)
        hleg = self.hist_ax.legend(loc="upper right", fontsize=9, frameon=False)
        for t in hleg.get_texts():
            t.set_color(INK)

        self.fig.subplots_adjust(left=0.09, right=0.98, top=0.88, bottom=0.17)
        self.draw_idle()

    def plot_formula(self, r):
        self._layout(width_ratios=[3, 2], share_y=False, wspace=0.12)
        data, K, S0 = r["formula"], r["K"], r["S0"]
        run = r["runs"][0]
        color, price = run["color"], run["price"]

        ax = self.ax
        ax.plot(data["grid"], data["payoff"], color=INK_MUTED, lw=1, ls="--",
                label="Payoff at expiry:  max(S − K, 0)")
        ax.plot(data["grid"], data["value"], color=color, lw=2.2,
                label="Black-Scholes value today")
        ax.axvline(K, color=INK_MUTED, lw=0.8, ls=":", label=f"Strike  \\${K:,.2f}")
        ax.plot(S0, price, "o", ms=9, color=color, markeredgecolor=BG, markeredgewidth=2,
                linestyle="none",
                label=f"Today: stock \\${S0:,.2f}  →  call \\${price:,.4f}")
        ax.set_xlim(data["grid"][0], data["grid"][-1])
        ax.set_ylim(bottom=0)
        ax.set_xlabel("Stock price ($)", color=INK_MUTED)
        ax.set_ylabel("Call value ($)", color=INK_MUTED)
        ax.set_title(f"{r['symbol']}  |  Call value vs stock price ({r['n']} steps to expiry)",
                     color=INK, fontsize=12, loc="left")
        leg = ax.legend(loc="upper left", fontsize=9, frameon=False)
        for t in leg.get_texts():
            t.set_color(INK)

        hx = self.hist_ax
        dist = data["dist"]
        if dist is None:
            hx.text(0.5, 0.5, "No volatility: the expiry price is certain",
                    transform=hx.transAxes, ha="center", va="center", color=INK_MUTED)
        else:
            ST, pdf = dist["ST"], dist["pdf"]
            hx.fill_between(ST, pdf, where=ST <= K, color=OTM_COLOR, linewidth=0,
                            label="finishes below strike (worthless)")
            hx.fill_between(ST, pdf, where=ST >= K, color=ITM_COLOR, linewidth=0,
                            label="finishes above strike (pays out)")
            hx.plot(ST, pdf, color=INK_MUTED, lw=1)
            hx.axvline(K, color=INK_MUTED, lw=0.8, ls=":")
            hx.set_xlim(ST[0], ST[-1])
            hx.set_ylim(bottom=0, top=pdf.max() * 1.45)
            hx.text(0.03, 0.97, f"Chance of finishing above strike: {dist['p_itm']:.1%}",
                    transform=hx.transAxes, ha="left", va="top", color=INK, fontsize=10)
            hleg = hx.legend(loc="upper left", bbox_to_anchor=(0, 0.9), fontsize=9, frameon=False)
            for t in hleg.get_texts():
                t.set_color(INK)
        hx.set_title("Expected stock price at expiry",
                     color=INK, fontsize=11, loc="left")
        hx.set_xlabel("Stock price at expiry ($)", color=INK_MUTED)
        hx.tick_params(left=False, labelleft=False)
        hx.grid(False, axis="y")
        for a in (ax, hx):
            a.set_axisbelow(True)          

        self.fig.subplots_adjust(left=0.07, right=0.98, top=0.92, bottom=0.17)
        self.draw_idle()

# Inherit and overide plot
class FpgaCanvas(PathCanvas):

    def plot(self, r):
        self._layout(width_ratios=[3, 2], share_y=False, wspace=0.55)
        fpga_runs = [run for run in r["runs"] if "fpga" in run]

        if not fpga_runs:
            self.hist_ax.set_visible(False)
            self.ax.text(0.5, 0.5, f"FPGA run failed:\n{r['fpga_error']}", wrap=True,
                         transform=self.ax.transAxes, ha="center", va="center",
                         color=INK_MUTED, fontsize=11)
            self.ax.set_xticks([])
            self.ax.set_yticks([])
            self.ax.grid(False)
            self.draw_idle()
            return

        run = fpga_runs[0]
        fr, K = run["fpga"], r["K"]
        self._plot_paths(r, run, fr, K)
        self._plot_speed(r["runs"])
        self.fig.subplots_adjust(left=0.11, right=0.97, top=0.88, bottom=0.17)
        self.draw_idle()

    def _plot_paths(self, r, run, fr, K):
        ax = self.ax
        paths = fr["paths"]
        if paths is None or len(paths) == 0:
            ax.text(0.5, 0.5, "No paths traced (Paths to plot = 0)", transform=ax.transAxes,
                    ha="center", va="center", color=INK_MUTED)
            return
        steps = np.arange(paths.shape[1])
        ax.plot(steps, paths.T, color=PATH_COLOR, lw=0.6, alpha=0.35)
        ax.axhline(K, color=INK_MUTED, lw=1, ls="--", label=f"Strike  \\${K:,.2f}")

        disc = r["beta"] ** (paths.shape[1] - 1)
        best = int(np.argmin(np.abs(disc * np.maximum(paths[:, -1] - K, 0) - run["price"])))
        ax.plot(steps, paths[best], color=run["color"], lw=2.2,
                path_effects=[pe.Stroke(linewidth=4.5, foreground=BG), pe.Normal()],
                label=f"{run['name']}:  \\${run['price']:,.4f}  in {fmt_time(run['elapsed'])}")
        ax.plot(steps[-1], paths[best, -1], "o", ms=8, color=run["color"],
                markeredgecolor=BG, markeredgewidth=2)

        ax.set_xlim(0, steps[-1])
        lo, hi = paths.min(), paths.max()
        span = (hi - lo) or 1.0
        ax.set_ylim(lo - 0.05 * span, hi + 0.75 * span)
        ax.set_xlabel("Step (trading days)", color=INK_MUTED)
        ax.set_ylabel("Price ($)", color=INK_MUTED)
        ax.set_title(f"{r['symbol']}  |  {run['name']}\n{fr['simulations']:,} sims, {fr['lanes']} lanes, "
                     f"{len(paths)} paths traced",
                     color=INK, fontsize=12, loc="left")
        leg = ax.legend(loc="upper left", fontsize=9, frameon=False,
                        title="Highlighted: path with payoff ≈ FPGA price",
                        title_fontsize=9, alignment="left")
        leg.get_title().set_color(INK_MUTED)
        for t in leg.get_texts():
            t.set_color(INK)

    def _plot_speed(self, runs):
        bx = self.hist_ax
        bx.tick_params(labelleft=True, labelbottom=True)
        labels, y = [], 0
        baseline = runs[0]["elapsed"]
        for run in runs:
            bx.barh(y, run["elapsed"], color=run["color"], height=0.6)
            speed = f"  {fmt_time(run['elapsed'])}"
            if run is not runs[0]:
                speed += f"  ({baseline / run['elapsed']:.1f}×)"
            bx.text(run["elapsed"], y, speed, va="center", ha="left", color=INK, fontsize=9)
            labels.append(run["name"])
            y += 1
            if "fpga" in run and not run["fpga"]["emulated"]:
                wall = run["fpga"]["wall_s"]
                bx.barh(y, wall, height=0.6, facecolor="none", edgecolor=run["color"], lw=1.2)
                bx.text(wall, y, f"  {fmt_time(wall)}", va="center", ha="left",
                        color=INK_MUTED, fontsize=9)
                labels.append("  incl. JTAG")
                y += 1
        times = [run["elapsed"] for run in runs]
        bx.set_xscale("log")
        walls = [run["fpga"]["wall_s"] for run in runs if "fpga" in run]
        bx.set_xlim(min(times) / 3, max(times + walls) * 30)   # room for the labels
        bx.set_yticks(range(len(labels)))
        bx.set_yticklabels(labels, color=INK, fontsize=9)
        bx.invert_yaxis()
        bx.grid(False, axis="y")
        bx.set_xlabel("Time (log scale)", color=INK_MUTED)
        bx.set_title("Speed", color=INK, fontsize=11, loc="left")
        bx.set_axisbelow(True)

# User interface, mainly written by Claude
class OptionPricerWindow(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Option Pricer")
        self.setFont(QFont("Times", 14))

        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)

        self.market_cache = {}
        self.worker = None
        self.fpga = None             

        self.prompt = QLabel("Select a stock and a pricing method to price a European call")
        self.prompt.setAlignment(Qt.AlignCenter)
        self.prompt.setStyleSheet("font-size: 24pt")

        self.symbol_box = QLineEdit()
        self.symbol_box.setPlaceholderText(f"Ticker (blank = {DEFAULT_SYMBOL})")
        self.symbol_box.returnPressed.connect(lambda: self.run(next(iter(PRICING_METHODS))))

        self.strike_box = QDoubleSpinBox()
        self.strike_box.setRange(0, 1_000_000)
        self.strike_box.setDecimals(2)
        self.strike_box.setSpecialValueText("At the money")  
        self.n_box = self._int_box(1, 1000, default_n)
        self.m_box = self._int_box(1_000, 50_000_000, 100_000, step=10_000)
        self.paths_box = self._int_box(10, 2000, 200, step=50)

        self.mu_box = self._float_box(-1, 1, default_mu, 6)
        self.beta_box = self._float_box(0, 1, default_beta, 6)
        self.p_box = self._float_box(-1, 1, default_p, 4)
        self.nu_box = self._float_box(0, 5, default_nu, 6)

        left = QFormLayout()
        left.addRow("Stock:", self.symbol_box)
        left.addRow("Strike K:", self.strike_box)
        left.addRow("Steps n:", self.n_box)
        left.addRow("Simulations M:", self.m_box)

        right = QFormLayout()
        right.addRow("Drift μ:", self.mu_box)
        right.addRow("Discount β:", self.beta_box)
        right.addRow("Vol persistence p:", self.p_box)
        right.addRow("Vol of vol ν:", self.nu_box)
        right.addRow("Paths to plot:", self.paths_box)

        self.fpga_box = QCheckBox("Also run on the FPGA (Monte Carlo)")
        left.addRow("FPGA:", self.fpga_box)

        for box in (self.symbol_box, self.strike_box, self.n_box, self.m_box, self.paths_box,
                    self.mu_box, self.beta_box, self.p_box, self.nu_box):
            box.setFixedWidth(260)

        inputs = QHBoxLayout()
        inputs.addStretch()
        inputs.addLayout(left)
        inputs.addSpacing(40)
        inputs.addLayout(right)
        inputs.addStretch()

        self.button_row = QGridLayout()
        self.buttons = []
        names = list(PRICING_METHODS)
        for k, name in enumerate(names):
            button = QPushButton(name)
            button.clicked.connect(lambda _checked=False, l=name: self.run(l))
            if k == len(names) - 1 and k % 2 == 0:
                self.button_row.addWidget(button, 1 + k // 2, 0, 1, 2)
            else:
                self.button_row.addWidget(button, 1 + k // 2, k % 2)
            self.buttons.append(button)
        self.canvas = PathCanvas()
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.toolbar.setStyleSheet("background-color: #dddddd;")

        self.fpga_canvas = FpgaCanvas()
        self.fpga_toolbar = NavigationToolbar2QT(self.fpga_canvas, self)
        self.fpga_toolbar.setStyleSheet("background-color: #dddddd;")

        laptop_col = QVBoxLayout()
        laptop_col.addWidget(self.toolbar)
        laptop_col.addWidget(self.canvas, stretch=1)
        self.fpga_panel = QWidget()
        fpga_col = QVBoxLayout(self.fpga_panel)
        fpga_col.setContentsMargins(0, 0, 0, 0)
        fpga_col.addWidget(self.fpga_toolbar)
        fpga_col.addWidget(self.fpga_canvas, stretch=1)
        self.fpga_panel.setVisible(False)

        plots = QHBoxLayout()
        plots.addLayout(laptop_col, stretch=1)
        plots.addWidget(self.fpga_panel, stretch=1)

        self.result = QLabel("")
        self.result.setAlignment(Qt.AlignCenter)
        self.result.setWordWrap(True)
        self.result.setTextFormat(Qt.RichText)
        self.result.setStyleSheet("font-size: 14pt")

        layout = QVBoxLayout()
        layout.addWidget(self.prompt)
        layout.addLayout(inputs)
        layout.addLayout(self.button_row)
        layout.addLayout(plots, stretch=1)
        layout.addWidget(self.result)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

    def _int_box(self, lo, hi, value, step=1):
        box = QSpinBox()
        box.setRange(lo, hi)
        box.setSingleStep(step)
        box.setGroupSeparatorShown(True)
        box.setValue(value)
        return box

    def _float_box(self, lo, hi, value, decimals):
        box = QDoubleSpinBox()
        box.setDecimals(decimals)
        box.setRange(lo, hi)
        box.setSingleStep(10 ** -decimals * 10)
        box.setValue(value)
        return box

    def settings(self):
        return {
            "K": self.strike_box.value(),
            "n": self.n_box.value(),
            "M": self.m_box.value(),
            "paths": self.paths_box.value(),
            "mu": self.mu_box.value(),
            "beta": self.beta_box.value(),
            "p": self.p_box.value(),
            "nu": self.nu_box.value(),
        }

    def run(self, method):
        if self.worker is not None and self.worker.isRunning():
            return

        symbol = self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL
        st = self.settings()

        self.prompt.setText(f"Pricing {symbol} with {method}...")
        if method == "Monte Carlo" and st["M"] > 200_000:
            self.result.setText("The Standard loop is slow at this M, give it a moment.")
        for b in self.buttons:
            b.setEnabled(False)

        fpga = None
        if method == "Monte Carlo" and self.fpga_box.isChecked():
            if self.fpga is None:
                self.fpga = make_fpga()
            fpga = self.fpga

        self.worker = PricingWorker(method, symbol, st, self.market_cache, fpga)
        self.worker.progress.connect(self.prompt.setText)
        self.worker.finished_ok.connect(self.show_result)
        self.worker.failed.connect(self.show_error)
        self.worker.finished.connect(lambda: [b.setEnabled(True) for b in self.buttons])
        self.worker.start()

    # Function below was heavily assisted by Claude
    def show_result(self, r):
        runs = r["runs"]
        self.prompt.setText(f"{r['symbol']} call price ({r['method']})")
        self.canvas.plot(r)

        show_fpga = r["mode"] == "paths" and r["fpga_attempted"]
        self.fpga_panel.setVisible(show_fpga)
        fpga_run = next((run for run in runs if "fpga" in run), None)
        if show_fpga:
            self.fpga_canvas.plot(r)
            if fpga_run is not None and fpga_run["fpga"]["paths"] is not None:
                (a, b), (c, d) = self.canvas.ax.get_ylim(), self.fpga_canvas.ax.get_ylim()
                for ax in (self.canvas.ax, self.fpga_canvas.ax):
                    ax.set_ylim(min(a, c), max(b, d))
                self.canvas.draw_idle()
                self.fpga_canvas.draw_idle()

        baseline = runs[0]["elapsed"]          
        multi = len(runs) > 1                  
        rows = ""
        for run in runs:
            rows += (
                f"<tr>"
                f"<td><span style='color:{run['color']}'>&#9632;</span> {run['name']}</td>"
                f"<td align='right'>${run['price']:,.4f}</td>"
                f"<td align='right'>{fmt_time(run['elapsed'])}</td>"
            )
            if multi:
                rows += f"<td align='right'>{baseline / run['elapsed']:.1f}×</td>"
            rows += "</tr>"

        header = "<tr><th align='left'>Method</th><th>Price</th><th>Time</th>"
        if multi:
            header += f"<th>Speed-up vs {runs[0]['name']}</th>"
        header += "</tr>"
        table = f"<table cellspacing='0' cellpadding='4' align='center'>{header}{rows}</table>"

        info = ""
        if any("simulations" in run for run in runs):
            info += f"{r['M']:,} simulations each&nbsp;&nbsp;|&nbsp;&nbsp;"
        info += (
            f"S0 = ${r['S0']:,.2f}&nbsp;&nbsp;K = ${r['K']:,.2f}&nbsp;&nbsp;"
            f"daily σ = {r['sigma'] * 100:.2f}%&nbsp;&nbsp;|&nbsp;&nbsp;Data: {r['source']}"
        )
        if fpga_run is not None:
            fr = fpga_run["fpga"]
            steps = fr["simulations"] * r["n"]
            if fr["emulated"]:
                info += ("<br>FPGA (emulated, no board): time is the cycle count the "
                         f"{fr['lanes']}-lane design would need at "
                         f"{fr['clock_hz'] / 1e6:.0f} MHz")
            else:
                info += (f"<br>FPGA: {fr['lanes']} lanes @ {fr['clock_hz'] / 1e6:.1f} MHz"
                         f"&nbsp;&nbsp;|&nbsp;&nbsp;{steps:,} path-steps in "
                         f"{fr['cycles']:,} cycles = {fmt_time(fr['onchip_s'])} on chip "
                         f"({fr['steps_per_s'] / 1e6:,.0f} M steps/s)"
                         f"&nbsp;&nbsp;|&nbsp;&nbsp;{fmt_time(fr['wall_s'])} including JTAG")

        warnings = [r["warning"]]
        if fpga_run is not None:
            warnings.append(fpga_run["fpga"]["warning"])
        if r["fpga_error"]:
            warnings.append(f"FPGA run failed: {r['fpga_error']}")
        warning = "".join(f"⚠ {w}<br>" for w in warnings if w)
        self.result.setText(f"{warning}{table}{info}")

    def show_error(self, message):
        self.prompt.setText("Pricing failed")
        self.result.setText(message)

    def closeEvent(self, event):
        if self.fpga is not None:
            self.fpga.close()         
        super().closeEvent(event)


class OptionPricing(QPushButton):

    def __init__(self, text="Option Pricer", parent=None):
        super().__init__(text, parent)
        self._window = None
        self.clicked.connect(self.open)

    def open(self):
        if self._window is None:
            self._window = OptionPricerWindow()
            self._window.setAttribute(Qt.WA_DeleteOnClose)
            self._window.destroyed.connect(self.clear)
        self._window.show()
        self._window.raise_()
        self._window.activateWindow()

    def clear(self):
        self._window = None


def main():
    app = QApplication(sys.argv)
    window = OptionPricerWindow()
    window.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()