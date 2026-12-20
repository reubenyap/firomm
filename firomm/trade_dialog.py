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
    QGridLayout,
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

from .execution import (
    TradingError,
    can_verify,
    confirm_fee,
    history,
    last_report,
    outstanding,
    pending,
    pending_fee,
    verify_closed,
)
from .key_dialog import BICONOMY_ACCESS, KeyDialog, _field
from .live_limits import BalanceMismatch, Limits, confirm_balances, saved
from .model import TRADING_VENUES
from .reads import ReadError
from .trading import (
    CLIENTS,
    INTERVAL,
    MODES,
    OPEN_WARNING,
    Plan,
    Session,
    diagnose,
    preview,
    resolve,
    suggest,
)
from .vault import Vault, VaultError, trading_slot


class _Control:
    """A stalled or sleeping desktop must not leave an unattended submission loop."""

    def __init__(self, worker_failed):
        self.worker_failed = worker_failed
        self._clock_lock = Lock()
        self.abort = Event()
        self.confirm = Event()
        self.confirm_phrase = None
        self.external_ids = ()
        self.confirm_fills = False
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

    def set(self):
        self.abort.set()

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


def _run(profile, entry, venue, plan, action, control, verification=None):
    result = "Stopped. Check the exchange for any outstanding orders."
    try:
        if action == "fee" and venue == "Biconomy":
            if not control.is_set():
                confirm_fee(profile, entry.key, *verification)
                result = "Recorded the verified Biconomy fee currency."
            return
        if action == "verify":
            sampled_at = time.monotonic()
            server_ms = CLIENTS[venue](None, control).server_ms()
            if not control.is_set():
                verify_closed(
                    profile, entry.key, *verification, server_ms=server_ms, sampled_at=sampled_at
                )
                result = (
                    f"Recorded external verification. {venue} orders are blocked until midnight UTC."
                )
            return
        if action in ("query", "cancel"):
            resolve(profile, entry, venue, cancel=action == "cancel")
            result = "All tracked orders are closed."
            return
        if pending(profile) or control.is_set():
            raise TradingError("Check outstanding orders before starting.")
        if venue == "MEXC" and action in ("test", "test_order"):
            result = diagnose(entry, control, plan)
            return
        if action == "suggest":
            market = CLIENTS[venue](entry, control).preflight()
            draft = suggest(venue, plan, market, saved(profile, venue=venue))
            preview(draft, market)  # No journal updates or session authorization.
            result = (draft, f"Free on {venue}: {market.firo:f} FIRO and {market.usdt:f} USDT.")
            return
        if action != "preview":
            raise TradingError("Unsupported trading action.")
        market = CLIENTS[venue](entry, control).preflight()
        try:
            detail = preview(plan, market, profile)
            stage = "preview"
        except BalanceMismatch as exc:
            detail = str(exc)
            control.external_ids = exc.closed_ids
            stage = "balances"
        ready = time.monotonic()
        control.events.put((stage, detail))
        while not control.is_set():
            if time.monotonic() - ready >= 60:
                result = "Preview expired. Unlock and check again."
                return
            if control.confirm.wait(0.2):
                if time.monotonic() - ready >= 60 or control.is_set():
                    return
                control.notify(
                    f"Checking {venue} balances again. No orders will be placed."
                    if stage == "balances"
                    else "Armed. Waiting for the request budget, then rechecking balances and prices."
                )
                if control.wait(max(0, ready + INTERVAL - time.monotonic())):
                    return
                if stage == "balances":
                    fresh = CLIENTS[venue](entry, control).preflight()
                    if not control.is_set():
                        ids = control.external_ids if control.confirm_fills else ()
                        confirm_balances(profile, market, fresh, venue=venue, external_ids=ids)
                        reason = " for external fills" if ids else ""
                        result = (
                            f"{venue} balances confirmed{reason}. Unlock and preview again to trade."
                        )
                    return
                result = Session(
                    profile, entry, plan, control, control.notify, preview_ms=market.server_ms
                ).run()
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
    "tolerance_bp": "Refresh tolerance (bp)",
    "max_age": "Maximum quote age (seconds)",
    "target_firo": "Target FIRO held",
}
_QUOTE_OPTIONS = {
    "tolerance_bp": "10 (0 to 100)",
    "max_age": "180 (24 to 600)",
    "target_firo": "Optional, between minimum and maximum FIRO",
}
_TIPS = {
    "total": "Maximum FIRO to buy or sell over the session. In a range each side has its own cap.",
    "limit": "Highest price per FIRO you will pay when buying, or lowest you will accept when selling.",
    "minutes": "How long to run. At expiry the bot requests cancellation of any remaining orders.",
    "fee_pct": "Highest fee you accept per fill, in percent. Enter 0.2 for 0.2%. Higher fees stop new orders.",
    "clip": "Maximum FIRO in one order. A smaller amount may be used to respect depth, inventory or pacing.",
    "participation": "Limit each buy to this percentage of the best bid size, and each sell to this percentage of the best ask size. At 5%, 100 FIRO of depth allows 5 FIRO.",
    "lower": "Lowest allowed quote price per FIRO. Both quotes must fit between the floor and ceiling.",
    "upper": "Highest allowed quote price per FIRO. If either quote falls outside the range, the bot cannot place the pair.",
    "width": "Distance from the midpoint to each quote. 100 bp = 1%. At 0.50 USDT that gives 0.495 and 0.505 before tick, book and fee adjustments.",
    "tolerance_bp": "How far a quote price can drift before replacement. 10 basis points is 0.1%.",
    "max_age": "Refresh a resting quote at the next check after this many seconds, even if its price is unchanged.",
    "target_firo": "Preferred total FIRO on this exchange, including locked funds. Above target the bot buys less. Below target it sells less. Leave blank to disable this adjustment.",
    "min_firo": "Lowest total FIRO balance allowed after sales and possible fees. Includes locked FIRO.",
    "max_firo": "Highest total FIRO balance allowed after purchases. Includes locked FIRO.",
    "daily_usdt": "Combined value of buys and sells at their limit prices for this exchange and UTC day. Open orders also use this budget.",
    "loss_usdt": "Stop for the UTC day if account value falls this much from its opening level. FIRO is valued at the best bid, so a price drop alone can trigger it.",
}
_LIMITS = {
    "min_firo": "Minimum FIRO held",
    "max_firo": "Maximum FIRO held",
    "daily_usdt": "Daily order value (USDT)",
    "loss_usdt": "Daily loss stop (USDT)",
}


