"""
Trading algorithms window: live trades and quotes from Alpaca (IEX) with a choice of
  - Live Price               (liveplot.py)
  - Moving Average Crossover (MovingAvg.py: buy when MA5 crosses above MA25,
                              sell when it crosses below)
  - Moving Avg Buy Only      (buy when MA5 crosses 0.05% above MA25, then only
                              sell at the take-profit or stop-loss price)
  - Order-Book Imbalance     (hft_signals.obi: lean with the heavier queue)
  - Trade-Flow Momentum      (hft_signals.trade_flow: follow aggressive volume)
  - Pairs Z-Score            (hft_signals.pairs_z: trade the spread vs a 2nd stock)
  - ETF vs Basket            (hft_signals.etf_arb: ETF price vs its holdings)
  - Market Maker (A-S)       (hft_signals.as_params / as_quote: Avellaneda-Stoikov quotes)
  - Options Chain Checks     (hft_signals.chain_check: parity / strike order / butterflies)

"Run on FPGA" mirrors every hft_signals call to the signals engine on the
board (fpga_signals.py) and checks that the board gives the same answers.

When the market is closed, "Replay last session" downloads the last N minutes
of the most recent regular session (trades and quotes, IEX) and plays them
through the same handlers as the live stream, sped up, so every strategy runs.

Every strategy paper-trades in the background, so you can switch between
them and compare their P&L.

The hft_signals functions run on every trade or quote as it arrives (in the
stream thread), exactly as they would on the FPGA. The moving-average
strategies still run on 1-second bars in the GUI timer.
"""

import math
import os
import threading
import time
from collections import deque
from types import SimpleNamespace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QDoubleSpinBox,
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
import matplotlib.dates as mdates
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

import fpga_signals as fs
from hft_signals import as_params, as_quote, chain_check, etf_arb, obi, pairs_z, trade_flow

DEFAULT_SYMBOL = "AAPL"
FAST = 5              # fast moving average window (seconds of trades)
SLOW = 25             # slow moving average window
BAND = 0.0005         # Buy Only: MA5 must be 0.05% above MA25 to buy
TAKE_PROFIT = 0.001   # Buy Only: sell once price is 0.10% above the last buy price
STOP_LOSS = 0.005     # Buy Only: fail-safe, sell if price falls 0.50% below the last buy
MAX_POINTS = 1800
REFRESH_MS = 500
NY = ZoneInfo("America/New_York")

# ----- hft_signals settings -----
SIGNAL_POINTS = 5000          # history kept for the signal plots
OBI_THRESHOLD = 0.3           # lean when |imbalance| > 0.3
OBI_MIN_HOLD_S = 2.0          # don't flip the OBI position more often than this
FLOW_BUCKETS = 16
FLOW_BUCKET_S = 1.0           # 16 buckets x 1 s = 16-second window
FLOW_TH = 2000                # shares of net aggressive volume (IEX only sees part of the market)
PAIR_SYMBOL = "MSFT"          # default second stock for the pairs strategy
ETF_SYMBOL = "QQQ"
ETF_HOLDINGS = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "AVGO", "GOOGL", "TSLA"]
ETF_DIV = 1000                # "creation unit" size used for the integer weights
ETF_TH_FRAC = 0.0005          # trade when the basis is more than 5 bps of the ETF price
AS_GAMMA = 0.01               # risk aversion (per cent of inventory risk)
AS_K = 1.5                    # order-arrival decay
AS_HORIZON_S = 60             # rolling horizon tau, seconds
AS_QMAX = 5                   # inventory limit, shares
AS_SIGMA_DEFAULT = 2.0        # cents per sqrt(second), until there's enough data
OPT_STRIKES = 8               # strikes checked around the money
OPT_TOL = 25                  # parity tolerance, cents (American options + dividends: keep it loose)
OPT_POLL_S = 10               # seconds between option chain snapshots
OPT_FEED = "indicative"       # free plan; use "opra" if your Alpaca plan includes it
RISK_FREE = 0.04
REPLAY_MINUTES = 30           # replay the last 30 minutes of the session...
REPLAY_SPEED = 10.0           # ...at 10x, so it takes 3 minutes

BG = "#222222"
INK = "#ffffff"
INK_MUTED = "#a0a0a0"
GRID = "#3a3a3a"
PRICE_COLOR = "#7f8fa6"
MA5_COLOR = "#f5a623"
MA25_COLOR = "#4c9be8"
BUY_COLOR = "#2ecc71"
SELL_COLOR = "#e74c3c"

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

QPushButton:checked {
    background-color: #ffffff;
    color: #000000;
}

QLineEdit, QDoubleSpinBox, QSpinBox {
    background-color: #000000;
    border: 1px solid #ffffff;
    border-radius: 5px;
    padding: 3px;
}
"""

LIVE = "Live Price"
CROSSOVER = "Moving Average Crossover"
BUY_ONLY = "Moving Avg Buy Only"
OBI_ALGO = "Order-Book Imbalance"
FLOW_ALGO = "Trade-Flow Momentum"
PAIRS_ALGO = "Pairs Z-Score"
ETF_ALGO = "ETF vs Basket"
MM_ALGO = "Market Maker (A-S)"
CHAIN_ALGO = "Options Chain Checks"
ALGORITHMS = [LIVE, CROSSOVER, BUY_ONLY, OBI_ALGO, FLOW_ALGO, PAIRS_ALGO, ETF_ALGO,
              MM_ALGO, CHAIN_ALGO]
SIGNAL_ALGOS = {OBI_ALGO, FLOW_ALGO, PAIRS_ALGO, ETF_ALGO, MM_ALGO, CHAIN_ALGO}


# --------------------------------------------------------------------------- #
# Signal functions
# --------------------------------------------------------------------------- #
def moving_averages(y):
    s = pd.Series(y)
    return s.rolling(FAST).mean(), s.rolling(SLOW).mean()


def moving_avg_crossover(y):
    """
    Original MovingAvg.py logic:
      buy  when MA5 crosses above MA25
      sell when MA5 crosses below MA25
    Returns (ma5, ma25, buy, sell) with buy/sell as boolean arrays.
    """
    ma5, ma25 = moving_averages(y)
    diff = ma5 - ma25

    buy = ((diff > 0) & (diff.shift(1) <= 0)).to_numpy(copy=True)
    sell = ((diff < 0) & (diff.shift(1) >= 0)).to_numpy(copy=True)
    buy[-1] = sell[-1] = False   # last second is still forming
    return ma5, ma25, buy, sell


def moving_avg_buy_only(y):
    """
    Buy signal only: MA5 has to get BAND (0.05%) above MA25 after having been
    BAND below it. Selling is handled by the take-profit / stop-loss levels.
    Returns (ma5, ma25, buy, state) where state is +1 (MA trend up),
    -1 (down) or NaN (not decided yet).
    """
    ma5, ma25 = moving_averages(y)
    rel = (ma5 - ma25) / ma25            # gap as a fraction of price

    state = pd.Series(np.nan, index=rel.index)
    state[rel > BAND] = 1
    state[rel < -BAND] = -1
    state = state.ffill()                # inside the band: keep previous state

    prev = state.shift(1)
    buy = ((state == 1) & (prev == -1)).to_numpy(copy=True)
    buy[-1] = False   # last second is still forming
    return ma5, ma25, buy, state


def cents(price):
    """Alpaca prices are floats in dollars; hft_signals works in integer cents."""
    return int(round(price * 100))


def parse_occ(symbol):
    """'AAPL251219C00230000' -> (date(2025,12,19), 'C', 230.0)."""
    tail = symbol[-15:]
    expiry = datetime.strptime(tail[:6], "%y%m%d").date()
    return expiry, tail[6], int(tail[7:]) / 1000


# --------------------------------------------------------------------------- #
# Paper trading accounts
# --------------------------------------------------------------------------- #
class PaperTrader:
    """1 share, long only (the moving-average strategies)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.position = 0             # 0 = flat, 1 = holding one share
        self.entry_price = None
        self.realized = 0.0           # $ per share from closed trades
        self.realized_pct = 0.0       # sum of % returns from closed trades
        self.closed_trades = 0
        self.wins = 0
        self.stops = 0                # trades closed by a stop-loss
        self.last_checked_x = -np.inf # last completed second already processed
        self.buy_marks = []           # (time, price) of trades actually taken
        self.sell_marks = []
        self.stop_marks = []

    def new_seconds(self, x):
        """Indexes of completed seconds not processed yet (the last one is still forming)."""
        return np.where(x[:-1] > self.last_checked_x)[0]

    def buy(self, t, price):
        self.position = 1
        self.entry_price = price
        self.buy_marks.append((t, price))

    def sell(self, t, price, stopped=False):
        profit = price - self.entry_price
        self.realized += profit
        self.realized_pct += profit / self.entry_price
        self.closed_trades += 1
        self.wins += profit > 0
        self.position = 0
        self.entry_price = None
        if stopped:
            self.stops += 1
            self.stop_marks.append((t, price))
        else:
            self.sell_marks.append((t, price))

    def pnl(self, last_price):
        """(total, unrealized) in $."""
        unrealized = (last_price - self.entry_price
                      if self.position == 1 and last_price is not None else 0.0)
        return self.realized + unrealized, unrealized


