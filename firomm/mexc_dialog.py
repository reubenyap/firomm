"""One-shot private view. The paper worker never receives an account or key."""

from datetime import UTC, datetime
from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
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

from . import mexc_http, nonkyc_http
from .key_dialog import _field, _IdleTimer
from .vault import Vault, VaultError

_READERS = {"MEXC": mexc_http, "NonKYC": nonkyc_http}


def _fetch(entry, cancelled, result, *, venue):
    try:
        response = _READERS[venue].read_account(entry, cancelled)
    except (mexc_http.MexcError, nonkyc_http.NonKycError) as exc:
        response = str(exc)
    except Exception:  # noqa: BLE001 - never surface third-party request details
        # Never print a traceback with HTTP request data from a reader thread.
        response = "Account read failed. No snapshot displayed."
    if not cancelled.is_set():
        result.put(response)


def _utc(at):
    return datetime.fromtimestamp(at / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S")


class AccountDialog(QDialog):
    def __init__(self, parent, profile, venue):
        super().__init__(parent)
        if venue not in _READERS:
            raise ValueError("Choose a supported venue for read-only access.")
        self.profile = profile
        self.venue = venue
        self.setWindowTitle(f"{venue}   /   Read-only account")
        self.resize(750, 460)
        self.cancelled = Event()
        self.result = Queue()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        title = QLabel(f"{venue}   /   Real account   /   Read only")
        title.setObjectName("title")
        layout.addWidget(title)
        permissions = (
            "Use only SPOT_ACCOUNT_READ and SPOT_DEAL_READ."
            if venue == "MEXC"
            else "This app cannot verify NonKYC key permissions. Check them on the exchange first. "
            "Open orders include standard spot orders only."
        )
        info = QLabel(
            f"Unlock the saved {venue} entry for one signed lookup. Your API key goes to {venue} "
            f"and the secret signs requests locally. {permissions} "
            "Real funds stay separate from paper balances."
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
        self.permission = None
        if venue == "NonKYC":
            self.permission = QCheckBox(
                "I verified this dedicated key is read-only, with trading and withdrawals disabled."
            )
            self.permission.toggled.connect(self.read.setEnabled)
            self.read.setEnabled(False)
            layout.addWidget(self.permission)
        controls.addWidget(self.read)
        layout.addLayout(controls)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setObjectName("subhead")
        layout.addWidget(self.status)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        balances = (
            ["Asset", "Free", "Locked"] if venue == "MEXC" else ["Asset", "Free", "Held", "Pending"]
        )
        self.balances = self.table("Balances", balances)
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
        self.timeout = _IdleTimer(self)
        self.timeout.timeout.connect(self.reject)
        self.phrase.textEdited.connect(self.timeout.expired)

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
        if self.permission:
            self.permission.setChecked(False)
        for table in (self.balances, self.orders, self.fills):
            table.setRowCount(0)

    def set_busy(self, busy):
        self.phrase.setEnabled(not busy)
        if self.permission:
            self.permission.setEnabled(not busy)
        self.read.setEnabled(not busy and (not self.permission or self.permission.isChecked()))

    def fetch(self):
        if self.cancelled.is_set() or self.poller.isActive() or self.timeout.expired():
            return
        if self.permission and not self.permission.isChecked():
            return
        vault = Vault(self.profile)
        try:
            if not vault.exists():
                raise VaultError(f"Save a {self.venue} entry under API keys first.")
            vault.unlock(self.phrase.text())
            entry = vault.get(self.venue)
            if not entry or not entry.secret:
                raise VaultError(
                    f"Save a {self.venue} key with its paired secret under API keys first."
                )
        except VaultError as exc:
            self.status.setText(str(exc))
            return
        except (OSError, ValueError):
            self.status.setText("Unable to read this profile's local vault.")
            return
        finally:
            vault.lock()
            self.clear()
        if not self.timeout.refresh():
            return
        self.status.setText(f"Reading {self.venue}…")
        self.set_busy(True)
        try:
            Thread(
                target=_fetch,
                args=(entry, self.cancelled, self.result),
                kwargs={"venue": self.venue},
                daemon=True,
            ).start()
        except RuntimeError:
            self.set_busy(False)
            self.status.setText("Could not start the account reader. Unlock and try again.")
            return
        self.poller.start()

    def receive(self):
        if self.cancelled.is_set() or self.timeout.expired():
            return
        try:
            snapshot = self.result.get_nowait()
        except Empty:
            return
        self.poller.stop()
        if not self.timeout.refresh():
            return
        self.set_busy(False)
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
            self.set_busy(False)
        self.status.setText(f"Save a read-only {self.venue} key and secret under API keys first.")
        self.timeout.refresh()
        super().showEvent(event)

    def hideEvent(self, event):
        self.cancelled.set()
        self.timeout.clear()
        self.poller.stop()
        self.clear()
        self.status.clear()
        self.result = Queue()
        super().hideEvent(event)
