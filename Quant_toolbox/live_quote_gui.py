"""
Live FPGA option quotes window.

Live trades from Alpaca (or simulated prices) are sent to the FPGA over the
board's USB-UART. The FPGA updates the call price on every trade with
    C_now = C_ref + delta * dS + 0.5 * gamma * dS^2
and every few seconds the laptop re-centres it with an exact Black-Scholes
price, delta and gamma (black_Scholes.py).

The plot shows the stock price, and the FPGA's call price next to the exact
Black-Scholes price. The panel at the bottom shows how fast the board answers.

Link to the board:
  - JTAG (VIO), default: fpga_quote_vio.py, works on any board. Needs the
    quote_vio_top bitstream (QUOTE_BITFILE / QUOTE_LTXFILE); the board is
    programmed automatically.
  - UART: fpga_quote.py, needs the ARM program (fw/main.c) running.
  - Ethernet (UDP): fpga_quote.UdpTransport, same packets, needs the ARM
    program to answer them over lwIP as well.
"""

import math
import os
import queue
import threading
import time
from collections import deque
from datetime import date

import numpy as np
from PySide6.QtCore import QDate, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDoubleSpinBox,
    QFormLayout,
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
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure

from black_Scholes import black_scholes_call, black_scholes_delta, black_scholes_gamma
from fpga_quote import FpgaQuoter, QuoteError, UdpTransport
from fpga_quote_vio import FpgaQuoterVIO

DEFAULT_SYMBOL = "AAPL"
TRADING_DAYS = 252
MAX_POINTS = 3000         # points kept on the plot
REDRAW_MS = 250

VOL_HISTORICAL = "Historical (last ~120 days)"
VOL_IMPLIED = "Implied (Alpaca option chain)"
VOL_MANUAL = "Manual"

LINK_JTAG = "JTAG (VIO), any board"
LINK_UART = "UART (needs ARM program)"
LINK_UDP = "Ethernet / UDP (needs ARM program)"

BG = "#222222"
INK = "#ffffff"
INK_MUTED = "#a0a0a0"
GRID = "#3a3a3a"
PRICE_COLOR = "#7f8fa6"
BS_COLOR = "#c98500"      # same gold as Black-Scholes in the option pricer
FPGA_COLOR = "#b36ae2"    # same purple as the FPGA in the option pricer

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

