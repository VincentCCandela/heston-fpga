"""
Trading algorithms window (Heavy work in progress)
"""

import os
import threading
from collections import deque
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
    QVBoxLayout,
    QWidget,
)

import matplotlib
matplotlib.use("QtAgg")
import matplotlib.dates as mdates
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

DEFAULT_SYMBOL = "AAPL"
FAST = 5              
SLOW = 25             
BAND = 0.0005         
TAKE_PROFIT = 0.001   
STOP_LOSS = 0.005     
MAX_POINTS = 1800
REFRESH_MS = 500
NY = ZoneInfo("America/New_York")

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

QLineEdit, QDoubleSpinBox {
    background-color: #000000;
    border: 1px solid #ffffff;
    border-radius: 5px;
    padding: 3px;
}
"""

LIVE = "Live Price"
CROSSOVER = "Moving Average Crossover"
BUY_ONLY = "Moving Avg Buy Only"
ALGORITHMS = [LIVE, CROSSOVER, BUY_ONLY]


# Calculate averages of the windows
def moving_averages(y):
    s = pd.Series(y)
    return s.rolling(FAST).mean(), s.rolling(SLOW).mean()


def moving_avg_crossover(y):
    """
    Buy  when short crosses above Long
    Sell when Short crosses below Long
    """
    ma5, ma25 = moving_averages(y)
    diff = ma5 - ma25

    buy = ((diff > 0) & (diff.shift(1) <= 0)).to_numpy(copy=True)
    sell = ((diff < 0) & (diff.shift(1) >= 0)).to_numpy(copy=True)
    buy[-1] = sell[-1] = False   
    return ma5, ma25, buy, sell


def moving_avg_buy_only(y):
    ma5, ma25 = moving_averages(y)
    rel = (ma5 - ma25) / ma25            

    state = pd.Series(np.nan, index=rel.index)
    state[rel > BAND] = 1
    state[rel < -BAND] = -1
    state = state.ffill()                

    prev = state.shift(1)
    buy = ((state == 1) & (prev == -1)).to_numpy(copy=True)
    buy[-1] = False   
    return ma5, ma25, buy, state

# Claude written the code below, mainly for plotting to to keep track of profits
class PaperTrader:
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


# --------------------------------------------------------------------------- #
# Window
# --------------------------------------------------------------------------- #
class TradingWindow(QMainWindow):
    stream_error = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Trading Algorithms")
        self.setFont(QFont("Times", 14))

        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)

        # Shared trade buffer (filled by the stream thread, read by the timer)
        self.times = deque(maxlen=MAX_POINTS)
        self.prices = deque(maxlen=MAX_POINTS)
        self.lock = threading.Lock()
        self.last_sec = None

        self.stream = None
        self.stream_id = 0          # trades from an old stream are ignored
        self.symbol = None
        self.algorithm = ALGORITHMS[0]

        # One paper account per strategy
        self.traders = {CROSSOVER: PaperTrader(), BUY_ONLY: PaperTrader()}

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

        # ----- Algorithm buttons (two per row, last one spans, like the OPC button) -----
        self.button_row = QGridLayout()
        self.buttons = {}
        i = j = 0
        for name in ALGORITHMS:
            if i == 2:
                j += 1
                i = 0
            button = QPushButton(name)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, l=name: self.select_algorithm(l))
            if name == BUY_ONLY:
                self.button_row.addWidget(button, 1 + j, 0, 1, 2)
            else:
                self.button_row.addWidget(button, 1 + j, i)
            self.buttons[name] = button
            i += 1
        self.buttons[self.algorithm].setChecked(True)

        # ----- Plot -----
        self.fig = Figure(figsize=(10, 5), facecolor=BG)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.ax = self.fig.add_subplot(111)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.toolbar.setStyleSheet("background-color: #dddddd;")
        self._setup_axes()

        self.status = QLabel("")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size: 14pt")
        self.stream_error.connect(self.show_stream_error)

        # ----- Profit accumulator (bottom of the window) -----
        self.pnl_label = QLabel("")
        self.pnl_label.setAlignment(Qt.AlignCenter)
        self.pnl_label.setTextFormat(Qt.RichText)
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
        layout.addLayout(self.button_row)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, stretch=1)
        layout.addWidget(self.status)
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

    # ------------------------------------------------------------------ #
    # Stream handling
    # ------------------------------------------------------------------ #
    def start_stream(self):
        symbol = self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL
        if symbol == self.symbol and self.stream is not None:
            return

        self.stop_stream()
        self.symbol = symbol
        self.stream_id += 1
        my_id = self.stream_id

        with self.lock:
            self.times.clear()
            self.prices.clear()
            self.last_sec = None
        self.reset_pnl()            # new stock, new P&L
        self.waiting.set_visible(True)
        self.prompt.setText(f"{symbol}  |  {self.algorithm}")

        key = os.environ.get("ALPACA_API_KEY")
        secret = os.environ.get("ALPACA_SECRET_KEY")
        if not key or not secret:
            self.status.setText("Set ALPACA_API_KEY and ALPACA_SECRET_KEY environment variables first.")
            return
        self.status.setText(f"Streaming {symbol} trades from Alpaca (IEX). "
                            "Trades only arrive while the market is open.")

        async def on_trade(trade):
            if my_id == self.stream_id:
                self.add_trade(trade.timestamp, trade.price)

        def run():
            try:
                from alpaca.data.enums import DataFeed
                from alpaca.data.live import StockDataStream
                stream = StockDataStream(key, secret, feed=DataFeed.IEX)
                self.stream = stream
                stream.subscribe_trades(on_trade, symbol)
                stream.run()
            except Exception as e:
                if my_id == self.stream_id:
                    self.stream_error.emit(f"{type(e).__name__}: {e}")

        threading.Thread(target=run, daemon=True).start()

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
    # Algorithms
    # ------------------------------------------------------------------ #
    def select_algorithm(self, name):
        self.algorithm = name
        for label, button in self.buttons.items():
            button.setChecked(label == name)
        self.settings_widget.setVisible(name == BUY_ONLY)
        self.prompt.setText(f"{self.symbol}  |  {name}")
        self.update_plot()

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

    def update_plot(self):
        with self.lock:
            x, y = np.array(self.times), np.array(self.prices)

        algo = self.algorithm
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

        # Both strategies run every refresh so each P&L keeps counting
        # no matter which view is on screen.
        ma5, ma25, cross_buy, cross_sell = moving_avg_crossover(y)
        self.run_crossover(x, y, cross_buy, cross_sell)
        _, _, band_buy, state = moving_avg_buy_only(y)
        self.run_buy_only(x, y, band_buy)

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
    # Profit accumulator
    # ------------------------------------------------------------------ #
    def reset_pnl(self):
        for trader in self.traders.values():
            trader.reset()
        self.update_pnl_label(self.prices[-1] if len(self.prices) else None)

    @staticmethod
    def _money(v):
        color = "#2ecc71" if v > 0 else "#e74c3c" if v < 0 else "#ffffff"
        return f'<span style="color:{color}">{"+" if v >= 0 else "-"}${abs(v):,.2f}</span>'

    def _total(self, trader, last_price):
        unrealized = (last_price - trader.entry_price
                      if trader.position == 1 and last_price is not None else 0.0)
        return trader.realized + unrealized, unrealized

    def update_pnl_label(self, last_price):
        sep = "&nbsp;&nbsp;|&nbsp;&nbsp;"

        # Live Price view: show both strategies side by side
        if self.algorithm == LIVE:
            parts = []
            for name, trader in self.traders.items():
                total, _ = self._total(trader, last_price)
                parts.append(f"{name}: <b>{self._money(total)}</b> ({trader.closed_trades} trades)")
            self.pnl_label.setText("P&amp;L (1 share)" + sep + sep.join(parts))
            return

        trader = self.traders[self.algorithm]
        total, unrealized = self._total(trader, last_price)

        if trader.position == 1 and last_price is not None:
            open_text = f"Holding 1 share @ ${trader.entry_price:,.2f}"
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

        self.pnl_label.setText(
            f"<b>Total P&amp;L: {self._money(total)}</b>"
            f"{sep}Realized: {self._money(trader.realized)} ({trader.realized_pct:+.2%})"
            f"{sep}{open_text}{sep}{stats}"
        )

    def closeEvent(self, event):
        self.timer.stop()
        self.stream_id += 1
        self.stop_stream()
        super().closeEvent(event)