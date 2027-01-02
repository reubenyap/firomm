"""Explicitly armed real trading. Keep credentials and exchange traffic off the paper worker."""

import time
from dataclasses import dataclass
from math import ceil
from queue import Empty, Queue
from threading import Event, Lock, Thread

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStyle,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import awake, trade_drafts, trade_levels
from .execution import (
    DAY_MS,
    TradingError,
    can_verify,
    confirm_fee,
    dashboard_records,
    exchange_day,
    history,
    last_report,
    order_cursor,
    outstanding,
    pending,
    pending_fee,
    recovery_rows,
    verify_closed,
    verify_settled,
)
from .key_dialog import BICONOMY_ACCESS, KeyDialog, _field, _IdleTimer
from .live_limits import BalanceMismatch, check_saved_stop, confirm_balances, saved_day
from .model import TRADING_VENUES
from .reads import ReadError
from .theme import DeskHeader, restyle
from .trade_dashboard import SessionSummary, TradeDashboard
from .trade_form import LIMITS as _LIMITS
from .trade_form import (
    FieldError,
    field_names,
    limit_values,
    parse_field,
    plan_values,
    strategy_values,
    zero_total,
)
from .trade_history import TradeHistory, save_session
from .trade_market import CheckedMarket, MarketPanel
from .trade_presets import PresetDialog, preferences
from .trade_setup import _QUOTE_OPTIONS, TradeSetup, label, number
from .trade_setup import button as action_button
from .trade_status import TradingStatus
from .trading import (
    CANCEL_PAUSED,
    CLIENTS,
    FILLS_UNVERIFIED,
    INTERVAL,
    MODES,
    OPEN_WARNING,
    IncompleteSuggestion,
    OrderSizeError,
    Plan,
    Session,
    balance_warning,
    diagnose,
    preview_details,
    resolve,
    setup_preflight,
    suggest,
)
from .vault import Vault, VaultError, trading_slot

KEY_IDLE = 300
# The confirm buttons appear where another control was a moment ago. Hold them this
# long, so a click already on its way to that control cannot authorize anything.
CONFIRM_DELAY_MS = 1000
_AWAKE_NOTE = (
    " FiroMM asks this computer to stay awake while the session runs."
    " Closing the lid, sleep or power loss still leaves orders live on the exchange."
)
_RECOVERY_ONLY = (
    "Paper desk unavailable. Only recovery works now. "
    "To trade again, repair the paper profile and restart FiroMM."
)
_DEPTH_HINT = "Too little depth. Review the order sizes on the dashboard."
_BALANCE_FIELDS = {"total", "clip", "target_firo", "skew_bp", *_LIMITS}
_INPUT = (QEvent.KeyPress, QEvent.MouseButtonPress, QEvent.Wheel)


class _FirstFrame(QObject):
    """Call back once, after the event-loop pass that first paints one of these buttons."""

    def __init__(self, parent, buttons, callback):
        super().__init__(parent)
        self._callback = callback
        for button in buttons:
            button.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Paint and self._callback:
            callback, self._callback = self._callback, None
            QTimer.singleShot(0, self.parent(), callback)
            self.deleteLater()
        return False


class _Keys:
    """Trading keys read from the vault once, then held until idle, locked or hidden.

    Only complete trading entries leave the vault. The passphrase, the cipher and the
    read-only entries are dropped as soon as the vault has been read. Consent to use an
    exchange lasts no longer than the keys.
    """

    def __init__(self, clock=time.monotonic, wall=time.time):
        self.clock, self.wall = clock, wall
        self.lock()

    def lock(self):
        self._entries = None
        self.consent = set()
        self._seen = self._offset = 0.0

    @property
    def unlocked(self):
        return self._entries is not None

    def open(self, profile, phrase):
        vault = Vault(profile)
        try:
            vault.unlock(phrase)
            found = {venue: vault.get(trading_slot(venue)) for venue in TRADING_VENUES}
        except (OSError, ValueError):
            raise TradingError("Cannot open this profile's vault.") from None
        finally:
            vault.lock()
        entries = {venue: entry for venue, entry in found.items() if entry and entry.secret}
        if not entries:
            raise TradingError("No trading keys saved. Use Set up API keys to add one.")
        self._entries = entries
        self.touch()

    def get(self, venue):
        return self._entries.get(venue) if self.unlocked else None

    def touch(self):
        self._seen = self.clock()
        self._offset = self.wall() - self._seen

    def stale(self):
        """Why the keys must be dropped now, or nothing while they may stay."""
        now = self.clock()
        if not self.unlocked:
            return ""
        # A sleeping computer can stop one clock. Treat any disagreement as time away.
        if abs(self.wall() - now - self._offset) > 3:
            return "Trading keys locked because the computer slept or its clock changed."
        if not 0 <= now - self._seen < KEY_IDLE:
            return f"Trading keys locked after {KEY_IDLE // 60} minutes without input."
        return ""

    def remaining(self):
        return max(0, KEY_IDLE - (self.clock() - self._seen)) if self.unlocked else 0


class _Control:
    """A stalled or sleeping desktop must not leave an unattended submission loop."""

    def __init__(self, worker_failed):
        self.worker_failed = worker_failed
        self._clock_lock = Lock()
        self.abort = Event()
        self.confirm = Event()
        self.checked_market = self.checked_at = None
        self.balances_confirmed = False
        self.depth_limited = False
        self.deadline = None
        self.session_cursor = None
        self.session_error = False
        self.ended_at = None
        self.problem = False
        self.interrupted = False
        # The receipt shows no valuation: the session ended interrupted, or the computer slept.
        self.unvalued = False
        self.external_ids = ()
        self.confirm_fills = False
        self.events = Queue()
        self.beat = time.monotonic()
        self.offset = time.time() - self.beat

    def is_set(self, *, heartbeat=False):
        with self._clock_lock:
            now, wall = time.monotonic(), time.time()
            slept = abs(wall - now - self.offset) > 3
            if self.worker_failed.is_set() or not 0 <= now - self.beat < 3 or slept:
                if not self.abort.is_set():
                    self.interrupted = True
                # Time asleep is missing from the age of the last bid, also after a stop request.
                self.unvalued = self.unvalued or slept
                self.abort.set()
            elif heartbeat:
                # Renew both marks, as the key lock does, or slow clock drift adds up over hours.
                self.beat, self.offset = now, wall - now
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
        self.events.put(("progress", (time.strftime("%H:%M:%S", time.gmtime()), message)))


@dataclass(frozen=True)
class _Suggestions:
    venue: str
    mode: str
    fields: dict
    warning: str
    refresh: bool
    # Setup checkboxes the draft turns on, by name. The form applies them and never stores them.
    switches: tuple = ()
    # The newest saved limits and their UTC day, once that day has passed. They no longer bind.
    previous: tuple | None = None


def _day_limits(profile, venue, market):
    """The saved limits that bind at this check, or else those of an earlier day with that day."""
    policy, day = saved_day(profile, venue=venue)
    if policy and day != exchange_day(market.server_ms):
        # Saved limits bind on their own UTC day. Later they only show what changes.
        return None, (policy, day)
    return policy, None


def _as_tight(name, text, saved):
    """Whether a typed limit is at least as tight as the saved one. Only such a limit stays."""
    try:
        own = parse_field(name, text, "")
    except FieldError:
        return False
    return own >= saved if name == "min_firo" else own <= saved


def _run(profile, entry, venue, plan, action, control, verification=None, *, entered=None, level=None):
    cautious = result = "Stopped. Check the exchange for any outstanding orders."
    try:
        if action == "fee" and venue == "Biconomy":
            if not control.is_set():
                confirm_fee(profile, entry.key, *verification)
                result = "Recorded the verified Biconomy fee currency."
            return
        if action in ("verify", "settle"):
            sampled_at = time.monotonic()
            server_ms = CLIENTS[venue](None, control).server_ms()
            if not control.is_set():
                record = verify_settled if action == "settle" else verify_closed
                record(profile, entry.key, *verification, server_ms=server_ms, sampled_at=sampled_at)
                recorded = "the fills you verified" if action == "settle" else "external verification"
                result = f"Recorded {recorded}. {venue} orders are blocked until midnight UTC."
            return
        if action in ("query", "cancel"):
            resolve(profile, entry, venue, cancel=action == "cancel")
            result = "All tracked orders are closed."
            return
        if pending(profile) or control.is_set():
            raise TradingError("Check outstanding orders before starting.")
        # No tracked order is open. Until a session is armed, only reads and MEXC's
        # test route are used, and that route places nothing.
        result = "Stopped. No orders were sent."
        diagnostic = venue == "MEXC" and action in ("test", "test_order")
        if not diagnostic and action not in ("balances_read", "suggest", "preview"):
            raise TradingError("Unsupported trading action.")
        client = CLIENTS[venue](entry, control)
        market = setup_preflight(venue, client, control)
        # Only a successful preflight reaches here. These checks refuse at the daily loss
        # stop without saving it: only a session blocks the day. A preview checks in assess.
        if action != "preview" or level or control.is_set():
            if control.worker_failed.is_set():
                return
            check_saved_stop(profile, market, venue=venue, latch=False)
            if control.is_set():
                return
        lookup = action in ("balances_read", "suggest")
        saved = None
        if level and not lookup:
            # A level is sized again from the prices of this signed check. The plan reviewed
            # is then centred on them, and it is the object the session trades.
            saved, _ = _day_limits(profile, venue, market)
            plan = suggest(venue, plan, market, saved, entered=entered, level=level)
        if diagnostic:
            result = diagnose(client, market, control, plan)
            return
        if lookup:
            if plan is None or balance_warning(market):
                result = (None, market)
                return
            policy, previous = _day_limits(profile, venue, market)
            fields, warning, switches = {}, "", ()
            try:
                draft = suggest(
                    venue,
                    plan,
                    market,
                    policy,
                    entered=entered,
                    include_target=action == "suggest",
                    level=level,
                )
                preview_details(draft, market)  # No journal writes or authorization.
                fields = {
                    k: getattr(draft, k)
                    for k in field_names(plan)
                    # A level sets every field. Otherwise only Suggest fills the quote options,
                    # and a fixed size leaves the target to the member.
                    if level
                    or (action == "suggest" or k not in _QUOTE_OPTIONS)
                    and not (draft.fixed_size and k in ("target_firo", "skew_bp"))
                }
                fields.update(vars(draft.limits))
                switches = tuple(k for k in ("fixed_size", "one_sided") if getattr(draft, k))
            except (TradingError, ReadError) as exc:
                if isinstance(exc, IncompleteSuggestion):
                    fields = exc.fields
                control.depth_limited = isinstance(exc, OrderSizeError) and exc.depth_limited
                warning = str(exc)
            # A level's check replaces what its last one left in the form, as Suggest does.
            refresh = action == "suggest" or bool(level)
            result = (
                _Suggestions(venue, plan, fields, warning, refresh, switches, previous),
                market,
            )
            control.problem = bool(warning)
            return
        try:
            summary, tickets, risk = preview_details(
                plan, market, profile, dashboard=True, level=bool(level)
            )
            terms = ()
            if level:
                terms = trade_levels.explain(
                    plan, market, level, used=risk.used, saved=saved is not None
                )
            detail = (summary, plan, market, tickets, risk, terms)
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
                result = "Preview expired. Preview again to continue."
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
                    fresh = setup_preflight(venue, CLIENTS[venue](entry, control), control)
                    if not control.is_set():
                        ids = control.external_ids if control.confirm_fills else ()
                        confirm_balances(profile, market, fresh, venue=venue, external_ids=ids)
                        control.balances_confirmed = True
                        reason = " for external fills" if ids else ""
                        result = f"{venue} balances confirmed{reason}. Preview again to trade."
                    return
                control.session_cursor = order_cursor(profile)
                control.session_error = True
                result = cautious
                # Idle sleep would leave the orders live with no checks running. Hold only
                # for a confirmed session, until its own cancellation pass has ended.
                release = awake.hold()
                try:
                    result = Session(
                        profile,
                        entry,
                        plan,
                        control,
                        control.notify,
                        preview_ms=market.server_ms,
                        preview_depth=client.last_depth if venue in ("MEXC", "NonKYC") else None,
                        on_update=control.update,
                    ).run()
                finally:
                    control.ended_at = time.monotonic()
                    release()
                control.session_error = False
                return
    except (TradingError, ReadError) as exc:
        control.problem = True
        control.depth_limited = isinstance(exc, OrderSizeError) and exc.depth_limited
        result = str(exc)
    except Exception:  # noqa: BLE001 - never log a request or secret from this thread
        control.problem = True
        result = "Real trading stopped unexpectedly. Check open orders directly on the exchange."
    finally:
        # A request interrupted by sleep can raise even after successful cancellation.
        if control.session_cursor is not None and control.interrupted:
            # Preserve OPEN_WARNING at the start so recovery can name the affected side.
            cause = "Paper desk stopped" if control.worker_failed.is_set() else "Desktop interrupted"
            warning = f"{cause}. Check open orders on the exchange."
            result = (
                f"{result}\n{warning}" if result.startswith(OPEN_WARNING) else f"{warning}\n{result}"
            )
            control.session_error = True
            control.unvalued = True
        control.events.put(("done", result))


