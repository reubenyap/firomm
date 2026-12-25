"""Explicitly armed real trading. Keep credentials and exchange traffic off the paper worker."""

import time
from math import ceil
from queue import Empty, Queue
from threading import Event, Lock, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .execution import (
    TradingError,
    can_verify,
    confirm_fee,
    dashboard_orders,
    history,
    last_report,
    order_cursor,
    outstanding,
    pending,
    pending_fee,
    verify_closed,
)
from .key_dialog import BICONOMY_ACCESS, KeyDialog, _field
from .live_limits import BalanceMismatch, confirm_balances, saved
from .model import TRADING_VENUES
from .reads import ReadError
from .trade_dashboard import TradeDashboard
from .trade_form import LIMITS as _LIMITS
from .trade_form import FieldError, field_names, plan_values, strategy_values
from .trade_setup import _QUOTE_OPTIONS, TradeSetup, label
from .trading import (
    CLIENTS,
    INTERVAL,
    MODES,
    OPEN_WARNING,
    Plan,
    Session,
    diagnose,
    preview,
    preview_details,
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
        self.deadline = None
        self.session_cursor = None
        self.session_error = False
        self.interrupted = False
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
                if not self.abort.is_set():
                    self.interrupted = True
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

    def update(self, snapshot):
        self.events.put(("snapshot", snapshot))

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
            summary, tickets, risk = preview_details(plan, market, profile, dashboard=True)
            detail = (summary, plan, market, tickets, risk)
            stage = "preview"
        except BalanceMismatch as exc:
            detail = str(exc)
            control.external_ids = exc.closed_ids
            stage = "balances"
        ready = time.monotonic()
        control.deadline = ready + 60
        control.events.put((stage, detail))
        while not control.is_set():
            if time.monotonic() >= control.deadline:
                result = "Preview expired. Unlock and check again."
                return
            if control.confirm.wait(0.2):
                if time.monotonic() >= control.deadline or control.is_set():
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
                control.session_cursor = order_cursor(profile)
                control.session_error = True
                result = Session(
                    profile,
                    entry,
                    plan,
                    control,
                    control.notify,
                    preview_ms=market.server_ms,
                    on_update=control.update,
                ).run()
                control.session_error = False
                if control.interrupted:
                    result = "Desktop interrupted. Check open orders on the exchange. " + result
                    control.session_error = True
                return
    except (TradingError, ReadError) as exc:
        result = str(exc)
    except Exception:  # noqa: BLE001 - never log a request or secret from this thread
        result = "Real trading stopped unexpectedly. Check open orders directly on the exchange."
    finally:
        control.events.put(("done", result))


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
        self.session_cursor = None
        self.monitoring = False
        self.tray = None
        screen = self.screen().availableGeometry()
        self.resize(min(1160, screen.width() - 20), min(765, screen.height() - 50))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(label("FiroMM / FIRO/USDT", "title"))
        header.addWidget(label("REAL", "realMode"))
        self.stage = label("Setup", "state")
        header.addWidget(self.stage)
        header.addStretch()
        self.clock = label(style="subhead")
        header.addWidget(self.clock)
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
        warning = label(
            "Real money at risk. Paper lot protection does not apply. Stop requests cancellation. "
            "Orders may remain open after a disconnect or crash.",
            "warning",
            wrap=True,
        )
        layout.addWidget(warning)
        body = QHBoxLayout()
        body.setSpacing(18)
        layout.addLayout(body, 1)
        self.setup = TradeSetup(MODES)
        self.setup.setMinimumWidth(420)
        body.addWidget(self.setup, 5)
        self.form = self.setup.form
        self.mode = self.setup.mode
        self.fields = self.setup.fields
        self.limit_box = self.setup.limit_box
        self.hint = self.setup.hint
        self.private_updates = self.setup.private_updates
        self.mode.currentIndexChanged.connect(self._select)
        for field in self.fields.values():
            field.textChanged.connect(self._clear_result)
        self.private_updates.toggled.connect(self._clear_result)
        self.setup.one_sided.toggled.connect(self._clear_result)

        right = QVBoxLayout()
        right.setSpacing(12)
        body.addLayout(right, 7)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        pane = QWidget()
        self.scroll.setWidget(pane)
        right.addWidget(self.scroll, 1)
        inner = QVBoxLayout(pane)
        inner.setContentsMargins(0, 2, 4, 0)
        inner.setSpacing(12)
        self.dashboard = TradeDashboard()
        inner.addWidget(self.dashboard)
        self.status = label(style="subhead", wrap=True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        inner.addWidget(self.status)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(96)
        self.log.setMaximumHeight(175)
        self.log.setAccessibleName("Recent real orders")
        self.log_title = label("Recent real orders   /   All exchanges", "muted")
        inner.addWidget(self.log_title)
        inner.addWidget(self.log)
        inner.addStretch()

        self.access = QFrame()
        self.access.setObjectName("card")
        access = QVBoxLayout(self.access)
        access.setContentsMargins(14, 12, 14, 12)
        access.setSpacing(9)
        access.addWidget(label("Unlock for one action", "subhead"))
        self.details = label(style="muted", wrap=True)
        access.addWidget(self.details)
        self.permission = QCheckBox("I verified eligibility and key permissions.")
        if self.permission.sizeHint().width() > 450:
            self.permission.setText("I verified eligibility and\nkey permissions.")
        self.permission.setToolTip(
            "Check your account eligibility, spot permissions and withdrawal restrictions on this exchange first."
        )
        access.addWidget(self.permission)
        self.phrase = _field("Vault passphrase")
        self.phrase.setToolTip(
            "Unlock this exchange’s trading key for one action. The passphrase stays on this device."
        )
        self.phrase.setPlaceholderText("Vault passphrase")
        access.addWidget(self.phrase)
        self.guide = QWidget()
        guide = QHBoxLayout(self.guide)
        guide.setContentsMargins(0, 0, 0, 0)
        guide.addWidget(
            label("Fill blank settings from your account. No orders sent.", "muted", wrap=True), 1
        )
        self.suggest = QPushButton("Suggest from balances")
        self.suggest.setAutoDefault(False)
        self.suggest.setToolTip(
            "Read balances, fees and market depth. Draft sizes use up to 5% of free funds and 5% of the best level. Keeps your entries and saved limits. No orders are sent."
        )
        self.suggest.clicked.connect(lambda: self.begin("suggest"))
        guide.addWidget(self.suggest)
        access.addWidget(self.guide)
        right.addWidget(self.access)
        self.consent = label(style="subhead", wrap=True)
        layout.addWidget(self.consent)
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
        self.setup.step_changed.connect(self.update_preview_style)
        self.test_mexc = button("Test MEXC", lambda: self.begin("test"))
        self.test_mexc.setToolTip("Check the trading key, account and market without an order.")
        self.test_order = button("Test order (no trade)", lambda: self.begin("test_order"))
        self.test_order.setToolTip(
            "Check the first strategy order with MEXC's test endpoint. "
            "A pair tests only the bid. A lone quote tests its proposed buy or sell."
        )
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
        self.return_button = button("Return to setup", self.return_to_setup)
        self.start = button("Start real trading", self.arm)
        self.start.setObjectName("danger")
        self.confirm.textChanged.connect(self.update_confirmation)
        self.close_button = button("Paper trading", self.reject)
        self.stop_key = label("F12", "muted")
        buttons.insertWidget(buttons.indexOf(self.stop) + 1, self.stop_key)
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

    def update_preview_style(self):
        # Keep the shortcut available, but highlight only the next step.
        self.preview.setObjectName("primary" if self.setup.forward.isHidden() else "")
        self.preview.style().unpolish(self.preview)
        self.preview.style().polish(self.preview)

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
        self.setup.one_sided.setChecked(False)
        self.session_cursor = None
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
        if not self.control and not self.order and not self.setup.isHidden():
            self.dashboard.draft(self.setup)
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
            if name not in (*field_names(draft.mode), *_LIMITS) or field.text().strip():
                continue
            value = getattr(draft.limits if name in _LIMITS else draft, name)
            text = str(value) if isinstance(value, int) else format(value, "f")
            field.setText(text)
            self._suggested[name] = text
        try:
            strategy_values(draft.mode, self.setup.values())
        except FieldError as exc:
            # The draft sized the skew for its own width and fee, not ones you kept.
            if exc.field == "skew_bp" and "skew_bp" in self._suggested:
                self.fields["skew_bp"].clear()
                del self._suggested["skew_bp"]
        self.reset(
            f"{summary} Filled {len(self._suggested)} fields. Kept your entries and saved limits. "
            "Review the values, then unlock again to preview."
        )
        self.setup.show_step(False)

    def _select(self):
        self._clear_result()
        self._clear_suggestions()
        self.private_updates.setChecked(False)
        mode = self.mode.currentText()
        paired = mode == "Two-sided range"
        if not paired:
            for name in _QUOTE_OPTIONS:
                self.fields[name].clear()
        self.setup.show_step(False, venue=self.venue)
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
        if mode == "Buyback":
            hint += " Set the amount to buy in FIRO."
        if mode == "Liquidation":
            hint += " Your sell floor is before fees. Sales can be below cost."
        self.hint.setText(hint)
        self.dashboard.draft(self.setup)

    def return_to_setup(self):
        if self.control or self.order or self.invalidated:
            return
        self.change_venue(self.venue)

    def alert_operator(self):
        # Keep balances, venue, order details and errors off the lock screen.
        QApplication.alert(self.window())
        if self.window().isActiveWindow() and not self.window().isMinimized():
            QApplication.beep()
        elif QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages():
            if not self.tray:
                self.tray = QSystemTrayIcon(
                    self.style().standardIcon(QStyle.SP_MessageBoxWarning), self
                )
                self.tray.setToolTip("FiroMM")
                self.tray.activated.connect(self.restore_window)
                self.tray.messageClicked.connect(self.restore_window)
            self.tray.show()
            self.tray.showMessage(
                "FiroMM", "Trading needs attention. Check your orders.", QSystemTrayIcon.Warning
            )
        else:
            QApplication.beep()

    def restore_window(self):
        window = self.window()
        if window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()

    def reset(self, message=""):
        recovery = self.order is not None
        session_error = self.control is not None and self.control.session_error
        if self.control and self.control.session_cursor is not None:
            self.session_cursor = self.control.session_cursor
        self.monitoring = False
        self.plan = None
        self.clock.clear()
        self.consent.hide()
        self.stop_key.hide()
        self.return_button.hide()
        self.scroll.verticalScrollBar().setValue(0)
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
            if self.order:
                rows = dashboard_orders(self.profile, self.venue, since=self.session_cursor)
                self.dashboard.recovery(rows, session=self.session_cursor is not None)
                self.stage.setText("Recovery")
                if not recovery:
                    self.alert_operator()
            elif recovery or self.session_cursor is not None:
                rows = (
                    dashboard_orders(self.profile, self.venue, since=self.session_cursor)
                    if self.session_cursor is not None
                    else ()
                )
                self.dashboard.finished(rows, session=self.session_cursor is not None)
                self.stage.setText("Stopped")
                self.return_button.show()
                if session_error:
                    self.alert_operator()
            else:
                self.stage.setText("Setup")
                self.dashboard.draft(self.setup)
        except TradingError as exc:
            self.status.setText(str(exc))
            self.stage.setText("Check orders")
            self.dashboard.reset("Check the exchange directly")
            self.setup.hide()
            self.access.hide()
            self.log.clear()
            self.log_title.hide()
            self.alert_operator()
            for b in self._idle_actions:
                b.hide()
            return
        ready = not self.order and not recovery and self.session_cursor is None
        self.exchange.setEnabled(ready)
        self.keys.setEnabled(ready or bool(self.order))
        self.keys.setVisible(self.keys.isEnabled())
        self.log.setPlainText(log)
        self.log.setMaximumHeight(105 if self.order or ready else 175)
        self.log.setVisible(bool(log))
        self.log_title.setVisible(bool(log))
        self.access.setVisible(ready or bool(self.order))
        self.guide.setVisible(ready)
        self.setup.setVisible(ready)
        self.setup.setEnabled(True)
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
        if message:
            QTimer.singleShot(0, self, self.reveal_status)
        if not self.confirm.isHidden():
            self.consent.setText(self.confirm.placeholderText())
            self.consent.show()

    def reveal_status(self):
        if self.status.text() and not self.control:
            self.scroll.ensureWidgetVisible(self.status, 0, 8)

    def read_plan(self, *, test_order=False):
        return Plan(
            **plan_values(
                self.venue,
                self.mode.currentText(),
                self.setup.values(),
                test_order=test_order,
                private_updates=self.private_updates.isChecked(),
                one_sided=self.setup.one_sided.isChecked(),
            )
        )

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
        if (
            self.invalidated
            or self.control
            or bool(self.order) != recovery
            or (not recovery and self.preview.isHidden())
        ):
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
                    raise TradingError(
                        "Confirm permissions and enter the vault passphrase below, then choose Suggest from balances. Use Set up API keys first if needed."
                    )
                plan = self.mode.currentText()
            if action in ("preview", "test_order"):
                plan = self.read_plan(test_order=testing)
            entry = self.unlock()
        except (TradingError, VaultError) as exc:
            self.phrase.clear()
            if isinstance(exc, FieldError):
                self.setup.show_error(exc)
            self.status.setText(str(exc))
            self._showing_result = True
            QTimer.singleShot(0, self, self.reveal_status)
            return
        self._showing_result = testing or action == "suggest"
        self.control = _Control(self.worker_failed)
        self.scroll.verticalScrollBar().setValue(0)
        self.close_button.setEnabled(False)
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.keys.hide()
        self.guide.hide()
        self.setup.setEnabled(False)
        self.setup.clear_error()
        self.return_button.hide()
        self.consent.hide()
        self.stage.setText("Checking")
        self.permission.setEnabled(False)
        self.phrase.setEnabled(False)
        for widget in (*self._idle_actions, self.confirm):
            widget.hide()
        self.stop.setText(
            "Stop lookup" if action == "suggest" else "Stop test" if testing else "Stop and cancel"
        )
        self.stop.setVisible(not self.order)
        self.stop_key.setVisible(not self.order)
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

    def update_confirmation(self):
        if self.control and self.control.confirm_phrase:
            matches = self.confirm.text() == self.control.confirm_phrase
            if self.control.external_ids:
                matches |= self.confirm.text() == f"FILLS {self.venue}"
            self.start.setEnabled(matches and not self.control.abort.is_set())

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
        self.consent.hide()
        self.clock.clear()
        if self.control.confirm_phrase == f"TRADE {self.venue}":
            self.monitoring = True
            self.stop.setText("Stop and cancel")
            self.dashboard.reset("Rechecking the market and balances")
            self.status.setText("Waiting for the exchange check. No orders sent yet.")
            self.stage.setText("Starting")
        else:
            self.stage.setText("Reconciling")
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
                    self.setup.hide()
                    self.access.hide()
                    self.log.hide()
                    self.log_title.hide()
                    self.scroll.verticalScrollBar().setValue(0)
                    if stage == "balances":
                        self.stage.setText("Balances")
                        self.dashboard.reset("Reconcile balances   /   No orders will be sent")
                        self.status.setText(message)
                        self.control.confirm_phrase = f"BALANCES {self.venue}"
                        label = (
                            "Reconcile balances" if self.control.external_ids else "Confirm balances"
                        )
                        self.confirm.setAccessibleName(label)
                        self.start.setText(label)
                        self.stop.setText("Stop balance check")
                    else:
                        summary, self.plan, market, tickets, risk = message
                        self.stage.setText(
                            "3 / 3   Review" if self.setup.simple.isChecked() else "Review"
                        )
                        self.dashboard.review(self.plan, market, tickets, risk)
                        self.status.setText(summary)
                        self.control.confirm_phrase = f"TRADE {self.venue}"
                        self.stop.setText("Discard preview")
                    phrase = self.control.confirm_phrase
                    if self.control.external_ids:
                        phrase = f"FILLS {self.venue} or {phrase}"
                    self.consent.setText(
                        f"Type {phrase} to authorize the entire session."
                        if stage == "preview"
                        else f"Type {phrase} after verifying the difference."
                    )
                    self.consent.show()
                    self.confirm.setPlaceholderText(f"Type {phrase} to confirm within 60 seconds")
                    self.confirm.clear()
                    self.update_confirmation()
                    self.confirm.show()
                    self.start.show()
                    self.confirm.setFocus()
                elif stage == "snapshot" and self.monitoring:
                    if not self.control.abort.is_set():
                        self.stage.setText("Running")
                    self.dashboard.running(self.plan, message)
                elif stage == "progress":
                    if not self.control.abort.is_set():
                        self.status.setText(message)
                    self.log.setPlainText(history(self.profile))
                    if self.log.toPlainText():
                        self.log_title.show()
                        self.log.show()
        except Empty:
            pass
        except TradingError:
            self.halt()
        if self.control and not self.control.abort.is_set():
            now = time.monotonic()
            if not self.start.isHidden():
                self.clock.setText(f"Confirm in {max(0, ceil(self.control.deadline - now))}s")
            elif self.monitoring:
                self.clock.setText(self.dashboard.tick(now))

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
            self.stage.setText("Stopping")
            self.clock.clear()
            self.consent.hide()
            self.start.hide()
            self.confirm.hide()
            self.stop.setEnabled(False)
            self.status.setText(
                "Stopping. Checking outstanding orders…"
                if self.monitoring or self.order
                else "Stopping this check. No orders sent."
            )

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
