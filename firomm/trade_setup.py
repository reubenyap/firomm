"""Two views of one real-order draft. No credentials or exchange access."""

import re
import time
from decimal import Decimal

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .execution import DAY_MS
from .risk import accounting_precision, down, order_loss, up
from .strategy import prices
from .theme import number_font, restyle
from .trade_form import (
    FIELDS,
    LEVEL,
    LIMITS,
    FieldError,
    budget_size,
    field_names,
    limit_values,
    parse_field,
    sizing_issue,
    strategy_values,
    zero_total,
)
from .trade_levels import LEVELS, MAX_SIDE_USDT

_GOALS = {
    "Limit buy": "Buy at a specific price",
    "Limit sell": "Sell at a specific price",
    "Buyback": "Accumulate FIRO",
    "Liquidation": "Sell FIRO gradually",
    "Two-sided range": "Provide liquidity",
}
_QUOTE_OPTIONS = {
    "tolerance_bp": "10 (0 to 100)",
    "max_age": "180 (24 to 600)",
    "target_firo": "Optional",
    "skew_bp": "Needs a target",
}
_TIPS = {
    "total": "Maximum FIRO per side for the session. For automated strategies, 0 removes the session volume cap. All other limits still apply.",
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
    "skew_bp": "Moves both quotes down when you hold more FIRO than the target and up when you hold less. The full shift applies at an inventory limit. Neither quote moves inside the best price or within the fee ceiling of the midpoint. Leave blank for none.",
    "min_firo": "Lowest total FIRO balance allowed after sales and possible fees. Includes locked FIRO.",
    "max_firo": "Highest total FIRO balance allowed after purchases. Includes locked FIRO.",
    "daily_usdt": "Combined value of buys and sells at their limit prices for this exchange and UTC day. Open orders also use this budget.",
    "loss_usdt": "Stop for the UTC day if account value falls this much from its opening level. FIRO is valued at the best bid, so a price drop alone can trigger it.",
    "depth_usdt": "About how much each of your two orders is worth, in USDT. Leave it blank to use the level's share of your free USDT or of your free FIRO at the price now, whichever is worth less.",
}
_ADVANCED = {"participation", "width", *_QUOTE_OPTIONS}
_DEFAULTS = {"participation": "5", "width": "100"}
_SHORT_LABELS = {
    "minutes": "Duration (min)",
    "clip": "Max per order (FIRO)",
    "participation": "Share of best level (%)",
    "width": "Half-width (bp)",
    "max_age": "Max quote age (sec)",
    "skew_bp": "Max price skew (bp)",
}


def label(text="", style="", *, wrap=False):
    item = QLabel(text)
    item.setTextFormat(Qt.PlainText)
    item.setObjectName(style)
    item.setWordWrap(wrap)
    return item


def button(title, slot, style=""):
    widget = QPushButton(title)
    widget.setAutoDefault(False)
    widget.setObjectName(style)
    widget.clicked.connect(slot)
    return widget


def _amount(title, tip):
    field = QLineEdit()
    field.setAccessibleName(title)
    field.setAccessibleDescription(tip)
    field.setToolTip(tip)
    field.setFont(number_font(field))
    field.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    field.setMaxLength(28)
    field.setMinimumWidth(85)
    return field


def number(value):
    if value is None:
        return "—"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@accounting_precision
def estimate(value):
    return "—" if value is None else number(round(value, 12) or 0)


def signed_estimate(value):
    text = estimate(value)
    return "+" + text if text not in ("—", "0") and value > 0 else text


class StrategyCombo(QComboBox):
    """Display goals in Simple while keeping stable strategy names for drafts and plans."""

    def __init__(self, modes):
        super().__init__()
        # Qt otherwise keeps the widest Simple goal as the minimum even in Advanced.
        self.setMinimumContentsLength(15)
        for mode in modes:
            self.addItem(_GOALS[mode], mode)

    def select(self, mode):
        index = self.findData(mode)
        if index >= 0:
            self.setCurrentIndex(index)

    def show_goals(self, simple):
        with QSignalBlocker(self):
            for index in range(self.count()):
                mode = self.itemData(index)
                self.setItemText(index, _GOALS[mode] if simple else mode)