class TradeDialog(QDialog):
    recovery_finished = Signal()
    setup_locked = Signal()

    def __init__(self, parent, profile, venue, worker_failed, *, recovery_only=False):
        super().__init__(parent)
        self.worker_failed = worker_failed
        self.profile, self.venue = profile, venue
        self.invalidated = False
        # The paper desk failed while this process still holds the profile. Tracked
        # orders can be checked and cancelled. A new session cannot start.
        self.recovery_only = recovery_only
        self.setup_visited = False
        self._showing_result = False
        self._status_problem = ""
        self._status_operation = ""
        self._status_update = None
        self._status_target = None
        self._recovery_status = ""
        self._suggested = {}
        # Limits shown from the order journal that the member did not type.
        self._restored = {}
        self.held = _Keys()
        self.needs_setup = False
        # Text for the form only. Preview parses every value again before any request.
        self.drafts = trade_drafts.load(profile)
        self._limits_loaded = False
        self._draft_mode = None
        # The risk level whose settings the form holds. They are the level's, never the draft's.
        self._draft_level = ""
        self.control = None
        self.order = None
        self.session_cursor = None
        self.monitoring = False
        self.tray = None
        screen = self.screen().availableGeometry()
        self.resize(min(1160, screen.width() - 20), min(765, screen.height() - 50))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)
        self.exchange = QComboBox()
        self.exchange.setAccessibleName("Trading exchange")
        self.exchange.setToolTip(
            "Choose the exchange for balances, orders and daily limits. Each exchange keeps its own "
            "settings and asks you to confirm permissions once per unlock."
        )
        self.exchange.addItems(TRADING_VENUES)
        self.exchange.setCurrentText(venue)
        self.close_button = action_button("Paper trading", self.reject)
        self.stop = action_button("Stop and cancel", lambda: self.halt(pause_prices=False), "danger")
        self.header = DeskHeader(
            self.exchange, self.close_button, QPushButton("REAL"), self.stop, real=True
        )
        layout.addWidget(self.header)
        self.stage = label("Setup", "state")
        self.clock = label(style="subhead")
        self.stop_key = label("F12", "muted")
        header = self.header.tools
        header.addWidget(self.stage)
        header.addStretch()
        header.addWidget(self.clock)
        self.presets = action_button("Presets", self.open_presets)
        self.orders = action_button("History", self.show_history)
        self.presets.setToolTip("Save and compare named strategies or clear this exchange's draft.")
        self.orders.setToolTip("Review real orders and fills in this profile or export them to CSV.")
        header.addWidget(self.presets)
        header.addWidget(self.orders)
        self.keys = QPushButton("Set up API keys")
        self.keys.setToolTip(
            "Create or unlock your local vault, then check and save a dedicated trading key."
        )
        self.keys.setAutoDefault(False)
        self.keys.clicked.connect(lambda: self.manage_keys())
        self.header.layout().addWidget(self.stop_key)
        warning = label(
            "Real funds at risk. Stop requests cancellation. Orders may stay open after a disconnect "
            "or crash. Paper lot protection does not apply.",
            "warning",
            wrap=True,
        )
        layout.addWidget(warning)
        self.readiness = QWidget()
        checks = QHBoxLayout(self.readiness)
        checks.setContentsMargins(0, 0, 0, 0)
        checks.setSpacing(8)
        self.check_buttons = {}
        for name in ("Strategy", "Limits"):
            item = action_button(name, lambda _, key=name: self.review_check(key), "step")
            self.check_buttons[name] = item
            checks.addWidget(item)
        self.review_step = label("3   Review", "step")
        checks.addWidget(self.review_step)
        checks.addStretch()
        layout.addWidget(self.readiness)
        self.operation_status = TradingStatus(self._activate_status)
        layout.addWidget(self.operation_status)
        body = QHBoxLayout()
        body.setSpacing(14)
        layout.addLayout(body, 1)
        self.setup = TradeSetup(MODES)
        prefs = preferences(profile)
        self.setup.notify_end.setChecked(prefs.get("notify_end", False))
        if prefs.get("advanced"):
            self.setup.advanced.setChecked(True)
        self.setup.setMinimumWidth(420)
        self.setup.setMaximumWidth(540)
        body.addWidget(self.setup, 5)
        self.form = self.setup.form
        self.mode = self.setup.mode
        self.fields = self.setup.fields
        self.limit_box = self.setup.limit_box
        self.hint = self.setup.hint
        self.private_updates = self.setup.private_updates
        self.mode.currentIndexChanged.connect(self._select)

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
        inner.setSpacing(9)
        self.market = MarketPanel(profile, prefs=prefs)
        self.market.window_size.setCurrentIndex(prefs.get("chart", 1))
        self.market.rules_changed.connect(self.setup.set_rules)
        self.market.prices_edited.connect(self._set_prices)
        inner.addWidget(self.market)
        self.dashboard = TradeDashboard()
        # Keep the last signed balances above the scrolling setup and chart.
        right.insertWidget(0, self.dashboard.balances)
        inner.addWidget(self.dashboard, alignment=Qt.AlignTop)
        self.response = QFrame()
        self.response.setObjectName("card")
        messages = QVBoxLayout(self.response)
        messages.setContentsMargins(12, 10, 12, 10)
        messages.setSpacing(8)
        response_header = QHBoxLayout()
        self.response_title = label(style="subhead", wrap=True)
        response_header.addWidget(self.response_title, 1)
        self.review_fixed = action_button("Review fixed size", self._review_fixed)
        self.review_fixed.setToolTip("Show the sizing option without changing your orders or limits.")
        response_header.addWidget(self.review_fixed)
        messages.addLayout(response_header)
        self.status = label(wrap=True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        messages.addWidget(self.status)
        inner.addWidget(self.response)
        details = QHBoxLayout()
        inner.addLayout(details)
        self.activity = QPlainTextEdit(readOnly=True)
        self.activity.setAccessibleName("Session activity in UTC")
        self.activity.setMaximumBlockCount(60)
        self.activity.setMaximumHeight(165)
        details.addWidget(self.activity, 4)
        self.checked_market = CheckedMarket()
        details.addWidget(self.checked_market, 6)
        self.draft_warning = label(
            "Could not save settings. Check the values next time you open Real trading.",
            "warning",
            wrap=True,
        )
        self.draft_warning.hide()
        inner.addWidget(self.draft_warning)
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
        self.access_title = label("Unlock trading keys", "subhead", wrap=True)
        key_header = QHBoxLayout()
        key_header.addWidget(self.access_title, 1)
        key_header.addWidget(self.keys)
        access.addLayout(key_header)
        self.details = label(style="muted", wrap=True)
        access.addWidget(self.details)
        self.permission = QCheckBox("I verified eligibility and key permissions.")
        self.permission.setToolTip(
            "Verify eligibility, spot permissions and withdrawal restrictions. "
            "With the keys unlocked, confirming reads balances once and checks any daily loss stop. "
            "No orders are sent."
        )
        self.permission.toggled.connect(self._consent_changed)
        self.permission.clicked.connect(self._check_on_unlock)
        access.addWidget(self.permission)
        self.locked_row = QWidget()
        locked = QHBoxLayout(self.locked_row)
        locked.setContentsMargins(0, 0, 0, 0)
        self.phrase = _field("Vault passphrase")
        self.phrase.setToolTip(
            "Unlock your trading keys once. They lock again after five minutes without input, "
            "or when you lock them, minimize the window or leave Real trading. "
            "The passphrase stays on this device."
        )
        self.phrase.setPlaceholderText("Vault passphrase")
        self.phrase.returnPressed.connect(self.open_keys)
        locked.addWidget(self.phrase, 1)
        self.unlock_button = QPushButton("Unlock")
        self.unlock_button.setAutoDefault(False)
        self.unlock_button.clicked.connect(self.open_keys)
        locked.addWidget(self.unlock_button)
        access.addWidget(self.locked_row)
        self.held_row = QWidget()
        held = QHBoxLayout(self.held_row)
        held.setContentsMargins(0, 0, 0, 0)
        self.lock_state = label(style="muted", wrap=True)
        held.addWidget(self.lock_state, 1)
        self.lock_now = QPushButton("Lock now")
        self.lock_now.setAutoDefault(False)
        self.lock_now.setToolTip(
            "Lock trading keys and discard any unconfirmed preview. A running session keeps its own key."
        )
        self.lock_now.clicked.connect(lambda: self.lock_keys("Trading keys locked."))
        held.addWidget(self.lock_now)
        self.guide = QWidget()
        guide = QHBoxLayout(self.guide)
        guide.setContentsMargins(0, 0, 0, 0)
        self.diagnostics = action_button("Diagnostics", self.show_diagnostics)
        self.diagnostics.setCheckable(True)
        self.diagnostics.setToolTip("Show or hide MEXC checks. Neither test places an order.")
        guide.addWidget(self.diagnostics)
        guide.addStretch()
        self.balances = action_button("Check balances", lambda: self.begin("balances_read"))
        self.balances.setToolTip(
            "Read free funds and size rules. In Simple, fill blank Provide liquidity settings "
            "using your risk level, or else your chosen cap or 5% of free funds by default. "
            "Review before previewing."
        )
        guide.addWidget(self.balances)
        self.suggest = QPushButton("Suggest from balances")
        self.suggest.setAutoDefault(False)
        self.suggest.setToolTip(
            "Use your risk level or your entered session cap for a range, or start with 5% of free funds. "
            "The default share of the best level is 5%. Keeps your edits and the limits saved today. No orders are sent."
        )
        self.suggest.clicked.connect(lambda: self.begin("suggest"))
        guide.addWidget(self.suggest)
        access.addWidget(self.guide)
        self.tests = QWidget()
        diagnostics = QHBoxLayout(self.tests)
        diagnostics.setContentsMargins(0, 0, 0, 0)
        self.test_mexc = action_button("Test MEXC", lambda: self.begin("test"))
        self.test_order = action_button("Test order (no trade)", lambda: self.begin("test_order"))
        diagnostics.addWidget(label("No orders sent.", "muted", wrap=True), 1)
        diagnostics.addWidget(self.test_mexc)
        diagnostics.addWidget(self.test_order)
        self.tests.hide()
        access.addWidget(self.tests)
        right.addWidget(self.access)
        # The access card is hidden during review, trading and the session receipt.
        right.addWidget(self.held_row)
        self.whole_session = SessionSummary()
        self.whole_session.hide()
        layout.addWidget(self.whole_session)
        # Manual recovery still requires the exact ticket or fee currency.
        self.confirm = QLineEdit()
        self.confirm.setToolTip(
            "Review the details and type the exact phrase shown to authorize this action."
        )
        layout.addWidget(self.confirm)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.consent = label(style="subhead", wrap=True)
        # A typed phrase holds a 26-character ticket ID. Let the operator copy it from here.
        self.consent.setTextInteractionFlags(Qt.TextSelectableByMouse)
        buttons.addWidget(self.consent, 1)

        def button(title, slot):
            widget = QPushButton(title)
            widget.setAutoDefault(False)
            widget.clicked.connect(slot)
            buttons.addWidget(widget)
            return widget

        self.preview = action_button("Preview real orders", lambda: self.begin("preview"), "primary")
        self.setup.actions.addWidget(self.preview, 1)
        self.setup.step_changed.connect(self.update_steps)
        self.test_mexc.setToolTip("Check the trading key, account and market without an order.")
        self.test_order.setToolTip(
            "Check the first strategy order with MEXC's test endpoint. "
            "A pair tests only the bid. A lone quote tests its proposed buy or sell."
        )
        for check in (self.balances, self.suggest, self.test_mexc, self.test_order):
            check.setToolTip(
                check.toolTip() + "\nThis check tells you when the account is at or below a saved "
                "daily loss stop. Only a running session blocks trading until midnight UTC."
            )
        self.query = button("Check status", lambda: self.begin("query"))
        self.cancel = button("Cancel pending", lambda: self.begin("cancel"))
        self.external = button("Verify manually", self.manual_verify)
        self._idle_actions = (
            self.preview,
            self.query,
            self.cancel,
            self.external,
        )
        buttons.addStretch()
        self.return_button = button("Return to setup", self.return_to_setup)
        self.confirm_transfer = button("Confirm transfer", self._record_balances)
        self.confirm_fills = button("Confirm fills and fees", lambda: self._record_balances(fills=True))
        self.start = button("Start real trading", self.arm)
        self.start.setObjectName("danger")
        self.preview.setToolTip(
            "Read the market and your account, then check these settings against daily limits. This sends no order."
        )
        self.start.setToolTip(
            "Authorize real orders for the entire session shown above, subject to the reviewed limits."
        )
        self.confirm_transfer.setToolTip("Record the new balances after verifying a transfer.")
        self.confirm_fills.setToolTip(
            "Record the new balances against the manually closed or settled tickets you checked "
            "on the exchange."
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
        self.timeout = _IdleTimer(self)
        self.timeout.timeout.connect(self.phrase.clear)
        self.phrase.textEdited.connect(self.timeout.refresh)
        self.key_timer = QTimer(self, interval=1000)
        self.key_timer.timeout.connect(self.key_tick)
        self.setup.budget_changed.connect(self._refresh_draft)
        self.setup.draft_edited.connect(self._draft_edited)
        self.setup.fixed_size.toggled.connect(self._fixed_changed)
        self.setup.level.currentIndexChanged.connect(self._level_changed)
        self.setup.simple.toggled.connect(self._level_changed)
        self.setup.budget.apply.clicked.connect(self._fit_suggestions)
        for name, field in self.fields.items():
            field.textEdited.connect(lambda _, key=name: self._manual_entry(key))
        self.setup.spread.textEdited.connect(lambda: self._manual_entry("width"))
        self.setup.presets.activated.connect(lambda: self._manual_entry("minutes"))
        for field in (
            self.fields["total"],
            self.fields["fee_pct"],
            self.setup.spread,
            self.fields["width"],
        ):
            field.editingFinished.connect(self._fit_suggestions)
        self.exchange.currentTextChanged.connect(self.change_venue)
        self.change_venue(venue)

    def update_steps(self):
        """One primary action for the current form. Only preview can run exchange checks."""
        for name, item in self.check_buttons.items():
            current = self.setup.limits_page == (name == "Limits")
            if item.property("current") != current:
                item.setProperty("current", current)
                restyle(item)
        # Returning users can preview a complete, restored draft directly from step 3.
        # On Limits and in Advanced, put this one action alongside the other form controls.
        shortcut = not self.setup.forward.isHidden()
        target = self.readiness if shortcut else self.setup
        if self.preview.parentWidget() is not target:
            self.preview.setParent(target)
            if shortcut:
                self.readiness.layout().insertWidget(2, self.preview)
            else:
                self.setup.actions.addWidget(self.preview, 1)
        self.preview.setObjectName("step" if shortcut else "primary")
        self.preview.setText("3   Preview real orders" if shortcut else "Preview real orders")
        restyle(self.preview)
        self.review_step.setVisible(not shortcut or self.needs_setup)
        self.preview.setVisible(
            not self.setup.isHidden() and not self.control and not (shortcut and self.needs_setup)
        )
        self.preview.setEnabled(not self.needs_setup)
        self._refresh_status()

    def show_diagnostics(self):
        self.tests.setVisible(
            self.diagnostics.isChecked() and not self.guide.isHidden() and self.venue == "MEXC"
        )

    def _refresh_status(self):
        """Describe existing state; only the original controls can perform an action."""
        target = None
        action = ""
        problems = getattr(self, "problems", {})
        only_missing_clip = (
            problems.keys() == {"Strategy"}
            and problems["Strategy"].field == "clip"
            and not self.fields["clip"].text().strip()
        )
        if self.invalidated:
            state, detail = "Trading unavailable", "The profile worker stopped. Check the desk."
        elif self.control:
            update = self._status_update if self.monitoring else None
            phase = getattr(update, "phase", "")
            reason = getattr(update, "reason", "")
            cleanup = phase in ("Cancelling", "Reconciling", "Check status")
            if self.control.abort.is_set():
                state = phase if cleanup else "Stopping"
                if not self.monitoring and not self.order:
                    detail = "Stopping this check. No orders sent."
                elif cleanup and reason:
                    detail = reason
                else:
                    detail = "Stop requested. Order closure and fills still need verification."
            elif self.monitoring:
                state = phase or "Checking"
                detail = reason or "Checking prices, balances and order status."
                next_check = getattr(update, "next_check", None)
                if next_check is not None:
                    remaining = next_check - time.monotonic()
                    timing = (
                        f"Next planned check in {ceil(remaining)}s."
                        if remaining > 0
                        else "Next planned check is due."
                    )
                    detail = f"{detail} {timing}"
                if not cleanup:
                    target, action = self.dashboard, "View your orders"
            elif not self.start.isHidden():
                state = "Review before trading"
                detail = "Check the proposed orders and limits. No orders have been sent."
                target, action = self.response, "View order details"
            elif not self.confirm_transfer.isHidden():
                state = "Review balance difference"
                detail = "Check the difference on the exchange before recording new balances."
            elif self.control.confirm.is_set():
                state = "Rechecking balances"
                detail = "No orders will be sent. Preview again after the check to trade."
                target, action = self.stop, self.stop.text()
            else:
                state = {
                    "balances_read": "Checking balances",
                    "suggest": "Checking suggested settings",
                    "preview": "Checking draft",
                    "query": "Checking recovery",
                    "cancel": "Cancelling",
                    "fee": "Recording fee verification",
                    "verify": "Recording external verification",
                    "settle": "Recording verified fills",
                }.get(self._status_operation, "Checking")
                detail = self.status.text() or "Waiting for the exchange check."
                if not self.stop.isHidden():
                    target, action = self.stop, self.stop.text()
        elif self.order:
            if self.fee_detail:
                state = "Fee confirmation required"
                target, action = self.confirm, "Review fee confirmation"
            elif not self.query.isHidden() and self.cancel.isHidden():
                state = "Fills need verification"
                target, action = self.query, "Check status"
            else:
                state = "Recovery required"
                target, action = self.response, "Review recovery"
            detail = self._recovery_status or "Verify outstanding orders on the exchange."
        elif self.session_cursor is not None:
            state = "Session needs review" if self._status_problem else "Session stopped"
            detail = self._status_problem or (
                _RECOVERY_ONLY
                if self.recovery_only
                else "Review the receipt before preparing another session."
            )
            target, action = self.return_button, "Return to setup"
        elif self.setup.isHidden():
            state, detail = "Check orders", self.status.text() or "Check the exchange directly."
        elif self.needs_setup:
            state = "Set up trading keys"
            detail = "Public prices need no key. Save a trading key before previewing real orders."
            target, action = self.keys, "Set up API keys"
        elif (
            self._status_problem
            and not self.review_fixed.isHidden()
            and (not problems or only_missing_clip)
        ):
            # Thin depth deliberately leaves the suggested maximum blank.
            state, detail = self.response_title.text(), self._status_problem
            target, action = self.review_fixed, "Review fixed size"
        elif problems:
            step = "Strategy" if "Strategy" in problems else "Limits"
            state, detail = f"{step} needs attention", str(problems[step])
            target, action = self.check_buttons[step], f"Review {step.lower()}"
        elif self._status_problem:
            state, detail = "Review required", self._status_problem
            target, action = self.response, "View details"
        elif not self.held.unlocked:
            state = "Unlock to preview"
            detail = "Local fields are complete. Unlock and confirm this exchange's permissions."
            target, action = self.phrase, "Review access"
        elif self.held.get(self.venue) is None:
            state, detail = "Trading key missing", f"Save a dedicated {self.venue} trading key."
            target, action = self.keys, "Set up API keys"
        elif not self.permission.isChecked() or self.venue not in self.held.consent:
            state = "Confirm permissions"
            detail = "Review eligibility and key permissions for this exchange before previewing."
            target, action = self.permission, "Review access"
        else:
            state = "Ready to preview"
            detail = "Local fields are complete. Preview checks current account and market data."
            target, action = self.preview, "Preview real orders"
        if target is not None and (not target.isEnabled() or target.isHidden()):
            target, action = None, ""
        self._status_target = target
        self.operation_status.display(f"{self.venue} · {state}", detail, action)

    def _activate_status(self):
        # A late click cannot turn an old hint into a different operation.
        target = self._status_target
        context = self.venue, self.control
        self._refresh_status()
        if (
            target is None
            or target is not self._status_target
            or context != (self.venue, self.control)
            or self.invalidated
        ):
            return
        if target is self.dashboard:
            self.scroll.verticalScrollBar().setValue(0)
        elif target is self.response:
            # A risk level's sentences sit above the order review. Show them first.
            top = self.dashboard.terms if self.dashboard.terms.isVisible() else self.response
            y = top.mapTo(self.scroll.widget(), QPoint(0, 0)).y()
            self.scroll.verticalScrollBar().setValue(y)
        elif isinstance(target, QPushButton):
            target.click()
        else:
            target.setFocus()

    def _clear_review(self):
        self.start.hide()
        self.confirm_transfer.hide()
        self.confirm_fills.hide()
        self.consent.hide()
        self.whole_session.hide()
        self.clock.show()
        self.clock.clear()

    def change_venue(self, venue):
        if self.control or self.order or self.invalidated:
            self.exchange.setCurrentText(self.venue)
            return
        # Save explicit entries before clearing prices used by the budget.
        # _remember already excludes every untouched suggestion.
        self._remember()
        self._suggested.clear()
        self.market.disconnect_feed()
        self.market.venue = venue
        self._set_balances()
        self.setup.clear_budget()
        self.venue = venue
        self.diagnostics.setChecked(False)
        self.setWindowTitle(f"FiroMM   /   Real trading   /   {venue}   /   FIRO/USDT")
        permission = {
            "MEXC": "Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE.",
            "NonKYC": "NonKYC key permissions cannot be checked automatically. Verify them on NonKYC.",
            "Biconomy": BICONOMY_ACCESS
            + " Check fees on Biconomy. If a submission times out, verify the order there.",
        }[venue]
        self.details.setText(
            f"For {trading_slot(venue)}. {permission} Disable transfers and withdrawals. "
            "Confirm authorization for this account, location and strategy. "
            "Use one profile and no other orders or bots."
        )
        # A typed passphrase is never carried to another exchange. Consent is per exchange.
        self.phrase.clear()
        self.permission.setChecked(venue in self.held.consent)
        self._clear_draft_fields()
        self.setup.one_sided.setChecked(False)
        remembered = self.drafts.get(venue, {}).get("mode")
        if remembered in MODES:
            blocked = self.mode.blockSignals(True)
            self.mode.select(remembered)
            self.mode.blockSignals(blocked)
        saved = self.drafts.get(venue, {})
        blocked = self.setup.level.blockSignals(True)
        self.setup.level.setCurrentIndex(max(0, self.setup.level.findText(saved.get("level", ""))))
        self.setup.level.blockSignals(blocked)
        self.fields["depth_usdt"].setText(saved.get("depth_usdt", ""))
        self._limits_loaded = False
        self.session_cursor = None
        self.session_settings = None
        self._clear_result()
        self._show_mode()
        self.reset()
        if not self.setup.isHidden():
            self._restore_limits()
        self.refresh_checks()

    def _clear_draft_fields(self):
        # QLineEdit.clear() would leave values recoverable via Undo.
        for field in (*self.fields.values(), self.setup.spread):
            field.setText("")

    def _restore_limits(self):
        """The order journal takes precedence over remembered drafts, except a tighter typed limit."""
        self._restored, self.setup.limits_day = {}, None
        try:
            policy, day = saved_day(self.profile, venue=self.venue)
        except TradingError as exc:
            self._message(str(exc))
            return
        # A level sets the day's limits itself, so limits typed for Custom stay in the draft.
        # Its own check fills the four fields. Until then no day is known, so none is shown.
        typed = {} if self._draft_level else self.drafts.get(self.venue, {}).get("limits", {})
        for name in _LIMITS:
            text = typed.get(name, "")
            if policy and not self._draft_level and not _as_tight(name, text, getattr(policy, name)):
                # The member typed none, or a looser one that the saved limit overrides. The
                # saved one counts as a suggestion: the draft does not keep it, and Suggest
                # from balances may replace it on a later day.
                text = self._restored[name] = self._suggested[name] = number(getattr(policy, name))
                self.setup.limits_day = day
            self.fields[name].setText(text)
        self._limits_loaded = True

    def _remember(self):
        """Keep this exchange's strategy and entries for the next visit, without generated values."""
        # On a strategy switch the combo already points at the next draft.
        mode = self._draft_mode
        if mode is None:
            return

        def typed(names):
            return {
                name: text
                for name in names
                if (text := self.fields[name].text().strip()) and self._suggested.get(name) != text
            }

        prior = self.drafts.get(self.venue, trade_drafts.blank())
        entries = typed(field_names(mode))
        if self.setup.budget_pending():
            entries.pop("total", None)
        if "target_firo" not in entries and self.fields["target_firo"].text().strip():
            # The target in the form is a suggestion and is not kept. Its skew cannot stay alone.
            entries.pop("skew_bp", None)
        draft = {
            "mode": mode,
            "modes": {**prior["modes"], mode: entries},
            "limits": typed(_LIMITS) if self._limits_loaded else prior["limits"],
        }
        if self._draft_level:
            # The form holds the level's settings. What was entered for Custom stays as it was.
            draft.update(modes=prior["modes"], limits=prior["limits"])
        for name, text in (
            ("level", self.setup.level.currentText() if self.setup.level.currentIndex() else ""),
            ("depth_usdt", self.fields["depth_usdt"].text().strip()),
        ):
            if text:
                draft[name] = text
        # A previous write failure needs a retry even if the form hasn't changed.
        if draft != prior or not self.draft_warning.isHidden():
            self.drafts[self.venue] = draft
            self.draft_warning.setVisible(not trade_drafts.save(self.profile, self.drafts))

    def _refresh_draft(self):
        if not self.control and not self.order and not self.setup.isHidden():
            self.dashboard.draft(self.setup)
            self.refresh_checks()

    def _set_prices(self, changes):
        """Chart edits go through the same draft and budget checks as typing."""
        if (
            self.control
            or self.order
            or self.invalidated
            or self.setup.isHidden()
            or not self.market.isVisible()
            or self.market.venue != self.venue
            or self.setup.risk_level()
        ):
            return
        allowed = {"lower", "upper"} if self.mode.currentData() == "Two-sided range" else {"limit"}
        if not changes or not allowed.issuperset(changes):
            return
        for name, price in changes.items():
            self._suggested.pop(name, None)
            self.fields[name].setText(price)
        self.setup.focus_field(next(iter(changes)))

    def _manual_entry(self, name):
        # Retyping a suggested value makes it an explicit choice. Keep the key
        # until lock so _clear_suggestions also retires the field's undo history.
        if name in self._suggested:
            self._suggested[name] = None

    def _fixed_changed(self, enabled):
        if enabled:
            self._clear_suggestions({"target_firo", "skew_bp"})

    def _level_changed(self):
        # A level's settings are its own. Entering or leaving one swaps the draft in the form,
        # as a change of strategy does.
        if self.setup.risk_level() != self._draft_level:
            self._select()

    def _draft_edited(self):
        # Applying a quantity is an explicit edit even if the numeric amount
        # happens to equal the previous suggestion. Feed updates never get here.
        if self.setup.budget.applied is not None:
            self._suggested.pop("total", None)
        self._clear_result()

    def _clear_result(self):
        # A lock clears draft settings even when a receipt or recovery is on screen.
        if self.control or self.setup.isHidden():
            return
        self._status_problem = ""
        self._refresh_draft()
        if self._showing_result:
            self._showing_result = False
            self._message("")

    def refresh_checks(self):
        """Local checks only. Never imply that a venue has authorized trading."""
        if self._draft_mode is None or self.control or self.order:
            self._refresh_status()
            return
        problems = {}
        mode = self.mode.currentData()
        values = self.setup.values()
        self.market.set_draft(mode, values)
        depth_gap = self._status_problem and not self.review_fixed.isHidden() and not values["clip"]
        if depth_gap:
            # The missing cap would mask errors in later fields. Validate the rest
            # against the cap (one unit if unlimited) only in this local copy.
            values = dict(values, clip="1" if zero_total(values["total"]) else values["total"])
        try:
            self.setup.check_budget()
            strategy_values(mode, values)
        except FieldError as exc:
            problems["Strategy"] = exc
        try:
            limit_values(mode, values)
        except FieldError as exc:
            problems["Limits"] = exc
        if not problems:
            try:
                plan_values(self.venue, mode, values, one_sided=self.setup.one_sided.isChecked())
            except FieldError as exc:
                problems["Strategy"] = exc
        if depth_gap and not problems:
            problems["Strategy"] = FieldError("clip", _DEPTH_HINT)
        if self.setup.risk_level():
            # Preview sizes a level from the account itself. Only the amount is entered.
            problems = {}
            try:
                if values["depth_usdt"]:
                    parse_field("depth_usdt", values["depth_usdt"], mode)
            except FieldError as exc:
                problems["Strategy"] = exc
        self.problems = problems
        for index, name in enumerate(("Strategy", "Limits"), 1):
            issue = problems.get(name)
            item = self.check_buttons[name]
            hint = None if issue else self.setup.advice(name)
            step = str(index) if issue or hint else "✓"
            item.setText(f"{step}   {name}" + ("  ·  Review" if hint else ""))
            item.setToolTip(
                str(issue or hint)
                if issue or hint
                else "Form complete. Preview checks current balances and venue rules."
            )
        self._refresh_status()

    def review_check(self, name):
        if self.control or self.order or self.invalidated:
            return
        if name in self.problems:
            self.setup.show_error(self.problems[name])
        elif hint := self.setup.advice(name):
            self.setup.focus_field(hint.field)
        else:
            # A level hides the session cap. Its amount is the one entry of the Strategy page.
            entry = "depth_usdt" if self.setup.risk_level() else "total"
            self.setup.focus_field("daily_usdt" if name == "Limits" else entry)

    def show_history(self):
        if self.control or self.invalidated:
            return
        self.market.disconnect_feed()
        dialog = TradeHistory(
            self, self.profile, self.venue, allow_reuse=not self.order and self.setup.isVisible()
        )
        try:
            if dialog.exec() and dialog.choice is not None:
                self.apply_preset(dialog.choice)
        finally:
            dialog.deleteLater()
            self.market.resume_feed()

    def open_presets(self):
        if self.control or self.order or self.invalidated or self.setup.isHidden():
            return
        dialog = PresetDialog(
            self,
            self.profile,
            self.venue,
            self.mode.currentData(),
            self.setup.values(),
            budget_pending=self.setup.budget_pending,
        )
        self.setup_locked.connect(dialog.invalidate_current)
        try:
            if dialog.exec() and dialog.choice is not None and not self.invalidated:
                self.apply_preset(dialog.choice)
        finally:
            self.setup_locked.disconnect(dialog.invalidate_current)
            dialog.deleteLater()

    def apply_preset(self, item):
        if self.control or self.order or self.invalidated or self.setup.isHidden():
            return
        self._clear_result()
        # Saved settings are entries of your own, so they load into Custom.
        self.setup.level.setCurrentIndex(0)
        self.setup.clear_budget()
        self._clear_suggestions()
        self.setup.one_sided.setChecked(False)
        self.setup.fixed_size.setChecked(False)
        self.private_updates.setChecked(False)
        if item == "clear":
            self.drafts.pop(self.venue, None)
            self._clear_draft_fields()
            self._restore_limits()
            self.draft_warning.setVisible(not trade_drafts.save(self.profile, self.drafts))
            self.setup.show_step(False)
            message = "Cleared this exchange’s drafts. Saved daily limits stay in place."
        else:
            self.mode.select(item["mode"])
            for key, value in item["fields"].items():
                self.fields[key].setText(value)
            self.setup.show_step(False)
            message = (
                "Settings loaded. Check prices, sizes and this exchange’s limits before previewing."
            )
        self._key_message(message)

    def manage_keys(self):
        if self.control or self.invalidated:
            return
        self.market.disconnect_feed()
        self.lock_keys()
        self.private_updates.setChecked(False)
        self.setup.one_sided.setChecked(False)
        self._clear_result()
        self._clear_suggestions()
        dialog = KeyDialog(self, self.profile, trading_slot(self.venue), "REAL")
        try:
            dialog.exec()
            self.show_keys()
            self.update_steps()
            self.refresh_checks()
            if dialog.last_saved == trading_slot(self.venue) and not self.order:
                self._message(
                    "Trading key checked. Review remembered prices, sizes and limits for this account."
                )
                self._showing_result = True
        finally:
            dialog.deleteLater()
            self.market.resume_feed()

    def _clear_suggestions(self, names=None):
        for name in tuple(self._suggested):
            if names is not None and name not in names:
                continue
            if name in self._restored and self._suggested[name] == self._restored[name]:
                continue  # The journal's limits come from no balance check. They stay.
            value = self._suggested.pop(name)
            field = self.fields[name]
            # Preserve edits without leaving the retired value recoverable by Undo.
            field.setText("" if field.text() == value else field.text())
            if name == "target_firo" and not field.text():
                # One side alone is refused without a target, and Simple hides the box.
                self.setup.one_sided.setChecked(False)

    def _fit_suggestions(self):
        """Only reduce generated values. A manually entered cap always needs review."""
        mode = self.mode.currentData()
        clip = self.fields["clip"]
        if clip.text() == self._suggested.get("clip"):
            try:
                total = (
                    self.setup.budget.quote()[0]
                    if self.setup.by_budget.isChecked()
                    else parse_field("total", self.fields["total"].text(), mode)
                )
                if total and parse_field("clip", clip.text(), mode) > total:
                    # Size and step errors take priority over the cap mismatch.
                    issue = self.setup.sizing_issue()
                    if issue and issue.field == "clip":
                        self._suggested["clip"] = number(total)
                        clip.setText(number(total))
            except FieldError:
                pass  # The user is still entering an amount.
        skew = self.fields["skew_bp"]
        if skew.text() == self._suggested.get("skew_bp"):
            try:
                strategy_values(mode, self.setup.values())
            except FieldError as exc:
                if exc.field == "skew_bp":
                    del self._suggested["skew_bp"]
                    skew.setText("")

    def _suggestion_inputs(self, *, refresh):
        mode = self.mode.currentData()
        entered = {}
        budget_order = mode.startswith("Limit") and self.setup.by_budget.isChecked()
        names = ("fee_pct",) if budget_order else ("fee_pct", "total")
        if not mode.startswith("Limit"):
            names += ("participation", "clip")
        if mode == "Two-sided range":
            names += ("lower", "upper", "width", "daily_usdt")
            if self.setup.fixed_size.isChecked():
                entered["fixed_size"] = True
        else:
            names += ("limit",)
        for name in names:
            raw = self.fields[name].text().strip()
            if not raw or (refresh or name == "daily_usdt") and raw == self._suggested.get(name):
                continue
            if name == "total" and self.setup.budget_pending():
                continue
            try:
                entered[name] = parse_field(name, raw, mode)
            except FieldError:
                pass  # An unfinished entry must not block a balance check.
        if budget_order:
            # An applied quantity belongs to the previous price, fee and size step.
            key = "cash" if mode == "Limit buy" else "inventory"
            try:
                entered["budget"] = parse_field(key, getattr(self.setup.budget, key).text(), mode)
            except FieldError:
                pass
        return entered

    def _apply_suggestions(self, draft, market):
        if (
            self.control.is_set()
            or self.invalidated
            or (draft and (draft.venue != self.venue or draft.mode != self.mode.currentData()))
        ):
            self.reset("Balance lookup stopped. No suggestions applied.")
            return
        if missing := balance_warning(market):
            self.control.problem = True
            self._forget_balances(checked_rules=market.rules)
            self.reset(missing)
            return
        fields = draft.fields if draft else {}
        warning = draft.warning if draft else ""
        refresh = draft is not None and draft.refresh
        applied = self.setup.budget.applied is not None
        self._set_balances(market, self.control.checked_at)
        if warning:
            self._clear_suggestions(_BALANCE_FIELDS.difference(fields))
        if refresh and self.setup.by_budget.isChecked():
            # The direct cap is hidden. Never restore a stale suggestion on untick.
            self._clear_suggestions({"total"})
        minimums = [
            f"{number(qty)} {asset}"
            for asset, qty in (("FIRO", market.rules.min_qty), ("USDT", market.rules.min_value))
            if qty
        ]
        summary = []
        if draft and "fixed_size" in draft.switches:
            # Before the fields: ticking it retires a target suggested for another size.
            self.setup.fixed_size.setChecked(True)
        # Update each generated field in place. Clearing the price and fee
        # transiently would invalidate even an unchanged applied budget.
        filled = 0
        for name, value in fields.items():
            field = self.fields[name]
            if (
                name in ("target_firo", "skew_bp")
                and name in self._suggested
                and self._suggested[name] is None
            ):
                continue
            if field.text().strip() and (not refresh or field.text() != self._suggested.get(name)):
                continue
            if name == "total" and self.setup.by_budget.isChecked():
                continue
            text = number(value)
            if field.text() != text:
                field.setText(text)
                filled += 1
            self._suggested[name] = text
            if name == "target_firo" and "one_sided" in draft.switches:
                # The tick needs this target. _clear_suggestions retires the two together.
                self.setup.one_sided.setChecked(True)
        if draft and draft.mode == "Two-sided range" and self.setup.by_budget.isChecked():
            self.setup.budget.seed_range(fields.get("total"), refresh=refresh)
        if fields:
            self._fit_suggestions()
        if fields and not warning and not self.setup.budget_pending():
            # Manual entries take precedence over suggestions. Check the actual
            # combination locally before describing the result to the operator.
            try:
                preview_details(self.read_plan(), market)
            except FieldError:
                pass  # Incomplete entries already have field-specific guidance.
            except (TradingError, ReadError) as exc:
                warning = str(exc)
                self.control.depth_limited = isinstance(exc, OrderSizeError) and exc.depth_limited
        if warning:
            summary.append(warning)
        if not self.control.depth_limited:
            minimum = f"Minimum order {' and '.join(minimums)}   ·   " if minimums else ""
            summary.append(f"{minimum}Size step {number(market.rules.step)} FIRO")
        level = self.setup.risk_level()
        if level and "clip" in fields:
            each = trade_levels.each_side(fields["clip"], market.bid, market.ask)
            summary.append(
                f"{level}: one buy and one sell order of up to {number(fields['clip'])} FIRO "
                f"each, about {each} USDT. Preview shows today's limits and what you risk."
            )
        elif filled:
            summary.append(f"Filled {filled} fields. Review Strategy and Limits.")
        if draft and draft.previous:
            old, day = draft.previous
            changes = []
            for name, title in _LIMITS.items():
                was, now = getattr(old, name), fields.get(name)
                # Only a value this check left in the form replaces one. Typed limits stay.
                if now is None or now == was or self._suggested.get(name) != number(now):
                    continue
                looser = now < was if name == "min_firo" else now > was
                mark = " (looser)" if looser else ""
                changes.append(f"{title} {number(was)} -> {number(now)}{mark}")
            if changes:
                # The form no longer shows that day's limits, so Limits stops saying it does.
                self.setup.limits_day = None
                when = time.strftime("%d %b", time.gmtime(day * DAY_MS // 1000))
                summary.append(f"Limits for today replace those of {when}: {', '.join(changes)}.")
        if conflict := self.setup.limits_issue():
            summary.append(str(conflict))
        if self.setup.by_budget.isChecked() and self.setup.budget.apply.isEnabledTo(self.setup):
            if applied:
                summary.append("Review the new size rules and apply your budget again.")
            elif draft and draft.mode == "Two-sided range":
                summary.append("Review both budgets and choose Apply size.")
            else:
                summary.append("Review your budget and choose Apply size.")
        depth_limited = self.control.depth_limited
        self.control.problem = bool(warning)
        self.reset("\n".join(summary), title="Check settings" if warning else "Balances checked")
        if refresh:
            self.setup.show_step(False)
        if warning and "total" in fields and "clip" not in fields and not self.setup.limits_page:
            issue = self.problems.get("Strategy") if depth_limited else None
            self.setup.show_error(
                issue or FieldError("clip", _DEPTH_HINT if depth_limited else warning), focus=False
            )

    def _select(self):
        self._clear_result()
        self._clear_suggestions()
        self._remember()
        level = self._draft_level
        self._show_mode()
        if level != self._draft_level:
            # Limits entered for Custom do not apply to a level, and return after it.
            self._restore_limits()

    def _show_mode(self):
        """Show the chosen strategy with this exchange's last entries for it."""
        self.private_updates.setChecked(False)
        self.setup.fixed_size.setChecked(False)
        mode = self._draft_mode = self.mode.currentData()
        level = self._draft_level = self.setup.risk_level()
        # A level starts from a blank form. Its own check fills in every setting.
        remembered = {} if level else self.drafts.get(self.venue, {}).get("modes", {}).get(mode)
        if remembered is not None:
            for name in field_names(mode):
                self.fields[name].setText(remembered.get(name, ""))
        else:
            # Never turn a buy ceiling into a sell floor or vice versa.
            self.fields["limit"].setText("")
            if zero_total(self.fields["total"].text()):
                self.fields["total"].setText("")
        paired = mode == "Two-sided range"
        if not paired:
            for name in _QUOTE_OPTIONS:
                self.fields[name].setText("")
        self.setup.show_step(False, venue=self.venue)
        hint = (
            "One limit order. A marketable price can fill immediately."
            if mode.startswith("Limit")
            else trade_levels.describe(level)
            if level
            else "Both sides can fill. Check balances fills blanks in Simple. "
            "0 removes the session cap per side. Order and daily limits still apply."
            if paired
            else "0 removes the session volume cap and allows up to Max per order each cycle."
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
        self.refresh_checks()

    def return_to_setup(self):
        if self.control or self.order or self.invalidated or self.recovery_only:
            return
        self.change_venue(self.venue)

    def alert_operator(self, *, completed=False):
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
                "FiroMM",
                "Session ended. Review the receipt."
                if completed
                else "Trading needs attention. Check your orders.",
                QSystemTrayIcon.Information if completed else QSystemTrayIcon.Warning,
            )
        else:
            QApplication.beep()

    def restore_window(self):
        window = self.window()
        if window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()

    def reset(self, message="", *, title=""):
        self._status_problem = (
            message if self.control and (self.control.problem or self.control.session_error) else ""
        )
        self._status_update = None
        # Only a Check status run from this page, which found every order closed and could
        # not verify the trades of one, opens the typed settlement below.
        unverified = self._status_operation == "query" and message.startswith(
            FILLS_UNVERIFIED.format(venue=self.venue)
        )
        # A settlement that recorded nothing leaves that order as it was, so its offer stays.
        offered = self.order if self._status_operation == "settle" and self.settle_detail else None
        self._status_operation = ""
        recovery = self.order is not None
        ended = self.control is not None
        depth_limited = (
            self.control is not None
            and self.control.depth_limited
            and not self.control.abort.is_set()
            and self.held.unlocked
        )
        session_error = self.control is not None and self.control.session_error
        # Sleep, a stalled window or a paper desk failure withholds the valuation. An error does
        # not, and neither does a window that stalls once the session thread has ended.
        interrupted = self.control is not None and self.control.unvalued
        ended_at = self.control.ended_at if self.control else None
        if self.control and self.control.session_cursor is not None:
            self.session_cursor = self.control.session_cursor
            self._remember()
        self.monitoring = False
        self.plan = None
        self._clear_review()
        self.stop_key.hide()
        self.return_button.hide()
        self.scroll.verticalScrollBar().setValue(0)
        if self.private_updates.isChecked() and self._showing_result:
            message += "\nPrivate MEXC updates are off. Enable them again in Advanced before preview."
        self.private_updates.setChecked(False)
        self.control = None
        self.timer.stop()
        self.close_button.setEnabled(True)
        if self.invalidated:
            self.reject()
            return
        self.phrase.clear()
        self.permission.setChecked(self.venue in self.held.consent)
        self.confirm.setText("")
        self.confirm.hide()
        self.confirm.setAccessibleName("")
        self.confirm.setPlaceholderText("")
        self.stop.hide()
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.guide.hide()
        self.tests.hide()
        self.checked_market.clear()
        self.activity.hide()
        self.activity.clear()
        self.orders.hide()
        self.presets.hide()
        self.readiness.hide()
        self.market.hide()
        self.fee_detail = ""
        # Set again below only when this reset ends such a Check status, or a settlement of
        # the same order that recorded nothing. Any other reset, so also every change of
        # order or exchange, withdraws the offer.
        self.settle_detail = ""
        try:
            self.order = pending(self.profile)
            if (
                self.recovery_only
                and ended
                and not recovery
                and not self.order
                and self.session_cursor is None
            ):
                # The paper desk failed during a check. No session ran and no tracked
                # order is left to resolve. Leave Real trading, as before.
                self.reject()
                return
            self.show_keys()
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
            try:
                log = history(self.profile)
            except TradingError:
                # A damaged receipt on another venue must not prevent cancellation.
                if not (self.order or recovery):
                    raise
                log = ""
                message += "\nRecent order log unavailable. Check orders and fills on the exchanges."
            if self.order:
                rows = recovery_rows(self.profile, self.venue, since=self.session_cursor)
                self.dashboard.recovery(rows, session=self.session_cursor is not None)
                self.stage.setText("Recovery")
                if not recovery:
                    self.alert_operator()
                # The journal decides what may be settled: the exchange's own final report
                # with a fill. A Biconomy fee that awaits its currency is another status.
                if (
                    (unverified or self.order == offered)
                    and awaiting
                    and any(
                        row.client_id == self.order.client_id and row.status == "Awaiting fills"
                        for row in rows
                    )
                ):
                    self.settle_detail = (
                        f"{self.venue} order {report.order_id}, local ticket "
                        f"{self.order.client_id}, reported fill {number(report.filled)} FIRO"
                    )
            elif recovery or self.session_cursor is not None:
                records = (
                    dashboard_records(self.profile, self.venue, since=self.session_cursor)
                    if self.session_cursor is not None
                    else ()
                )
                closing_bid = self.dashboard.finished(
                    tuple(record.order for record in records),
                    session=self.session_cursor is not None,
                    records=records,
                    interrupted=interrupted,
                    ended=ended_at,
                )
                if self.session_settings and self.session_cursor is not None:
                    try:
                        save_session(
                            self.profile, *self.session_settings, records, closing_bid=closing_bid
                        )
                    except TradingError:
                        message += (
                            "\nCould not group this session in History. Check the individual orders."
                        )
                    self.session_settings = None
                self.stage.setText("Stopped")
                if self.recovery_only:
                    # There is no setup to return to until FiroMM has been restarted.
                    message += "\n" + _RECOVERY_ONLY
                else:
                    self.return_button.show()
                if session_error:
                    self.alert_operator()
                elif not recovery and self.setup.notify_end.isChecked():
                    self.alert_operator(completed=True)
            else:
                self.stage.setText("Setup")
                self.dashboard.draft(self.setup)
        except TradingError as exc:
            self._message(str(exc))
            self.stage.setText("Check orders")
            self.stage.show()
            self.dashboard.reset("Check the exchange directly")
            self.setup.hide()
            self.access.hide()
            self.lock_keys()
            self.log.clear()
            self.log_title.hide()
            self.alert_operator()
            for b in self._idle_actions:
                b.hide()
            return
        ready = not self.order and not recovery and self.session_cursor is None
        if ready:
            self.setup_visited = True
        self.exchange.setEnabled(ready)
        self.keys.setEnabled(ready or bool(self.order))
        self.keys.setVisible(self.keys.isEnabled())
        self.log.setPlainText(log)
        self.log.setMaximumHeight(105 if self.order or ready else 175)
        self.log.setVisible(bool(log))
        self.log_title.setVisible(bool(log))
        self.access.setVisible(ready or bool(self.order))
        self.market.setVisible(ready)
        self.readiness.setVisible(ready)
        self.presets.setVisible(ready)
        self.orders.show()
        self.setup.setVisible(ready)
        self.setup.setEnabled(True)
        self.stage.setVisible(not ready)
        self.update_steps()
        self.show_access()
        self.external.setText("Confirm fee currency" if self.fee_detail else "Verify manually")
        self.external.setVisible(manual or bool(self.fee_detail or self.settle_detail))
        self.query.setVisible(lookup)
        self.cancel.setVisible(lookup and not awaiting)
        for widget in (self.permission, self.phrase, self.unlock_button):
            widget.setEnabled(True)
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
                # The journal holds the exchange's final report. A check that could not even
                # start, such as a key that has not found the order, changes nothing about that.
                message = (
                    f"Use Check status to reconcile the closed {self.venue} order's fills.\n"
                    + message.removeprefix(OPEN_WARNING).strip()
                )
                if self.settle_detail:
                    # Kept short: the status strip shows 260 characters of this message.
                    message += (
                        "\nIf Check status keeps failing, check the order's fills and fees on "
                        f"{self.venue}, then type the phrase below and choose Verify manually."
                    )
                    self.confirm.setAccessibleName("Confirm verified fills")
                    self.confirm.setPlaceholderText(
                        f"Fills verified on the exchange: SETTLED {self.order.client_id}"
                    )
                    self.confirm.show()
            else:
                action = "Use Cancel pending or check the exchange directly."
                if CANCEL_PAUSED in message:
                    # The exchange is refusing requests. Cancel pending cannot work yet.
                    action = "Check the exchange directly."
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
        self._recovery_status = message.strip() if self.order else ""
        self._message(message.strip(), title=title, depth_limited=ready and depth_limited)
        self.refresh_checks()
        # Leave a completed receipt at the top, above activity and the order log.
        if message and (self.order or self.session_cursor is None):
            QTimer.singleShot(0, self, self.reveal_status)
        if not self.confirm.isHidden():
            self.consent.setText(self.confirm.placeholderText())
            self.consent.show()
        if recovery and not self.order:
            self.recovery_finished.emit()

    def _message(self, text, *, title="", depth_limited=False):
        """Put setup feedback above the chart and order details below the live dashboard."""
        if depth_limited:
            title = "Not enough depth to quote"
            self._showing_result = True
        layout = self.scroll.widget().layout()
        position = 0 if not self.control and not self.order and self.session_cursor is None else 2
        if layout.indexOf(self.response) != position:
            layout.insertWidget(position, self.response)
        self.response_title.setText(title)
        self.response_title.setVisible(bool(title))
        self.status.setText(text)
        self.review_fixed.setVisible(depth_limited)
        self.response.setVisible(bool(text))
        self._refresh_status()

    def _review_fixed(self):
        if self.control or self.order or self.mode.currentData() != "Two-sided range":
            return
        self.setup.show_step(False)
        option = self.setup.fixed_size
        option.setFocus()
        self.setup.scroll.ensureWidgetVisible(option)
        self._message(
            "Fixed size ignores the depth share. An order can exceed the visible quantity.\n"
            "To use it, select Fixed size and review Max per order. "
            "Choose Suggest from balances to refresh missing settings, then preview again.",
            title="Review fixed size",
        )

    def reveal_status(self):
        if self.status.text() and not self.control:
            self.scroll.verticalScrollBar().setValue(self.response.y())

    def read_plan(self, *, test_order=False):
        self.setup.check_budget()
        return Plan(
            **plan_values(
                self.venue,
                self.mode.currentData(),
                self.setup.values(),
                test_order=test_order,
                private_updates=self.private_updates.isChecked(),
                one_sided=self.setup.one_sided.isChecked(),
                fixed_size=self.setup.fixed_size.isChecked(),
            )
        )

    def _consent_changed(self, checked):
        # Consent given before unlocking is recorded when the keys are read.
        if checked and self.held.unlocked:
            self.held.consent.add(self.venue)
        elif not checked:
            self.held.consent.discard(self.venue)
            if self.held.unlocked:
                self._forget_balances()
        self._unlock_caption()
        self.refresh_checks()

    def _forget_balances(self, *, checked_rules=None):
        self.setup_locked.emit()
        self._set_balances(forget=True, checked_rules=checked_rules)
        if not self.control or not self.control.confirm.is_set():
            self._clear_suggestions(_BALANCE_FIELDS)
        if self._showing_result and not self.control and not self.access.isHidden():
            self._clear_result()

    def show_keys(self):
        self._unlock_caption()
        unlocked = self.held.unlocked
        self.needs_setup = False
        if not unlocked and not self.order:
            try:
                Vault(self.profile).path.lstat()
            except FileNotFoundError:
                self.needs_setup = True
            except OSError:
                pass  # Let the normal unlock flow report an inaccessible vault.
        self.access_title.setText("Trading keys unlocked" if unlocked else "Unlock trading keys")
        if self.needs_setup:
            self.access_title.setText(
                "Paper trading and public prices need no key. Set up keys to preview real orders."
            )
        self.details.setVisible(not self.needs_setup)
        self.permission.setVisible(not self.needs_setup)
        self.locked_row.setVisible(not unlocked and not self.needs_setup)
        self.show_access()
        self.held_row.setVisible(unlocked)
        if unlocked:
            left = ceil(self.held.remaining())
            self.lock_now.setText("Lock setup keys" if self.monitoring else "Lock now")
            note = (
                " Locking leaves this session running. F12 requests cancellation."
                if self.monitoring
                else ""
            )
            self.lock_state.setText(f"Locks in {left // 60}:{left % 60:02} without input.{note}")

    def show_access(self):
        available = not self.control and not self.order and not self.needs_setup
        self.guide.setVisible(available and not self.setup.isHidden())
        self.diagnostics.setVisible(self.venue == "MEXC")
        self.show_diagnostics()
        self.preview.setEnabled(available)

    def _read_keys(self):
        """Read the vault once. The passphrase is never kept."""
        try:
            if self.timeout.expired() or not self.phrase.text():
                raise TradingError(
                    "Enter the vault passphrase to unlock your trading keys. "
                    "Use Set up API keys first if you have not saved one."
                )
            self.held.open(self.profile, self.phrase.text())
            if self.timeout.expired():
                self.held.lock()
                raise TradingError("The passphrase expired. Unlock again.")
        finally:
            self.timeout.clear()
            self.phrase.clear()
        if self.permission.isChecked():
            self.held.consent.add(self.venue)
        QApplication.instance().installEventFilter(self)
        self.key_timer.start()
        self.show_keys()
        self.refresh_checks()

    def _unlock_caption(self):
        check = self.permission.isChecked() and not self.order
        self.unlock_button.setText("Unlock and check balances" if check else "Unlock")
        self.unlock_button.setToolTip(
            self.balances.toolTip() if check else "Unlock locally. No exchange is contacted."
        )
        if self.held.unlocked and not self.order and not self.permission.isChecked():
            self.permission.setText("I verified eligibility and key permissions.\nCheck balances now.")
        else:
            self.permission.setText("I verified eligibility and key permissions.")
            if self.permission.sizeHint().width() > 450:
                self.permission.setText("I verified eligibility and\nkey permissions.")

    def _check_on_unlock(self):
        """Only an explicit unlock or permission click may start this signed read."""
        if not self.order and self.held.unlocked and self.permission.isChecked():
            self.begin("balances_read")

    def open_keys(self):
        """Recovery and local-only unlock never start a background request."""
        if self.invalidated or self.control or self.held.unlocked:
            return
        self._clear_result()
        try:
            self._read_keys()
        except (TradingError, VaultError) as exc:
            self._key_message(str(exc), problem=True)
        else:
            self._key_message(
                f"Trading keys unlocked. They lock after {KEY_IDLE // 60} minutes without input."
            )
            self._check_on_unlock()

    def _key_message(self, message, *, problem=False):
        self._status_problem = message if problem else ""
        if self.order:
            message = f"{self._recovery_status}\n{message}"
        self._message(message)
        self._showing_result = not self.order
        QTimer.singleShot(0, self, self.reveal_status)

    def lock_keys(self, message=""):
        """Discard pending checks without interrupting confirmed trading or order recovery."""
        held = self.held.unlocked
        self.held.lock()
        self.setup.fixed_size.setChecked(False)
        self._forget_balances()
        if self.control and not self.order and not self.control.confirm.is_set():
            self.halt()
        self.key_timer.stop()
        QApplication.instance().removeEventFilter(self)
        self.phrase.clear()
        self.confirm.setText("")
        self.permission.setChecked(False)
        self.show_keys()
        self.refresh_checks()
        if message and held and not self.control and not self.access.isHidden():
            self._key_message(message)

    def key_tick(self):
        if reason := self.held.stale():
            self.lock_keys(reason)
        else:
            self.show_keys()
            if not self.monitoring:
                self.dashboard.tick(time.monotonic())

    def eventFilter(self, obj, event):
        # Input can arrive before the first timer tick after waking.
        if (
            event.type() in _INPUT
            and self.held.unlocked
            and isinstance(obj, QWidget)
            and (obj is self or self.isAncestorOf(obj))
        ):
            if reason := self.held.stale():
                self.lock_keys(reason)
            else:
                self.held.touch()
        return super().eventFilter(obj, event)

    def unlock(self):
        """Return this exchange's trading key, reading the vault only when no keys are held."""
        try:
            if not self.permission.isChecked():
                raise TradingError("Check your account and key permissions first.")
            if reason := self.held.stale():
                self.lock_keys()
                raise TradingError(reason)
            if not self.held.unlocked:
                self._read_keys()
            entry = self.held.get(self.venue)
            if entry is None:
                raise TradingError(f"Save a dedicated {self.venue} trading entry under API keys.")
            self.held.consent.add(self.venue)
            self.held.touch()
            return entry
        finally:
            self.phrase.clear()

    def manual_verify(self):
        if self.invalidated or self.control or not self.order or self.external.isHidden():
            return
        value = self.confirm.text()
        if self.fee_detail:
            if value not in ("FEE FIRO", "FEE USDT"):
                self._message(
                    f"{self.fee_detail}. Verify the currency on Biconomy, then type FEE FIRO or FEE USDT."
                )
                return
            action = "fee"
            value = value.removeprefix("FEE ")
            warning = (
                f"{self.fee_detail} {value}. I verified this total on Biconomy and confirmed that "
                f"all fees for this order were paid in {value}."
            )
        elif self.settle_detail:
            if value != "SETTLED " + self.order.client_id:
                self._message(
                    f"First check on {self.venue} that this order is closed, and check its fills "
                    "and fees there. Then type SETTLED and the local ticket ID shown below, "
                    "separated by a space."
                )
                return
            action = "settle"
            warning = (
                f"{self.settle_detail}. Nothing about this order is sent to {self.venue}. "
                f"I checked directly on {self.venue} that this order is closed, and I checked "
                "its fills and fees there. FiroMM will keep the reported quantity without trade "
                f"details, read {self.venue}'s public clock and block further {self.venue} orders "
                "until midnight UTC. On a later UTC day any balance difference has to be "
                "confirmed before trading."
            )
        else:
            if value != "CLOSED " + self.order.client_id:
                self._message(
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
        recovery = action in ("query", "cancel", "verify", "fee", "settle")
        if (
            self.invalidated
            or self.control
            or bool(self.order) != recovery
            or (not recovery and (self.setup.isHidden() or self.needs_setup))
            or (action == "preview" and self.preview.isHidden())
        ):
            return
        testing = action in ("test", "test_order")
        if testing and self.venue != "MEXC":
            return
        if self.recovery_only and not recovery:
            # No account read and no preview: neither may lead to a new session.
            self.phrase.clear()
            self._key_message(_RECOVERY_ONLY, problem=True)
            return
        self._clear_result()
        # A risk level sizes its plan inside the signed check, from the prices that check reads.
        derived = ("balances_read", "suggest", "preview", "test_order")
        level = self.setup.risk_level() if action in derived else ""
        entered = None
        try:
            plan = None
            if action == "suggest":
                if not self.permission.isChecked() or not (self.held.unlocked or self.phrase.text()):
                    field = self.phrase if self.permission.isChecked() else self.permission
                    field.setFocus()
                    raise TradingError(
                        "Confirm permissions and unlock your trading keys below, then choose Suggest from balances. Use Set up API keys first if needed."
                    )
                plan = self.mode.currentData()
            elif (
                action == "balances_read"
                and self.setup.simple.isChecked()
                and self.mode.currentData() == "Two-sided range"
            ):
                plan = self.mode.currentData()
            if level:
                plan, amount = self.mode.currentData(), self.fields["depth_usdt"].text().strip()
                entered = {"depth_usdt": parse_field("depth_usdt", amount, plan)} if amount else {}
            elif action in ("preview", "test_order"):
                plan = self.read_plan(test_order=testing)
            entry = self.unlock()
        except (TradingError, VaultError) as exc:
            self.phrase.clear()
            if isinstance(exc, FieldError):
                self.setup.show_error(exc)
            self._key_message(str(exc), problem=True)
            return
        lookup = action in ("balances_read", "suggest")
        if lookup and plan is not None and not level:
            entered = self._suggestion_inputs(refresh=action == "suggest")
        self._showing_result = testing or lookup or action == "preview"
        self._set_balances()
        # In recovery-only mode this process still holds the profile, so the paper
        # failure that led here must not abort the check or cancellation of an order.
        exempt = self.recovery_only and recovery
        self.control = _Control(Event() if exempt else self.worker_failed)
        self._status_operation = action
        self._status_update = None
        self.market.disconnect_feed()
        self.market.hide()
        self.readiness.hide()
        self.orders.hide()
        self.presets.hide()
        self.scroll.verticalScrollBar().setValue(0)
        self.close_button.setEnabled(False)
        self.exchange.setEnabled(False)
        self.keys.setEnabled(False)
        self.keys.hide()
        self.guide.hide()
        self.tests.hide()
        self.stage.show()
        self.setup.setEnabled(False)
        self.setup.clear_error()
        self.return_button.hide()
        self.consent.hide()
        self.stage.setText("Checking")
        for widget in (self.permission, self.phrase, self.unlock_button):
            widget.setEnabled(False)
        for widget in (*self._idle_actions, self.confirm):
            widget.hide()
        self.stop.setText("Stop lookup" if lookup else "Stop test" if testing else "Stop and cancel")
        self.stop.setVisible(not self.order)
        self.stop_key.setVisible(not self.order)
        self.stop.setEnabled(True)
        self._message(f"Checking {self.venue}…")
        try:
            Thread(
                target=_run,
                args=(self.profile, entry, self.venue, plan, action, self.control, verification),
                kwargs={"entered": entered, "level": level},
                name="real-spot",
            ).start()
        except RuntimeError:
            self.control.problem = True
            self.reset("Could not start the real trading thread.")
            return
        self.timer.start()

    def _delay_confirm(self):
        """Show the confirm buttons disabled for a moment. _can_confirm refuses a disabled button."""
        control = self.control
        buttons = (self.start, self.confirm_transfer, self.confirm_fills)
        for button in buttons:
            button.setEnabled(not CONFIRM_DELAY_MS)
        if not CONFIRM_DELAY_MS:
            return  # Zero is for tests that click as soon as the review appears.

        def enable():
            # Only the review that started this wait may enable its buttons. A discarded,
            # locked, expired or replaced check leaves them disabled for the next review.
            if (
                control is self.control
                and not control.is_set()
                and not control.confirm.is_set()
                and time.monotonic() < control.deadline
            ):
                for button in buttons:
                    button.setEnabled(True)

        def wait(steps=10):
            # Ten short waits, each started by the one before. Time in which the event loop
            # stood still then does not count, and a click made meanwhile meets a disabled button.
            if steps:
                QTimer.singleShot(CONFIRM_DELAY_MS // 10, self, lambda: wait(steps - 1))
            else:
                enable()

        # Count from the first frame that shows a confirm button, not from now. A busy
        # desktop would otherwise use up the wait before the button is drawn.
        _FirstFrame(self, buttons, wait)

    def _can_confirm(self, button):
        control = self.control
        if (
            self.invalidated
            or self.recovery_only
            or not control
            or not button.isVisible()
            or not button.isEnabled()
            or control.is_set()
            or control.confirm.is_set()
            or control.deadline is None
            or time.monotonic() >= control.deadline
        ):
            return False
        if (
            self.held.stale()
            or self.held.get(self.venue) is None
            or self.venue not in self.held.consent
            or not self.permission.isChecked()
            or self.exchange.currentText() != self.venue
        ):
            self.lock_keys()
            return False
        return True

    def _record_balances(self, *, fills=False):
        button = self.confirm_fills if fills else self.confirm_transfer
        if self.plan is not None or not self._can_confirm(button):
            return
        if fills and not self.control.external_ids:
            return
        self.control.confirm_fills = fills
        self._clear_review()
        self.stage.setText("Reconciling")
        self.control.confirm.set()
        self._message("Rechecking balances. No orders will be sent.")

    def arm(self):
        if not self.plan or self.plan.venue != self.venue or not self._can_confirm(self.start):
            return
        self._clear_review()
        self.session_settings = int(time.time()), self.plan
        self._set_balances()
        self.checked_market.clear()
        self.monitoring = True
        self.show_keys()
        self.stop.setText("Stop and cancel")
        self.scroll.verticalScrollBar().setValue(0)
        self.dashboard.reset("Rechecking the market and balances")
        self._message("Waiting for the exchange check. No orders sent yet.")
        self.stage.setText("Starting")
        self.control.confirm.set()
        self._refresh_status()

    def _set_balances(self, market=None, checked_at=None, *, forget=False, checked_rules=None):
        """Publish or retire one account snapshot for both setup views."""
        self.dashboard.set_balances(market, now=checked_at)
        if forget:
            self.setup.forget_balances(checked_rules=checked_rules)
        else:
            self.setup.set_balances(market, checked_at=checked_at)

    def _finish_check(self, message):
        control = self.control
        if not self.held.unlocked:
            # A lock during confirmation defers cleanup until we know whether
            # a session used the suggested values. Its first snapshot retires them.
            self._clear_suggestions(_BALANCE_FIELDS)
        if not self.order and not self.held.unlocked and not self.monitoring:
            # A confirmed adjustment can finish after locking. Show its outcome
            # without restoring account figures or forwarding private errors.
            if control.balances_confirmed:
                outcome = (
                    "Balances confirmed for external fills."
                    if control.confirm_fills
                    else "Transfer recorded."
                )
            elif control.confirm.is_set():
                outcome = "Balance change not confirmed. Unlock and preview again."
            else:
                outcome = "Pending check discarded."
            self.reset(f"Trading keys locked. {outcome}")
            return
        if isinstance(message, tuple):
            self._apply_suggestions(*message)
            return
        # A dismissed preview already showed this account snapshot. Restore
        # its original age, but never display late results of a stopped lookup.
        market = control.checked_market
        if (
            market is not None
            and (not control.confirm.is_set() or control.balances_confirmed)
            and self.venue in self.held.consent
            and (not control.is_set() or self.plan is not None)
        ):
            if balance_warning(market):
                self._forget_balances(checked_rules=market.rules)
            else:
                self._set_balances(market, control.checked_at)
        self.reset(message)

    def receive(self):
        if not self.control:
            return
        if reason := self.held.stale():
            self.lock_keys(reason)
        self.control.is_set(heartbeat=True)
        try:
            while self.control:
                stage, message = self.control.events.get_nowait()
                if stage == "done":
                    self._finish_check(message)
                elif stage in ("preview", "balances") and not self.control.is_set():
                    self._delay_confirm()
                    self.setup.hide()
                    self.access.hide()
                    self.log.hide()
                    self.log_title.hide()
                    self.scroll.verticalScrollBar().setValue(0)
                    if stage == "balances":
                        self.stage.setText("Balances")
                        self.dashboard.reset("Reconcile balances   /   No orders will be sent")
                        self._message(message)
                        self.consent.setText(
                            f"Confirm only what you verified on {self.venue}. "
                            "This records balances and sends no orders."
                        )
                        self.confirm_transfer.show()
                        self.confirm_fills.setVisible(bool(self.control.external_ids))
                        self.stop.setText("Stop balance check")
                    else:
                        summary, self.plan, market, tickets, risk, terms = message
                        self.stage.setText(
                            "3 / 3   Review" if self.setup.simple.isChecked() else "Review"
                        )
                        # The most one order can be worth: its full size at the range ceiling.
                        each = terms and trade_levels.money(self.plan.clip * self.plan.upper)
                        self.whole_session.display(self.plan, each)
                        self.whole_session.show()
                        self.clock.hide()
                        self.dashboard.review(
                            self.plan,
                            market,
                            tickets,
                            risk,
                            checked_at=self.control.checked_at,
                            terms=terms,
                        )
                        book = market.display_book(self.plan.venue, time.monotonic())
                        self.checked_market.show_orders(self.plan, book, tickets, review=risk)
                        self._message(summary, title="Order review")
                        consent = f"Starting authorizes real orders on {self.plan.venue} for the whole session."
                        if terms:
                            # Fixed size and no session cap, in the terms that bound a level.
                            consent += (
                                f" Each order is worth up to {each} USDT, however few "
                                "other orders the market has. After a fill it can be placed "
                                "again, as far as today's limits allow, until the session ends."
                            )
                        if self.plan.fixed_size and not terms:
                            consent += " Fixed size ignores market depth."
                        if self.plan.unlimited and not terms:
                            consent += " Unlimited session volume."
                        left = (DAY_MS - market.server_ms % DAY_MS) // 60_000
                        if left <= self.plan.minutes:
                            # A session starts 12 s or more after this check, so the boundary counts.
                            consent += f" Midnight UTC ends it in about {max(left, 1)} min."
                        if not self.plan.manual:
                            # Quoting again after a failed request is part of what Start confirms.
                            # In an outage no cancellation gets through, so none is promised.
                            consent += (
                                f" If {self.plan.venue} gives no usable answer, FiroMM waits and"
                                " quotes again inside these limits, but only once its open orders"
                                " are verified closed. Waiting does not extend the session."
                            )
                        self.consent.setText(consent + _AWAKE_NOTE)
                        self.start.show()
                        self.stop.setText("Discard preview")
                    self.consent.show()
                    # Keyboard input after preview should scroll the review, never authorize it.
                    self.scroll.setFocus()
                elif stage == "snapshot" and self.monitoring:
                    # Only Session.run emits snapshots. A start click can still be cancelled.
                    # Save on reset or hide, keeping disk writes out of the monitoring loop.
                    # The draft adopts what the session uses, except two kinds of suggestion:
                    # limits, which the journal holds for their day, and the target with its
                    # skew, whose one-sided switch is never stored.
                    kept = ("target_firo", "skew_bp", *_LIMITS)
                    self._suggested = {k: v for k, v in self._suggested.items() if k in kept}
                    if not self.control.abort.is_set():
                        self.stage.setText("Paused" if message.phase == "Paused" else "Running")
                    self._status_update = message
                    self.dashboard.running(self.plan, message)
                    self.checked_market.show_orders(self.plan, message.book, message.verified_orders)
                elif stage == "progress":
                    when, message = message
                    if not self.control.abort.is_set():
                        self._message(message)
                    if self.monitoring:
                        self.activity.appendPlainText(f"{when} UTC   {message}")
                        self.activity.show()
        except Empty:
            pass
        except TradingError:
            self.halt()
        if self.control:
            now = time.monotonic()
            if self.monitoring:
                # Ages must keep advancing while cancellation is in flight.
                remaining = self.dashboard.tick(now)
                if not self.control.abort.is_set():
                    self.clock.setText(remaining)
            elif not self.control.abort.is_set() and (
                not self.start.isHidden() or not self.confirm_transfer.isHidden()
            ):
                remaining = f"Confirm in {max(0, ceil(self.control.deadline - now))}s"
                if self.whole_session.isHidden():
                    self.clock.setText(remaining)
                else:
                    self.whole_session.set_countdown(remaining)
        self._refresh_status()

    def invalidate(self):
        """Do not allow another preview after the profile worker fails."""
        self.invalidated = True
        self.lock_keys()
        self.reject()

    def limit_to_recovery(self):
        """The paper desk failed, but this process still holds the profile.

        Stop whatever is running, as a stop request would. Stay open while a tracked
        order needs resolving or a session has its receipt to show. reset() decides
        that once a running check or session has ended.
        """
        self.recovery_only = True
        if self.control:
            # Let the control note that this stop was not requested here, whichever
            # thread sees the failure first. The session's final message says so.
            self.control.is_set()
            self.halt()
        elif not self.order and self.session_cursor is None:
            self.invalidate()
        else:
            # The receipt or the recovery stays. There is no setup to return to.
            self.return_button.hide()
            if self._status_problem and not self.order and _RECOVERY_ONLY not in self.status.text():
                # The session ended with its own message before this page heard of the
                # failure. Say why there is no way back to setup, as reset() does in the
                # other order of events. A clean receipt gets the sentence from the status.
                self.status.setText(f"{self.status.text()}\n{_RECOVERY_ONLY}")
            self._refresh_status()

    def halt(self, *, pause_prices=True):
        self.phrase.clear()
        self.confirm.setText("")
        self.private_updates.setChecked(False)
        if pause_prices:
            self.market.pause_feed()
        if not self.control:
            # Nothing is running, so F12 or a stop request also forgets the keys.
            self.lock_keys()
        else:
            # Keep the keys while stopping, so Cancel pending and Check status need no retyping.
            self.control.abort.set()
            self.stage.setText("Stopping")
            self._clear_review()
            self.confirm.hide()
            self.stop.setEnabled(False)
            self._message(
                "Stopping. Checking outstanding orders…"
                if self.monitoring or self.order
                else "Stopping this check. No orders sent."
            )

    def keyPressEvent(self, event):
        # Esc, like any Cancel key, would stop a confirmed session through reject().
        # Stop and cancel or F12 ends it.
        if event.matches(QKeySequence.Cancel) and self.monitoring:
            return
        super().keyPressEvent(event)

    def reject(self):
        if self.control:
            self.halt()
            return
        super().reject()

    def hideEvent(self, event):
        self.market.disconnect_feed()
        self._remember()
        if self.window().isMinimized():
            # Keep an armed session and its order history visible on restore.
            # The heartbeat and deadline still apply while minimized.
            if not self.control or not self.control.confirm.is_set():
                self.halt(pause_prices=False)
            # A hidden screen never keeps keys. A running session holds its own.
            self.lock_keys()
            super().hideEvent(event)
            return
        self.halt(pause_prices=False)
        self.lock_keys()
        self.log.clear()
        self._message("")
        super().hideEvent(event)