class LongShortTrader:
    """1 unit, long (+1), flat (0) or short (-1). Used by the hft_signals strategies.

    The "price" is whatever the strategy trades: the stock for OBI and flow,
    the spread for pairs, the basis for ETF vs basket. buy_px / sell_px let a
    strategy pay the spread (buy at the ask, sell at the bid).
    """

    def __init__(self, pct=True):
        self.pct = pct                # % returns only make sense for a stock price
        self.reset()

    def reset(self):
        self.position = 0
        self.entry_price = None
        self.mark = None              # latest price of the traded series
        self.realized = 0.0
        self.realized_pct = 0.0
        self.closed_trades = 0
        self.wins = 0
        self.stops = 0
        self.last_change = -1e9       # event time (days) of the last position change
        self.buy_marks = []
        self.sell_marks = []
        self.stop_marks = []

    def target(self, t, pos, buy_px, sell_px):
        """Move to position pos, buying at buy_px and selling at sell_px."""
        if pos == self.position:
            return
        if self.position != 0:                              # close what we have
            exit_px = sell_px if self.position == 1 else buy_px
            profit = (exit_px - self.entry_price) * self.position
            self.realized += profit
            if self.pct and self.entry_price:
                self.realized_pct += profit / abs(self.entry_price)
            self.closed_trades += 1
            self.wins += profit > 0
            (self.sell_marks if self.position == 1 else self.buy_marks).append((t, exit_px))
        if pos != 0:                                        # open the new side
            self.entry_price = buy_px if pos == 1 else sell_px
            (self.buy_marks if pos == 1 else self.sell_marks).append((t, self.entry_price))
        else:
            self.entry_price = None
        self.position = pos
        self.last_change = t

    def pnl(self, _last_price=None):
        unrealized = ((self.mark - self.entry_price) * self.position
                      if self.position != 0 and self.mark is not None else 0.0)
        return self.realized + unrealized, unrealized


