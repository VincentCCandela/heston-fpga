"""
FPGA market maker window: replay ITCH market data through the option market
maker (ITCH parser -> order book -> quotes + delta hedge -> risk checks) on
  - the Python model (always: it's the reference and makes the fills)
  - the real board over JTAG
and compare their decisions (must be identical) and their speed.

Lives next to finance_gui.py; the market-maker code is in the mm/ folder.
Run on its own:  python mm_gui.py
"""

import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "mm"))

import numpy as np
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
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
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

import mm_backends

DEFAULT_SYMBOL = "AAPL"
WORK_DIR = HERE / "mm_run"          # replay files for this run (also what the board build uses)

SRC_SYNTH = "Synthetic market"
SRC_NASDAQ = "NASDAQ ITCH 5.0 file"

BG = "#222222"
INK = "#ffffff"
INK_MUTED = "#a0a0a0"
GRID = "#3a3a3a"
PRICE_COLOR = "#7f8fa6"
FAIR_COLOR = "#c98500"      # Black-Scholes gold, as in the option pricer
BID_COLOR = "#2ecc71"       # buy / sell colours from the trading window
ASK_COLOR = "#e74c3c"
INV_COLOR = "#b36ae2"
RUN_COLORS = {"python": "#3987e5", "board": "#b36ae2"}
REJECT_NAMES = ["kill switch", "quantity", "price band", "position", "notional", "order rate"]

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

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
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

