"""
Launcher for toolkit
"""

import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from live_quote_gui import LiveQuoteWindow
from mm_gui import MarketMakerWindow
from option_gui import OptionPricerWindow
from trading_gui import TradingWindow


class WindowLauncher(QPushButton):

    def __init__(self, text, window_class, parent=None):
        super().__init__(text, parent)
        self.window_class = window_class
        self._window = None
        self.clicked.connect(self.open)

    def open(self):
        if self._window is None:
            self._window = self.window_class()
            self._window.setAttribute(Qt.WA_DeleteOnClose)
            self._window.destroyed.connect(self.clear)
        self._window.show()
        self._window.raise_()
        self._window.activateWindow()

    def clear(self):
        self._window = None


class FinanceProgram(QMainWindow):
    def __init__(self):
        super().__init__()

        self.setStyleSheet("""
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
""")
        self.setWindowTitle("Quant Toolkit")

        serifFont = QFont("Times", 32)
        self.setFont(serifFont)

        (width, height) = QGuiApplication.primaryScreen().size().toTuple()
        self.resize(width, height)

        self.prompt = QLabel("Select what to run")
        self.prompt.setAlignment(Qt.AlignCenter)
        self.prompt.setStyleSheet("font-size: 24pt")

        layout = QVBoxLayout()
        layout.addWidget(self.prompt)
        BottomLayout = QHBoxLayout()
        BottomLayout.addWidget(WindowLauncher("Trading Algorithms", TradingWindow))
        BottomLayout.addWidget(WindowLauncher("Option Pricing", OptionPricerWindow))
        BottomLayout.addWidget(WindowLauncher("Live FPGA Quotes", LiveQuoteWindow))
        BottomLayout.addWidget(WindowLauncher("FPGA Market Maker", MarketMakerWindow))
        layout.addLayout(BottomLayout)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)


def main():
    app = QApplication(sys.argv)
    window = FinanceProgram()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