class MarketMakerAccount:
    """Inventory and cash for the Avellaneda-Stoikov quotes (1-share fills)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.q = 0                    # shares held (negative = short)
        self.cash = 0                 # cents
        self.mark = None              # mid, cents
        self.closed_trades = 0        # fills
        self.wins = 0
        self.position = 0
        self.buy_marks = []
        self.sell_marks = []
        self.stop_marks = []

    def fill(self, t, side, px):
        if side > 0:
            self.q += 1
            self.cash -= px
            self.buy_marks.append((t, px / 100))
        else:
            self.q -= 1
            self.cash += px
            self.sell_marks.append((t, px / 100))
        self.closed_trades += 1

    def pnl(self, _last_price=None):
        if self.mark is None:
            return self.cash / 100, 0.0
        inventory_value = self.q * self.mark / 100
        return self.cash / 100 + inventory_value, inventory_value


# --------------------------------------------------------------------------- #
# Window
# --------------------------------------------------------------------------- #
class TradingWindow(QMainWindow):
    stream_error = Signal(str)
    replay_status = Signal(str)
    fpga_status = Signal(str)
    fpga_ready = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Trading Algorithms")
        self.setFont(QFont("Times", 14))

        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)

        # Shared trade buffer (filled by the stream thread, read by the timer).
        # RLock: the stream handlers hold it while calling add_trade.
        self.times = deque(maxlen=MAX_POINTS)
        self.prices = deque(maxlen=MAX_POINTS)
        self.lock = threading.RLock()
        self.last_sec = None

        self.stream = None
        self.stream_id = 0          # trades from an old stream are ignored
        self.symbol = None
        self.pair_symbol = None
        self.algorithm = ALGORITHMS[0]
        self.replaying = False
        self.replay_now = None      # timestamp (s) of the event being replayed
        self.fpga = None            # FpgaMirror while "Run on FPGA" is on
        self.fpga_sent = {}         # config registers already sent this session

        # One paper account per strategy
        self.traders = {
            CROSSOVER: PaperTrader(),
            BUY_ONLY: PaperTrader(),
            OBI_ALGO: LongShortTrader(),
            FLOW_ALGO: LongShortTrader(),
            PAIRS_ALGO: LongShortTrader(pct=False),
            ETF_ALGO: LongShortTrader(pct=False),
            MM_ALGO: MarketMakerAccount(),
        }
        self.reset_signals()

        self.prompt = QLabel("Select a stock and a trading algorithm")
        self.prompt.setAlignment(Qt.AlignCenter)
        self.prompt.setStyleSheet("font-size: 24pt")

        # ----- Stock input -----
        self.symbol_box = QLineEdit()
        self.symbol_box.setPlaceholderText(f"Ticker (blank = {DEFAULT_SYMBOL}), press Enter")
        self.symbol_box.setFixedWidth(360)
        self.symbol_box.returnPressed.connect(self.start_stream)

        stock_row = QHBoxLayout()
        stock_row.addStretch()
        stock_row.addWidget(QLabel("Stock:"))
        stock_row.addWidget(self.symbol_box)

        # ----- Replay of the last session (for when the market is closed) -----
        self.replay_button = QPushButton("Replay last session")
        self.replay_button.clicked.connect(self.toggle_replay)
        self.replay_minutes = QSpinBox()
        self.replay_minutes.setRange(1, 390)
        self.replay_minutes.setValue(REPLAY_MINUTES)
        self.replay_minutes.setPrefix("last ")
        self.replay_minutes.setSuffix(" min")
        self.replay_speed = QDoubleSpinBox()
        self.replay_speed.setRange(1.0, 200.0)
        self.replay_speed.setDecimals(0)
        self.replay_speed.setValue(REPLAY_SPEED)
        self.replay_speed.setPrefix("at ")
        self.replay_speed.setSuffix("x")
        stock_row.addSpacing(30)
        stock_row.addWidget(self.replay_button)
        stock_row.addWidget(self.replay_minutes)
        stock_row.addWidget(self.replay_speed)

        # ----- FPGA -----
        self.fpga_button = QPushButton("Run on FPGA")
        self.fpga_button.setCheckable(True)
        self.fpga_button.toggled.connect(self.toggle_fpga)
        stock_row.addSpacing(30)
        stock_row.addWidget(self.fpga_button)
        stock_row.addStretch()

        # ----- Buy Only settings (only shown for that algorithm) -----
        self.tp_box = self._percent_box(0.01, 20.0, TAKE_PROFIT * 100)
        self.sl_box = self._percent_box(0.01, 50.0, STOP_LOSS * 100)
        self.sl_box.setPrefix("-")

        settings_row = QHBoxLayout()
        settings_row.addStretch()
        settings_row.addWidget(QLabel("Take-profit above last buy:"))
        settings_row.addWidget(self.tp_box)
        settings_row.addSpacing(30)
        settings_row.addWidget(QLabel("Stop-loss below last buy:"))
        settings_row.addWidget(self.sl_box)
        settings_row.addStretch()
        self.settings_widget = QWidget()
        self.settings_widget.setLayout(settings_row)
        self.settings_widget.setVisible(False)

        # ----- Pairs setting (only shown for that algorithm) -----
        self.pair_box = QLineEdit()
        self.pair_box.setPlaceholderText(f"Second stock (blank = {PAIR_SYMBOL}), press Enter")
        self.pair_box.setFixedWidth(360)
        self.pair_box.returnPressed.connect(self.start_stream)
        pair_row = QHBoxLayout()
        pair_row.addStretch()
        pair_row.addWidget(QLabel("Pair with:"))
        pair_row.addWidget(self.pair_box)
        pair_row.addStretch()
        self.pair_widget = QWidget()
        self.pair_widget.setLayout(pair_row)
        self.pair_widget.setVisible(False)

        # ----- Algorithm buttons (two per row, an odd last one spans both) -----
        self.button_row = QGridLayout()
        self.buttons = {}
        for n, name in enumerate(ALGORITHMS):
            button = QPushButton(name)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, l=name: self.select_algorithm(l))
            row, col = divmod(n, 2)
            if n == len(ALGORITHMS) - 1 and col == 0:
                self.button_row.addWidget(button, row, 0, 1, 2)
            else:
                self.button_row.addWidget(button, row, col)
            self.buttons[name] = button
        self.buttons[self.algorithm].setChecked(True)

        # ----- Plot -----
        self.fig = Figure(figsize=(10, 5), facecolor=BG)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.ax = self.fig.add_subplot(111)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.toolbar.setStyleSheet("background-color: #dddddd;")
        self._setup_axes()
        self._setup_signal_axes()

        self.status = QLabel("")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size: 14pt")
        self.stream_error.connect(self.show_stream_error)
        self.replay_status.connect(self.show_replay_status)
        self.fpga_status.connect(lambda m: self.fpga_label.setText(m))
        self.fpga_ready.connect(self.on_fpga_ready)
        self.fpga_label = QLabel("")
        self.fpga_label.setAlignment(Qt.AlignCenter)
        self.fpga_label.setWordWrap(True)
        self.fpga_label.setStyleSheet("font-size: 12pt; color: #a0a0a0")
        self.fpga_label.setVisible(False)
        self.base_status = ""

        # ----- Profit accumulator (bottom of the window) -----
        self.pnl_label = QLabel("")
        self.pnl_label.setAlignment(Qt.AlignCenter)
        self.pnl_label.setTextFormat(Qt.RichText)
        self.pnl_label.setWordWrap(True)
        self.pnl_label.setStyleSheet(
            "font-size: 18pt; border: 1px solid #ffffff; border-radius: 5px; padding: 8px;"
        )
        reset_button = QPushButton("Reset P&&L")   # && shows a single & on a button
        reset_button.clicked.connect(self.reset_pnl)

        pnl_row = QHBoxLayout()
        pnl_row.addWidget(self.pnl_label, stretch=1)
        pnl_row.addWidget(reset_button)

        layout = QVBoxLayout()
        layout.addWidget(self.prompt)
        layout.addLayout(stock_row)
        layout.addWidget(self.settings_widget)
        layout.addWidget(self.pair_widget)
        layout.addLayout(self.button_row)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, stretch=1)
        layout.addWidget(self.status)
        layout.addWidget(self.fpga_label)
        layout.addLayout(pnl_row)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.reset_pnl()

        # Redraw on a timer, like FuncAnimation in the original scripts
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_plot)
        self.timer.start(REFRESH_MS)

        self.start_stream()

    def _percent_box(self, lo, hi, value):
        box = QDoubleSpinBox()
        box.setRange(lo, hi)
        box.setDecimals(2)
        box.setSingleStep(0.05)
        box.setSuffix(" %")
        box.setValue(value)
        return box

    # ------------------------------------------------------------------ #
    # Plot setup
    # ------------------------------------------------------------------ #
    def _setup_axes(self):
        ax = self.ax
        ax.set_facecolor(BG)
        ax.tick_params(colors=INK_MUTED, labelsize=9)
        for spine in ax.spines.values():
            spine.set_color(GRID)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(color=GRID, linewidth=0.6)
        ax.xaxis_date(tz=NY)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S", tz=NY))
        ax.set_xlabel("Time (New York)", color=INK_MUTED)
        ax.set_ylabel("Price ($)", color=INK_MUTED)

        (self.line,) = ax.plot([], [], lw=1.5, color=PRICE_COLOR, label="price")
        (self.ma5_line,) = ax.plot([], [], lw=1.2, color=MA5_COLOR, label=f"MA{FAST}")
        (self.ma25_line,) = ax.plot([], [], lw=1.2, color=MA25_COLOR, label=f"MA{SLOW}")
        (self.buy_pts,) = ax.plot([], [], "^", color=BUY_COLOR, markersize=10,
                                  markeredgecolor=BG, label="buy")
        (self.sell_pts,) = ax.plot([], [], "v", color=SELL_COLOR, markersize=10,
                                   markeredgecolor=BG, label="sell")
        (self.stop_pts,) = ax.plot([], [], "X", color=SELL_COLOR, markersize=10,
                                   markeredgecolor=BG, label="stop-loss sell")
        self.target_line = ax.axhline(0, color=BUY_COLOR, lw=1, ls=":", label="take-profit")
        self.stop_line = ax.axhline(0, color=SELL_COLOR, lw=1, ls=":", label="stop-loss")
        self.waiting = ax.text(0.5, 0.5, "Waiting for trades...", transform=ax.transAxes,
                               ha="center", va="center", fontsize=14, color=INK_MUTED)
        self.fig.autofmt_xdate()
        self.fig.subplots_adjust(left=0.09, right=0.98, top=0.92, bottom=0.15)

    def _setup_signal_axes(self):
        """Axes for the hft_signals views: a top panel for the traded series, a
        bottom panel for the signal, and a separate one for the options chain.
        They're redrawn from scratch on every refresh."""
        self.ax_top = self.fig.add_axes([0.09, 0.42, 0.89, 0.50])
        self.ax_sig = self.fig.add_axes([0.09, 0.15, 0.89, 0.22], sharex=self.ax_top)
        self.ax_chain = self.fig.add_axes([0.09, 0.15, 0.89, 0.77])
        for ax in (self.ax_top, self.ax_sig, self.ax_chain):
            ax.set_visible(False)

    def _show_views(self, signal_view):
        chain = signal_view and self.algorithm == CHAIN_ALGO
        self.ax.set_visible(not signal_view)
        self.ax_top.set_visible(signal_view and not chain)
        self.ax_sig.set_visible(signal_view and not chain)
        self.ax_chain.set_visible(chain)

    @staticmethod
    def _style(ax, ylabel, xlabel=None, dates=True):
        ax.set_facecolor(BG)
        ax.tick_params(colors=INK_MUTED, labelsize=9)
        for spine in ax.spines.values():
            spine.set_color(GRID)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(color=GRID, linewidth=0.6)
        ax.set_ylabel(ylabel, color=INK_MUTED)
        if xlabel:
            ax.set_xlabel(xlabel, color=INK_MUTED)
        if dates:
            ax.xaxis_date(tz=NY)
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S", tz=NY))

    @staticmethod
    def _legend(ax):
        leg = ax.legend(loc="upper left", fontsize=9, frameon=False)
        for t in leg.get_texts():
            t.set_color(INK)

    # ------------------------------------------------------------------ #
    # Stream handling
    # ------------------------------------------------------------------ #
    def _begin_session(self, symbol, pair):
        """Stop whatever is running (stream or replay) and clear all data and P&L.
        Returns (my_id, key, secret), or None if the API keys are missing."""
        self.stop_stream()
        self.symbol = symbol
        self.pair_symbol = pair
        self.stream_id += 1         # old stream, replay and chain threads see this and stop
        self.replay_now = None

        with self.lock:
            self.times.clear()
            self.prices.clear()
            self.last_sec = None
            self.reset_signals()
        self.reset_pnl()            # new stock, new P&L
        self.waiting.set_visible(True)
        self.prompt.setText(f"{symbol}  |  {self.algorithm}")

        key = os.environ.get("ALPACA_API_KEY")
        secret = os.environ.get("ALPACA_SECRET_KEY")
        if not key or not secret:
            self.base_status = "Set ALPACA_API_KEY and ALPACA_SECRET_KEY environment variables first."
            self.status.setText(self.base_status)
            return None
        return self.stream_id, key, secret

    def start_stream(self):
        symbol = self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL
        pair = self.pair_box.text().strip().upper() or PAIR_SYMBOL
        if self.replaying:          # Enter in a ticker box during a replay: replay the new stock
            self.start_replay()
            return
        if symbol == self.symbol and pair == self.pair_symbol and self.stream is not None:
            return

        session = self._begin_session(symbol, pair)
        if session is None:
            return
        my_id, key, secret = session
        self.base_status = (f"Streaming {symbol} trades and quotes from Alpaca (IEX). "
                            "Trades only arrive while the market is open.")
        self.status.setText(self.base_status)

        # One websocket for everything: the main stock, the pair stock and the ETF basket.
        symbols = list(dict.fromkeys([symbol, pair, ETF_SYMBOL, *ETF_HOLDINGS]))

        async def on_trade(trade):
            if my_id == self.stream_id:
                self._guarded(self.handle_trade, trade)

        async def on_quote(quote):
            if my_id == self.stream_id:
                self._guarded(self.handle_quote, quote)

        def run():
            try:
                from alpaca.data.enums import DataFeed
                from alpaca.data.live import StockDataStream
                stream = StockDataStream(key, secret, feed=DataFeed.IEX)
                self.stream = stream
                stream.subscribe_trades(on_trade, *symbols)
                stream.subscribe_quotes(on_quote, symbol)
                stream.run()
            except Exception as e:
                if my_id == self.stream_id:
                    self.stream_error.emit(f"{type(e).__name__}: {e}")

        threading.Thread(target=run, daemon=True).start()
        threading.Thread(target=self.poll_chain, args=(my_id, symbol, key, secret),
                         daemon=True).start()

    def _guarded(self, fn, msg):
        """An exception in a handler would kill the websocket; report it instead."""
        try:
            fn(msg)
        except Exception as e:
            self.stream_error.emit(f"{type(e).__name__} in {fn.__name__}: {e}")

    def stop_stream(self):
        stream, self.stream = self.stream, None
        if stream is not None:
            # stop() waits on the websocket, so do it off the GUI thread
            threading.Thread(target=self._safe_stop, args=(stream,), daemon=True).start()

    @staticmethod
    def _safe_stop(stream):
        try:
            stream.stop()
        except Exception:
            pass

    def add_trade(self, timestamp, price):
        """Same per-second bucketing as liveplot.py / MovingAvg.py."""
        sec = timestamp.replace(microsecond=0)
        with self.lock:
            if sec == self.last_sec:
                self.prices[-1] = price
            else:
                self.times.append(mdates.date2num(sec))
                self.prices.append(price)
                self.last_sec = sec

    def show_stream_error(self, message):
        self.status.setText(f"Stream error: {message}")

    # ------------------------------------------------------------------ #
    # hft_signals: state and per-event handlers (run in the stream thread)
    # ------------------------------------------------------------------ #
    def reset_signals(self):
        """State dicts for the hft_signals functions, plus plot history."""
        with self.lock:
            self.book = None                    # (bid, bid_size, ask, ask_size), cents
            self.last_main = None               # last trade price of the main stock, cents
            self.last_side = True               # last aggressor guess (tick rule fallback)
            self.obi_hist = deque(maxlen=SIGNAL_POINTS)      # (t, micro $, imbalance)

            self.flow_st = {"b": [0] * FLOW_BUCKETS, "head": 0, "flow": 0}
            self.flow_next = None               # time (s) the current bucket ends
            self.flow_hist = deque(maxlen=SIGNAL_POINTS)     # (t, flow)

            self.pair_last = {}                 # symbol -> cents
            self.pair_beta = None               # Q16, set from the first two prices
            self.pair_st = {"mean": 0, "var": 0, "seeded": False}
            self.pair_hist = deque(maxlen=SIGNAL_POINTS)     # (t, spread $, mean $, std $)

            self.etf_prices = {}                # symbol -> cents
            self.etf_st = None                  # set once every symbol has a price
            self.etf_cash = self.etf_th = 0
            self.etf_hist = deque(maxlen=SIGNAL_POINTS)      # (t, etf $, fair $, basis $)

            self.mm_last = None                 # last quote sent: (bid, ask, bid_ok, ask_ok)
            self.mm_hist = deque(maxlen=SIGNAL_POINTS)       # (t, bid $, ask $)
            self.mm_q_hist = deque(maxlen=SIGNAL_POINTS)     # (t, inventory)
            self.as_gs2, self.as_clog = as_params(AS_GAMMA, AS_SIGMA_DEFAULT, AS_K)
            self.as_sigma = AS_SIGMA_DEFAULT

            self.chain = None                   # latest chain_check result
            self.chain_error = ""
            self._fpga_session_start()

    def handle_quote(self, q):
        """Main stock's best bid/ask changed: order-book imbalance and market-maker quotes."""
        bid, ask = cents(q.bid_price), cents(q.ask_price)
        bq, aq = int(q.bid_size), int(q.ask_size)
        if bid <= 0 or ask <= 0 or ask < bid:
            return
        t = mdates.date2num(q.timestamp)
        with self.lock:
            self.book = (bid, bq, ask, aq)

            # --- order-book imbalance ---
            imb, micro, lean = obi(bid, bq, ask, aq, round(OBI_THRESHOLD * 65536))
            self.obi_hist.append((t, micro / 25600, imb / 65536))   # Q8 cents -> $
            tr = self.traders[OBI_ALGO]
            tr.mark = (bid + ask) / 200
            if lean != 0 and lean != tr.position and (t - tr.last_change) * 86400 >= OBI_MIN_HOLD_S:
                tr.target(t, lean, ask / 100, bid / 100)            # cross the spread

            # --- Avellaneda-Stoikov quotes around the microprice ---
            mm = self.traders[MM_ALGO]
            mm.mark = (bid + ask) / 2
            tau = AS_HORIZON_S
            quote, changed = as_quote(micro, mm.q, tau, self.mm_last,
                                      self.as_gs2, self.as_clog, AS_QMAX)
            if changed:
                self.mm_last = quote
                self.mm_hist.append((t, quote[0] / 100, quote[1] / 100))

            if self.fpga:                       # same call on the board: obi -> as_quote
                self._fpga_cfg(fs.AS_Q, mm.q)
                self._fpga_cfg(fs.GS2, self.as_gs2)
                self._fpga_cfg(fs.CLOG, self.as_clog)
                self.fpga.command(fs.QUOTE, (bid, bq, ask, aq),
                                  expect=[imb, micro, lean, *quote, changed])

    def handle_trade(self, trade):
        """A trade printed: route it to every strategy that uses that symbol."""
        sym, px, t = trade.symbol, cents(trade.price), mdates.date2num(trade.timestamp)
        with self.lock:
            if sym == self.symbol:
                self.add_trade(trade.timestamp, trade.price)
                self._on_main_trade(t, trade.timestamp.timestamp(), px, int(trade.size))
            if sym in (self.symbol, self.pair_symbol):
                self._on_pair_trade(t, sym, px)
            if sym == ETF_SYMBOL or sym in ETF_HOLDINGS:
                self._on_etf_trade(t, sym, px)

    def _aggressor_is_buyer(self, px):
        """Alpaca trades don't say who crossed the spread, so infer it from the
        quote (Lee-Ready): at/above the ask or above the mid = buyer, at/below
        the bid or below the mid = seller; at the mid, use the tick rule."""
        if self.book:
            bid, _, ask, _ = self.book
            if px >= ask or 2 * px > bid + ask:
                return True
            if px <= bid or 2 * px < bid + ask:
                return False
        if self.last_main is not None and px != self.last_main:
            return px > self.last_main
        return self.last_side

    def _advance_flow_clock(self, now_s):
        """Send trade_flow a tick for every bucket that has ended."""
        with self.lock:
            if self.flow_next is None or now_s < self.flow_next - 2 * FLOW_BUCKET_S:
                # first event, or the clock jumped backwards (live -> replay): restart the window
                self.flow_st = {"b": [0] * FLOW_BUCKETS, "head": 0, "flow": 0}
                self.flow_next = now_s + FLOW_BUCKET_S
                if self.fpga:
                    self.fpga.command(fs.FLOW_CLR)
                return
            if now_s - self.flow_next > FLOW_BUCKETS * FLOW_BUCKET_S:      # long gap: start over
                self.flow_st = {"b": [0] * FLOW_BUCKETS, "head": 0, "flow": 0}
                self.flow_next = now_s + FLOW_BUCKET_S
                if self.fpga:
                    self.fpga.command(fs.FLOW_CLR)
                return
            while now_s >= self.flow_next:
                res = trade_flow(self.flow_st, True, False, 0, False, FLOW_TH)
                if self.fpga:
                    self.fpga.command(fs.TICK, expect=res)
                self.flow_next += FLOW_BUCKET_S

    def _on_main_trade(self, t, ts, px, size):
        # --- trade-flow momentum ---
        self._advance_flow_clock(ts)
        buyer = self._aggressor_is_buyer(px)
        self.last_side, self.last_main = buyer, px
        # resting_sell = True when a buyer hit a resting sell order
        flow, up, down = trade_flow(self.flow_st, False, True, size, buyer, FLOW_TH)
        if self.fpga:
            self.fpga.command(fs.TRADE, (size, int(buyer)), expect=[flow, up, down])
        self.flow_hist.append((t, flow))
        tr = self.traders[FLOW_ALGO]
        tr.mark = px / 100
        buy_px = self.book[2] / 100 if self.book else px / 100
        sell_px = self.book[0] / 100 if self.book else px / 100
        if up:
            tr.target(t, 1, buy_px, sell_px)
        elif down:
            tr.target(t, -1, buy_px, sell_px)

        # --- market maker fills: a trade at or through our quote fills 1 share ---
        if self.mm_last:
            bid, ask, bid_ok, ask_ok = self.mm_last
            mm = self.traders[MM_ALGO]
            if ask_ok and px >= ask:
                mm.fill(t, -1, ask)
                self.mm_q_hist.append((t, mm.q))
            elif bid_ok and px <= bid:
                mm.fill(t, +1, bid)
                self.mm_q_hist.append((t, mm.q))

    def _on_pair_trade(self, t, sym, px):
        if self.symbol == self.pair_symbol:
            return
        self.pair_last[sym] = px
        a, b = self.pair_last.get(self.symbol), self.pair_last.get(self.pair_symbol)
        if a is None or b is None:
            return
        if self.pair_beta is None:              # hedge ratio: equal dollars in each leg
            self.pair_beta = round(a / b * 65536)
            if self.fpga:
                self.fpga.config(fs.BETA, self.pair_beta)
        d, go_short, go_long, go_flat = pairs_z(self.pair_st, a, b, self.pair_beta)
        if self.fpga:
            self.fpga.command(fs.PAIR, (a, b),
                              expect=[d, self.pair_st["var"], go_short, go_long, go_flat])
        spread = ((a << 4) - ((self.pair_beta * b) >> 12)) / 1600       # Q4 cents -> $
        mean = self.pair_st["mean"] / 1600
        std = math.sqrt(self.pair_st["var"] / 256) / 100
        self.pair_hist.append((t, spread, mean, std))
        tr = self.traders[PAIRS_ALGO]
        tr.mark = spread
        if go_short:
            tr.target(t, -1, spread, spread)
        elif go_long:
            tr.target(t, 1, spread, spread)
        elif go_flat:
            tr.target(t, 0, spread, spread)

    def _on_etf_trade(self, t, sym, px):
        self.etf_prices[sym] = px
        if self.etf_st is None:
            if not all(s in self.etf_prices for s in [ETF_SYMBOL, *ETF_HOLDINGS]):
                return
            # Calibrate once: equal-dollar weights, and cash chosen so the basis starts at 0.
            etf = self.etf_prices[ETF_SYMBOL]
            n = len(ETF_HOLDINGS)
            w = [max(1, round(etf * ETF_DIV / (n * self.etf_prices[h]))) for h in ETF_HOLDINGS]
            self.etf_st = {"w": w, "mid": [0] * n, "nav": 0, "etf": 0}
            for i, h in enumerate(ETF_HOLDINGS):
                etf_arb(self.etf_st, False, i, self.etf_prices[h])
                if self.fpga:                    # same weights and prices on the board
                    self.fpga.command(fs.ETF_W, (i, w[i]))
                    self.fpga.command(fs.ETF, (0, i, self.etf_prices[h]))
            self.etf_cash = etf * ETF_DIV - self.etf_st["nav"]
            self.etf_th = round(etf * ETF_DIV * ETF_TH_FRAC)
            if self.fpga:
                self.fpga.config64(fs.CASH_LO, self.etf_cash)
                self.fpga.config64(fs.TH_LO, self.etf_th)
            sym = ETF_SYMBOL                     # fall through with the ETF price
            px = etf
        if sym == ETF_SYMBOL:
            idx = 0
            basis, buy, sell = etf_arb(self.etf_st, True, 0, px, ETF_DIV, self.etf_cash, self.etf_th)
        else:
            idx = ETF_HOLDINGS.index(sym)
            basis, buy, sell = etf_arb(self.etf_st, False, idx, px, ETF_DIV, self.etf_cash, self.etf_th)
        if self.fpga:
            self.fpga.command(fs.ETF, (int(sym == ETF_SYMBOL), idx, px), expect=[basis, buy, sell])
        etf_px = self.etf_st["etf"] / 100
        basis_d = basis / ETF_DIV / 100                       # $ per ETF share
        self.etf_hist.append((t, etf_px, etf_px - basis_d, basis_d))
        tr = self.traders[ETF_ALGO]
        tr.mark = basis_d
        if buy:                                  # ETF cheap: long ETF, short basket
            tr.target(t, 1, basis_d, basis_d)
        elif sell:                               # ETF rich: short ETF, long basket
            tr.target(t, -1, basis_d, basis_d)
        elif (tr.position == 1 and basis >= 0) or (tr.position == -1 and basis <= 0):
            tr.target(t, 0, basis_d, basis_d)    # gap closed

    # ------------------------------------------------------------------ #
    # Options chain (polled in its own thread)
    # ------------------------------------------------------------------ #
    def poll_chain(self, my_id, symbol, key, secret):
        try:
            from alpaca.data.enums import OptionsFeed
            from alpaca.data.historical.option import OptionHistoricalDataClient
            client = OptionHistoricalDataClient(key, secret)
            feed = OptionsFeed(OPT_FEED)
        except Exception as e:
            with self.lock:
                self.chain_error = f"{type(e).__name__}: {e}"
            return
        while my_id == self.stream_id:
            with self.lock:
                s = self.last_main or (self.book and (self.book[0] + self.book[2]) // 2)
            if s:
                try:
                    self.check_chain(client, feed, symbol, s)
                except Exception as e:
                    with self.lock:
                        self.chain_error = f"{type(e).__name__}: {e}"
            for _ in range(int(OPT_POLL_S * 10)):
                if my_id != self.stream_id:
                    return
                time.sleep(0.1)

    def check_chain(self, client, feed, symbol, s):
        """Fetch the nearest expiry, pick OPT_STRIKES strikes around the money,
        and run chain_check on their mids."""
        from alpaca.data.requests import OptionChainRequest
        today = datetime.now(NY).date()
        req = OptionChainRequest(
            underlying_symbol=symbol, feed=feed,
            expiration_date_gte=today, expiration_date_lte=today + timedelta(days=21),
            strike_price_gte=round(s * 0.85 / 100, 2), strike_price_lte=round(s * 1.15 / 100, 2))
        snaps = client.get_option_chain(req)

        by_exp = {}                                     # expiry -> strike -> {"C": mid, "P": mid}
        for occ, snap in snaps.items():
            qt = snap.latest_quote
            if qt is None or not qt.bid_price or not qt.ask_price:
                continue
            expiry, cp, strike = parse_occ(occ)
            mid = round((qt.bid_price + qt.ask_price) * 50)          # cents
            by_exp.setdefault(expiry, {}).setdefault(strike, {})[cp] = mid

        for expiry in sorted(by_exp):
            strikes = sorted(k for k, v in by_exp[expiry].items() if "C" in v and "P" in v)
            if len(strikes) < OPT_STRIKES:
                continue
            centre = min(range(len(strikes)), key=lambda i: abs(strikes[i] * 100 - s))
            lo = max(0, min(centre - OPT_STRIKES // 2, len(strikes) - OPT_STRIKES))
            ks = strikes[lo:lo + OPT_STRIKES]
            close = datetime(expiry.year, expiry.month, expiry.day, 16, tzinfo=NY)
            tau = max((close - datetime.now(NY)).total_seconds(), 0) / (365 * 86400)
            C = [by_exp[expiry][k]["C"] for k in ks]
            P = [by_exp[expiry][k]["P"] for k in ks]
            KD = [round(k * 100 * math.exp(-RISK_FREE * tau)) for k in ks]
            par, mono, fly = chain_check(s, C, P, KD, OPT_TOL)
            with self.lock:
                if self.fpga:                    # load the same chain on the board and check it
                    for k in range(len(ks)):
                        self.fpga.command(fs.OPT, (k, C[k], P[k]))
                        self.fpga.command(fs.KD, (k, KD[k]))
                    self.fpga.command(fs.CHK, (s,), expect=[par, mono, fly])
            even = len({round(b - a, 4) for a, b in zip(ks, ks[1:])}) == 1
            if not even:
                fly = 0                          # butterfly test needs equal strike spacing
            with self.lock:
                self.chain = dict(expiry=expiry, strikes=ks, C=C, P=P, KD=KD, S=s,
                                  err=[(c - p) - (s - kd) for c, p, kd in zip(C, P, KD)],
                                  par=par, mono=mono, fly=fly, even=even,
                                  when=datetime.now(NY).strftime("%H:%M:%S"))
                self.chain_error = ""
            return
        with self.lock:
            self.chain_error = f"no expiry in the next 3 weeks has {OPT_STRIKES} strikes with call and put quotes"

    # ------------------------------------------------------------------ #
    # Algorithms
    # ------------------------------------------------------------------ #
    def select_algorithm(self, name):
        self.algorithm = name
        for label, button in self.buttons.items():
            button.setChecked(label == name)
        self.settings_widget.setVisible(name == BUY_ONLY)
        self.pair_widget.setVisible(name == PAIRS_ALGO)
        self.prompt.setText(f"{self.symbol}  |  {name}")
        self._refresh_status()
        self.update_plot()

    def _refresh_status(self):
        """Stream/replay status, plus a note on how to read the current view."""
        name = self.algorithm
        notes = {
            ETF_ALGO: f"{ETF_SYMBOL} vs {len(ETF_HOLDINGS)} of its holdings, equal-dollar weights "
                      "fixed at the first prices: a relative-value signal, not true creation/"
                      "redemption arbitrage (that needs the real basket).",
            CHAIN_ALGO: f"Option quotes from Alpaca's '{OPT_FEED}' feed every {OPT_POLL_S} s. "
                        "US equity options are American and the stock may pay dividends, so "
                        "parity only holds approximately.",
            MM_ALGO: "Toy fills: we assume a trade at or through our price fills 1 share. "
                     "Real queue position would fill less often.",
        }
        self.status.setText(self.base_status + ("\n" + notes[name] if name in notes else ""))

    def run_crossover(self, x, y, buy, sell):
        """Crossover account: buy on a cross up, sell on a cross down."""
        trader = self.traders[CROSSOVER]
        for i in trader.new_seconds(x):
            if trader.position == 0 and buy[i]:
                trader.buy(x[i], y[i])
            elif trader.position == 1 and sell[i]:
                trader.sell(x[i], y[i])
            trader.last_checked_x = x[i]

    def target_price(self, trader):
        return trader.entry_price * (1 + self.tp_box.value() / 100)

    def stop_price(self, trader):
        return trader.entry_price * (1 - self.sl_box.value() / 100)

    def run_buy_only(self, x, y, buy):
        """
        Buy Only account:
          flat    + buy signal                  -> buy 1 share
          holding + price >= buy * (1 + TP%)    -> sell (take profit)
          holding + price <= buy * (1 - SL%)    -> sell (stop-loss fail-safe)
        """
        trader = self.traders[BUY_ONLY]
        for i in trader.new_seconds(x):
            if trader.position == 0 and buy[i]:
                trader.buy(x[i], y[i])
            elif trader.position == 1:
                if y[i] >= self.target_price(trader):
                    trader.sell(x[i], y[i])
                elif y[i] <= self.stop_price(trader):
                    trader.sell(x[i], y[i], stopped=True)
            trader.last_checked_x = x[i]

    def _update_as_params(self, y):
        """Laptop side of the market maker: estimate sigma from the 1-second
        prices and turn gamma, sigma, k into the two integer constants."""
        sigma = AS_SIGMA_DEFAULT
        if len(y) >= 30:
            sigma = float(np.std(np.diff(y[-301:]) * 100)) or AS_SIGMA_DEFAULT
        sigma = min(max(sigma, 0.1), 100.0)        # 100 cents/sqrt(s) keeps GS2 inside 32 bits
        gs2, clog = as_params(AS_GAMMA, sigma, AS_K)
        with self.lock:
            self.as_sigma, self.as_gs2, self.as_clog = sigma, gs2, clog

    def update_plot(self):
        with self.lock:
            x, y = np.array(self.times), np.array(self.prices)

        now = self.market_now()
        if now is not None:
            self._advance_flow_clock(now)
        self._refresh_fpga_label()
        self._update_as_params(y)

        # Both MA strategies run every refresh so each P&L keeps counting
        # no matter which view is on screen.
        if len(x):
            ma5, ma25, cross_buy, cross_sell = moving_avg_crossover(y)
            self.run_crossover(x, y, cross_buy, cross_sell)
            _, _, band_buy, state = moving_avg_buy_only(y)
            self.run_buy_only(x, y, band_buy)

        algo = self.algorithm
        if algo in SIGNAL_ALGOS:
            self._show_views(True)
            if algo == CHAIN_ALGO:
                self.draw_chain_view()
            else:
                self.draw_signal_view(algo, x, y)
            self.update_pnl_label(y[-1] if len(y) else None)
            self.canvas.draw_idle()
            return
        self._show_views(False)

        show_ma = algo != LIVE
        for artist in (self.ma5_line, self.ma25_line, self.buy_pts, self.sell_pts):
            artist.set_visible(show_ma)
        self.stop_pts.set_visible(algo == BUY_ONLY)
        self.target_line.set_visible(False)
        self.stop_line.set_visible(False)

        if len(x) == 0:
            self.update_pnl_label(None)
            self.canvas.draw_idle()
            return
        self.waiting.set_visible(False)
        self.line.set_data(x, y)

        self.update_pnl_label(y[-1])

        title = f"{self.symbol}  |  last: \\${y[-1]:.2f}"
        handles = [self.line]

        if show_ma:
            trader = self.traders[algo]
            self.ma5_line.set_data(x, ma5)
            self.ma25_line.set_data(x, ma25)

            # Markers are the trades actually taken, limited to what's on screen
            def plot_marks(artist, marks):
                marks = [m for m in marks if m[0] >= x[0]]
                artist.set_data([m[0] for m in marks], [m[1] for m in marks])

            plot_marks(self.buy_pts, trader.buy_marks)
            plot_marks(self.sell_pts, trader.sell_marks)
            plot_marks(self.stop_pts, trader.stop_marks)
            handles += [self.ma5_line, self.ma25_line, self.buy_pts, self.sell_pts]

            if algo == CROSSOVER:
                if len(y) < SLOW:
                    title += f"   (MA{SLOW} needs {SLOW} seconds of trades, have {len(y)})"
                elif ma5.iloc[-1] > ma25.iloc[-1]:
                    title += f"   MA{FAST} above MA{SLOW} (long)"
                else:
                    title += f"   MA{FAST} below MA{SLOW} (flat)"

            else:  # BUY_ONLY
                handles.append(self.stop_pts)
                holding = trader.position == 1
                if holding:
                    self.target_line.set_visible(True)
                    self.stop_line.set_visible(True)
                    self.target_line.set_ydata([self.target_price(trader)] * 2)
                    self.stop_line.set_ydata([self.stop_price(trader)] * 2)
                    handles += [self.target_line, self.stop_line]

                if len(y) < SLOW:
                    title += f"   (MA{SLOW} needs {SLOW} seconds of trades, have {len(y)})"
                elif holding:
                    title += (f"   holding, sell at \\${self.target_price(trader):.2f}"
                              f" or stop at \\${self.stop_price(trader):.2f}")
                elif state.iloc[-1] == 1:
                    title += "   MA trend: up (waiting for the next buy cross)"
                elif state.iloc[-1] == -1:
                    title += "   MA trend: down (waiting for a buy)"
                else:
                    title += "   waiting for a buy signal"

        leg = self.ax.legend(handles=handles, loc="upper left", fontsize=9, frameon=False)
        for t in leg.get_texts():
            t.set_color(INK)

        self.ax.set_title(title, color=INK, fontsize=12, loc="left")
        self.ax.relim(visible_only=True)
        self.ax.autoscale_view()
        self.canvas.draw_idle()

    # ------------------------------------------------------------------ #
    # Drawing the hft_signals views
    # ------------------------------------------------------------------ #
    @staticmethod
    def _marks(ax, trader, t0, buy_label="buy", sell_label="sell"):
        for marks, sym, color, label in ((trader.buy_marks, "^", BUY_COLOR, buy_label),
                                         (trader.sell_marks, "v", SELL_COLOR, sell_label)):
            pts = [m for m in marks if m[0] >= t0]
            if pts:
                ax.plot([p[0] for p in pts], [p[1] for p in pts], sym, color=color,
                        markersize=9, markeredgecolor=BG, label=label, ls="none")

    def draw_signal_view(self, algo, x, y):
        top, sig = self.ax_top, self.ax_sig
        top.clear()
        sig.clear()
        with self.lock:                            # copy everything the stream thread writes
            obi_h = list(self.obi_hist)
            flow_h = list(self.flow_hist)
            pair_h = list(self.pair_hist)
            etf_h = list(self.etf_hist)
            mm_h = list(self.mm_hist)
            q_h = list(self.mm_q_hist)
            trader = self.traders[algo]
            buy_marks, sell_marks = list(trader.buy_marks), list(trader.sell_marks)
            book, sigma = self.book, self.as_sigma
            flow_now = self.flow_st["flow"]
            mm_q = self.traders[MM_ALGO].q
        snap = SimpleNamespace(buy_marks=buy_marks, sell_marks=sell_marks)

        def finish(title, top_label, sig_label):
            self._style(top, top_label)
            self._style(sig, sig_label, "Time (New York)")
            top.tick_params(labelbottom=False)
            sig.tick_params(axis="x", labelrotation=30)
            top.set_title(title, color=INK, fontsize=12, loc="left")
            if top.lines:
                self._legend(top)

        def waiting(msg):
            top.text(0.5, 0.5, msg, transform=top.transAxes, ha="center", va="center",
                     fontsize=14, color=INK_MUTED)

        if algo == OBI_ALGO:
            if obi_h:
                t = [h[0] for h in obi_h]
                if len(x):
                    top.plot(x, y, lw=1.2, color=PRICE_COLOR, label="last trade (1 s)")
                top.plot(t, [h[1] for h in obi_h], lw=1, color=MA5_COLOR, label="microprice")
                self._marks(top, snap, t[0])
                sig.plot(t, [h[2] for h in obi_h], lw=0.8, color=MA25_COLOR)
                for lvl in (OBI_THRESHOLD, -OBI_THRESHOLD):
                    sig.axhline(lvl, color=INK_MUTED, lw=0.8, ls=":")
                sig.set_ylim(-1.05, 1.05)
                b = book
                title = (f"{self.symbol}  |  bid \\${b[0]/100:.2f} x {b[1]}   ask \\${b[2]/100:.2f} x {b[3]}"
                         f"   imbalance {obi_h[-1][2]:+.2f}")
            else:
                waiting("Waiting for quotes...")
                title = self.symbol
            finish(title, "Price ($)", "Imbalance")

        elif algo == FLOW_ALGO:
            if flow_h and len(x):
                top.plot(x, y, lw=1.2, color=PRICE_COLOR, label="last trade (1 s)")
                self._marks(top, snap, flow_h[0][0])
                sig.plot([h[0] for h in flow_h], [h[1] for h in flow_h], lw=1,
                         color=MA25_COLOR, drawstyle="steps-post")
                for lvl in (FLOW_TH, -FLOW_TH):
                    sig.axhline(lvl, color=INK_MUTED, lw=0.8, ls=":")
                title = (f"{self.symbol}  |  net aggressive volume, last "
                         f"{FLOW_BUCKETS * FLOW_BUCKET_S:.0f} s: {flow_now:+,} shares")
            else:
                waiting("Waiting for trades...")
                title = self.symbol
            finish(title, "Price ($)", "Signed volume")

        elif algo == PAIRS_ALGO:
            if self.symbol == self.pair_symbol:
                waiting("Pick a second stock that's different from the first.")
                title = self.symbol
            elif pair_h:
                t = [h[0] for h in pair_h]
                mean = np.array([h[2] for h in pair_h])
                std = np.array([h[3] for h in pair_h])
                top.plot(t, [h[1] for h in pair_h], lw=1.2, color=PRICE_COLOR, label="spread")
                top.plot(t, mean, lw=1, color=MA5_COLOR, label="mean")
                top.fill_between(t, mean - 2 * std, mean + 2 * std, color=MA25_COLOR,
                                 alpha=0.15, label="±2σ")
                self._marks(top, snap, t[0], "long spread", "short spread")
                z = [(h[1] - h[2]) / h[3] if h[3] > 0 else 0 for h in pair_h]
                sig.plot(t, z, lw=0.8, color=MA25_COLOR)
                for lvl, ls in ((2, ":"), (-2, ":"), (0.5, "--"), (-0.5, "--")):
                    sig.axhline(lvl, color=INK_MUTED, lw=0.8, ls=ls)
                beta = self.pair_beta / 65536 if self.pair_beta else 0
                title = (f"{self.symbol} − {beta:.3f} × {self.pair_symbol}  |  "
                         f"spread \\${pair_h[-1][1]:.2f}, z = {z[-1]:+.2f}")
            else:
                waiting(f"Waiting for trades in {self.symbol} and {self.pair_symbol}...")
                title = f"{self.symbol} vs {self.pair_symbol}"
            finish(title, "Spread ($)", "z-score")

        elif algo == ETF_ALGO:
            if etf_h:
                t = [h[0] for h in etf_h]
                top.plot(t, [h[1] for h in etf_h], lw=1.2, color=PRICE_COLOR, label=ETF_SYMBOL)
                top.plot(t, [h[2] for h in etf_h], lw=1, color=MA5_COLOR, label="basket fair value")
                sig.plot(t, [h[3] for h in etf_h], lw=0.8, color=MA25_COLOR, label="basis")
                th = self.etf_th / ETF_DIV / 100
                for lvl in (th, -th):
                    sig.axhline(lvl, color=INK_MUTED, lw=0.8, ls=":")
                self._marks(sig, snap, t[0], "ETF cheap: buy", "ETF rich: sell")
                title = f"{ETF_SYMBOL} vs basket  |  basis \\${etf_h[-1][3]:+.3f} per share"
                finish(title, "Price ($)", "Basis ($)")
                self._legend(sig)
                return
            else:
                with self.lock:
                    have = len(self.etf_prices)
                waiting(f"Waiting for a first trade in all {len(ETF_HOLDINGS) + 1} symbols "
                        f"(have {have})...")
                title = f"{ETF_SYMBOL} vs basket"
            finish(title, "Price ($)", "Basis ($)")

        elif algo == MM_ALGO:
            if mm_h and len(x):
                t0 = mm_h[0][0]
                keep = x >= t0
                top.plot(x[keep], y[keep], lw=1.2, color=PRICE_COLOR, label="last trade (1 s)")
                t = [h[0] for h in mm_h] + [x[-1]]
                top.plot(t, [h[1] for h in mm_h] + [mm_h[-1][1]], lw=1, color=BUY_COLOR,
                         drawstyle="steps-post", label="our bid")
                top.plot(t, [h[2] for h in mm_h] + [mm_h[-1][2]], lw=1, color=SELL_COLOR,
                         drawstyle="steps-post", label="our ask")
                self._marks(top, snap, t0, "bought", "sold")
                qt = [t0] + [h[0] for h in q_h] + [x[-1]]
                qv = [0] + [h[1] for h in q_h] + [mm_q]
                sig.plot(qt, qv, lw=1, color=MA25_COLOR, drawstyle="steps-post")
                sig.axhline(0, color=INK_MUTED, lw=0.8, ls=":")
                title = (f"{self.symbol}  |  quoting \\${mm_h[-1][1]:.2f} / \\${mm_h[-1][2]:.2f}"
                         f"   inventory {mm_q:+d}   σ ≈ {sigma:.1f}¢/√s")
            else:
                waiting("Waiting for quotes and trades...")
                title = self.symbol
            finish(title, "Price ($)", "Inventory (shares)")

    def draw_chain_view(self):
        ax = self.ax_chain
        ax.clear()
        self._style(ax, "Parity error (¢):  (C − P) − (S − K·e^(−rτ))", "Strike ($)", dates=False)
        with self.lock:
            ch, err_msg = self.chain, self.chain_error
        if not ch:
            msg = "Waiting for the option chain..." + (f"\n{err_msg}" if err_msg else "")
            ax.text(0.5, 0.5, msg, transform=ax.transAxes, ha="center", va="center",
                    fontsize=14, color=INK_MUTED)
            ax.set_title(f"{self.symbol} options", color=INK, fontsize=12, loc="left")
            return
        ks, err = ch["strikes"], ch["err"]
        n = len(ks)
        colors = [SELL_COLOR if ch["par"] >> i & 1 else PRICE_COLOR for i in range(n)]
        pos = np.arange(n)
        ax.bar(pos, err, color=colors, width=0.6)
        for lvl in (OPT_TOL, -OPT_TOL):
            ax.axhline(lvl, color=INK_MUTED, lw=0.8, ls=":")
        top = max(max(abs(e) for e in err), OPT_TOL) * 1.15
        for i in range(n):
            if ch["mono"] >> i & 1:
                ax.text(i, top, "order", color=MA5_COLOR, ha="center", fontsize=9)
            if ch["fly"] >> i & 1:
                ax.text(i, top * 0.9, "fly", color=MA25_COLOR, ha="center", fontsize=9)
        ax.set_ylim(-top * 1.1, top * 1.1)
        ax.set_xticks(pos)
        ax.set_xticklabels([f"{k:g}" for k in ks])
        count = lambda m: bin(m).count("1")
        title = (f"{self.symbol} options exp {ch['expiry']}  |  S \\${ch['S']/100:.2f}   "
                 f"parity {count(ch['par'])}/{n}   strike order {count(ch['mono'])}   "
                 f"butterfly {count(ch['fly'])}"
                 f"{'' if ch['even'] else ' (uneven strikes: skipped)'}   at {ch['when']}")
        ax.set_title(title, color=INK, fontsize=12, loc="left")

    # ------------------------------------------------------------------ #
    # Profit accumulator
    # ------------------------------------------------------------------ #
    def reset_pnl(self):
        with self.lock:
            for trader in self.traders.values():
                trader.reset()
            self.mm_q_hist.clear()
        self.update_pnl_label(self.prices[-1] if len(self.prices) else None)

    @staticmethod
    def _money(v):
        color = "#2ecc71" if v > 0 else "#e74c3c" if v < 0 else "#ffffff"
        return f'<span style="color:{color}">{"+" if v >= 0 else "-"}${abs(v):,.2f}</span>'

    def _total(self, trader, last_price):
        return trader.pnl(last_price)

    def update_pnl_label(self, last_price):
        sep = "&nbsp;&nbsp;|&nbsp;&nbsp;"

        # Live Price view: show every strategy side by side
        if self.algorithm == LIVE:
            parts = []
            with self.lock:
                for name, trader in self.traders.items():
                    total, _ = self._total(trader, last_price)
                    parts.append(f"{name}: <b>{self._money(total)}</b> ({trader.closed_trades})")
            self.pnl_label.setText("P&amp;L (trades)" + sep + sep.join(parts))
            return

        if self.algorithm == CHAIN_ALGO:
            with self.lock:
                ch = self.chain
            if ch:
                flagged = bin(ch["par"] | ch["mono"] | ch["fly"]).count("1")
                self.pnl_label.setText(
                    f"<b>{flagged} of {len(ch['strikes'])} strikes flagged</b>{sep}"
                    f"tolerance ±{OPT_TOL}¢{sep}no trading: this is a checker")
            else:
                self.pnl_label.setText("Options chain: no snapshot yet")
            return

        with self.lock:
            trader = self.traders[self.algorithm]
            total, unrealized = self._total(trader, last_price)

            if self.algorithm == MM_ALGO:
                self.pnl_label.setText(
                    f"<b>Total P&amp;L: {self._money(total)}</b>{sep}"
                    f"Inventory: {trader.q:+d} shares ({self._money(unrealized)} at mid)"
                    f"{sep}Fills: {trader.closed_trades}{sep}Limit ±{AS_QMAX}")
                return

            unit = {PAIRS_ALGO: "spread", ETF_ALGO: "basis"}.get(self.algorithm, "share")
            if trader.position != 0 and (last_price is not None or getattr(trader, "mark", None) is not None):
                side = "Long" if trader.position == 1 else "Short"
                open_text = f"{side} 1 {unit} @ ${trader.entry_price:,.2f}"
                if self.algorithm == BUY_ONLY:
                    open_text += (f", target ${self.target_price(trader):,.2f}, "
                                  f"stop ${self.stop_price(trader):,.2f}")
                open_text += f" ({self._money(unrealized)})"
            else:
                open_text = "No open position"

            win_rate = f"{trader.wins / trader.closed_trades:.0%}" if trader.closed_trades else "n/a"
            stats = f"Trades: {trader.closed_trades}&nbsp;&nbsp;Win rate: {win_rate}"
            if self.algorithm == BUY_ONLY:
                stats += f"&nbsp;&nbsp;Stopped out: {trader.stops}"
            pct = (f" ({trader.realized_pct:+.2%})"
                   if not isinstance(trader, LongShortTrader) or trader.pct else "")

            self.pnl_label.setText(
                f"<b>Total P&amp;L: {self._money(total)}</b>"
                f"{sep}Realized: {self._money(trader.realized)}{pct}"
                f"{sep}{open_text}{sep}{stats}"
            )

    # ------------------------------------------------------------------ #
    # FPGA: mirror every hft_signals call to the board
    # ------------------------------------------------------------------ #
    def toggle_fpga(self, checked):
        if checked:
            self.fpga_button.setEnabled(False)          # until connect() finishes
            self.fpga_label.setVisible(True)
            self.fpga_label.setText("FPGA: connecting...")
            threading.Thread(target=self._connect_fpga, daemon=True).start()
        else:
            with self.lock:
                mirror, self.fpga = self.fpga, None
            if mirror:
                mirror.stop()
            self.fpga_label.setText("FPGA off")

    def _connect_fpga(self):
        """Background thread: find the board, loading it with xsdb if needed."""
        try:
            board = fs.connect(log=self.fpga_status.emit)
        except Exception as e:
            self.fpga_status.emit(f"FPGA: {e}")
            board = None
        self.fpga_ready.emit(board)

    def on_fpga_ready(self, board):
        self.fpga_button.setEnabled(True)
        if board is None:
            self.fpga_button.blockSignals(True)         # keep the error message on screen
            self.fpga_button.setChecked(False)
            self.fpga_button.blockSignals(False)
            return
        with self.lock:
            self.fpga = fs.FpgaMirror(board)
        # Start the session over so the board and Python begin from the same state.
        self.symbol = None
        if self.replaying:
            self.start_replay()
        else:
            self.start_stream()

    def _fpga_session_start(self):
        """New session (called from reset_signals): clear the board, send the settings."""
        if not self.fpga:
            return
        self.fpga_sent = {}
        self.fpga.command(fs.CLEAR)
        for addr, value in ((fs.T_Q16, round(OBI_THRESHOLD * 65536)), (fs.FLOW_TH, FLOW_TH),
                            (fs.BETA, 65536), (fs.ZIN2, 1024), (fs.ZOUT2, 64),
                            (fs.ETF_DIV, ETF_DIV), (fs.QMAX, AS_QMAX),
                            (fs.AS_TAU, AS_HORIZON_S), (fs.TOL, OPT_TOL)):
            self.fpga.config(addr, value)
        self.fpga.config64(fs.CASH_LO, 0)
        self.fpga.config64(fs.TH_LO, 0)

    def _fpga_cfg(self, addr, value):
        """Send a config register only when its value changed."""
        if self.fpga_sent.get(addr) != value:
            self.fpga.config(addr, value)
            self.fpga_sent[addr] = value

    def _refresh_fpga_label(self):
        mirror = self.fpga
        if not mirror:
            return
        self.fpga_label.setText(mirror.summary())
        if mirror.error:                                # board stopped answering
            with self.lock:
                self.fpga = None
            self.fpga_button.blockSignals(True)
            self.fpga_button.setChecked(False)
            self.fpga_button.blockSignals(False)

    # ------------------------------------------------------------------ #
    # Replay of the last session
    # ------------------------------------------------------------------ #
    def market_now(self):
        """Clock for the flow buckets: the replayed time during a replay (None
        until the first event arrives), else the wall clock."""
        return self.replay_now if self.replaying else time.time()

    def show_replay_status(self, message):
        self.base_status = message
        self._refresh_status()

    def toggle_replay(self):
        if self.replaying:                      # "Stop replay (go live)"
            self.replaying = False
            self.replay_button.setText("Replay last session")
            self.symbol = None                  # force start_stream to reconnect
            self.start_stream()
        else:
            self.start_replay()

    def start_replay(self):
        symbol = self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL
        pair = self.pair_box.text().strip().upper() or PAIR_SYMBOL
        self.replaying = True
        self.replay_button.setText("Stop replay (go live)")
        session = self._begin_session(symbol, pair)
        if session is None:
            return
        my_id, key, secret = session
        minutes, speed = self.replay_minutes.value(), self.replay_speed.value()
        self.show_replay_status(f"Finding the last session for {symbol}...")
        threading.Thread(target=self.run_replay,
                         args=(my_id, symbol, pair, key, secret, minutes, speed),
                         daemon=True).start()
        # The option chain has no history here, so the Options view uses the latest snapshot.
        threading.Thread(target=self.poll_chain, args=(my_id, symbol, key, secret),
                         daemon=True).start()

    @staticmethod
    def find_last_session(client, symbol, minutes):
        """(start, end) of the last `minutes` of the most recent regular session.
        Asks Alpaca for the latest trade, so weekends, holidays and early closes
        need no calendar. Pre-market trades push the search back a day, and
        after-hours trades are cut off at 16:00."""
        from alpaca.common.enums import Sort
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockTradesRequest
        search_end = datetime.now(NY)
        for _ in range(10):
            req = StockTradesRequest(symbol_or_symbols=symbol, start=search_end - timedelta(days=10),
                                     end=search_end, limit=1, sort=Sort.DESC, feed=DataFeed.IEX)
            found = client.get_stock_trades(req).data.get(symbol)
            if not found:
                break
            last = found[0].timestamp.astimezone(NY)
            d = last.date()
            open_ = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY)
            close = datetime(d.year, d.month, d.day, 16, 0, tzinfo=NY)
            if last < open_:                    # only pre-market so far: use the day before
                search_end = open_ - timedelta(hours=12)
                continue
            end = min(last + timedelta(seconds=1), close)
            return max(end - timedelta(minutes=minutes), open_), end
        raise RuntimeError(f"no {symbol} trades found on IEX in the last few weeks")

    def run_replay(self, my_id, symbol, pair, key, secret, minutes, speed):
        try:
            from alpaca.data.enums import DataFeed
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import StockQuotesRequest, StockTradesRequest
            client = StockHistoricalDataClient(key, secret)
            start, end = self.find_last_session(client, symbol, minutes)
            when = f"{start:%a %b %d} {start:%H:%M}-{end:%H:%M}"

            symbols = list(dict.fromkeys([symbol, pair, ETF_SYMBOL, *ETF_HOLDINGS]))
            self.replay_status.emit(f"Downloading {len(symbols)} symbols' trades, {when}...")
            trades = client.get_stock_trades(StockTradesRequest(
                symbol_or_symbols=symbols, start=start, end=end, feed=DataFeed.IEX)).data
            if my_id != self.stream_id:
                return
            self.replay_status.emit(f"Downloading {symbol} quotes, {when}...")
            quotes = client.get_stock_quotes(StockQuotesRequest(
                symbol_or_symbols=symbol, start=start, end=end, feed=DataFeed.IEX)).data

            # One time-ordered list; a quote goes before a trade with the same timestamp.
            events = [(q.timestamp, 0, q) for q in quotes.get(symbol, [])]
            events += [(t.timestamp, 1, t) for lst in trades.values() for t in lst]
            events.sort(key=lambda e: (e[0], e[1]))
            if not events:
                self.replay_status.emit(f"No IEX data for {symbol} in {when}.")
                return

            ts0, wall0 = events[0][0], time.monotonic()
            total = (events[-1][0] - ts0).total_seconds()
            next_report = 0.0
            for ts, kind, ev in events:
                # Wait until this event's (sped-up) time, in short naps so Stop is quick.
                target = wall0 + (ts - ts0).total_seconds() / speed
                while True:
                    if my_id != self.stream_id:
                        return
                    wait = target - time.monotonic()
                    if wait <= 0:
                        break
                    time.sleep(min(wait, 0.2))
                self.replay_now = ts.timestamp()
                self._guarded(self.handle_quote if kind == 0 else self.handle_trade, ev)
                if time.monotonic() >= next_report:
                    done = (ts - ts0).total_seconds()
                    self.replay_status.emit(
                        f"Replaying {when} at {speed:g}x  |  {ts.astimezone(NY):%H:%M:%S}  "
                        f"({done / max(total, 1):.0%}, {len(events):,} trades and quotes)")
                    next_report = time.monotonic() + 1.0
            self.replay_status.emit(
                f"Replay of {when} finished ({len(events):,} trades and quotes). "
                "Press Stop replay to go live, or Replay again.")
        except Exception as e:
            if my_id == self.stream_id:
                self.stream_error.emit(f"Replay: {type(e).__name__}: {e}")

    def closeEvent(self, event):
        if self.fpga:
            self.fpga.stop()
        self.timer.stop()
        self.stream_id += 1
        self.stop_stream()
        super().closeEvent(event)
