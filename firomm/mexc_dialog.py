"""One-shot private view. The paper worker never receives an account or key."""

from datetime import UTC, datetime
from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
)

from .key_dialog import _field
from .mexc_http import MexcError, read_account
from .vault import Vault, VaultError


def _fetch(entry, cancelled, result):
    try:
        response = read_account(entry, cancelled)
    except MexcError as exc:
        response = str(exc)
    except Exception:  # noqa: BLE001 - never surface third-party request details
        # Never print a traceback with HTTP request data from a reader thread.
        response = "Account read failed. No snapshot displayed."
    if not cancelled.is_set():
        result.put(response)


def _utc(at):
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S")


class AccountDialog(QDialog):
    def __init__(self, parent, profile):
        super().__init__(parent)
        self.profile = profile
        self.setWindowTitle("MEXC   /   Read-only account")
        self.resize(750, 460)
        self.cancelled = Event()
        self.result = Queue()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        title = QLabel("Real account   /   Read only")
        title.setObjectName("title")
        layout.addWidget(title)
        info = QLabel(
            "Unlock the saved MEXC entry for one signed lookup. Your API key goes to MEXC, "
            "and the secret signs requests locally. Use only SPOT_ACCOUNT_READ and "
            "SPOT_DEAL_READ. Real funds stay separate from paper balances."
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        controls = QHBoxLayout()
        self.phrase = _field("Vault passphrase")
        self.phrase.setPlaceholderText("Vault passphrase")
        controls.addWidget(self.phrase)
        self.read = QPushButton("Read account once")
        self.read.setObjectName("primary")
        self.read.clicked.connect(self.fetch)
        controls.addWidget(self.read)
        layout.addLayout(controls)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setObjectName("subhead")
        layout.addWidget(self.status)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.balances = self.table("Balances", ["Asset", "Free", "Locked"])
        self.orders = self.table("Open orders", ["UTC", "Side", "Price", "FIRO", "Filled"])
        self.fills = self.table("Recent fills", ["UTC", "Side", "Price", "FIRO", "Fee", "Asset"])
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("FIRO/USDT   /   Last 50 fills at most   /   Clears after 60 seconds"))
        bottom.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        self.poller = QTimer(self, interval=100)
        self.poller.timeout.connect(self.receive)
        self.timeout = QTimer(self, interval=60_000, singleShot=True)
        self.timeout.timeout.connect(self.reject)

    def table(self, title, headings):
        table = QTableWidget(0, len(headings))
        table.setHorizontalHeaderLabels(headings)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        self.tabs.addTab(table, title)
        return table

    def clear(self):
        self.phrase.setText("")
        for table in (self.balances, self.orders, self.fills):
            table.setRowCount(0)

    def fetch(self):
        if self.cancelled.is_set() or self.poller.isActive():
            return
        vault = Vault(self.profile)
        try:
            if not vault.exists():
                raise VaultError("Save a MEXC entry under API keys first.")
            vault.unlock(self.phrase.text())
            entry = vault.get("MEXC")
            if not entry or not entry.secret:
                raise VaultError("Save a MEXC key with its paired secret under API keys first.")
        except VaultError as exc:
            self.status.setText(str(exc))
            return
        except (OSError, ValueError):
            self.status.setText("Unable to read this profile's local vault.")
            return
        finally:
            vault.lock()
            self.clear()
        self.status.setText("Checking permissions and reading MEXC…")
        self.read.setEnabled(False)
        self.phrase.setEnabled(False)
        self.timeout.start()
        Thread(target=_fetch, args=(entry, self.cancelled, self.result), daemon=True).start()
        self.poller.start()

    def receive(self):
        if self.cancelled.is_set():
            return
        try:
            snapshot = self.result.get_nowait()
        except Empty:
            return
        self.poller.stop()
        self.timeout.start()
        self.read.setEnabled(True)
        self.phrase.setEnabled(True)
        if isinstance(snapshot, str):
            self.status.setText(snapshot)
            return
        self.status.setText(
            f"Snapshot requested at {_utc(snapshot.at)} UTC   /   Maker {snapshot.maker:.5%}"
            f"   /   Taker {snapshot.taker:.5%}"
        )
        for table, rows in (
            (self.balances, snapshot.balances),
            (self.orders, snapshot.orders),
            (self.fills, snapshot.fills),
        ):
            table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    if j == 0 and table is not self.balances:
                        value = _utc(value)
                    text = "Unreported" if value is None else str(value)
                    table.setItem(i, j, QTableWidgetItem(text))

    def showEvent(self, event):
        if self.cancelled.is_set():
            # A minimized dialog can return while its old reader is winding down.
            # Never clear the cancellation flag held by that reader.
            self.cancelled = Event()
            self.read.setEnabled(True)
            self.phrase.setEnabled(True)
        self.status.setText("Save a read-only MEXC key and secret under API keys first.")
        self.timeout.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self.cancelled.set()
        self.timeout.stop()
        self.poller.stop()
        self.clear()
        self.status.clear()
        self.result = Queue()
        super().hideEvent(event)
