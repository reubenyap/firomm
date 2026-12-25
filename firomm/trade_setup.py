"""Two views of one real-order draft. No credentials or exchange access."""

from decimal import Decimal

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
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

from .trade_form import FIELDS, LIMITS, FieldError, field_names, parse_field, strategy_values

_QUOTE_OPTIONS = {
    "tolerance_bp": "10 (0 to 100)",
    "max_age": "180 (24 to 600)",
    "target_firo": "Optional",
    "skew_bp": "Optional (needs a target)",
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
    "skew_bp": "Moves both quotes down when you hold more FIRO than the target and up when you hold less. The full shift applies at an inventory limit. Neither quote moves inside the best price or within the fee ceiling of the midpoint. Leave blank for none.",
    "min_firo": "Lowest total FIRO balance allowed after sales and possible fees. Includes locked FIRO.",
    "max_firo": "Highest total FIRO balance allowed after purchases. Includes locked FIRO.",
    "daily_usdt": "Combined value of buys and sells at their limit prices for this exchange and UTC day. Open orders also use this budget.",
    "loss_usdt": "Stop for the UTC day if account value falls this much from its opening level. FIRO is valued at the best bid, so a price drop alone can trigger it.",
}
_ADVANCED = {"participation", "width", *_QUOTE_OPTIONS}
_DEFAULTS = {"participation": "5", "width": "100"}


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