class TradeDialog(QDialog):
    def __init__(self, parent, profile, venue, worker_failed):
        super().__init__(parent)
        self.worker_failed = worker_failed
        self.profile, self.venue = profile, venue
        self.invalidated = False
        self._showing_result = False
        self._suggested = {}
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
        self.exchange.setToolTip(
            "Choose the exchange for balances, orders and daily limits. Switching clears the form."
        )
        self.exchange.addItems(TRADING_VENUES)
        self.exchange.setCurrentText(venue)
        header.addWidget(self.exchange)
        self.keys = QPushButton("Set up API keys")
        self.keys.setToolTip(
            "Create or unlock your local vault, then check and save a dedicated trading key."
        )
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
        self.guide = QWidget()
        guide = QHBoxLayout(self.guide)
        guide.setContentsMargins(0, 0, 0, 0)
        hint = QLabel("Choose a strategy and unlock below to fill empty fields. Review before trading.")
        hint.setWordWrap(True)
        guide.addWidget(hint, 1)
        self.suggest = QPushButton("Suggest from balances")
        self.suggest.setAutoDefault(False)
        self.suggest.setToolTip(
            "Read balances, fees and market depth. Draft sizes use up to 5% of free funds and 5% of the best level. Keeps your entries and saved limits. No orders are sent."
        )
        self.suggest.clicked.connect(lambda: self.begin("suggest"))
        guide.addWidget(self.suggest)
        layout.addWidget(self.guide)
        self.scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll, 1)
        pane = QWidget()
        scroll.setWidget(pane)
        inner = QVBoxLayout(pane)
        self.form = QWidget()
        form = QFormLayout(self.form)
        form.setSizeConstraint(QFormLayout.SizeConstraint.SetMinimumSize)
        self.mode = QComboBox()
        self.mode.setToolTip(
            "Limit places one order. Buyback buys over time. Liquidation sells over time. Two-sided range quotes both sides."
        )
        self.mode.addItems(MODES)
        form.addRow("Strategy", self.mode)
        self.fields = {}
        for name, title in (_FIELDS | _LIMITS).items():
            field = QLineEdit()
            field.setAccessibleName(title)
            field.setMaxLength(28)
            field.setToolTip(_TIPS[name])
            self.fields[name] = field
            field.textChanged.connect(self._clear_result)
            if name in _FIELDS:
                form.addRow(title, field)
                form.labelForField(field).setToolTip(field.toolTip())
            if name in _QUOTE_OPTIONS:
                field.setPlaceholderText(_QUOTE_OPTIONS[name])
        self.mode.currentIndexChanged.connect(self._select)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        form.addRow(self.hint)
        self.limit_box = QWidget()
        limits = QGridLayout(self.limit_box)
        limits.setContentsMargins(0, 0, 0, 0)
        caption = QLabel(
            "The first eligible order sets limits for this exchange. You can only tighten them until midnight UTC."
        )
        caption.setWordWrap(True)
        caption.setObjectName("muted")
        limits.addWidget(caption, 0, 0, 1, len(_LIMITS))
        for column, (name, title) in enumerate(_LIMITS.items()):
            label = QLabel(title)
            label.setToolTip(_TIPS[name])
            label.setWordWrap(True)
            limits.addWidget(label, 1, column)
            limits.addWidget(self.fields[name], 2, column)
        form.addRow(self.limit_box)
        self.private_updates = QCheckBox(
            "Stream private orders and trades after TRADE MEXC\nREST checks continue."
        )
        self.private_updates.setToolTip(
            "Use a private WebSocket for this session only. Tests, previews and recovery use REST."
        )
        self.private_updates.toggled.connect(self._clear_result)
        form.addRow(self.private_updates)
        inner.addWidget(self.form)
        self.permission = QCheckBox("I verified eligibility and key permissions.")
        self.permission.setToolTip(
            "Check your account eligibility, spot permissions and withdrawal restrictions on this exchange first."
        )
        self.details = QLabel()
        self.details.setWordWrap(True)
        inner.addWidget(self.details)
        inner.addWidget(self.permission)
        self.phrase = _field("Vault passphrase")
        self.phrase.setToolTip(
            "Unlock this exchange’s trading key for one action. The passphrase stays on this device."
        )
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
        self.confirm.setToolTip(
            "Review the details and type the exact phrase shown to authorize this action."
        )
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
        self.test_mexc = button("Test MEXC", lambda: self.begin("test"))
        self.test_mexc.setToolTip("Check the trading key, account and market without an order.")
        self.test_order = button("Test order (no trade)", lambda: self.begin("test_order"))
        self.test_order.setToolTip(
            "Check the first strategy order with MEXC's test endpoint. "
            "For two-sided range, only the bid is tested."
        )
        self.start = button("Start real trading", self.arm)
        self.start.setObjectName("danger")
        self.query = button("Check status", lambda: self.begin("query"))
        self.cancel = button("Cancel pending", lambda: self.begin("cancel"))
        self.external = button("Verify manually", self.manual_verify)
        self._idle_actions = (
            self.preview,
            self.test_mexc,
            self.test_order,
            self.query,
            self.cancel,
            self.external,
        )
        self.stop = button("Stop and cancel", self.halt)
        self.stop.setObjectName("danger")
        buttons.addStretch()
        self.close_button = button("Paper trading", self.reject)
        self.preview.setToolTip(
            "Read the market and your account, then check these settings against daily limits. This sends no order."
        )
        self.start.setToolTip(
            "Confirm the action shown above. Starting a trading session can place real orders."
        )
        self.query.setToolTip("Check the tracked order and reconcile its fills with the exchange.")
        self.cancel.setToolTip("Request cancellation of tracked orders and check for fills.")
        self.external.setToolTip(
            "Record details you verified on the exchange. This sends no cancellation."
        )
        self.stop.setToolTip(
            "Stop the current action. During trading the bot also tries to cancel its orders."
        )
        self.close_button.setToolTip("Return to the simulator, which uses virtual funds.")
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
        permission = {
            "MEXC": "Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE.",
            "NonKYC": "NonKYC key permissions cannot be checked automatically. Verify them on NonKYC.",
            "Biconomy": BICONOMY_ACCESS
            + " Check fees on Biconomy. If a submission times out, verify the order there.",
        }[venue]
        self.details.setText(
            f"Unlock {trading_slot(venue)}. {permission} Disable transfers and withdrawals. "
            "Confirm authorization for this account, location and strategy. "
            "Use one profile and no other orders or bots."
        )
        for field in self.fields.values():
            field.clear()
        self.private_updates.setVisible(venue == "MEXC")
        self._select()
        self.reset()
        if not self.preview.isHidden():
            try:
                limits = saved(self.profile, venue=venue)
                if limits:
                    for name in _LIMITS:
                        self.fields[name].setText(format(getattr(limits, name), "f"))
            except TradingError as exc:
                self.status.setText(str(exc))

    def _clear_result(self):
        if self._showing_result and not self.control:
            self._showing_result = False
            self.status.clear()

    def manage_keys(self):
        if self.control or self.invalidated:
            return
        self.phrase.clear()
        self.permission.setChecked(False)
        self.private_updates.setChecked(False)
        self.confirm.clear()
        self._clear_result()
        self._clear_suggestions()
        dialog = KeyDialog(self, self.profile, trading_slot(self.venue), "REAL")
        try:
            dialog.exec()
            if dialog.last_saved == trading_slot(self.venue) and not self.order:
                self.status.setText(
                    "Trading key checked. Choose a strategy and use Suggest from balances or enter your own values."
                )
                self._showing_result = True
        finally:
            dialog.deleteLater()

    def _clear_suggestions(self):
        for name, value in self._suggested.items():
            if self.fields[name].text() == value:
                self.fields[name].clear()
        self._suggested.clear()

    def _apply_suggestions(self, draft, summary):
        if (
            self.control.is_set()
            or self.invalidated
            or draft.venue != self.venue
            or draft.mode != self.mode.currentText()
        ):
            self.reset("Balance lookup stopped. No suggestions applied.")
            return
        self._clear_suggestions()
        for name, field in self.fields.items():
            if field.isHidden() or field.text().strip():
                continue
            value = getattr(draft.limits if name in _LIMITS else draft, name)
            text = str(value) if isinstance(value, int) else format(value, "f")
            field.setText(text)
            self._suggested[name] = text
        self.reset(
            f"{summary} Filled {len(self._suggested)} fields. Kept your entries and saved limits. "
            "Review the values, then unlock again to preview."
        )
        self.scroll.verticalScrollBar().setValue(0)

    def _select(self):
        self._clear_result()
        self._clear_suggestions()
        self.private_updates.setChecked(False)
        mode = self.mode.currentText()
        paired = mode == "Two-sided range"
        form = self.form.layout()
        for name in _FIELDS:
            visible = (
                name in ("total", "minutes", "fee_pct")
                or (name == "limit" and not paired)
                or (name in ("lower", "upper", "width") and paired)
                or (name in _QUOTE_OPTIONS and paired)
                or (name in ("clip", "participation") and not mode.startswith("Limit"))
            )
            form.setRowVisible(self.fields[name], visible)
            if not visible and name in _QUOTE_OPTIONS:
                self.fields[name].clear()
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
                else f" {self.venue} limits can take liquidity if the market moves."
            )
        self.hint.setText(hint)

    def reset(self, message=""):
        recovery = self.order is not None
        self.private_updates.setChecked(False)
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
        self.confirm.setAccessibleName("Confirm real trading")
        self.confirm.setPlaceholderText("")
        self.start.hide()
        self.start.setText("Start real trading")
        self.stop.hide()
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.guide.hide()
        self.fee_detail = ""
        try:
            self.order = pending(self.profile)
            if self.order and self.order.venue != self.venue:
                raise TradingError(f"Reopen Real trading to resolve the {self.order.venue} order.")
            report = last_report(self.profile, self.order) if self.order else None
            awaiting = bool(report and report.terminal)
            if awaiting and self.venue == "Biconomy":
                fee = pending_fee(self.profile, self.order)
                if fee is not None:
                    self.fee_detail = (
                        f"Biconomy order {report.order_id}, local ticket {self.order.client_id}, "
                        f"fee {fee:f}"
                    )
            manual = bool(self.order and not awaiting and can_verify(self.profile, self.order))
            lost_ack = self.venue == "Biconomy" and self.order and report is None
            lookup = bool(self.order and not self.fee_detail)
            if lost_ack:
                # Biconomy cannot find a local ticket, but its other side may still be cancellable.
                lookup = any(
                    (other := last_report(self.profile, ticket)) and not other.terminal
                    for ticket in outstanding(self.profile)
                    if ticket != self.order
                )
            log = history(self.profile)
        except TradingError as exc:
            self.status.setText(str(exc))
            self.form.hide()
            for b in self._idle_actions:
                b.hide()
            return
        ready = not self.order and not recovery
        self.exchange.setEnabled(ready)
        self.keys.setEnabled(True)
        self.log.setPlainText(log)
        self.log.setVisible(bool(log))
        self.guide.setVisible(ready)
        self.form.setVisible(ready)
        self.form.setEnabled(True)
        self.preview.setVisible(ready)
        for b in (self.test_mexc, self.test_order):
            b.setVisible(ready and self.venue == "MEXC")
        self.external.setText("Confirm fee currency" if self.fee_detail else "Verify manually")
        self.external.setVisible(manual or bool(self.fee_detail))
        self.query.setVisible(lookup)
        self.cancel.setVisible(lookup and not awaiting)
        self.permission.setEnabled(True)
        self.phrase.setEnabled(True)
        if self.order:
            if self.fee_detail:
                message = (
                    f"{self.fee_detail}. The API omits the fee currency. Check every fill on Biconomy. "
                    "Leave this unresolved if currencies differ or you are unsure.\n" + message
                )
                self.confirm.setAccessibleName("Confirm Biconomy fee currency")
                self.confirm.setPlaceholderText("After verification, type FEE FIRO or FEE USDT")
                self.confirm.show()
            elif awaiting:
                message = (
                    f"Use Check status to reconcile the closed {self.venue} order's fills.\n" + message
                )
            else:
                action = "Use Cancel pending or check the exchange directly."
                if lost_ack:
                    action = (
                        f"Biconomy cannot look up local ticket {self.order.client_id}. "
                        "Check open orders and trade history directly on Biconomy."
                    )
                    if lookup:
                        action += " Use Cancel pending for the other side."
                message = (
                    f"Unresolved {self.order.side} on {self.venue} may still be live. {action}\n"
                    + message.removeprefix(OPEN_WARNING).strip()
                )
                if manual:
                    self.confirm.setAccessibleName("Confirm external closure")
                    self.confirm.setPlaceholderText(
                        f"Manual closure only: CLOSED {self.order.client_id}"
                    )
                    self.confirm.show()
                else:
                    message += f"\nUse Check status to reconcile {self.venue} fills after cancellation."
        self.status.setText(message.strip())
        if recovery and not self.order:
            self.phrase.hide()
            self.permission.hide()
            self.details.hide()

    def read_plan(self, *, test_order=False):
        def read(name):
            field = self.fields[name]
            value = field.text().strip()
            integer = name in ("minutes", "max_age")
            pattern = r"[0-9]{1,4}" if integer else r"[0-9]{1,12}(?:\.[0-9]{1,12})?"
            if not re.fullmatch(pattern, value):
                kind = "whole" if integer else "decimal"
                raise TradingError(f"Enter a {kind} number for {field.accessibleName()}.")
            return int(value) if integer else D(value)

        values = {
            name: read(name)
            for name in _FIELDS
            if not self.fields[name].isHidden()
            and (name not in _QUOTE_OPTIONS or self.fields[name].text().strip())
        }
        if self.venue == "MEXC":
            values["private_updates"] = not test_order and self.private_updates.isChecked()
        if not test_order or self.venue != "MEXC" or "target_firo" in values:
            values["limits"] = Limits(**{name: read(name) for name in _LIMITS})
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

    def manual_verify(self):
        if self.invalidated or self.control or not self.order or self.external.isHidden():
            return
        value = self.confirm.text()
        if self.fee_detail:
            if value not in ("FEE FIRO", "FEE USDT"):
                self.status.setText(
                    f"{self.fee_detail}. Verify the currency on Biconomy, then type FEE FIRO or FEE USDT."
                )
                return
            action = "fee"
            value = value.removeprefix("FEE ")
            warning = (
                f"{self.fee_detail} {value}. I verified this total on Biconomy and confirmed that "
                f"all fees for this order were paid in {value}."
            )
        else:
            if value != "CLOSED " + self.order.client_id:
                self.status.setText(
                    "First verify final status and fills at the exchange. Then type CLOSED "
                    "and the local ticket ID shown below, separated by a space."
                )
                return
            action = "verify"
            warning = (
                "This sends no cancellation. I verified directly on the exchange that this order "
                "cannot fill again and accounted for any fills. "
                f"FiroMM will read {self.venue}'s public clock and block further {self.venue} orders "
                "until midnight UTC."
            )
        answer = QMessageBox.warning(
            self, "External verification", warning, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer == QMessageBox.Yes:
            self.begin(action, verification=(self.order, value))

    def begin(self, action, *, verification=None):
        recovery = action in ("query", "cancel", "verify", "fee")
        if self.invalidated or self.control or bool(self.order) != recovery:
            return
        testing = action in ("test", "test_order")
        if testing and self.venue != "MEXC":
            return
        self._clear_result()
        try:
            plan = None
            if action == "suggest":
                if not self.permission.isChecked() or not self.phrase.text():
                    field = self.phrase if self.permission.isChecked() else self.permission
                    field.setFocus()
                    self.scroll.ensureWidgetVisible(self.phrase)
                    raise TradingError(
                        "Confirm permissions and enter the vault passphrase below, then choose Suggest from balances. Use Set up API keys first if needed."
                    )
                plan = self.mode.currentText()
            if action in ("preview", "test_order"):
                plan = self.read_plan(test_order=testing)
            entry = self.unlock()
        except (TradingError, VaultError) as exc:
            self.phrase.clear()
            self.status.setText(str(exc))
            return
        self._showing_result = testing or action == "suggest"
        self.control = _Control(self.worker_failed)
        self.close_button.setEnabled(False)
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.guide.hide()
        self.form.setEnabled(False)
        self.permission.setEnabled(False)
        self.phrase.setEnabled(False)
        for widget in (*self._idle_actions, self.confirm):
            widget.hide()
        self.stop.setText(
            "Stop lookup" if action == "suggest" else "Stop test" if testing else "Stop and cancel"
        )
        self.stop.setVisible(not self.order)
        self.stop.setEnabled(True)
        self.status.setText(f"Checking {self.venue}…")
        try:
            Thread(
                target=_run,
                args=(self.profile, entry, self.venue, plan, action, self.control, verification),
                name="real-spot",
            ).start()
        except RuntimeError:
            self.reset("Could not start the real trading thread.")
            return
        self.timer.start()

    def arm(self):
        if not self.control or self.start.isHidden() or self.control.is_set():
            return
        if self.control.external_ids and self.confirm.text() == f"FILLS {self.venue}":
            self.control.confirm_fills = True
        elif self.confirm.text() != self.control.confirm_phrase:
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
                    if isinstance(message, tuple):
                        self._apply_suggestions(*message)
                    else:
                        self.reset(message)
                elif stage in ("preview", "balances") and not self.control.is_set():
                    self.status.setText(message)
                    if stage == "balances":
                        self.control.confirm_phrase = f"BALANCES {self.venue}"
                        label = (
                            "Reconcile balances" if self.control.external_ids else "Confirm balances"
                        )
                        self.confirm.setAccessibleName(label)
                        self.start.setText(label)
                        self.stop.setText("Stop balance check")
                    else:
                        self.control.confirm_phrase = f"TRADE {self.venue}"
                    phrase = self.control.confirm_phrase
                    if self.control.external_ids:
                        phrase = f"FILLS {self.venue} or {phrase}"
                    self.confirm.setPlaceholderText(f"Type {phrase} to confirm within 60 seconds")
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
        self.private_updates.setChecked(False)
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
