"""Explicitly armed real trading. Keep credentials and exchange traffic off the paper worker."""

import re
import time
from decimal import Decimal as D
from queue import Empty, Queue
from threading import Event, Lock, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .execution import TradingError, history, pending, verify_closed
from .key_dialog import KeyDialog, _field
from .model import LIVE_VENUES
from .reads import ReadError
from .trading import CLIENTS, INTERVAL, MODES, Plan, Session, preview, resolve
from .vault import Vault, VaultError, trading_slot


class _Control:
    """A stalled or sleeping desktop must not leave an unattended submission loop."""

    def __init__(self, worker_failed):
        self.worker_failed = worker_failed
        self._clock_lock = Lock()
        self.abort = Event()
        self.confirm = Event()
        self.events = Queue()
        self.beat = time.monotonic()
        self.offset = time.time() - self.beat

    def is_set(self, *, heartbeat=False):
        with self._clock_lock:
            now = time.monotonic()
            if (
                self.worker_failed.is_set()
                or not 0 <= now - self.beat < 3
                or abs(time.time() - now - self.offset) > 3
            ):
                self.abort.set()
            elif heartbeat:
                self.beat = now
            return self.abort.is_set()

    def wait(self, seconds):
        until = time.monotonic() + seconds
        while not self.is_set():
            remaining = until - time.monotonic()
            if remaining <= 0:
                return False
            self.abort.wait(min(remaining, 0.25))
        return True

    def notify(self, message):
        self.events.put(("progress", message))


def _run(profile, entry, venue, plan, action, control):
    result = "Stopped. Check the exchange for any outstanding orders."
    try:
        if action != "preview":
            resolve(profile, entry, venue, cancel=action == "cancel")
            result = "All tracked orders are closed."
            return
        if pending(profile) or control.is_set():
            raise TradingError("Check outstanding orders before starting.")
        market = CLIENTS[venue](entry, control).preflight()
        detail = preview(plan, market)
        ready = time.monotonic()
        control.events.put(("preview", detail))
        while not control.is_set():
            if time.monotonic() - ready >= 60:
                result = "Preview expired. Unlock and check again."
                return
            if control.confirm.wait(0.2):
                if time.monotonic() - ready >= 60:
                    return
                control.notify(
                    "Armed. Waiting for the request budget, then rechecking balances and prices."
                )
                if not control.wait(max(0, ready + INTERVAL - time.monotonic())):
                    result = Session(profile, entry, plan, control, control.notify).run()
                return
    except (TradingError, ReadError) as exc:
        result = str(exc)
    except Exception:  # noqa: BLE001 - never log a request or secret from this thread
        result = "Real trading stopped unexpectedly. Check open orders directly on the exchange."
    finally:
        control.events.put(("done", result))


_FIELDS = {
    "total": "Total FIRO",
    "limit": "Limit price (USDT)",
    "minutes": "Duration (minutes, 1 to 1,440)",
    "fee_pct": "Maximum fee (%)",
    "clip": "Maximum FIRO per order",
    "participation": "Share of best level (%, up to 10)",
    "lower": "Range floor (USDT)",
    "upper": "Range ceiling (USDT)",
    "width": "Half-width (basis points)",
}