class TradeSetup(QFrame):
    step_changed = Signal()

    def __init__(self, modes):
        super().__init__()
        self.setObjectName("setup")
        self.limits_page = False
        self.invalid = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        row = QHBoxLayout()
        self.heading = label(style="subhead", wrap=True)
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
        form = QFormLayout(self.form)
        form.setContentsMargins(0, 0, 6, 0)
        form.setSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form.setSizeConstraint(QFormLayout.SetMinimumSize)
        self.mode = QComboBox()
        self.mode.setToolTip(
            "Place one limit order, buy or sell gradually, or quote both sides of the market."
        )
        self.mode.addItems(modes)
        form.addRow("Strategy", self.mode)
        self.hint = label(style="muted", wrap=True)
        form.addRow(self.hint)
        self.fields = {}
        self.limit_box = QWidget()
        limits = QFormLayout(self.limit_box)
        limits.setContentsMargins(0, 0, 0, 0)
        limits.setSpacing(9)
        limits.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        limits.setRowWrapPolicy(QFormLayout.WrapLongRows)
        limits.addRow(label("Inventory & daily limits", "value", wrap=True))
        limits.addRow(
            label(
                "Include locked FIRO. Buys and sells both count toward the daily order value. "
                "After the first eligible order you can only tighten these limits until midnight UTC.",
                "muted",
                wrap=True,
            )
        )
        for name, title in (FIELDS | LIMITS).items():
            field = self.fields[name] = QLineEdit()
            field.setAccessibleName(title)
            field.setAccessibleDescription(_TIPS[name])
            field.installEventFilter(self)
            field.setToolTip(_TIPS[name])
            field.setMaxLength(28)
            field.setMinimumWidth(85)
            if name in _DEFAULTS:
                field.setPlaceholderText("Default " + _DEFAULTS[name])
            if name in _QUOTE_OPTIONS:
                field.setPlaceholderText(_QUOTE_OPTIONS[name])
            target = limits if name in LIMITS else form
            target.addRow(title, field)
            target.labelForField(field).setWordWrap(True)
            target.labelForField(field).setToolTip(_TIPS[name])
            field.textChanged.connect(self.clear_error)
            field.editingFinished.connect(lambda key=name: self.validate_edit(key))
        limits.addRow(
            label(
                "The loss stop uses account value at the best bid. Losses can exceed the stop.",
                "muted",
                wrap=True,
            )
        )
        form.addRow(self.limit_box)
        self.private_updates = QCheckBox("Stream private orders and trades\nREST checks continue.")
        if self.private_updates.sizeHint().width() > 350:
            self.private_updates.setText("Stream private orders\nand trades\nREST checks continue.")
        self.private_updates.setToolTip(
            "Enable private updates for this session only. Tests, previews and recovery use REST."
        )
        form.addRow(self.private_updates)
        self.one_sided = QCheckBox("Quote one side alone\nat an inventory limit")
        self.one_sided.setToolTip(
            "Needs a target. When inventory sizing leaves even a full-size buy or sell too small, "
            "buy below target or sell above it. A fill can take holdings past the target. "
            "Unchecked, the bot waits until both orders fit."
        )
        form.addRow(self.one_sided)
        self.help = label(style="muted", wrap=True)
        self.help.hide()
        layout.addWidget(self.help)
        self.feedback = label(style="warning", wrap=True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.forward = button("Next   ·   Set limits", self.next_step, "primary")
        self.back = button("Back to strategy", lambda: self.show_step(False))
        layout.addWidget(self.forward)
        layout.addWidget(self.back)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.FocusIn and self.invalid is None:
            self.help.setText(obj.toolTip())
            self.help.show()
        elif event.type() == QEvent.FocusOut:
            self.help.hide()
        return super().eventFilter(obj, event)

    def next_step(self):
        try:
            strategy_values(self.mode.currentText(), self.values())
        except FieldError as exc:
            self.show_error(exc)
            return
        self.show_step(True)
        self.fields["min_firo"].setFocus()

    def show_step(self, limits, *, venue=None):
        if venue is not None:
            self.venue = venue
        self.clear_error()
        simple = self.simple.isChecked()
        self.limits_page = simple and limits
        self.heading.setText(
            "2 / 3   Limits" if self.limits_page else "1 / 3   Strategy" if simple else "Settings"
        )
        form = self.form.layout()
        mode = self.mode.currentText()
        relevant = field_names(mode)
        for widget in (self.mode, self.hint):
            form.setRowVisible(widget, not self.limits_page)
        for name in FIELDS:
            visible = (
                name in relevant and not self.limits_page and (not simple or name not in _ADVANCED)
            )
            form.setRowVisible(self.fields[name], visible)
        paired = mode == "Two-sided range"
        title = "Total FIRO per side" if paired else FIELDS["total"]
        form.labelForField(self.fields["total"]).setText(title)
        self.fields["total"].setAccessibleName(title)
        price = (
            "Buy ceiling (USDT)"
            if mode == "Buyback"
            else "Sell floor (USDT)"
            if mode == "Liquidation"
            else FIELDS["limit"]
        )
        form.labelForField(self.fields["limit"]).setText(price)
        self.fields["limit"].setAccessibleName(price)
        form.setRowVisible(self.limit_box, self.limits_page or not simple)
        form.setRowVisible(self.private_updates, not simple and self.venue == "MEXC")
        form.setRowVisible(self.one_sided, not simple and paired)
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
        return values

    def validate_edit(self, name):
        if not self.isEnabled() or self.fields[name].isHidden() or not self.fields[name].text():
            return
        try:
            parse_field(name, self.fields[name].text(), self.mode.currentText())
        except FieldError as exc:
            self.show_error(exc, focus=False)

    def clear_error(self):
        if self.invalid is not None:
            self.invalid.setStyleSheet("")
            self.invalid = None
            self.feedback.hide()

    def show_error(self, error, *, focus=True):
        name = error.field
        self.clear_error()
        if focus:
            if name in _ADVANCED:
                self.advanced.setChecked(True)
            self.show_step(name in LIMITS)
        field = self.invalid = self.fields[name]
        self.help.hide()
        field.setStyleSheet("QLineEdit { border: 1px solid #ff967c; }")
        self.feedback.setText(str(error))
        self.feedback.show()
        if focus:
            field.setFocus()
            field.selectAll()
            QTimer.singleShot(0, self, self.reveal_error)

    def reveal_error(self):
        if self.invalid is not None:
            self.scroll.ensureWidgetVisible(self.invalid)

    def rules_text(self):
        mode = self.mode.currentText()
        if mode.startswith("Limit"):
            return "Enter your own settings or use Suggest from balances to fill in a draft."
        data = self.values()
        for name in field_names(mode):
            if name in _ADVANCED:
                try:
                    parse_field(name, data[name], mode)
                except FieldError as exc:
                    return f"Check Advanced settings. {exc}"
        parts = [f"Up to {data['participation']}% of the best level"]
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