class BudgetEditor(QWidget):
    """An optional local calculator. Only an explicitly applied FIRO total enters the plan."""

    def __init__(self, setup):
        super().__init__()
        self.setup = setup
        self.mode = setup.mode.currentData()
        self.rules = self.balance = self.applied = None
        self._rules_from_balance = False
        self.expiry = QTimer(self, singleShot=True, interval=60_000)
        self.expiry.timeout.connect(lambda: self.set_balances(None))
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        self.amounts = QFormLayout()
        self.amounts.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.amounts.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.explanation = label(
            "Set both spending caps. Buys use USDT and sales use FIRO you already own. "
            "The smaller funded quantity sets the session cap for each side after fees.",
            "muted",
            wrap=True,
        )
        box.addWidget(self.explanation)
        box.addLayout(self.amounts)
        tip = "Maximum available for this session, including the fee allowance."
        self.cash = _amount("Buy budget (USDT)", tip)
        self.inventory = _amount("Sell inventory (FIRO)", tip)
        self.shortcut_values = {}
        self._seeded = set()
        for field in (self.cash, self.inventory):
            self.amounts.addRow(field.accessibleName(), field)
            field.textChanged.connect(lambda _, f=field: self._seeded.discard(f))
            field.textChanged.connect(self.edited)
        self.shortcuts = QWidget()
        self.shortcuts.setStyleSheet("QPushButton { padding: 7px 3px; }")
        row = QHBoxLayout(self.shortcuts)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        for pct in (10, 25, 50, 75, 100):
            name = "Max" if pct == 100 else f"{pct}%"
            b = button(name, lambda _, p=pct: self.share(p))
            # Allow the five short labels to share a narrow form even when
            # the native Windows style suggests wider push buttons.
            b.setMinimumWidth(50)
            b.setToolTip(f"Use {pct}% of the last checked free balance for each side.")
            row.addWidget(b, 1)
        box.addWidget(self.shortcuts)
        self.source = label(style="muted", wrap=True)
        box.addWidget(self.source)
        self.result = label(style="subhead", wrap=True)
        self.result.setFont(number_font(self.result))
        box.addWidget(self.result)
        self.apply = button("Apply size", self.apply_size)
        box.addWidget(self.apply)
        self.set_balances(None)

    def configure(self):
        # Keep sizing tied to the displayed inputs through a strategy switch.
        mode = self.mode = self.setup.mode.currentData()
        self.explanation.setVisible(mode == "Two-sided range")
        self.amounts.setRowVisible(self.cash, mode not in ("Limit sell", "Liquidation"))
        self.amounts.setRowVisible(self.inventory, mode not in ("Limit buy", "Buyback"))
        self.refresh()

    def set_balances(self, market, *, checked_at=None):
        self.expiry.stop()
        now = time.monotonic()
        checked = now if checked_at is None else checked_at
        elapsed = now - checked
        if not 0 <= elapsed < 60:
            market = None
        self.balance = None
        self.total_firo = market.total_firo if market is not None else None
        self.touch = (market.bid, market.ask) if market is not None else None
        self.depth = (market.bid_qty, market.ask_qty) if market is not None else None
        self.server_ms = market.server_ms if market is not None else None
        if market is not None:
            self.balance = market.usdt, market.firo, checked, time.time() - elapsed
            self.expiry.start(max(1, int((60 - elapsed) * 1000)))
        self.shortcuts.setVisible(self.balance is not None)
        self.source.setText(
            f"Free at last check   ·   {number(market.usdt)} USDT   ·   {number(market.firo)} FIRO"
            if self.balance
            else "After key setup, use Check balances for percentages and exchange size rules."
        )
        self.set_rules(market.rules if market is not None else None, from_balance=True)

    def set_rules(self, rules, *, from_balance=False):
        # Keep only the newest rules. Disconnecting a feed or expiring the
        # balance shortcuts can retire its own rules, never the other source's.
        if rules is not None or from_balance == self._rules_from_balance:
            self.rules = rules
            self._rules_from_balance = from_balance
            self.recheck()
        # Direct FIRO edits also need updated rules and expiring balance checks.
        self.setup.budget_changed.emit()

    def recheck(self):
        # Retire an invalid size while the book and rules are still available.
        # Expiry or locking must not turn it back into an applied quantity.
        if self.applied and self.setup.budget_pending():
            self.applied = None
            self.setup.fields["total"].setText("")
        self.refresh()

    def free_balances(self):
        if not self.balance:
            return None
        cash, firo, checked, wall = self.balance
        elapsed = time.monotonic() - checked
        if not 0 <= elapsed < 60 or abs(time.time() - wall - elapsed) > 3:
            return None
        return cash, firo

    @accounting_precision
    def share(self, percent):
        free = self.free_balances()
        if free is None:
            if self.balance:
                self.set_balances(None)
            return
        cash, firo = free
        self._seeded.clear()
        for field, available in ((self.cash, cash), (self.inventory, firo)):
            if not field.isHidden():
                value = down(available * percent / 100, Decimal("1e-12"))
                field.setText(number(value) if value < 10**12 else "")
                self.shortcut_values[field] = field.text()

    @accounting_precision
    def seed_range(self, cap=None, *, refresh=False):
        """Only an explicit refresh can replace untouched automatic estimates."""
        free = self.free_balances()
        if free is None:
            return
        if refresh:
            # Retire the old estimate even if the new balance or price is unusable.
            for field in tuple(self._seeded):
                field.setText("")
        fields = self.setup.values()
        try:
            if fields["total"]:
                entered = parse_field("total", fields["total"], self.mode)
                if entered:
                    cap = min(entered, cap) if cap is not None else entered
            upper = parse_field("upper", fields["upper"], self.mode)
            fee = 1 + parse_field("fee_pct", fields["fee_pct"], self.mode) / 100
        except FieldError:
            return
        step = Decimal("1e-12")
        for field, available, price in ((self.cash, free[0], upper), (self.inventory, free[1], 1)):
            if not field.text().strip():
                value = down(available / 20, step)
                if cap is not None:
                    value = min(value, up(cap * price * fee, step))
                if 0 < value < 10**12:
                    field.setText(number(value))
                    self.shortcut_values[field] = field.text()
                    self._seeded.add(field)

    def clear_amounts(self, *, balance_only=False):
        for field in (self.cash, self.inventory):
            if not balance_only or field in self.shortcut_values:
                # Even a manually edited field can retain Max in its undo stack.
                keep = balance_only and field.text() != self.shortcut_values[field]
                field.setText(field.text() if keep else "")
        self.shortcut_values.clear()

    @accounting_precision
    def bid_quote(self):
        """Reprice the draft spread against the most recent checked book."""
        if (
            self.mode != "Two-sided range"
            # The mode selector changes before the old budget is cleared.
            or self.mode != self.setup.mode.currentData()
            or not self.rules
            or not self.touch
            or self.free_balances() is None
        ):
            return None
        data = self.setup.values()
        try:
            width = parse_field("width", data["width"], self.mode)
            skew = parse_field("skew_bp", data["skew_bp"], self.mode)
            if skew and parse_field("target_firo", data["target_firo"], self.mode) != self.total_firo:
                return None  # Preview accounts for an inventory-dependent price.
        except FieldError:
            return None
        bid, ask = self.touch
        quote, *_ = prices((bid + ask) / 2, 0, 0, width, self.rules.tick)
        return min(bid, quote)

    def quote(self):
        sizing = budget_size(
            self.mode,
            self.setup.values(),
            self.cash.text(),
            self.inventory.text(),
            self.rules,
            bid_quote=self.bid_quote(),
        )
        # Losing a snapshot must never suggest a larger size than the operator applied.
        if not self.rules and self.applied and self.applied[0] <= sizing[0]:
            return self.applied
        return sizing

    def matches(self, sizing):
        return self.applied == sizing and self.setup.fields["total"].text() == number(sizing[0])

    def edited(self):
        # A new ceiling must not leave a quantity derived from the old one in saved drafts.
        if self.applied and self.setup.by_budget.isChecked() and self.matches(self.applied):
            self.setup.fields["total"].setText("")
        self.applied = None
        self.refresh()
        self.setup.clear_error()
        self.setup.draft_edited.emit()

    def _display(self, message, style):
        if self.result.objectName() != style:
            self.result.setObjectName(style)
            self.result.setMargin(6 if style == "warning" else 0)
            restyle(self.result)
        self.result.setText(message)

    def refresh(self):
        if not self.setup.by_budget.isChecked():
            return
        try:
            sizing = self.quote()
        except FieldError as exc:
            self._display(str(exc), "warning")
            self.apply.setText("Apply size")
            self.apply.setEnabled(False)
            return
        self._display(self.summary(sizing), "subhead")
        applied = self.matches(sizing)
        self.apply.setText("Size applied" if applied else "Apply size")
        self.apply.setEnabled(not applied)

    @accounting_precision
    def summary(self, sizing):
        qty, cost, inventory = sizing
        prefix = "Estimate " if self.rules is None else ""
        heading = f"{prefix}{number(qty)} FIRO"
        if cost is not None:
            key = "upper" if inventory is not None else "limit"
            price = Decimal(self.setup.fields[key].text())
        if cost is not None and inventory is not None:
            cash, stock = Decimal(self.cash.text()), Decimal(self.inventory.text())
            limit = "USDT" if cash < stock * price else "FIRO" if cash > stock * price else "both"
            heading = f"Session cap · {heading} per side  ·  Limited by {limit}"
        lines = [heading]

        def allowance(unit, used, base, field):
            step = Decimal("1e-12")
            reserve = up(used - base, step)
            unused = down(Decimal(field.text()) - used, step)
            lines.append(
                f"{number(up(used, step))} {unit} incl. {number(reserve)} fee reserve"
                f"  ·  {number(unused)} unused"
            )

        if cost is not None:
            allowance("USDT", cost, qty * price, self.cash)
        if inventory is not None:
            allowance("FIRO", inventory, qty, self.inventory)
        return "\n".join(lines)

    def apply_size(self):
        try:
            self.applied = self.quote()
        except FieldError as exc:
            self.setup.show_error(exc)
            return
        self._seeded.clear()
        self.setup.fields["total"].setText(number(self.applied[0]))
        self.refresh()
        self.setup.clear_error()
        self.setup.draft_edited.emit()