QLineEdit, QDoubleSpinBox, QComboBox, QDateEdit {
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


# --------------------------------------------------------------------------- #
# Inputs that depend on the stock / option
# --------------------------------------------------------------------------- #
def historical_market(symbol):
    """S0 and daily volatility from recent daily closes (same as the option pricer)."""
    from option_gui import fetch_market
    return fetch_market(symbol)


def implied_volatility(symbol, expiry, strike):
    """Daily implied volatility of one call contract, from Alpaca's option chain."""
    from alpaca.data.historical.option import OptionHistoricalDataClient
    from alpaca.data.requests import OptionChainRequest
    from alpaca.trading.enums import ContractType

    client = OptionHistoricalDataClient(os.environ["ALPACA_API_KEY"],
                                        os.environ["ALPACA_SECRET_KEY"])
    chain = client.get_option_chain(OptionChainRequest(
        underlying_symbol=symbol, type=ContractType.CALL,
        expiration_date=expiry.isoformat(),
        strike_price_gte=strike, strike_price_lte=strike))
    for name, snap in chain.items():
        if snap.implied_volatility:
            # Alpaca quotes it per year; the model works per trading day
            return snap.implied_volatility / math.sqrt(TRADING_DAYS), name
    raise RuntimeError(f"no implied volatility for the {expiry} ${strike:g} call")


# --------------------------------------------------------------------------- #
# Price sources (each runs in its own thread and puts prices into a queue)
# --------------------------------------------------------------------------- #
def simulated_prices(out, S0, stop):
    """Random walk, ~50 prices a second, for when the market is closed."""
    rng = np.random.default_rng()
    S = S0
    while not stop.is_set():
        S *= math.exp(0.0004 * rng.standard_normal())
        out.put(S)
        time.sleep(0.02)


def alpaca_prices(out, symbol, stop, on_error):
    """Live trades, same stream as the trading window."""
    try:
        from alpaca.data.enums import DataFeed
        from alpaca.data.live import StockDataStream

        stream = StockDataStream(os.environ["ALPACA_API_KEY"],
                                 os.environ["ALPACA_SECRET_KEY"], feed=DataFeed.IEX)

        async def on_trade(trade):
            out.put(float(trade.price))

        stream.subscribe_trades(on_trade, symbol)
        threading.Thread(target=lambda: (stop.wait(), stream.stop()), daemon=True).start()
        stream.run()
    except Exception as e:
        if not stop.is_set():
            on_error(f"Price stream: {type(e).__name__}: {e}")


# --------------------------------------------------------------------------- #
# One quoting session: connect, set up the option, then quote every price
# --------------------------------------------------------------------------- #
class QuoteSession(QObject):
    status = Signal(str)      # progress messages for the window
    error = Signal(str)       # session stopped because of an error
    ready = Signal(dict)      # the option being priced (K, T, sigma, r, ...)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.prices = queue.Queue()
        self.lock = threading.Lock()
        # results, read by the window's redraw timer
        self.t = deque(maxlen=MAX_POINTS)
        self.S = deque(maxlen=MAX_POINTS)
        self.fpga = deque(maxlen=MAX_POINTS)
        self.exact = deque(maxlen=MAX_POINTS)
        self.board_us = deque(maxlen=MAX_POINTS)
        self.rtt_ms = deque(maxlen=MAX_POINTS)
        self.refs = deque(maxlen=200)          # times the model was refreshed
        self.count = 0
        self.option = None
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.stop_event.set()

    def _run(self):
        quoter = None
        try:
            quoter = self._connect()
            self._loop(quoter, *self._setup())
        except Exception as e:
            if not self.stop_event.is_set():
                self.error.emit(f"{type(e).__name__}: {e}")
        finally:
            self.stop_event.set()
            if quoter is not None:
                quoter.close()

    def _connect(self):
        if self.cfg["link"] == LINK_JTAG:
            quoter = FpgaQuoterVIO(progress=self.status.emit)
        elif self.cfg["link"] == LINK_UDP:
            address = self.cfg["address"] or "192.168.1.10"
            self.status.emit(f"Connecting to the board at {address}...")
            quoter = FpgaQuoter(transport=UdpTransport(address))
        else:
            port = self.cfg["port"] or None
            self.status.emit(f"Connecting to the board ({port or 'auto-detect'})...")
            quoter = FpgaQuoter(port)
        self.status.emit(f"Board found on {quoter.port}")
        return quoter

    def _setup(self):
        """Work out K, T, sigma, r for this option, then start the price feed."""
        cfg = self.cfg
        symbol = cfg["symbol"]
        notes = []

        market = None
        try:
            self.status.emit(f"Loading {symbol} market data...")
            market = historical_market(symbol)
        except Exception as e:
            notes.append(f"no market data ({e})")

        S_start = market["S0"] if market else 230.0
        K = cfg["K"] or round(S_start, 2)                       # 0 = at the money
        T = max(1, int(np.busday_count(date.today(), cfg["expiry"])))
        r = cfg["rate"] / TRADING_DAYS

        if cfg["vol_source"] == VOL_MANUAL:
            sigma, source = cfg["sigma"], "manual"
        elif cfg["vol_source"] == VOL_IMPLIED:
            try:
                self.status.emit("Looking up implied volatility...")
                sigma, contract = implied_volatility(symbol, cfg["expiry"], K)
                source = f"implied, {contract}"
            except Exception as e:
                notes.append(f"implied vol failed ({e}), using historical")
                sigma, source = None, None
        else:
            sigma, source = None, None
        if sigma is None:
            if market is None:
                raise RuntimeError("No volatility: market data failed. Choose Manual.")
            sigma, source = market["sigma"], "historical"

        self.option = {"symbol": symbol, "K": K, "T": T, "sigma": sigma, "r": r,
                       "source": source, "notes": notes}
        self.ready.emit(self.option)

        if cfg["simulate"]:
            src = threading.Thread(target=simulated_prices,
                                   args=(self.prices, S_start, self.stop_event))
            self.status.emit(f"Quoting {symbol} with simulated prices")
        else:
            src = threading.Thread(target=alpaca_prices,
                                   args=(self.prices, symbol, self.stop_event, self.error.emit))
            self.status.emit(f"Quoting {symbol} live (trades only arrive while the market is open)")
        src.daemon = True
        src.start()
        return K, T, sigma, r

    def _loop(self, quoter, K, T, sigma, r):
        refresh = self.cfg["refresh_s"]
        last_ref = -math.inf
        t0 = time.perf_counter()
        while not self.stop_event.is_set():
            try:
                S = self.prices.get(timeout=0.2)
            except queue.Empty:
                continue
            # If prices arrived faster than we could quote them, only the
            # newest one matters: quoting an old price is pointless.
            while True:
                try:
                    S = self.prices.get_nowait()
                except queue.Empty:
                    break

            now = time.perf_counter()

            # Slow path: exact Black-Scholes on the laptop, every `refresh` seconds
            if now - last_ref >= refresh:
                C = black_scholes_call(S, K, sigma, T, r)
                delta = black_scholes_delta(S, K, sigma, T, r)
                gamma = black_scholes_gamma(S, K, sigma, T, r)
                quoter.set_reference(S, float(C), float(delta), float(gamma))
                last_ref = now
                self.refs.append(now - t0)

            # Fast path: the FPGA reprices the call for this exact stock price
            q = quoter.quote(S)
            exact = float(black_scholes_call(S, K, sigma, T, r))

            with self.lock:
                self.t.append(time.perf_counter() - t0)
                self.S.append(S)
                self.fpga.append(q.call)
                self.exact.append(exact)
                self.board_us.append(q.board_ns / 1000)
                self.rtt_ms.append(q.round_trip_s * 1000)
                self.count += 1

    def snapshot(self):
        """Copies of the results, for drawing."""
        with self.lock:
            return (np.array(self.t), np.array(self.S), np.array(self.fpga),
                    np.array(self.exact), np.array(self.board_us), np.array(self.rtt_ms),
                    list(self.refs), self.count)


# --------------------------------------------------------------------------- #
# Window
# --------------------------------------------------------------------------- #
class LiveQuoteWindow(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("Live FPGA Quotes")
        self.setFont(QFont("Times", 14))

        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)

        self.session = None

        self.prompt = QLabel("Pick a stock and an option, then start live FPGA quotes")
        self.prompt.setAlignment(Qt.AlignCenter)
        self.prompt.setStyleSheet("font-size: 24pt")

        # ----- Inputs -----
        self.symbol_box = QLineEdit()
        self.symbol_box.setPlaceholderText(f"Ticker (blank = {DEFAULT_SYMBOL})")

        self.strike_box = QDoubleSpinBox()
        self.strike_box.setRange(0, 1_000_000)
        self.strike_box.setDecimals(2)
        self.strike_box.setSpecialValueText("At the money")      # shown when value == 0

        self.expiry_box = QDateEdit(QDate.currentDate().addDays(30))
        self.expiry_box.setCalendarPopup(True)
        self.expiry_box.setMinimumDate(QDate.currentDate().addDays(1))
        self.expiry_box.setDisplayFormat("yyyy-MM-dd")

        self.rate_box = QDoubleSpinBox()
        self.rate_box.setRange(0, 20)
        self.rate_box.setDecimals(2)
        self.rate_box.setSingleStep(0.25)
        self.rate_box.setSuffix(" % / year")
        self.rate_box.setValue(4.0)

        self.vol_box = QComboBox()
        self.vol_box.addItems([VOL_HISTORICAL, VOL_IMPLIED, VOL_MANUAL])
        self.sigma_box = QDoubleSpinBox()
        self.sigma_box.setRange(0.0001, 0.5)
        self.sigma_box.setDecimals(4)
        self.sigma_box.setSingleStep(0.001)
        self.sigma_box.setValue(0.015)
        self.sigma_box.setEnabled(False)
        self.vol_box.currentTextChanged.connect(
            lambda t: self.sigma_box.setEnabled(t == VOL_MANUAL))

        self.link_box = QComboBox()
        self.link_box.addItems([LINK_JTAG, LINK_UART, LINK_UDP])
        self.port_box = QLineEdit()
        self.port_box.setPlaceholderText("auto-detect (e.g. /dev/ttyUSB1)")
        self.port_box.setEnabled(False)
        self.address_box = QLineEdit()
        self.address_box.setPlaceholderText("192.168.1.10:5005")
        self.address_box.setEnabled(False)
        self.link_box.currentTextChanged.connect(
            lambda t: (self.port_box.setEnabled(t == LINK_UART),
                       self.address_box.setEnabled(t == LINK_UDP)))

        self.refresh_box = QDoubleSpinBox()
        self.refresh_box.setRange(0.1, 60)
        self.refresh_box.setDecimals(1)
        self.refresh_box.setSuffix(" s")
        self.refresh_box.setValue(1.0)

        self.sim_box = QCheckBox("Simulated prices (market closed)")

        left = QFormLayout()
        left.addRow("Stock:", self.symbol_box)
        left.addRow("Strike K:", self.strike_box)
        left.addRow("Expiry:", self.expiry_box)
        left.addRow("Interest rate:", self.rate_box)

        right = QFormLayout()
        right.addRow("Volatility:", self.vol_box)
        right.addRow("Manual σ (daily):", self.sigma_box)
        right.addRow("Link:", self.link_box)
        right.addRow("Serial port (UART):", self.port_box)
        right.addRow("Board address (UDP):", self.address_box)
        right.addRow("Model refresh:", self.refresh_box)
        right.addRow("Prices:", self.sim_box)

        for box in (self.symbol_box, self.strike_box, self.expiry_box, self.rate_box,
                    self.vol_box, self.sigma_box, self.link_box, self.port_box,
                    self.address_box, self.refresh_box):
            box.setFixedWidth(300)

        inputs = QHBoxLayout()
        inputs.addStretch()
        inputs.addLayout(left)
        inputs.addSpacing(40)
        inputs.addLayout(right)
        inputs.addStretch()

        # ----- Start / Stop -----
        self.button_row = QGridLayout()
        self.start_button = QPushButton("Start")
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        self.button_row.addWidget(self.start_button, 0, 0)
        self.button_row.addWidget(self.stop_button, 0, 1)

        # ----- Plot: stock on top, call prices below -----
        self.fig = Figure(figsize=(10, 6), facecolor=BG)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        self.toolbar.setStyleSheet("background-color: #dddddd;")
        self._setup_axes()

        self.status = QLabel("")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size: 14pt")

        # ----- Stats panel (bottom), same look as the P&L panel -----
        self.stats = QLabel("")
        self.stats.setAlignment(Qt.AlignCenter)
        self.stats.setTextFormat(Qt.RichText)
        self.stats.setWordWrap(True)
        self.stats.setStyleSheet(
            "font-size: 16pt; border: 1px solid #ffffff; border-radius: 5px; padding: 8px;"
        )

        layout = QVBoxLayout()
        layout.addWidget(self.prompt)
        layout.addLayout(inputs)
        layout.addLayout(self.button_row)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.canvas, stretch=1)
        layout.addWidget(self.status)
        layout.addWidget(self.stats)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_plot)
        self.timer.start(REDRAW_MS)

    # ------------------------------------------------------------------ #
    # Plot setup
    # ------------------------------------------------------------------ #
    def _setup_axes(self):
        self.ax_s, self.ax_c = self.fig.subplots(2, 1, sharex=True,
                                                 gridspec_kw={"height_ratios": [1, 1]})
        for ax in (self.ax_s, self.ax_c):
            ax.set_facecolor(BG)
            ax.tick_params(colors=INK_MUTED, labelsize=9)
            for spine in ax.spines.values():
                spine.set_color(GRID)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            ax.grid(color=GRID, linewidth=0.6)

        (self.s_line,) = self.ax_s.plot([], [], lw=1.5, color=PRICE_COLOR, label="stock price")
        self.k_line = self.ax_s.axhline(0, color=INK_MUTED, lw=1, ls="--", label="strike")
        self.k_line.set_visible(False)
        self.ax_s.set_ylabel("Stock ($)", color=INK_MUTED)

        (self.bs_line,) = self.ax_c.plot([], [], lw=2.2, color=BS_COLOR,
                                         label="Black-Scholes (exact, laptop)")
        (self.fpga_line,) = self.ax_c.plot([], [], lw=1.2, color=FPGA_COLOR,
                                           label="FPGA (delta-gamma, every trade)")
        self.ax_c.set_ylabel("Call price ($)", color=INK_MUTED)
        self.ax_c.set_xlabel("Time since start (s)", color=INK_MUTED)

        for ax in (self.ax_s, self.ax_c):
            leg = ax.legend(loc="upper left", fontsize=9, frameon=False)
            for t in leg.get_texts():
                t.set_color(INK)

        self.waiting = self.ax_s.text(0.5, 0.5, "Press Start", transform=self.ax_s.transAxes,
                                      ha="center", va="center", fontsize=14, color=INK_MUTED)
        self.ref_lines = []
        self.fig.subplots_adjust(left=0.08, right=0.98, top=0.92, bottom=0.12, hspace=0.12)

    # ------------------------------------------------------------------ #
    # Start / stop
    # ------------------------------------------------------------------ #
    def settings(self):
        return {
            "symbol": self.symbol_box.text().strip().upper() or DEFAULT_SYMBOL,
            "K": self.strike_box.value(),
            "expiry": self.expiry_box.date().toPython(),
            "rate": self.rate_box.value() / 100,
            "vol_source": self.vol_box.currentText(),
            "sigma": self.sigma_box.value(),
            "link": self.link_box.currentText(),
            "port": self.port_box.text().strip(),
            "address": self.address_box.text().strip(),
            "refresh_s": self.refresh_box.value(),
            "simulate": self.sim_box.isChecked(),
        }

    def start(self):
        self.stop()
        cfg = self.settings()
        self.prompt.setText(f"{cfg['symbol']}  |  live FPGA quotes")
        self.status.setText("Starting...")
        self.stats.setText("")
        self.waiting.set_text("Waiting for prices...")
        self.waiting.set_visible(True)
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)

        self.session = QuoteSession(cfg)
        self.session.status.connect(self.status.setText)
        self.session.error.connect(self.show_error)
        self.session.ready.connect(self.show_option)

    def stop(self):
        if self.session is not None:
            self.session.stop()
            self.session = None
            self.status.setText("Stopped")
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)

    def show_error(self, message):
        self.stop()
        self.status.setText(f"Stopped: {message}")

    def show_option(self, opt):
        self.option = opt
        self.k_line.set_ydata([opt["K"]] * 2)
        self.k_line.set_visible(True)
        self.k_line.set_label(f"strike ${opt['K']:,.2f}")
        leg = self.ax_s.legend(loc="upper left", fontsize=9, frameon=False)
        for t in leg.get_texts():
            t.set_color(INK)
        if opt["notes"]:
            self.status.setText("⚠ " + "; ".join(opt["notes"]))

    # ------------------------------------------------------------------ #
    # Redraw (timer, every REDRAW_MS)
    # ------------------------------------------------------------------ #
    def update_plot(self):
        if self.session is None:
            return
        t, S, fpga, exact, board_us, rtt_ms, refs, count = self.session.snapshot()
        if len(t) == 0:
            return
        self.waiting.set_visible(False)

        self.s_line.set_data(t, S)
        self.bs_line.set_data(t, exact)
        self.fpga_line.set_data(t, fpga)

        # thin vertical lines where the laptop re-centred the FPGA's model
        for line in self.ref_lines:
            line.remove()
        self.ref_lines = [ax.axvline(x, color=GRID, lw=0.8)
                          for x in refs if x >= t[0] for ax in (self.ax_s, self.ax_c)]

        for ax in (self.ax_s, self.ax_c):
            ax.relim(visible_only=True)
            ax.autoscale_view()

        opt = self.option
        self.ax_s.set_title(
            f"{opt['symbol']}  |  ${opt['K']:,.2f} call, {opt['T']} trading days to expiry  |  "
            f"σ = {opt['sigma']:.2%}/day ({opt['source']})",
            color=INK, fontsize=12, loc="left")
        self.canvas.draw_idle()

        err = fpga[-1] - exact[-1]
        sep = "&nbsp;&nbsp;|&nbsp;&nbsp;"
        self.stats.setText(
            f"Stock <b>${S[-1]:,.2f}</b>{sep}"
            f"FPGA call <b><span style='color:{FPGA_COLOR}'>${fpga[-1]:,.4f}</span></b>{sep}"
            f"Black-Scholes <span style='color:{BS_COLOR}'>${exact[-1]:,.4f}</span> "
            f"(diff ${err:+.4f}){sep}"
            f"Quotes: {count:,}<br>"
            f"On FPGA/board: median {np.median(board_us):.2f} µs{sep}"
            f"Round trip: median {np.median(rtt_ms):.2f} ms, "
            f"worst {np.max(rtt_ms):.2f} ms{sep}"
            f"Largest FPGA error: ${np.max(np.abs(fpga - exact)):.4f}"
        )

    def closeEvent(self, event):
        self.timer.stop()
        self.stop()
        super().closeEvent(event)