QCheckBox:disabled {
    color: #777777;
}
"""


def fmt_time(ns):
    """ns -> '87 ns' / '1.3 µs' / '4.2 ms'"""
    if ns >= 1e6:
        return f"{ns / 1e6:.1f} ms"
    if ns >= 1e3:
        return f"{ns / 1e3:.1f} µs"
    return f"{ns:.0f} ns"


def q16(x):
    return int(round(x * 65536))


# --------------------------------------------------------------------------- #
# Worker thread: prepare the replay, then run it on every chosen target
# --------------------------------------------------------------------------- #
class ReplayWorker(QThread):
    finished_ok = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, settings):
        super().__init__()
        self.s = settings

    def run(self):
        try:
            self.finished_ok.emit(self._run())
        except Exception as e:
            traceback.print_exc()
            self.failed.emit(f"{type(e).__name__}: {e}")

    def _run(self):
        s = self.s
        self.progress.emit("Building the ITCH replay...")
        frames, cfg, data = mm_backends.prepare(
            WORK_DIR, source="nasdaq" if s["source"] == SRC_NASDAQ else "synthetic",
            symbol=s["symbol"], seed=s["seed"], nbytes=s["nbytes"], itch_path=s["itch_path"],
            overrides=s["overrides"], sigma=s["sigma"], T=s["T"])

        self.progress.emit("Python model: replaying (and simulating fills)...")
        py = mm_backends.run_python(WORK_DIR, frames, cfg, data)
        py["key"] = "python"
        runs, errors = [py], []

        if s["run_board"]:
            self.progress.emit("FPGA board: running...")
            try:
                r = mm_backends.run_board(WORK_DIR, self.progress.emit)
                r["key"] = "board"
                runs.append(r)
            except Exception as e:         # the model's results are still shown
                errors.append(f"FPGA board failed: {type(e).__name__}: {e}")

        return {"cfg": cfg, "frames": len(frames), "nbytes": len(data), "runs": runs,
                "errors": errors, "history": py["history"], "fills": py["fills"],
                "rej_counts": py["rej_counts"], "expected": py["expected"],
                "symbol": s["symbol"]}


# --------------------------------------------------------------------------- #
# Plot
# --------------------------------------------------------------------------- #
class ReplayCanvas(FigureCanvasQTAgg):
    def __init__(self):
        self.fig = Figure(figsize=(12, 7), facecolor=BG)
        super().__init__(self.fig)
        ax = self.fig.add_subplot(111)
        self._style(ax)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(0.5, 0.5, "Choose a replay and press Run", transform=ax.transAxes,
                ha="center", va="center", color=INK_MUTED, fontsize=14)
        self.draw()

    @staticmethod
    def _style(ax):
        ax.set_facecolor(BG)
        ax.tick_params(colors=INK_MUTED, labelsize=9)
        for spine in ax.spines.values():
            spine.set_color(GRID)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(color=GRID, linewidth=0.6)

    @staticmethod
    def _legend(ax, **kw):
        leg = ax.legend(fontsize=9, frameon=False, **kw)
        for t in leg.get_texts():
            t.set_color(INK)

    def plot(self, r):
        self.fig.clear()
        gs = self.fig.add_gridspec(3, 2, width_ratios=[3, 2], height_ratios=[1, 1.3, 1],
                                   hspace=0.12, wspace=0.32)
        ax_s = self.fig.add_subplot(gs[0, 0])
        ax_o = self.fig.add_subplot(gs[1, 0], sharex=ax_s)
        ax_i = self.fig.add_subplot(gs[2, 0], sharex=ax_s)
        right = gs[:, 1].subgridspec(2, 1, height_ratios=[2, 1], hspace=0.45)
        ax_l = self.fig.add_subplot(right[0])
        ax_r = self.fig.add_subplot(right[1])
        for ax in (ax_s, ax_o, ax_i, ax_l, ax_r):
            self._style(ax)

        h = r["history"]
        t = np.array([row[0] for row in h])
        mid = np.array([row[1] for row in h])
        fair = np.array([row[2] for row in h])
        bid = np.array([np.nan if row[3] is None else row[3] for row in h])
        ask = np.array([np.nan if row[4] is None else row[4] for row in h])
        inv = np.array([row[5] for row in h])
        stock = np.array([row[6] for row in h])
        opt = r["cfg"]["option"]

        # stock
        ax_s.step(t, mid, where="post", color=PRICE_COLOR, lw=1.3, label="stock mid (FPGA order book)")
        ax_s.set_ylabel("Stock ($)", color=INK_MUTED)
        ax_s.set_title(f"{r['symbol']}  ${opt['K']:,.2f} call, {opt['T']} days, "
                       f"σ {opt['sigma']:.2%}/day",
                       color=INK, fontsize=11, loc="left")
        self._legend(ax_s, loc="upper left")
        ax_s.tick_params(labelbottom=False)

        # option quotes
        ax_o.step(t, ask, where="post", color=ASK_COLOR, lw=1.2, label="our ask")
        ax_o.plot(t, fair, color=FAIR_COLOR, lw=1.6, label="fair value (delta-gamma on the FPGA)")
        ax_o.step(t, bid, where="post", color=BID_COLOR, lw=1.2, label="our bid")
        ax_o.set_ylabel("Call ($)", color=INK_MUTED)
        self._legend(ax_o, loc="upper left", ncol=3)
        ax_o.tick_params(labelbottom=False)

        # inventory + hedge
        ax_i.step(t, inv, where="post", color=INV_COLOR, lw=1.4, label="option inventory (contracts)")
        ax_i.axhline(0, color=GRID, lw=0.8)
        ax_i.set_ylabel("Contracts", color=INK_MUTED)
        ax_i.set_xlabel("Market time (s)", color=INK_MUTED)
        ax_h = ax_i.twinx()
        ax_h.step(t, stock, where="post", color=PRICE_COLOR, lw=1.0, alpha=0.8, label="stock hedge (shares)")
        ax_h.tick_params(colors=INK_MUTED, labelsize=9)
        for spine in ax_h.spines.values():
            spine.set_visible(False)
        ax_h.set_ylabel("Shares", color=INK_MUTED)
        lim = max(1, np.abs(inv).max()) * 1.2
        ax_i.set_ylim(-lim, lim)
        hl = max(1, np.abs(stock).max()) * 1.2
        ax_h.set_ylim(-hl, hl)
        lines = ax_i.get_lines()[:1] + ax_h.get_lines()[:1]
        leg = ax_i.legend(lines, [l.get_label() for l in lines], loc="upper left", fontsize=9,
                          frameon=False, ncol=2)
        for tx in leg.get_texts():
            tx.set_color(INK)
        if len(t):
            ax_s.set_xlim(t[0], t[-1])
        for ax, ys in ((ax_s, [mid]), (ax_o, [fair, bid, ask])):
            lo = np.nanmin([np.nanmin(y) for y in ys])
            hi = np.nanmax([np.nanmax(y) for y in ys])
            span = (hi - lo) or 1.0
            ax.set_ylim(lo - 0.05 * span, hi + 0.6 * span)     # room for the legend
        ax_i.set_ylim(-lim, lim * 1.8)
        ax_h.set_ylim(-hl, hl * 1.8)

        self._plot_latency(ax_l, r["runs"])
        self._plot_rejects(ax_r, r["rej_counts"])
        self.fig.subplots_adjust(left=0.06, right=0.97, top=0.93, bottom=0.09)
        self.draw_idle()

    def _plot_latency(self, ax, runs):
        """Filled bar: typical tick-to-order. Hollow bar: worst case."""
        labels, y, xs = [], 0, []
        for run in runs:
            c = RUN_COLORS[run["key"]]
            typ, worst = run["typical_ns"], run["worst_ns"]
            ax.barh(y, typ, color=c, height=0.6)
            ax.text(typ, y, f"  {fmt_time(typ)} {run['typical_label']}", va="center",
                    ha="left", color=INK, fontsize=9)
            labels.append(run["name"])
            y += 1
            ax.barh(y, worst, height=0.6, facecolor="none", edgecolor=c, lw=1.2)
            ax.text(worst, y, f"  {fmt_time(worst)}", va="center", ha="left",
                    color=INK_MUTED, fontsize=9)
            labels.append("   worst")
            y += 1
            xs += [typ, worst]
        ax.set_xscale("log")
        ax.set_xlim(max(1, min(xs) / 3), max(xs) * 40)
        ax.set_yticks(range(len(labels)))
        ax.set_yticklabels(labels, color=INK, fontsize=9)
        ax.set_ylim(max(len(labels), 4) - 0.5, -0.5)      # top-down, bars stay thin
        ax.grid(False, axis="y")
        ax.set_xlabel("log scale", color=INK_MUTED)
        ax.set_title("Tick-to-order: ITCH message in → order out", color=INK, fontsize=11, loc="left")

    def _plot_rejects(self, ax, counts):
        y = np.arange(len(REJECT_NAMES))
        ax.barh(y, counts, color=ASK_COLOR, height=0.6)
        for i, n in enumerate(counts):
            ax.text(n, i, f"  {n:,}", va="center", ha="left", color=INK, fontsize=9)
        ax.set_yticks(y)
        ax.set_yticklabels(REJECT_NAMES, color=INK, fontsize=9)
        ax.invert_yaxis()
        ax.grid(False, axis="y")
        ax.set_xlim(0, max(1, max(counts)) * 1.3)
        ax.set_title("Rejected by the risk gate", color=INK, fontsize=11, loc="left")


# --------------------------------------------------------------------------- #
# Window
# --------------------------------------------------------------------------- #
class MarketMakerWindow(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("FPGA Market Maker")
        self.setFont(QFont("Times", 14))
        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)
        self.worker = None

        self.prompt = QLabel("Replay market data through the FPGA option market maker")
        self.prompt.setAlignment(Qt.AlignCenter)
        self.prompt.setStyleSheet("font-size: 24pt")

        # ----- Data -----
        self.source_box = QComboBox()
        self.source_box.addItems([SRC_SYNTH, SRC_NASDAQ])
        self.file_box = QLineEdit()
        self.file_box.setPlaceholderText("e.g. 01302020.NASDAQ_ITCH50.gz")
        self.browse = QPushButton("Browse...")
        self.browse.clicked.connect(self.pick_file)
        file_row = QHBoxLayout()
        file_row.addWidget(self.file_box)
        file_row.addWidget(self.browse)
        self.file_widget = QWidget()
        self.file_widget.setLayout(file_row)
        file_row.setContentsMargins(0, 0, 0, 0)
        self.file_widget.setEnabled(False)
        self.source_box.currentTextChanged.connect(
            lambda t: (self.file_widget.setEnabled(t == SRC_NASDAQ),
                       self.seed_box.setEnabled(t == SRC_SYNTH)))
        self.symbol_box = QLineEdit()
        self.symbol_box.setPlaceholderText(f"Ticker (blank = {DEFAULT_SYMBOL})")
        self.seed_box = self._int_box(1, 10_000, 1)
        self.bytes_box = self._int_box(2_000, 65_000, 60_000, step=5_000)
        self.bytes_box.setSuffix(" bytes")
        self.sigma_box = self._float_box(0.001, 0.2, 0.015, 4, 0.001)
        self.days_box = self._int_box(1, 500, 20)

        # ----- Quoting -----
        self.spread_box = self._float_box(0.0, 5.0, 0.05, 3, 0.01, "$ ")
        self.skew_box = self._float_box(0.0, 1.0, 0.004, 4, 0.001, "$ ")
        self.size_box = self._int_box(1, 1000, 5)
        self.inv_box = self._int_box(1, 10_000, 40)
        self.hedge_box = self._int_box(1, 100_000, 300)
        self.hedge_box.setSuffix(" shares")

        # ----- Risk -----
        self.maxpos_box = self._int_box(1, 10_000, 30)
        self.maxqty_box = self._int_box(1, 10_000, 20)
        self.band_box = self._float_box(0.01, 100.0, 0.50, 2, 0.05, "$ ")
        self.burst_box = self._int_box(1, 255, 8)
        self.refill_box = self._int_box(1, 1_000_000, 120, step=10)
        self.refill_box.setSuffix(" clocks")
        self.kill_box = QCheckBox("Kill switch on")

        # ----- Where to run -----
        self.py_box = QCheckBox("Python model (reference)")
        self.py_box.setChecked(True)
        self.py_box.setEnabled(False)
        self.board_box = QCheckBox("FPGA board over JTAG")

        col1 = QFormLayout()
        col1.addRow("Data:", self.source_box)
        col1.addRow("ITCH file:", self.file_widget)
        col1.addRow("Stock:", self.symbol_box)
        col1.addRow("Seed:", self.seed_box)
        col1.addRow("Replay size:", self.bytes_box)
        col1.addRow("Option σ (daily):", self.sigma_box)
        col1.addRow("Days to expiry:", self.days_box)

        col2 = QFormLayout()
        col2.addRow("Half-spread:", self.spread_box)
        col2.addRow("Skew per contract:", self.skew_box)
        col2.addRow("Quote size:", self.size_box)
        col2.addRow("Max inventory:", self.inv_box)
        col2.addRow("Hedge above:", self.hedge_box)

        col3 = QFormLayout()
        col3.addRow("Max option position:", self.maxpos_box)
        col3.addRow("Max order size:", self.maxqty_box)
        col3.addRow("Price band:", self.band_box)
        col3.addRow("Order burst:", self.burst_box)
        col3.addRow("Refill 1 order per:", self.refill_box)
        col3.addRow("", self.kill_box)

        col4 = QFormLayout()
        col4.addRow("Run on:", self.py_box)
        col4.addRow("", self.board_box)

        for box in (self.source_box, self.file_widget, self.symbol_box, self.seed_box,
                    self.bytes_box, self.sigma_box, self.days_box, self.spread_box,
                    self.skew_box, self.size_box, self.inv_box, self.hedge_box,
                    self.maxpos_box, self.maxqty_box, self.band_box, self.burst_box,
                    self.refill_box):
            box.setFixedWidth(230)

        inputs = QHBoxLayout()
        inputs.addStretch()
        for k, col in enumerate((col1, col2, col3, col4)):
            if k:
                inputs.addSpacing(30)
            inputs.addLayout(col)
        inputs.addStretch()

        # ----- Run -----
        self.button_row = QGridLayout()
        self.run_button = QPushButton("Run replay")
        self.run_button.clicked.connect(self.run)
        self.button_row.addWidget(self.run_button, 0, 0)

        # ----- Plot + results -----
        self.canvas = ReplayCanvas()
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.toolbar.setStyleSheet("background-color: #dddddd;")

        self.result = QLabel("")
        self.result.setAlignment(Qt.AlignCenter)
        self.result.setWordWrap(True)
        self.result.setTextFormat(Qt.RichText)
        self.result.setStyleSheet("font-size: 14pt")

        layout = QVBoxLayout()
        layout.addWidget(self.prompt)
        layout.addLayout(inputs)
        layout.addLayout(self.button_row)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, stretch=1)
        layout.addWidget(self.result)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

    # small helpers for spin boxes (same as the option pricer)
    def _int_box(self, lo, hi, value, step=1):
        box = QSpinBox()
        box.setRange(lo, hi)
        box.setSingleStep(step)
        box.setGroupSeparatorShown(True)
        box.setValue(value)
        return box

    def _float_box(self, lo, hi, value, decimals, step, prefix=""):
        box = QDoubleSpinBox()
        box.setDecimals(decimals)
        box.setRange(lo, hi)
        box.setSingleStep(step)
        box.setValue(value)
        if prefix:
            box.setPrefix(prefix)
        return box

    def pick_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "NASDAQ ITCH 5.0 file", "",
                                              "ITCH files (*.gz *ITCH*);;All files (*)")
        if path:
            self.file_box.setText(path)

    def settings(self):
        return {
            "source": self.source_box.currentText(),
            "itch_path": self.file_box.text().strip() or None,
            "symbol": self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL,
            "seed": self.seed_box.value(),
            "nbytes": self.bytes_box.value(),
            "sigma": self.sigma_box.value(),
            "T": self.days_box.value(),
            "overrides": {
                "half_spread": q16(self.spread_box.value()),
                "skew": q16(self.skew_box.value()),
                "quote_size": self.size_box.value(),
                "max_inv": self.inv_box.value(),
                "hedge_thresh": self.hedge_box.value(),
                "max_pos_opt": self.maxpos_box.value(),
                "max_qty_opt": self.maxqty_box.value(),
                "band_opt": int(round(self.band_box.value() * 10000)),
                "burst": self.burst_box.value(),
                "refill": self.refill_box.value(),
                "kill": int(self.kill_box.isChecked()),
            },
            "run_board": self.board_box.isChecked(),
        }

    def run(self):
        if self.worker is not None and self.worker.isRunning():
            return
        s = self.settings()
        if s["source"] == SRC_NASDAQ and not (s["itch_path"] and Path(s["itch_path"]).is_file()):
            self.result.setText("Pick a NASDAQ ITCH 5.0 file first (or use the synthetic market).")
            return
        self.prompt.setText(f"Replaying {s['symbol']}...")
        self.run_button.setEnabled(False)
        self.worker = ReplayWorker(s)
        self.worker.progress.connect(self.prompt.setText)
        self.worker.finished_ok.connect(self.show_result)
        self.worker.failed.connect(self.show_error)
        self.worker.finished.connect(lambda: self.run_button.setEnabled(True))
        self.worker.start()

    def show_error(self, message):
        self.prompt.setText("Replay failed")
        self.result.setText(message)

    def show_result(self, r):
        self.prompt.setText(f"{r['symbol']}  |  FPGA option market maker replay")
        self.canvas.plot(r)
        exp = r["expected"]

        rows = ""
        for run in r["runs"]:
            if run["key"] == "python":
                same = "reference"
            elif run["match"]:
                same = "<span style='color:#2ecc71'>✓ same as model</span>"
            else:
                same = "<span style='color:#e74c3c'>✗ differ (rebuild from mm_run?)</span>"
            if run["key"] == "board":
                lo, avg, hi = run["clocks"]
                lat = f"{lo}–{hi} clocks ({fmt_time(run['best_ns'])}–{fmt_time(run['worst_ns'])})"
            else:
                lat = f"{fmt_time(run['typical_ns'])} median, {fmt_time(run['worst_ns'])} worst"
            rows += (f"<tr><td><span style='color:{RUN_COLORS[run['key']]}'>&#9632;</span> "
                     f"{run['name']}</td>"
                     f"<td align='right'>{run['n_acc']:,}</td><td align='right'>{run['n_rej']:,}</td>"
                     f"<td align='right'>{run['hash']:08x}</td><td align='center'>{same}</td>"
                     f"<td align='right'>{lat}</td>"
                     f"<td align='right'>{run['msgs_per_s'] / 1e6:,.2f} M/s</td></tr>")
        header = ("<tr><th align='left'>Run on</th><th>Accepted</th><th>Rejected</th>"
                  "<th>Order hash</th><th>Decisions</th><th>Tick-to-order</th>"
                  "<th>Messages/s</th></tr>")
        table = f"<table cellspacing='0' cellpadding='4' align='center'>{header}{rows}</table>"

        cfg = r["cfg"]
        sep = "&nbsp;&nbsp;|&nbsp;&nbsp;"
        info = (f"{r['frames']:,} messages ({r['nbytes']:,} bytes){sep}{len(r['fills'])} option fills"
                f"{sep}final inventory {exp['inv']:+d} contracts, stock {exp['stock_pos']:+,d} shares"
                f"{sep}S_ref ${cfg['option']['S_ref']:,.2f}, C_ref ${cfg['option']['C_ref']:,.4f}, "
                f"Δ {cfg['option']['delta']:.3f}"
                f"<br>Book: {exp['n_miss']} unknown orders, {exp['n_collide']} table collisions, "
                f"{exp['n_dropped']} levels past 16 dropped{sep}"
                f"Replay files in {WORK_DIR} (build the board's bitstream from these)")
        warn = "".join(f"⚠ {e}<br>" for e in r["errors"])
        self.result.setText(f"{warn}{table}{info}")


def main():
    app = QApplication(sys.argv)
    window = MarketMakerWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