class TradeSetup(QFrame):
    step_changed = Signal()
    budget_changed = Signal()
    draft_edited = Signal()

    def __init__(self, modes):
        super().__init__()
        self.setObjectName("setup")
        self.limits_page = False
        self.invalid = None
        # The UTC day of the journal's limits while the form still shows them untyped.
        self.limits_day = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        row = QHBoxLayout()
        self.heading = label(style="value", wrap=True)
        row.addWidget(self.heading, 1)
        self.views = QButtonGroup(self)
        self.simple = button("Simple", lambda: self.show_step(False))
        self.advanced = button("Advanced", lambda: self.show_step(False))
        for b in (self.simple, self.advanced):
            self.views.addButton(b)
            b.setCheckable(True)
            row.addWidget(b)
        self.simple.setChecked(True)
        layout.addLayout(row)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll, 1)
        self.form = QWidget()
        self.scroll.setWidget(self.form)
        form = QVBoxLayout(self.form)
        form.setContentsMargins(0, 0, 6, 0)
        form.setSpacing(10)
        form.setSizeConstraint(QVBoxLayout.SetMinimumSize)
        self.mode = StrategyCombo(modes)
        self.mode.setToolTip(
            "Place one limit order, buy or sell gradually, or quote both sides of the market."
        )
        choice = QHBoxLayout()
        self.mode_label = label("Goal", "muted")
        self.mode_label.setBuddy(self.mode)
        choice.addWidget(self.mode_label)
        choice.addWidget(self.mode, 1)
        form.addLayout(choice)
        self.level = QComboBox()
        self.level.setAccessibleName("Risk level")
        self.level.addItems(("Custom", *LEVELS))
        self.level.setToolTip(
            "Custom leaves every setting to you. A level sets the distance from the market price, "
            "the price range, the duration and the day's limits from one amount."
        )
        choice = QHBoxLayout()
        self.level_label = label("Risk level", "muted")
        self.level_label.setBuddy(self.level)
        choice.addWidget(self.level_label)
        choice.addWidget(self.level, 1)
        form.addLayout(choice)
        self.hint = label(style="muted", wrap=True)
        form.addWidget(self.hint)
        self.fields = {}
        self.labels = {}
        self.sizing_heading = label("Order sizing", "subhead")
        form.addWidget(self.sizing_heading)
        self.by_budget = QCheckBox("Size from budget")
        self.by_budget.setToolTip(
            "Convert spending and inventory caps to FIRO at the price and fee ceilings. "
            "Clear this option to edit the FIRO total directly."
        )
        self.budget = BudgetEditor(self)
        self.by_budget.toggled.connect(self._toggle_budget)
        self.mode.currentIndexChanged.connect(self.clear_budget)
        self.venue = None
        self.fixed_size = QCheckBox("Fixed size (ignore depth share)")
        self.fixed_size.setToolTip(
            "Use Max per order even on thin books. Remaining size and inventory targeting "
            "can reduce each order. Choose Check balances for a suggested size."
        )
        form.addWidget(self.fixed_size)
        self.limit_box = QWidget()
        limits = QVBoxLayout(self.limit_box)
        limits.setContentsMargins(0, 0, 0, 0)
        limits.setSpacing(10)
        limits.addWidget(label("Inventory & daily limits", "subhead", wrap=True))
        self.level_limits = label(
            "Your risk level sets these four limits, or keeps the ones that today's first order "
            "saved. Choose Custom to enter your own.",
            "muted",
            wrap=True,
        )
        limits.addWidget(self.level_limits)
        limits.addWidget(
            label(
                "Include locked FIRO. Buys and sells both count toward the daily order value. "
                "After the first eligible order you can only tighten these limits until midnight UTC.",
                "muted",
                wrap=True,
            )
        )
        for name, title in (FIELDS | LIMITS | LEVEL).items():
            field = self.fields[name] = _amount(title, _TIPS[name])
            field.installEventFilter(self)
            if name in _DEFAULTS:
                field.setPlaceholderText("Default " + _DEFAULTS[name])
            if name in _QUOTE_OPTIONS:
                field.setPlaceholderText(_QUOTE_OPTIONS[name])
            field.textChanged.connect(self.clear_error)
            field.editingFinished.connect(lambda key=name: self.validate_edit(key))
            if name in ("fee_pct", "limit", "lower", "upper"):
                field.textChanged.connect(self.budget.edited)
            else:
                if name in ("width", "skew_bp", "target_firo"):
                    field.textChanged.connect(self.budget.recheck)
                field.textChanged.connect(self.draft_edited)
        self.fields["total"].textChanged.connect(self.budget.refresh)
        self.fields["total"].editingFinished.connect(self._finish_total)
        self.spread = _amount(
            "Target spread (%)",
            "Total width before price rounding and book adjustments. 2% means 1% on each side.",
        )
        self.spread.installEventFilter(self)
        self.spread.setPlaceholderText("Default 2")
        self._editing_spread = False
        self.spread.textChanged.connect(self._set_width)
        self.fields["width"].textChanged.connect(self._set_spread)
        self._row(form, "depth_usdt")
        self._row(form, "clip")
        self._row(form, "participation")
        self.fixed_size.toggled.connect(self._fixed_changed)
        self.session_heading = label("Session allowance", "subhead")
        form.addWidget(self.session_heading)
        self.unlimited = QCheckBox("Unlimited session volume")
        self.unlimited.setToolTip(
            "Remove only the cumulative FIRO cap. Order size, funds, duration, inventory "
            "and daily limits still apply. Turning this off requires a new finite cap."
        )
        self.unlimited.toggled.connect(self._toggle_unlimited)
        for option in (self.unlimited, self.by_budget):
            option.installEventFilter(self)
        form.addWidget(self.unlimited)
        self._row(form, "total")
        form.addWidget(self.by_budget)
        form.addWidget(self.budget)
        self.size_summary = label(style="muted", wrap=True)
        self.size_summary.setAccessibleName("Sizing summary")
        form.addWidget(self.size_summary)
        self.price_heading = label("Pricing and duration", "subhead")
        form.addWidget(self.price_heading)
        self._row(form, "lower", "upper")
        self.range_note = label(
            "Floor and ceiling bound both quotes. Target spread sets the gap between them. "
            "At 2%, each quote starts 1% from the midpoint before rounding and market adjustments.",
            "muted",
            wrap=True,
        )
        form.addWidget(self.range_note)
        # Limit, spread and half-width are mutually exclusive views of the price settings.
        self._row(form, "limit", "spread", "width", "fee_pct")
        self.presets = QComboBox()
        self.presets.setAccessibleName("Duration presets")
        self.presets.addItem("Presets")
        for text, minutes in (("15 min", 15), ("1 h", 60), ("4 h", 240), ("12 h", 720), ("24 h", 1440)):
            self.presets.addItem(text, minutes)
        self.presets.activated.connect(self._preset)
        self._row(form, "minutes")
        self.refresh_heading = label("Quote refresh", "subhead")
        form.addWidget(self.refresh_heading)
        self._row(form, "tolerance_bp", "max_age")
        self.inventory_heading = label("Inventory target", "subhead")
        form.addWidget(self.inventory_heading)
        self._row(form, "target_firo", "skew_bp")
        self._row(limits, "min_firo", "max_firo")
        self._row(limits, "daily_usdt", "loss_usdt")
        limits.addWidget(
            label(
                "The loss stop uses account value at the best bid. Losses can exceed the stop.",
                "muted",
                wrap=True,
            )
        )
        # Checkboxes do not wrap, and their native width can change after styling.
        self.notify_end = QCheckBox("Alert me when\na session ends")
        self.notify_end.setToolTip(
            "Remember this desktop preference. Alerts for errors and unresolved orders stay on."
        )
        limits.addWidget(self.notify_end)
        self.private_updates = QCheckBox("Stream private orders\nand trades\nREST checks continue.")
        self.private_updates.setToolTip(
            "Enable private updates for this session only. Tests, previews and recovery use REST."
        )
        self.one_sided = QCheckBox("Quote one side alone\nat an inventory limit")
        self.one_sided.setToolTip(
            "Needs a target. When inventory sizing leaves even a full-size buy or sell too small, "
            "buy below target or sell above it. A fill can take holdings past the target. "
            "Unchecked, the bot waits until both orders fit."
        )
        form.addWidget(self.one_sided)
        form.addWidget(self.limit_box)
        form.addWidget(self.private_updates)
        form.addStretch()
        self.private_updates.toggled.connect(self.draft_edited)
        self.one_sided.toggled.connect(self.draft_edited)
        self.help = label(style="muted", wrap=True)
        self.help.hide()
        layout.addWidget(self.help)
        self.sizing_note = label(style="warning", wrap=True)
        self.sizing_note.hide()
        layout.addWidget(self.sizing_note)
        self.draft_edited.connect(self._show_sizing_note)
        self.budget_changed.connect(self._show_sizing_note)
        self.step_changed.connect(self._show_sizing_note)
        self.draft_edited.connect(self._sync_sizing)
        self.budget_changed.connect(self._sync_sizing)
        self.step_changed.connect(self._sync_sizing)
        self.feedback = label(style="warning", wrap=True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.forward = button("Next   ·   Set limits", self.next_step, "primary")
        self.back = button("Back to strategy", lambda: self.show_step(False))
        self.actions = QHBoxLayout()
        self.actions.addWidget(self.back)
        self.actions.addWidget(self.forward)
        layout.addLayout(self.actions)

    def _row(self, layout, *names):
        """Pair related inputs, letting a lone visible field use the row's full width."""
        row = QHBoxLayout()
        row.setSpacing(12)
        layout.addLayout(row)
        for name in names:
            field = self.spread if name == "spread" else self.fields[name]
            title = _SHORT_LABELS.get(name, field.accessibleName())
            caption = self.labels[name] = label(title, "muted", wrap=True)
            caption.setBuddy(field)
            caption.setToolTip(field.toolTip())
            caption.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
            col = QVBoxLayout()
            col.setSpacing(4)
            col.addWidget(caption)
            col.addWidget(field)
            row.addLayout(col)
            if name == "minutes":
                row.addWidget(self.presets, 0, Qt.AlignBottom)

    def _show_field(self, name, visible):
        self.labels[name].setVisible(visible)
        field = self.spread if name == "spread" else self.fields[name]
        field.setVisible(visible)
        if name == "minutes":
            self.presets.setVisible(visible)

    def _preset(self, index):
        if index:
            self.fields["minutes"].setText(str(self.presets.itemData(index)))
            self.presets.setCurrentIndex(0)

    def _set_width(self, text):
        text = text.strip()
        width = (
            number(Decimal(text) * 50) if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,14})?", text) else text
        )
        self._editing_spread = True
        try:
            self.fields["width"].setText(width)
        finally:
            self._editing_spread = False

    def _set_spread(self, text):
        # Keep a single canonical half-width in basis points for drafts and previews.
        if self._editing_spread:
            return
        with QSignalBlocker(self.spread):
            if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", text.strip()):
                self.spread.setText(number(Decimal(text) / 50))
            else:
                self.spread.setText(text)

    def _toggle_budget(self, active, *, keep_manual=False):
        total = self.fields["total"]
        # A budget always represents a finite allocation. Never revive an
        # earlier unlimited cap if a pending budget is later turned off.
        if active and zero_total(total.text()):
            total.setText("")
        total.setReadOnly(active)
        self._show_field("total", not active and not self.limits_page)
        self.budget.setVisible(active and not self.limits_page)
        if not active:
            self.budget.clear_amounts(balance_only=keep_manual)
            self.budget.result.clear()
        self.budget.configure()
        if active and self.mode.currentData() == "Two-sided range":
            self.budget.seed_range()
        self.budget.edited()

    def _toggle_unlimited(self, active):
        total = self.fields["total"]
        if active:
            # This is an explicit choice, never a side effect of a budget error.
            self.by_budget.setChecked(False)
            total.setText("0")
        elif zero_total(total.text()):
            total.setText("")
        self.clear_error()
        self.draft_edited.emit()

    def _finish_total(self):
        # The checkbox gets focus on press, but changes state on release.
        self.fields["total"].setModified(False)
        if QApplication.mouseButtons() & Qt.LeftButton and QApplication.focusWidget() in (
            self.unlimited,
            self.by_budget,
        ):
            return
        self._sync_sizing()

    def _sync_sizing(self):
        """Reflect canonical values without storing another sizing policy."""
        mode = self.mode.currentData()
        simple = self.simple.isChecked()
        automated = not mode.startswith("Limit")
        paired = mode == "Two-sided range"
        total = self.fields["total"]
        # A zero can be the first digit of 0.5 or the middle of editing 20 to 10.
        # Hiding the editor now would send the next keystroke to another control.
        editing = total.hasFocus() and total.isModified()
        unlimited = (
            automated and not self.by_budget.isChecked() and not editing and zero_total(total.text())
        )
        with QSignalBlocker(self.unlimited):
            self.unlimited.setChecked(unlimited)
        self.unlimited.setVisible(simple and automated and not self.limits_page)
        self._show_field(
            "total",
            not self.limits_page and not self.by_budget.isChecked() and not (simple and unlimited),
        )
        if simple and paired:
            self._show_field("participation", not self.limits_page and not self.fixed_size.isChecked())
        self.size_summary.setText(self.sizing_summary())
        self.size_summary.setVisible(simple and not self.limits_page)
        if self.risk_level():
            # A level sets all of these itself. Its amount is the only entry left on the page.
            for widget in (
                self.sizing_heading,
                self.fixed_size,
                self.session_heading,
                self.unlimited,
                self.by_budget,
                self.budget,
                self.size_summary,
                self.range_note,
                self.forward,
            ):
                widget.hide()
            for name in (*FIELDS, "spread"):
                self._show_field(name, False)

    def risk_level(self):
        """The chosen level while Simple offers it for Provide liquidity. Otherwise none."""
        on = self.simple.isChecked() and self.mode.currentData() == "Two-sided range"
        return self.level.currentText() if on and self.level.currentIndex() else ""

    def sizing_summary(self):
        """Describe current amounts; preview remains the authority for valid orders."""
        mode = self.mode.currentData()
        paired = mode == "Two-sided range"
        data = self.values()
        if self.by_budget.isChecked() and self.budget_pending():
            return "Apply the budget calculation to set a finite FIRO cap."
        try:
            total = parse_field("total", data["total"], mode)
        except FieldError:
            total = None
        if mode.startswith("Limit"):
            side = "Buy" if mode == "Limit buy" else "Sell"
            return (
                f"{side} up to {number(total)} FIRO in one order."
                if total is not None
                else "Enter the FIRO amount for this order, or calculate it from a budget."
            )
        try:
            clip = parse_field("clip", data["clip"], mode)
        except FieldError:
            clip = None
        parts = [f"Up to {number(clip)} FIRO per order" if clip else "Set Max per order"]
        if total == 0:
            parts.append("unlimited session volume")
        elif total is None:
            parts.append("set a session cap or choose Unlimited")
        else:
            unit = "per side" if paired else "for the session"
            parts.append(f"up to {number(total)} FIRO {unit}")
        if paired and self.fixed_size.isChecked():
            parts.append("depth share ignored")
        else:
            try:
                share = parse_field("participation", data["participation"], mode)
                parts.append(f"at most {number(share)}% of the best level")
            except FieldError:
                parts.append("check the depth share")
        if self.by_budget.isChecked():
            parts.append("cap calculated from budgets")
        if total == 0:
            parts.append("duration, inventory and daily limits still apply")
        return "; ".join(parts) + "."

    def _fixed_changed(self, checked):
        self.fields["participation"].setEnabled(not checked)
        self.labels["participation"].setEnabled(not checked)
        self.clear_error()
        self.draft_edited.emit()

    def set_balances(self, market, *, checked_at=None):
        self.budget.set_balances(market, checked_at=checked_at)

    def forget_balances(self, *, checked_rules=None):
        """Discard untouched percentage inputs without losing an explicitly applied size."""
        self.set_balances(None)
        if checked_rules is not None:
            # A partial account response can still invalidate the applied size.
            # Check before converting a shortcut to a fixed, remembered quantity.
            self.checked_rules(checked_rules)
        shortcuts = self.budget.shortcut_values
        if shortcuts:
            if any(f.text() == value for f, value in shortcuts.items()) and not self.budget_pending():
                # Return to a fixed total. A typed cap on the other side stays
                # available if the operator reopens this strategy's calculator.
                with QSignalBlocker(self.by_budget):
                    self.by_budget.setChecked(False)
                self._toggle_budget(False, keep_manual=True)
            else:
                self.budget.clear_amounts(balance_only=True)

    def set_rules(self, rules):
        self.budget.set_rules(rules)

    def checked_rules(self, rules):
        # A rejected preview can still supply newer increments. Never extend
        # the lifetime of balance shortcuts from an earlier account check.
        if not self.budget.expiry.isActive():
            self.budget.expiry.start(60_000)
        self.budget.set_rules(rules, from_balance=True)

    def clear_budget(self):
        # The checked book belongs to the venue and expires with the balances.
        if not self.by_budget.isChecked():
            self.budget.clear_amounts()
            return
        if self.budget_pending():
            self.fields["total"].setText("")
        self.by_budget.setChecked(False)

    def budget_pending(self):
        try:
            self.check_budget()
        except FieldError:
            return True
        return False

    def check_budget(self):
        if self.by_budget.isChecked() and not self.budget.matches(self.budget.quote()):
            raise FieldError(
                "budget", "Choose Apply size before continuing, or turn off budget sizing."
            )

    def _reduced_side(self):
        """Inventory sizing may reduce or omit this side on an uncapped range."""
        held = self.budget.total_firo
        if held is not None:
            try:
                target = parse_field(
                    "target_firo", self.fields["target_firo"].text(), "Two-sided range"
                )
            except FieldError:
                return None
            if target is not None and target != held:
                return "buy" if held > target else "sell"
        return None

    def sizing_issue(self):
        """Advisory only. Preview rechecks actual balances, prices and trading rules."""
        if self.risk_level():
            return None  # A level sizes its orders inside its own check.
        mode = self.mode.currentData()
        active = self.by_budget.isChecked()
        values = {}
        for name in field_names(mode):
            if name in ("total", "limit", "lower", "upper", "fee_pct", "clip"):
                try:
                    values[name] = parse_field(name, self.fields[name].text(), mode)
                except FieldError:
                    continue
        if active:
            try:
                values["total"] = self.budget.quote()[0]
            except FieldError:
                # The calculator already identifies the missing or invalid input.
                return None
        free = self.budget.free_balances()
        if free is not None and values.get("total") == 0 and self.budget.touch:
            if not self.fixed_size.isChecked():
                try:
                    values["participation"] = parse_field(
                        "participation", self.values()["participation"], mode
                    )
                    values["depth"] = self.budget.depth
                except FieldError:
                    pass  # The strategy step identifies an incomplete share.
            if mode == "Buyback" and "limit" in values:
                values["bid_quote"] = min(values["limit"], self.budget.touch[0])
        if mode == "Two-sided range" and free is not None:
            values["bid_quote"] = self.budget.bid_quote()
            if values.get("total") == 0:
                values["reduced"] = self._reduced_side()
        if self.fixed_size.isChecked() and not self.fields["clip"].text().strip():
            action = "Check balances" if self.simple.isChecked() else "Suggest from balances"
            return FieldError("clip", f"Enter Max per order or choose {action} for a fixed size.")
        return sizing_issue(mode, values, self.budget.rules, free, budget=active)

    @accounting_precision
    def limits_issue(self):
        """Explain retained limits without ever widening them on a balance check."""
        held = self.budget.total_firo
        if not isinstance(held, Decimal) or not held.is_finite() or self.budget.free_balances() is None:
            return None
        mode = self.mode.currentData()
        review = (
            "Review Limits. Suggest from balances replaces only limits you did not type. "
            "Clear a limit to have it suggested again. Limits saved today can only be tightened."
        )
        if self.limits_day is not None and self.budget.server_ms:
            # The exchange clock of the last check decides which UTC day it is.
            today = self.budget.server_ms // DAY_MS
            if self.limits_day == today:
                local = time.strftime("%H:%M", time.localtime((today + 1) * DAY_MS // 1000))
                review = (
                    "These limits were set with today's first order. "
                    f"You can only tighten them until midnight UTC ({local} here)."
                )
            else:
                review = (
                    "These limits are left from an earlier day. "
                    "Suggest from balances replaces the ones you did not type."
                )
        try:
            low = parse_field("min_firo", self.fields["min_firo"].text(), mode)
            high = parse_field("max_firo", self.fields["max_firo"].text(), mode)
            if not low <= held <= high:
                return FieldError(
                    "min_firo" if held < low else "max_firo",
                    f"Total holdings of {number(held)} FIRO are outside your inventory limits. {review}",
                )
            if self.budget_pending():
                return None
            total = parse_field("total", self.fields["total"].text(), mode)
            fee = parse_field("fee_pct", self.fields["fee_pct"].text(), mode)
            if mode in ("Buyback", "Liquidation"):
                warning = limit_values(mode, self.values()).paced_warning(
                    mode,
                    total,
                    parse_field("limit", self.fields["limit"].text(), mode),
                    fee=fee / 100,
                    held=held,
                    touch=self.budget.touch,
                    step=self.budget.rules.step if self.budget.rules else Decimal("1e-12"),
                )
                return FieldError(*warning) if warning else None
            if mode in ("Limit buy", "Limit sell"):
                if mode == "Limit buy" and held + total > high:
                    return FieldError("max_firo", f"A full buy would exceed maximum FIRO. {review}")
                if mode == "Limit sell" and held - total * (1 + fee / 100) < low:
                    return FieldError("min_firo", f"A full sale could breach minimum FIRO. {review}")
                price = parse_field("limit", self.fields["limit"].text(), mode)
                daily = parse_field("daily_usdt", self.fields["daily_usdt"].text(), mode)
                if total * price > daily:
                    return FieldError(
                        "daily_usdt",
                        f"Order value of {number(total * price)} USDT exceeds the daily limit. {review}",
                    )
                if self.budget.touch:
                    loss = parse_field("loss_usdt", self.fields["loss_usdt"].text(), mode)
                    bid = self.budget.touch[0]
                    if order_loss(mode == "Limit buy", price, total, bid, fee / 100) >= loss:
                        return FieldError(
                            "loss_usdt",
                            "At the last bid, this order alone could reach the daily loss stop. "
                            "Review its price and size before previewing.",
                        )
                return None
            cap = total or parse_field("clip", self.fields["clip"].text(), mode)
            reduced = self._reduced_side() if total == 0 else None
            above = reduced != "buy" and held + cap > high
            below = reduced != "sell" and held - cap * (1 + fee / 100) < low
            if below or above:
                basis = "session cap" if total else "order maximum"
                return FieldError(
                    "max_firo" if above else "min_firo",
                    f"Inventory limits may stop fills before the {number(cap)} FIRO {basis}. {review}",
                )
            clip = parse_field("clip", self.fields["clip"].text(), mode)
            upper = parse_field("upper", self.fields["upper"].text(), mode)
            daily = parse_field("daily_usdt", self.fields["daily_usdt"].text(), mode)
            pair = 2 * min(cap, clip) * upper
            if pair > daily:
                return FieldError(
                    "daily_usdt",
                    f"Two full orders at the range ceiling could use up to {number(pair)} USDT. "
                    f"Daily order value is {number(daily)} USDT. Review Max per order and Limits.",
                )
        except FieldError:
            pass  # The step checks identify missing or invalid entries.
        return None

    def advice(self, step):
        return self.limits_issue() if step == "Limits" else self.sizing_issue()

    def _show_sizing_note(self):
        issue = None if self.invalid else self.advice("Limits" if self.limits_page else "Strategy")
        if not self.invalid and not issue and self.advanced.isChecked():
            issue = self.limits_issue()
        self.sizing_note.setText(str(issue) if issue else "")
        self.sizing_note.setVisible(issue is not None)
        if issue:
            self.help.hide()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonRelease and obj in (self.unlimited, self.by_budget):
            # Also finish a zero edit when the press ended outside the checkbox.
            QTimer.singleShot(0, self, self._sync_sizing)
        if event.type() == QEvent.FocusIn and self.invalid is None and self.sizing_note.isHidden():
            self.help.setText(obj.toolTip())
            self.help.show()
        elif event.type() == QEvent.FocusOut:
            self.help.hide()
        return super().eventFilter(obj, event)

    def next_step(self):
        try:
            self.check_budget()
            strategy_values(self.mode.currentData(), self.values())
        except FieldError as exc:
            self.show_error(exc)
            return
        self.show_step(True)
        self.fields["min_firo"].setFocus()

    def show_step(self, limits, *, venue=None):
        if venue is not None and self.venue != venue:
            self.venue = venue
            self.clear_budget()
            self.set_balances(None)
            self.set_rules(None)
        self.clear_error()
        simple = self.simple.isChecked()
        level = self.risk_level()
        if level:
            self.clear_budget()  # A level sizes its own orders.
        self.limits_page = simple and limits
        self.heading.setText("Limits" if self.limits_page else "Strategy" if simple else "Settings")
        title = "Goal" if simple else "Strategy"
        self.mode.show_goals(simple)
        self.mode.setAccessibleName(title)
        self.mode_label.setText(title)
        mode = self.mode.currentData()
        relevant = field_names(mode)
        for widget in (self.mode_label, self.mode, self.hint):
            widget.setVisible(not self.limits_page)
        self.sizing_heading.setText("Quote size" if simple else "Order sizing")
        self.sizing_heading.setVisible(
            not self.limits_page and (not simple or not mode.startswith("Limit"))
        )
        self.session_heading.setText(
            "Order amount" if mode.startswith("Limit") else "Session allowance"
        )
        self.session_heading.setVisible(simple and not self.limits_page)
        self.price_heading.setVisible(not simple)
        for name in FIELDS:
            visible = (
                name in relevant
                and not self.limits_page
                and (not simple or name not in _ADVANCED)
                and (name != "total" or not self.by_budget.isChecked())
            )
            self._show_field(name, visible)
        paired = mode == "Two-sided range"
        offered = simple and paired and self.venue in MAX_SIDE_USDT and not self.limits_page
        for widget in (self.level_label, self.level):
            widget.setVisible(offered)
        self._show_field("depth_usdt", offered and bool(level))
        if offered and level:
            self.labels["depth_usdt"].setText(
                f"Keep on each side (USDT, up to {MAX_SIDE_USDT[self.venue]})"
            )
            self.fields["depth_usdt"].setPlaceholderText(
                f"{LEVELS[level].share_pct}% of your smaller balance"
            )
        self.level_limits.setVisible(bool(level))
        for name in LIMITS:
            self.fields[name].setReadOnly(bool(level))
        self.fixed_size.setVisible(paired and not self.limits_page)
        self.refresh_heading.setVisible(not simple and paired)
        self.inventory_heading.setVisible(not simple and paired)
        self._show_field("spread", paired and simple and not self.limits_page)
        self.range_note.setVisible(paired and simple and not self.limits_page)
        self.by_budget.setVisible(not self.limits_page and (simple or self.by_budget.isChecked()))
        self.budget.setVisible(not self.limits_page and self.by_budget.isChecked())
        self.budget.configure()
        title = "Total FIRO per side" if paired else FIELDS["total"]
        if paired and simple:
            title = "Session cap per side (FIRO)"
        self.labels["total"].setText(title)
        self.fields["total"].setAccessibleName(title)
        self.fields["total"].setPlaceholderText(
            "" if mode.startswith("Limit") else "0 = no session cap"
        )
        price = (
            "Buy ceiling (USDT)"
            if mode == "Buyback"
            else "Sell floor (USDT)"
            if mode == "Liquidation"
            else FIELDS["limit"]
        )
        self.labels["limit"].setText(price)
        self.fields["limit"].setAccessibleName(price)
        self.limit_box.setVisible(self.limits_page or not simple)
        self.private_updates.setVisible(not simple and self.venue == "MEXC")
        self.one_sided.setVisible(not simple and paired)
        if not paired:
            self.one_sided.setChecked(False)
        self.back.setVisible(self.limits_page)
        self.forward.setVisible(simple and not self.limits_page)
        self.scroll.verticalScrollBar().setValue(0)
        self.step_changed.emit()

    def values(self):
        values = {name: f.text().strip() for name, f in self.fields.items()}
        for name, default in _DEFAULTS.items():
            values[name] = values[name] or default
        if self.fixed_size.isChecked():
            try:
                parse_field("participation", values["participation"], self.mode.currentData())
            except FieldError:
                values["participation"] = _DEFAULTS["participation"]
        return values

    def validate_edit(self, name):
        if not self.isEnabled() or self.fields[name].isHidden() or not self.fields[name].text():
            return
        try:
            parse_field(name, self.fields[name].text(), self.mode.currentData())
        except FieldError as exc:
            self.show_error(exc, focus=False)

    def clear_error(self):
        if self.invalid is not None:
            self.invalid.setProperty("invalid", False)
            restyle(self.invalid)
            self.invalid = None
            self.feedback.hide()

    def _field(self, name):
        if name in ("budget", "cash", "inventory") or name == "total" and self.by_budget.isChecked():
            return (
                self.budget.inventory
                if name == "inventory" or self.budget.cash.isHidden()
                else self.budget.cash
            )
        if name == "width" and self.simple.isChecked():
            return self.spread
        return self.fields[name]

    def focus_field(self, name):
        if (
            name in _ADVANCED
            and name != "width"
            and not (name == "participation" and self.mode.currentData() == "Two-sided range")
        ):
            self.advanced.setChecked(True)
        self.show_step(name in LIMITS)
        field = self._field(name)
        field.setFocus()
        field.selectAll()
        self.scroll.ensureWidgetVisible(field)

    def show_error(self, error, *, focus=True):
        name = error.field
        self.clear_error()
        if focus:
            self.focus_field(name)
        field = self.invalid = self._field(name)
        self.help.hide()
        self.sizing_note.hide()
        field.setProperty("invalid", True)
        restyle(field)
        self.feedback.setText(
            "Set a target spread below 200% and above twice the maximum fee."
            if field is self.spread
            else str(error)
        )
        self.feedback.show()
        if focus:
            QTimer.singleShot(0, self, self.reveal_error)

    def reveal_error(self):
        if self.invalid is not None:
            self.scroll.ensureWidgetVisible(self.invalid)

    def rules_text(self):
        mode = self.mode.currentData()
        if mode == "Limit buy":
            return "Maximum spend is the total FIRO at your limit price plus the fee reserve."
        if mode == "Limit sell":
            return "Sale value assumes the full amount fills at your limit price, before fees."
        if level := self.risk_level():
            return f"{level} risk level. Preview shows its limits for today and what you risk."
        data = self.values()
        for name in field_names(mode):
            if name in _ADVANCED:
                try:
                    parse_field(name, data[name], mode)
                except FieldError as exc:
                    return f"Check Advanced settings. {exc}"
        parts = [
            "Fixed size · no depth limit"
            if self.fixed_size.isChecked()
            else f"Up to {data['participation']}% of the best level"
        ]
        if zero_total(data["total"]):
            parts.append("No session volume cap. Daily limits still apply.")
            if mode != "Two-sided range":
                parts.append("Up to Max per order each cycle")
        if mode == "Two-sided range":
            distance = Decimal(data["width"]) / 100
            parts.append(f"{distance:f}% from midpoint")
            parts.extend(
                [
                    f"Reprice beyond {data['tolerance_bp'] or '10'} bp or after {data['max_age'] or '180'}s",
                    f"Target {data['target_firo']} FIRO"
                    if data["target_firo"]
                    else "No inventory target",
                ]
            )
            if Decimal(data["skew_bp"] or 0):
                parts.append(f"Price skew up to {data['skew_bp']} bp")
            if self.one_sided.isChecked():
                parts.append("One side alone at an inventory limit")
        return "   ·   ".join(parts)