class TradeDialog(QDialog):
    def __init__(self, parent, profile, venue, worker_failed):
        super().__init__(parent)
        self.worker_failed = worker_failed
        self.profile, self.venue = profile, venue
        self.invalidated = False
        self.control = None
        self.order = None
        self.resize(680, min(745, self.screen().availableGeometry().height() - 60))
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        title = QLabel("FiroMM   /   Real trading   /   FIRO/USDT")
        title.setObjectName("title")
        header.addWidget(title)
        header.addStretch()
        self.exchange = QComboBox()
        self.exchange.setAccessibleName("Trading exchange")
        self.exchange.addItems(LIVE_VENUES)
        self.exchange.setCurrentText(venue)
        header.addWidget(self.exchange)
        self.keys = QPushButton("API keys")
        self.keys.setAutoDefault(False)
        self.keys.clicked.connect(self.manage_keys)
        header.addWidget(self.keys)
        layout.addLayout(header)
        warning = QLabel(
            "Orders use real money. Losses are possible. Paper safeguards and lots do not apply. "
            "Stop requests cancellation. Orders may remain live after an outage or crash."
        )
        warning.setObjectName("warning")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll, 1)
        pane = QWidget()
        scroll.setWidget(pane)
        inner = QVBoxLayout(pane)
        self.form = QWidget()
        form = QFormLayout(self.form)
        self.mode = QComboBox()
        self.mode.addItems(MODES)
        form.addRow("Strategy", self.mode)
        self.fields = {}
        for name, title in _FIELDS.items():
            field = QLineEdit()
            field.setAccessibleName(title)
            field.setMaxLength(28)
            self.fields[name] = field
            form.addRow(title, field)
        self.mode.currentIndexChanged.connect(self._select)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        form.addRow(self.hint)
        inner.addWidget(self.form)
        self.permission = QCheckBox("I verified eligibility and key permissions.")
        self.details = QLabel()
        self.details.setWordWrap(True)
        inner.addWidget(self.details)
        inner.addWidget(self.permission)
        self.phrase = _field("Vault passphrase")
        self.phrase.setPlaceholderText("Vault passphrase")
        inner.addWidget(self.phrase)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(105)
        self.log.setAccessibleName("Recent real orders")
        inner.addWidget(self.log)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setObjectName("subhead")
        layout.addWidget(self.status)
        self.confirm = QLineEdit()
        self.confirm.setAccessibleName("Confirm real trading")
        layout.addWidget(self.confirm)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)

        def button(title, slot):
            widget = QPushButton(title)
            widget.setAutoDefault(False)
            widget.clicked.connect(slot)
            buttons.addWidget(widget)
            return widget

        self.preview = button("Preview real orders", lambda: self.begin("preview"))
        self.preview.setObjectName("primary")
        self.start = button("Start real trading", self.arm)
        self.start.setObjectName("danger")
        self.query = button("Check status", lambda: self.begin("query"))
        self.cancel = button("Cancel pending", lambda: self.begin("cancel"))
        self.external = button("Verify manually", self.manual_close)
        self.stop = button("Stop and cancel", self.halt)
        self.stop.setObjectName("danger")
        buttons.addStretch()
        self.close_button = button("Paper trading", self.reject)
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.receive)
        self.timeout = QTimer(self, interval=60_000, singleShot=True)
        self.timeout.timeout.connect(self.phrase.clear)
        self.phrase.textEdited.connect(self.timeout.start)
        self.exchange.currentTextChanged.connect(self.change_venue)
        self.change_venue(venue)

    def change_venue(self, venue):
        if self.control or self.order or self.invalidated:
            self.exchange.setCurrentText(self.venue)
            return
        self.venue = venue
        self.setWindowTitle(f"FiroMM   /   Real trading   /   {venue}   /   FIRO/USDT")
        permission = (
            "Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE."
            if venue == "MEXC"
            else "NonKYC key permissions cannot be checked automatically. Verify them on NonKYC."
        )
        self.details.setText(
            f"Unlock {trading_slot(venue)}. {permission} Disable transfers and withdrawals. "
            "Confirm authorization for this account, location and strategy. "
            "Use one profile and no other orders or bots."
        )
        for field in self.fields.values():
            field.clear()
        self._select()
        self.reset()

    def manage_keys(self):
        if self.control or self.invalidated:
            return
        self.phrase.clear()
        self.permission.setChecked(False)
        self.confirm.clear()
        dialog = KeyDialog(self, self.profile, trading_slot(self.venue), "REAL")
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _select(self):
        mode = self.mode.currentText()
        paired = mode == "Two-sided range"
        form = self.form.layout()
        for name, field in self.fields.items():
            visible = (
                name in ("total", "minutes", "fee_pct")
                or (name == "limit" and not paired)
                or (name in ("lower", "upper", "width") and paired)
                or (name in ("clip", "participation") and not mode.startswith("Limit"))
            )
            form.setRowVisible(field, visible)
        total = self.fields["total"]
        title = "Total FIRO per side" if paired else _FIELDS["total"]
        form.labelForField(total).setText(title)
        total.setAccessibleName(title)
        hint = (
            "One limit order. A marketable price can fill immediately."
            if mode.startswith("Limit")
            else "Both buy and sell can fill. Quotes refresh until either side reaches its cap."
            if paired
            else "The buy ceiling or sell floor applies to every slice. Unfilled amounts can remain."
        )
        if not mode.startswith("Limit"):
            hint += (
                " MEXC uses maker-only orders."
                if self.venue == "MEXC"
                else " NonKYC limits can take liquidity if the market moves."
            )
        self.hint.setText(hint)

    def reset(self, message=""):
        recovery = self.order is not None
        self.control = None
        self.timer.stop()
        self.close_button.setEnabled(True)
        if self.invalidated:
            self.reject()
            return
        self.phrase.clear()
        self.permission.setChecked(False)
        self.confirm.clear()
        self.confirm.hide()
        self.start.hide()
        self.stop.hide()
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        try:
            self.order = pending(self.profile)
            log = history(self.profile)
        except TradingError as exc:
            self.status.setText(str(exc))
            self.form.hide()
            for b in (self.preview, self.query, self.cancel, self.external):
                b.hide()
            return
        self.exchange.setEnabled(not self.order and not recovery)
        self.keys.setEnabled(True)
        self.log.setPlainText(log)
        self.log.setVisible(bool(log))
        self.form.setVisible(not self.order)
        self.form.setEnabled(True)
        self.preview.setVisible(not self.order)
        for b in (self.query, self.cancel, self.external):
            b.setVisible(bool(self.order))
        self.permission.setEnabled(True)
        self.phrase.setEnabled(True)
        if self.order:
            message += f"\nUnresolved on {self.order.venue}. Check the venue before any new order."
            self.confirm.setPlaceholderText(f"Manual closure only: CLOSED {self.order.client_id}")
            self.confirm.show()
        self.status.setText(message.strip())
        if recovery and not self.order:
            self.form.hide()
            self.preview.hide()
            self.phrase.hide()
            self.permission.hide()
            self.details.hide()

    def read_plan(self):
        values = {}
        for name, field in self.fields.items():
            if field.isHidden():
                continue
            value = field.text().strip()
            pattern = r"[0-9]{1,4}" if name == "minutes" else r"[0-9]{1,12}(?:\.[0-9]{1,12})?"
            if not re.fullmatch(pattern, value):
                raise TradingError(f"Enter a decimal number for {_FIELDS[name]}.")
            values[name] = int(value) if name == "minutes" else D(value)
        return Plan(self.venue, self.mode.currentText(), **values)

    def unlock(self):
        vault = Vault(self.profile)
        try:
            if not self.permission.isChecked():
                raise TradingError("Check your account and key permissions first.")
            vault.unlock(self.phrase.text())
            entry = vault.get(trading_slot(self.venue))
            if not entry or not entry.secret:
                raise TradingError(f"Save a dedicated {self.venue} trading entry under API keys.")
            return entry
        except (OSError, ValueError) as exc:
            if isinstance(exc, TradingError):
                raise
            raise TradingError("Cannot open this profile's vault.") from None
        finally:
            self.phrase.clear()
            vault.lock()

    def manual_close(self):
        if self.invalidated or self.control or not self.order:
            return
        try:
            if self.confirm.text() != "CLOSED " + self.order.client_id:
                raise TradingError(
                    "First verify final status and fills at the exchange. Then type CLOSED "
                    "and the client ID shown below, separated by a space."
                )
            if (
                QMessageBox.warning(
                    self,
                    "External verification",
                    "This only clears the local hold. It sends no cancellation. I verified directly on "
                    "the exchange that this order cannot fill again and accounted for any fills.",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
            if self.invalidated:
                return
            verify_closed(self.profile, self.unlock().key, self.order, self.confirm.text())
            self.reset("Recorded external verification. Check actual fills on the exchange.")
        except (TradingError, VaultError) as exc:
            self.status.setText(str(exc))

    def begin(self, action):
        if self.invalidated or self.control or bool(self.order) != (action != "preview"):
            return
        try:
            plan = self.read_plan() if not self.order else None
            entry = self.unlock()
        except (TradingError, VaultError) as exc:
            self.status.setText(str(exc))
            return
        self.control = _Control(self.worker_failed)
        self.close_button.setEnabled(False)
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.form.setEnabled(False)
        self.permission.setEnabled(False)
        self.phrase.setEnabled(False)
        for widget in (self.preview, self.query, self.cancel, self.external, self.confirm):
            widget.hide()
        self.stop.setVisible(not self.order)
        self.stop.setEnabled(True)
        self.status.setText(f"Checking {self.venue}…")
        try:
            Thread(
                target=_run,
                args=(self.profile, entry, self.venue, plan, action, self.control),
                name="real-spot",
            ).start()
        except RuntimeError:
            self.reset("Could not start the real trading thread.")
            return
        self.timer.start()

    def arm(self):
        if not self.control or self.start.isHidden() or self.control.is_set():
            return
        if self.confirm.text() != f"TRADE {self.venue}":
            self.confirm.setFocus()
            return
        self.start.hide()
        self.confirm.clear()
        self.confirm.hide()
        self.control.confirm.set()

    def receive(self):
        if not self.control:
            return
        self.control.is_set(heartbeat=True)
        try:
            while self.control:
                stage, message = self.control.events.get_nowait()
                if stage == "done":
                    self.reset(message)
                elif stage == "preview" and not self.control.is_set():
                    self.status.setText(message)
                    self.confirm.setPlaceholderText(
                        f"Type TRADE {self.venue} to confirm within 60 seconds"
                    )
                    self.confirm.show()
                    self.start.show()
                    self.confirm.setFocus()
                elif stage == "progress":
                    self.status.setText(message)
                    self.log.setPlainText(history(self.profile))
                    self.log.show()
        except Empty:
            pass
        except TradingError:
            self.halt()

    def invalidate(self):
        """Do not allow another preview after the profile worker fails."""
        self.invalidated = True
        self.reject()

    def halt(self):
        self.phrase.clear()
        self.confirm.clear()
        self.permission.setChecked(False)
        if self.control:
            self.control.abort.set()
            self.start.hide()
            self.confirm.hide()
            self.stop.setEnabled(False)
            self.status.setText("Stopping. Checking outstanding orders…")

    def reject(self):
        if self.control:
            self.halt()
            return
        super().reject()

    def hideEvent(self, event):
        if self.window().isMinimized():
            # Keep an armed session and its order history visible on restore.
            # The heartbeat and deadline still apply while minimized.
            if not self.control or not self.control.confirm.is_set():
                self.halt()
            super().hideEvent(event)
            return
        self.halt()
        self.log.clear()
        self.status.clear()
        super().hideEvent(event)
