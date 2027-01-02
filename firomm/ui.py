"""Firo Market Maker desktop. Only commands and immutable snapshots cross the worker boundary."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal

from PySide6.QtCore import QDir, QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME
from .execution import TradingError, pending
from .key_dialog import KeyDialog
from .mexc_dialog import AccountDialog
from .model import LIVE_VENUES, TEMPLATES, VENUES, Command, Config, Table, preset
from .theme import DeskHeader, color, light_theme, number_font, restyle, set_theme, stylesheet
from .trade_dialog import TradeDialog
from .trade_market import feed_prompt
from .trade_presets import preferences, save_preferences
from .venues import CAPABILITIES
from .worker import Worker

STYLE = stylesheet()


def label(text="", style="", wrap=False):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(text)
    widget.setObjectName(style)
    widget.setWordWrap(wrap)
    return widget


def button(text, slot, shortcut="", style=""):
    widget = QPushButton(text)
    widget.setObjectName(style)
    widget.clicked.connect(slot)
    if shortcut:
        widget.setShortcut(QKeySequence(shortcut))
        widget.setToolTip(f"{text} ({widget.shortcut().toString(QKeySequence.NativeText)})")
    return widget


def row(*widgets):
    layout = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def decimal_text(value):
    return format(value.normalize(), "f") if value is not None else ""


def number(field, name):
    text = field.text().strip()
    if not re.fullmatch(r"(?:[0-9]{1,12}(?:\.[0-9]{0,16})?|\.[0-9]{1,16})", text):
        field.setFocus()
        raise ValueError(f"Enter a non-negative decimal for {name}. Use a dot for decimals.")
    return Decimal(text)


def choose_file(parent, title, extension, *, save=False):
    # Keep heartbeat timers running inside the picker. The worker also checks the
    # actual local path (including links and drive type) before opening a file.
    dialog = QFileDialog(parent, title, QDir.homePath(), f"*.{extension}")
    dialog.setOptions(QFileDialog.DontUseNativeDialog | QFileDialog.DontUseCustomDirectoryIcons)
    dialog.setSupportedSchemes(["file"])
    if save:
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setDefaultSuffix(extension)
        dialog.selectFile(f"paper.{extension}")
    else:
        dialog.setFileMode(QFileDialog.ExistingFile)
    path = dialog.selectedFiles()[0] if dialog.exec() else ""
    dialog.deleteLater()
    return path


class Sheet(QTableWidget):
    """Refresh changed cells only so the operator can keep a row in view."""

    def __init__(self):
        super().__init__()
        self.table = None
        self.setFont(number_font(self))
        self.setEditTriggers(QTableWidget.NoEditTriggers)
        self.setSelectionBehavior(QTableWidget.SelectRows)
        self.setHorizontalScrollMode(QTableWidget.ScrollPerPixel)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(26)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)

    def display(self, table: Table):
        if table == self.table:
            return
        if not self.table or table.headers != self.table.headers:
            self.setColumnCount(len(table.headers))
            self.setHorizontalHeaderLabels(table.headers)
            self.setAccessibleName(table.name)
            text_headers = {
                "Venue",
                "Side",
                "UTC",
                "Event",
                "Detail",
                "Order ID",
                "ID",
                "Type",
                "Access",
                "Currency",
                "Strategy",
                "State",
                "Feed",
                "Last trade UTC",
                "Book UTC",
                "Measure",
                "Buy",
                "Sell",
                "Signal",
                "Outcome",
                "Decision",
                "Lot",
            }
            for j, title in enumerate(table.headers):
                alignment = Qt.AlignLeft if title in text_headers else Qt.AlignRight
                self.horizontalHeaderItem(j).setTextAlignment(alignment | Qt.AlignVCenter)
            self.clearContents()
        self.setRowCount(len(table.rows))
        for i, values in enumerate(table.rows):
            for j, text in enumerate(values):
                item = self.item(i, j)
                if item and item.text() == text:
                    continue
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.Alignment(self.horizontalHeaderItem(j).textAlignment()))
                self.tint(item)
                self.setItem(i, j, item)
            if table.name == "Venues":
                self.item(i, 0).setToolTip(values[-1])
            elif table.name == "Scanner" and table.headers[3] == "Signal":
                self.item(i, 3).setToolTip(values[-1])
        self.table = table
        self.fit_columns()

    def tint(self, item):
        role = {
            "ask": "sell",
            "sell": "sell",
            "bid": "buy",
            "buy": "buy",
            "unknown": "warning",
            "disconnected": "warning",
            "rejected": "danger",
            "healthy": "buy",
            "filled": "buy",
            "above": "buy",
        }.get(item.text().lower())
        if role:
            item.setForeground(color(self, role))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.StyleChange:
            for row in range(self.rowCount()):
                for col in range(self.columnCount()):
                    if item := self.item(row, col):
                        self.tint(item)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.table and not self.table.rows:
            note = {
                "Orders": "No paper orders yet.",
                "Fills": "No simulated fills yet.",
                "Scanner": "Route estimates require two fresh order books.",
                "Candidates": "No eligible orders yet.",
                "Activity": "Waiting for a simulation.",
                "Lots": "No FIRO lots.",
            }.get(self.table.name, "No data.")
            with QPainter(self.viewport()) as painter:
                painter.setPen(color(self, "muted"))
                painter.drawText(self.viewport().rect(), Qt.AlignCenter, note)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_columns()

    def fit_columns(self):
        if self.table and self.columnCount():
            if self.table.name == "Venues":
                self.setColumnHidden(self.columnCount() - 1, self.width() < 1080)
            self.resizeColumnsToContents()
            count = self.columnCount() - self.horizontalHeader().hiddenSectionCount()
            extra = (self.viewport().width() - self.horizontalHeader().length()) // count
            if extra > 0:
                for column in range(self.columnCount()):
                    self.setColumnWidth(column, self.columnWidth(column) + extra)


class Depth(QWidget):
    """Cumulative price ladder. Both sides share a quantity scale."""

    def __init__(self):
        super().__init__()
        self.setFont(number_font(self))
        self.setMinimumHeight(104)
        self.sides = ()
        self.setAccessibleName("Cumulative depth. For values by price, open Ladder.")

    def display(self, venue, rows):
        self.venue = venue
        self.sides = [
            sorted(
                (
                    (Decimal(price), Decimal(size))
                    for v, side, price, size in rows
                    if v == venue and side == name
                ),
                reverse=name == "Bid",
            )
            for name in ("Bid", "Ask")
        ]
        self.update()

    def paintEvent(self, event):
        if not self.sides or not all(self.sides):
            return
        bids, asks = self.sides
        mid = (bids[0][0] + asks[0][0]) / 2
        radius = max(mid - bids[-1][0], asks[-1][0] - mid)
        totals = [sum(q for _, q in side) for side in self.sides]
        if radius <= 0 or max(totals) <= 0:
            return
        area = self.rect().adjusted(12, 4, -12, -4)
        center, base = area.center().x(), area.bottom() - 22
        scale = float((base - 24) / max(totals))
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), color(self, "table"))
            painter.setPen(QPen(color(self, "border"), 1, Qt.DashLine))
            painter.drawLine(center, 24, center, base)
            painter.setPen(color(self, "heading"))
            painter.drawText(area, Qt.AlignTop | Qt.AlignHCenter, f"{self.venue}   /   Ladder depth")
            painter.drawText(area, Qt.AlignBottom | Qt.AlignHCenter, f"Mid {mid:f} USDT")
            for i, (levels, total) in enumerate(zip(self.sides, totals, strict=True)):
                ink = color(self, "buy" if not i else "sell")
                align = Qt.AlignRight if i else Qt.AlignLeft
                painter.setPen(QPen(ink, 2))
                side = "Ask" if i else "Bid"
                painter.drawText(area, Qt.AlignTop | align, f"{side}   {total:,.2f} FIRO")
                painter.drawText(area, Qt.AlignBottom | align, f"{levels[-1][0]:f}")
                path = QPainterPath()
                path.moveTo(center, base)
                y = base
                for price, qty in levels:
                    x = center + float((price - mid) / radius) * (area.width() / 2 - 14)
                    path.lineTo(x, y)
                    y -= float(qty) * scale
                    path.lineTo(x, y)
                x = area.right() if i else area.left()
                path.lineTo(x, y)
                painter.drawPath(path)
                path.lineTo(x, base)
                ink.setAlpha(48)
                painter.fillPath(path, ink)


# Percent fields are shown in human units and converted once, at the form boundary.
SCHEDULE = (
    ("schedule_amount", "FIRO to sell"),
    ("duration_min", "Duration (minutes)"),
    ("price_limit", "Min sale (USDT/FIRO)"),
    ("participation", "Share of depth (%)"),
)
CORE = (
    ("budget", "Total incl. FIRO (USDT)"),
    ("inventory", "Starting FIRO"),
    ("basis", "Cost per FIRO (USDT)"),
    ("lower", "Lower price (USDT)"),
    ("upper", "Upper price (USDT)"),
    ("target", "Target FIRO (%)"),
    ("daily_loss", "Daily loss stop (%)"),
    ("drawdown", "Peak drawdown stop (%)"),
)
EXTRA = (
    ("low", "Min FIRO weight (%)"),
    ("high", "Max FIRO weight (%)"),
    ("deadband", "Deadband (% points)"),
    ("max_qty", "FIRO ceiling"),
    ("buy_budget", "Buy headroom (USDT)"),
    ("order_value", "Per order (USDT)"),
    ("widths", "Half-widths (bp)"),
    ("gain_bp", "Lot gain (bp)"),
    ("skew_bp", "Skew cap (bp)"),
    ("fee", "Fee per side (%)"),
    ("buffer", "Extra USDT per FIRO"),
    ("adverse_bp", "Adverse selection (bp)"),
    ("latency_bp", "Latency cost (bp)"),
    ("edge_bp", "Net edge (bp)"),
)
LAB = (
    ("route_budget", "Route budget (USDT)"),
    ("restoration", "Restoration (USDT)"),
    ("risk_reserve", "Execution risk (USDT)"),
)
PERCENT = {"target", "daily_loss", "drawdown", "low", "high", "deadband", "fee", "participation"}


class Setup(QFrame):
    def __init__(self, send):
        super().__init__()
        self.send = send
        self.request_id = 0
        self.live_venue = ""
        self.live_book = None
        self.setObjectName("setup")
        self.setFixedWidth(370)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        self.step = label(style="subhead")
        self.title = label(style="title")
        self.pages = QStackedWidget()
        layout.addWidget(self.step)
        layout.addWidget(self.title)
        layout.addWidget(self.pages)
        self.market_page()
        self.limits_page()
        self.preview = QTextEdit(readOnly=True)
        self.preview.setAccessibleName("Order and stress preview")
        self.pages.addWidget(self.preview)
        self.error = label(style="warning", wrap=True)
        layout.addWidget(self.error)
        self.back = button("Back", self.previous)
        self.next = button("Next", self.advance, "Ctrl+Return", "primary")
        layout.addLayout(row(self.back, None, self.next))
        self.reset(Config())

    def page(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(0, 6, 4, 6)
        layout.setSpacing(10)
        scroll.setWidget(pane)
        self.pages.addWidget(scroll)
        return layout

    def market_page(self):
        layout = self.page()
        layout.setSpacing(5)
        self.source = QComboBox()
        self.source.addItems(["Synthetic demo", "Local replay", "Live prices / paper"])
        self.source.model().item(2).setEnabled(False)
        self.venue = QComboBox()
        self.venue.addItems(VENUES)
        self.file = QLineEdit(readOnly=True, placeholderText="Choose a local recording")
        self.file.setAccessibleName("Replay file")
        self.browse = button("Browse", self.pick_file)
        self.permission = QCheckBox("I have permission to use this recording.")
        form = QFormLayout()
        form.addRow("Data source", self.source)
        form.addRow("Venue", self.venue)
        layout.addLayout(form)
        layout.addLayout(row(self.file, self.browse))
        layout.addWidget(self.permission)
        self.source.currentIndexChanged.connect(self.source_changed)
        layout.addWidget(label("Experimental templates", "subhead"))
        self.templates = {}
        for name, hint in zip(
            TEMPLATES,
            (
                "Monitor estimates. No orders or fills.",
                "One level per side · 10% FIRO target",
                "Two levels per side · 20% FIRO target",
                "Compare six pre-funded routes.",
                "Sell FIRO gradually with lot protection.",
                "Buy FIRO over time within a budget.",
            ),
            strict=True,
        ):
            choice = QRadioButton(f"{name}\n{hint}")
            choice.toggled.connect(lambda checked, key=name: checked and self.load(preset(key)))
            self.templates[name] = choice
            layout.addWidget(choice)
        self.source_hint = label(style="muted", wrap=True)
        layout.addWidget(self.source_hint)
        layout.addStretch()

    @property
    def live(self):
        return self.source.currentIndex() == 2

    def set_feed(self, venue, book):
        # Reprice initial defaults once, without changing a form as the book moves.
        connected = bool(venue)
        changed = venue != self.live_venue
        refresh = changed or bool(book) != bool(self.live_book)
        self.live_venue = venue
        self.live_book = book
        if not refresh:
            return
        self.source.setEnabled(not connected)
        self.source.setItemText(2, f"Live {venue} / paper" if venue else "Live prices / paper")
        self.source.model().item(2).setEnabled(bool(book))
        self.pages.widget(0).setEnabled(not connected or bool(book))
        if changed:
            if self.live and connected:
                self.source_changed()
            else:
                self.source.setCurrentIndex(2 if connected else 0)
        elif book and not self.config.live:
            self.load(preset(self.config.template))
        if self.pages.currentIndex() != 2:
            self.next.setEnabled(not connected or bool(book))

    def source_changed(self):
        for field in self.file, self.browse, self.permission:
            field.setVisible(self.source.currentIndex() == 1)
        self.venue.setEnabled(not self.live)
        self.single.setEnabled(not self.live)
        self.templates["Cross-venue lab"].setEnabled(not self.live)
        self.templates["Cross-venue lab"].setVisible(not self.live)
        self.source_hint.setText(
            f"{self.live_venue} only. One book halves order budgets. Disconnect to use demo or replay."
            if self.live
            else "Choose MEXC or NonKYC and Connect for live paper trading. Compare shows prices only."
        )
        if self.live:
            self.venue.setCurrentText(self.live_venue)
            if self.templates["Cross-venue lab"].isChecked():
                self.templates["Observe"].setChecked(True)
            self.load(preset(self.config.template))
        elif self.config.live:
            self.load(preset(self.config.template))
        for key in ("lower", "upper"):
            field = self.fields[key]
            if self.source.currentIndex() and field.text() == decimal_text(getattr(Config(), key)):
                field.clear()
            elif not self.source.currentIndex() and not field.text():
                field.setText(decimal_text(getattr(Config(), key)))
        self.permission.setChecked(False)
        self.go(0)

    def pick_file(self):
        path = choose_file(self, "Open a permitted local recording", "jsonl")
        if path:
            self.file.setText(path)
            self.permission.setChecked(False)

    def limits_page(self):
        layout = self.page()
        self.fields = {}
        self.schedule_hint = label(style="muted", wrap=True)
        layout.addWidget(self.schedule_hint)
        self.advanced = QCheckBox("Edit advanced settings")
        self.extras = QWidget()
        self.routes = QWidget()
        for pane, fields in ((None, SCHEDULE + CORE), (self.extras, EXTRA), (self.routes, LAB)):
            form = QFormLayout(pane)
            form.setContentsMargins(0, 0, 0, 0)
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            for key, title in fields:
                field = QLineEdit()
                field.setFont(number_font(field))
                field.setAlignment(Qt.AlignRight)
                field.setAccessibleName(title)
                field.setMinimumWidth(94)
                self.fields[key] = field
                form.addRow(title, field)
            if pane is None:
                self.core = form
                layout.addLayout(form)
                self.fields["lower"].setPlaceholderText("Opening mid − 10%")
                self.fields["upper"].setPlaceholderText("Opening mid + 10%")
                self.cost_hint = label(
                    "Leave cost blank for unknown basis. Protected lots may stay unsold indefinitely. "
                    "100 basis points (bp) = 1%.",
                    "muted",
                    True,
                )
                layout.addWidget(self.cost_hint)
                layout.addWidget(self.advanced)
            elif pane is self.extras:
                self.single = QCheckBox("Allow one book at half size")
                self.ordinary = QCheckBox("Ordinary limits with taker fees")
                form.addRow(self.single)
                form.addRow(self.ordinary)
                layout.addWidget(pane)
            else:
                self.route_kind = QComboBox()
                self.route_kind.addItems(["IOC", "FOK"])
                form.addRow("Simulated order", self.route_kind)
                layout.addWidget(pane)
        for key in "max_qty", "buy_budget":
            self.fields[key].setPlaceholderText("Automatic")
        self.fields["duration_min"].setToolTip("1 to 10,080 whole minutes.")
        self.fields["participation"].setToolTip("Above 0% and at most 10% of visible depth per order.")
        self.advanced.toggled.connect(self.show_advanced)
        layout.addStretch()

    def schedule_fields(self):
        scheduled = self.config.scheduled
        selling = self.config.template == "Liquidation"
        self.schedule_hint.setVisible(scheduled)
        self.cost_hint.setVisible(not scheduled)
        self.advanced.setText(
            "Per-order cap and advanced settings" if scheduled else "Edit advanced settings"
        )
        self.fields["basis"].setPlaceholderText("Required" if selling else "Unknown")
        for key, title in SCHEDULE:
            field = self.fields[key]
            self.core.setRowVisible(field, scheduled)
            if self.config.template == "Buyback":
                if key == "schedule_amount":
                    title = "Spend (USDT incl. fees)"
                elif key == "price_limit":
                    title = "Max buy (USDT/FIRO)"
            self.core.labelForField(field).setText(title)
            field.setAccessibleName(title)
        self.core.setRowVisible(self.fields["target"], not scheduled)
        extra = self.extras.layout()
        for key in ("deadband", "widths", "skew_bp", "adverse_bp", "latency_bp", "edge_bp"):
            extra.setRowVisible(self.fields[key], not scheduled)
        extra.setRowVisible(self.fields["buy_budget"], not selling)
        extra.setRowVisible(self.ordinary, not scheduled)
        if not scheduled:
            return
        self.fields["price_limit"].setPlaceholderText("Lower price" if selling else "Upper price")
        protection = (
            "Sales respect both the minimum price and each lot’s protected floor. Enter the cost basis."
            if selling
            else "The budget includes fees. No order can exceed the maximum buy price."
        )
        self.schedule_hint.setText(
            f"{protection} The depth cap applies within 1% of the midpoint. "
            "Maker orders may still be unfilled when the schedule ends."
        )

    def show_advanced(self):
        self.extras.setVisible(self.advanced.isChecked())
        self.routes.setVisible(self.advanced.isChecked() and self.config.template == "Cross-venue lab")

    def reset(self, config, *, saved=False):
        if config.live != bool(self.live_venue) or (config.live and config.venue != self.live_venue):
            config, saved = Config(), False
        self.templates[config.template].setChecked(True)
        self.venue.setCurrentText(config.venue)
        self.source.setCurrentIndex(2 if self.live_venue else int(bool(config.replay)))
        self.source_changed()
        self.file.setText(config.replay)
        self.load(config, saved=saved)
        self.go(0)

    def load(self, config, *, saved=False):
        if self.live and self.live_book and not saved:
            mid = self.live_book.mid
            qty = (config.budget * config.target / mid).quantize(Decimal(".0001"), rounding=ROUND_DOWN)
            if config.template == "Buyback":
                qty = Decimal(0)
            elif config.template == "Liquidation":
                config = replace(config, schedule_amount=min(config.schedule_amount, qty))
            config = replace(config, live=True, venue=self.live_venue, inventory=qty, basis=mid)
        self.config = config
        self.schedule_fields()
        for key, field in self.fields.items():
            value = getattr(config, key)
            if key in PERCENT:
                value *= 100
            if key == "widths":
                field.setText(", ".join(map(decimal_text, value)))
            elif not saved and (
                key in ("buy_budget", "max_qty")
                or (key in ("lower", "upper") and self.source.currentIndex())
            ):
                field.clear()
            else:
                field.setText(decimal_text(value))
        self.route_kind.setCurrentText(config.route_kind.upper())
        self.ordinary.setChecked(config.ordinary and not config.scheduled)
        self.single.setChecked(self.live or config.single)
        self.advanced.setChecked(False)
        self.show_advanced()
        self.pages.widget(1).verticalScrollBar().setValue(0)

    def read(self):
        if self.live and (not self.live_book or self.live_book.venue != self.venue.currentText()):
            raise ValueError(f"Wait for a fresh {self.live_venue} book before previewing.")
        values = {}
        for key, field in self.fields.items():
            if key == "widths":
                parts = [s.strip() for s in field.text().split(",")]
                if not all(re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", part) for part in parts):
                    field.setFocus()
                    raise ValueError("Enter half-widths in bp separated by commas.")
                values[key] = tuple(map(Decimal, parts))
            elif not field.text().strip() and key in (
                "basis",
                "max_qty",
                "buy_budget",
                "lower",
                "upper",
                "price_limit",
            ):
                values[key] = None
            else:
                value = number(field, field.accessibleName())
                values[key] = value / 100 if key in PERCENT else value
        draft = replace(
            preset(self.config.template),
            **values,
            venue=self.venue.currentText(),
            replay=self.file.text() if self.source.currentIndex() == 1 else "",
            live=self.live,
            route_kind=self.route_kind.currentText().lower(),
            ordinary=self.ordinary.isChecked() and not self.config.scheduled,
            single=self.live or self.single.isChecked(),
        )
        derived = draft.derive()
        automatic = ("buy_budget",) if draft.replay or draft.live else ("max_qty", "buy_budget")
        return replace(
            draft, **{key: getattr(derived, key) for key in automatic if values[key] is None}
        )

    def go(self, index):
        self.pages.setCurrentIndex(index)
        mode = ("PAPER", "REPLAY", f"{self.live_venue} PAPER")[self.source.currentIndex()]
        self.step.setText(f"{mode} SETUP     /     {index + 1} OF 3")
        limits = f"{self.config.template} limits" if self.config.scheduled else "Set your limits"
        self.title.setText(("Choose a market", limits, "Review simulation")[index])
        self.error.hide()
        self.back.setText("Close" if index == 0 else "Back")
        self.next.setText(("Set limits", "Preview orders", "Start")[index])
        self.next.setShortcut(QKeySequence("Ctrl+Return"))
        self.next.setEnabled(index != 2 and (not self.live_venue or bool(self.live_book)))
        self.next.setToolTip(self.next.text() + " (Ctrl+Return)")

    def previous(self):
        index = self.pages.currentIndex()
        if index:
            self.go(index - 1)
        else:
            self.hide()

    def advance(self):
        index = self.pages.currentIndex()
        if index == 0:
            if self.source.currentIndex() == 1 and not (
                self.file.text() and self.permission.isChecked()
            ):
                self.error.setText("Choose a local recording and confirm permission to replay it.")
                self.error.show()
                return
            self.go(1)
        elif index == 1:
            try:
                self.draft = self.read()
            except ValueError as exc:
                self.error.setText(str(exc))
                self.error.show()
                return
            self.go(2)
            self.preview.setPlainText("Checking limits and estimating orders…")
            self.request_id += 1
            self.send(Command("preview", self.draft, request_id=self.request_id))
        elif self.next.isEnabled():
            self.next.setEnabled(False)
            self.send(Command("start", self.draft, request_id=self.request_id))


class Window(QMainWindow):
    def __init__(self, worker: Worker):
        super().__init__()
        self.worker = worker
        self.view = None
        self.account_dialog = None
        self.real_dialog = None
        self.unresolved = None
        self.journal_ok = False
        self.setWindowTitle(APP_NAME)
        self.setStyleSheet(STYLE)
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 20, 1220), min(screen.height() - 48, 790))
        self.pages = QStackedWidget()
        self.setCentralWidget(self.pages)
        self.real_page = QWidget()
        self.real_layout = QHBoxLayout(self.real_page)
        self.real_layout.setContentsMargins(0, 0, 0, 0)
        self.loading = label("Opening profile...", "subhead")
        self.loading.setAlignment(Qt.AlignCenter)
        self.real_layout.addWidget(self.loading)
        self.pages.addWidget(self.real_page)
        self.paper_page = central = QWidget()
        self.pages.addWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)
        self.mode = QPushButton("PAPER")
        self.status = label("Loading", "state")
        self.context = label("", "muted")
        self.utc = label("", "muted")
        self.emergency = button("Emergency stop   F12", self.emergency_stop, "F12", "danger")
        self.emergency.setToolTip(
            "Stop the simulation, cancel paper orders and disconnect prices (F12)."
        )
        self.real = button("Real trading", self.real_trading)
        self.real.setToolTip(
            "Stop the simulation, disconnect public prices and choose a venue. Real trading uses separate keys."
        )
        self.real.setEnabled(False)
        # Keep the time with its source. Even a buy hold must leave room for F12.
        source = QWidget()
        source_layout = QVBoxLayout(source)
        source_layout.setContentsMargins(0, 0, 0, 0)
        source_layout.setSpacing(2)
        source_layout.addWidget(self.context)
        source_layout.addWidget(self.utc)
        self.header = DeskHeader(source, self.real, self.mode, self.emergency, real=False)
        self.setWindowIcon(self.header.logo)
        self.header.tools.addWidget(self.status)
        self.header.tools.addStretch()
        layout.addWidget(self.header)
        self.feed_status = label(style="subhead", wrap=True)
        self.feed_status.hide()
        layout.addWidget(self.feed_status)
        self.notice = label(style="warning", wrap=True)
        self.notice.hide()
        self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.notice)
        self.hedge_panel = QWidget()
        self.hedge_time = label(style="warning", wrap=True)
        self.hold = button("Hold and continue", lambda: worker.send(Command("hold")))
        self.hedge = button("Simulate hedge…", self.loss_dialog, style="danger")
        decisions = row(self.hedge_time, self.hold, self.hedge)
        decisions.setContentsMargins(0, 0, 0, 0)
        decisions.setStretch(0, 1)
        self.hedge_panel.setLayout(decisions)
        self.hedge_panel.hide()
        layout.addWidget(self.hedge_panel)
        self.setup = Setup(worker.send)
        self.setup.hide()
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        body.addWidget(self.setup)
        desk = QVBoxLayout()
        body.addLayout(desk, 1)
        self.configure = button("New simulation", self.new_simulation, "Ctrl+N", "primary")
        self.pause = button("Pause and cancel", lambda: worker.send(Command("pause")), "Ctrl+P")
        self.resume = button("Resume", lambda: worker.send(Command("resume")), "Ctrl+R")
        self.stop = button("Stop and cancel bot orders", lambda: worker.send(Command("stop")), "Ctrl+K")
        self.review = button("Review stop", self.review_stop)
        self.loss = button("Loss exit lab", self.loss_dialog)
        self.loss.setToolTip("For range templates, pause and reconcile before simulating a sale.")
        self.actions = QWidget()
        buttons = row(self.configure, self.pause, self.resume, self.stop, None, self.review, self.loss)
        buttons.setContentsMargins(0, 0, 0, 0)
        self.actions.setLayout(buttons)
        self.actions.hide()
        desk.addWidget(self.actions)
        metrics = QGridLayout()
        self.cards = []
        for index in range(6):
            card = QFrame()
            card.setObjectName("card")
            box = QVBoxLayout(card)
            caption, value = label("", "muted"), label("…", "value")
            value.setFont(number_font(value))
            box.addWidget(caption)
            box.addWidget(value)
            metrics.addWidget(card, index // 3, index % 3)
            metrics.setColumnStretch(index % 3, 1)
            self.cards.append((caption, value))
        desk.addLayout(metrics)
        self.tabs = QTabWidget()
        desk.addWidget(self.tabs, 1)
        self.sheets = {}
        overview = QWidget()
        markets = QVBoxLayout(overview)
        markets.setContentsMargins(0, 10, 0, 0)
        self.tabs.addTab(overview, "Overview")
        for name in ("Venues", "Candidates"):
            sheet = self.sheets[name] = Sheet()
            heading = label(name, "subhead")
            markets.addWidget(heading)
            markets.addWidget(sheet)
            if name == "Venues":
                sheet.setMaximumHeight(132)
                self.depth = Depth()
                markets.addWidget(self.depth, 1)
            else:
                self.candidates_heading = heading
                sheet.setMaximumHeight(166)
        for name in (
            "Portfolio",
            "Balances",
            "Orders",
            "Fills",
            "Lots",
            "Ladder",
            "Scanner",
            "Activity",
        ):
            sheet = self.sheets[name] = Sheet()
            self.tabs.addTab(sheet, name)
        self.export = button("Export CSV", self.export_csv, "Ctrl+E")
        self.record = button("Record locally", self.record_local)
        self.keys = button("API keys", self.manage_keys)
        self.feed_source = QComboBox()
        self.feed_source.setAccessibleName("Live prices")
        self.feed_source.addItems([*LIVE_VENUES, "Compare"])
        self.single_feed = self.feed_source.currentText()
        self.last_trading_venue = None
        self.trading_display = {}
        self.feed_source.currentTextChanged.connect(self.select_feed)
        self.feed_source.setToolTip(
            "Choose a venue for paper trading or Compare to monitor MEXC and NonKYC together."
        )
        self.feed_source.setEnabled(False)
        self.feed = button("Connect", self.toggle_feed)
        self.account = button("Read account", self.read_account)
        self.feed.setEnabled(False)
        self.account.setEnabled(False)
        self.account.setToolTip(
            "Read-only check for the connected venue. Requires fresh prices and a separate unlock."
        )
        self.keys.setEnabled(False)
        self.export.setEnabled(False)
        self.record.setEnabled(False)
        layout.addLayout(
            row(
                label("Public prices", "muted"),
                self.feed_source,
                self.feed,
                self.account,
                None,
                button("Help", self.help, "F1"),
                self.keys,
                self.record,
                self.export,
            )
        )
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        self.beat = QTimer(self, interval=500)
        self.beat.timeout.connect(lambda: worker.send(Command("heartbeat")))
        self.beat.start()
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.setup and event.type() in (QEvent.Show, QEvent.Hide):
            self.actions.setVisible(self.setup.isHidden())
        if obj is self.tabs and event.type() == QEvent.Resize:
            self.show_depth()
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_F12:
            if dialog := QApplication.activeModalWidget():
                dialog.close()
            self.emergency_stop()
            return True
        return super().eventFilter(obj, event)

    def closeEvent(self, event):
        if self.real_dialog and self.real_dialog.control:
            self.real_dialog.halt()
            event.ignore()
            return
        if self.view and self.view.status != "Error" and self.journal_ok:
            self.save_display()
        QApplication.instance().removeEventFilter(self)
        self.timer.stop()
        self.beat.stop()
        super().closeEvent(event)

    def new_simulation(self):
        self.setup.reset(self.view.config, saved=not self.view.first_run)
        self.setup.show()

    def toggle_feed(self):
        if self.view.live_status:
            self.worker.send(Command("disconnect"))
            return
        venue = self.feed_source.currentText()
        if self.confirm(feed_prompt(venue, paper=True)):
            self.worker.send(Command("connect", path=venue))

    def read_account(self):
        if not self.account.isEnabled():
            return
        dialog = self.account_dialog = AccountDialog(self, self.worker.profile, self.view.live_venue)
        try:
            dialog.exec()
        finally:
            self.account_dialog = None
            dialog.deleteLater()

    def check_real_orders(self):
        self.journal_ok = False
        try:
            self.unresolved = pending(self.worker.profile)
        except TradingError:
            self.real.setText("Check real orders")
            self.enable_trading()
            self.show_notice()
            return
        self.real.setText("Resolve real orders" if self.unresolved else "Real trading")
        self.journal_ok = True
        self.show_notice()
        self.enable_trading()

    def recovery_only(self):
        """The paper desk failed, but this process still holds the profile's writer lock.

        Only then may the order journal and the key vault be used to resolve real orders.
        """
        # Fail closed. Anything but the worker's own flag means another desk may own the profile.
        return bool(self.view and self.view.status == "Error") and (
            self.worker.profile_held.is_set() is True
        )

    def show_notice(self):
        message = self.view.message
        if self.view.status == "Error" and message and message[-1] not in ".!?":
            message += "."  # An error text from elsewhere may end without a full stop.
        if self.recovery_only() and self.journal_ok and self.unresolved:
            order = self.unresolved
            message += (
                f" An unresolved real {order.side} order on {order.venue} may still be live."
                " Choose Resolve real orders to check or cancel it, or check the exchange directly."
            )
        elif self.view.status == "Error":
            message += " Check the exchange directly for any open real orders."
        elif not self.journal_ok:
            message += " Cannot check open orders. Verify your exchanges directly."
        self.notice.setText(message.strip())
        self.notice.setVisible(bool(message))

    def select_feed(self, venue):
        if venue in LIVE_VENUES:
            self.single_feed = self.last_trading_venue = venue
        self.enable_trading()

    def restore_display(self):
        prefs = preferences(self.worker.profile)
        self.last_trading_venue = prefs.get("venue")
        self.trading_display = prefs
        if prefs.get("light_theme"):
            set_theme(self, True)
        if rect := prefs.get("window"):
            x, y, w, h = rect
            for screen in QApplication.screens():
                area = screen.availableGeometry()
                if area.contains(x, y) and 720 <= w <= area.width() and 480 <= h <= area.height():
                    self.resize(w, h)
                    self.move(min(x, area.right() - w + 1), min(y, area.bottom() - h + 1))
                    break

    def save_display(self, dialog=None):
        dialog = dialog or self.real_dialog
        if dialog and dialog.setup_visited:
            self.last_trading_venue = dialog.venue
            self.trading_display = {
                "advanced": dialog.setup.advanced.isChecked(),
                "auto_prices": sorted(dialog.market.auto_venues),
                "chart": dialog.market.window_size.currentIndex(),
                "notify_end": dialog.setup.notify_end.isChecked(),
            }
        geometry = (
            self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
        )
        save_preferences(
            self.worker.profile,
            {
                **self.trading_display,
                "light_theme": light_theme(self),
                "venue": self.last_trading_venue,
                "window": [self.x(), self.y(), geometry.width(), geometry.height()],
            },
        )

    def enable_trading(self):
        # After a paper failure only the journal conditions below can enable the button.
        self.real.setEnabled(
            bool(
                self.view
                and (self.view.status != "Error" or self.recovery_only())
                and not self.view.live_status
                and (
                    not self.journal_ok
                    or self.unresolved
                    or (
                        self.view.status in ("Ready", "Stopped")
                        and self.feed_source.currentText() in LIVE_VENUES
                    )
                )
            )
        )

    def real_trading(self):
        if self.real_dialog or not self.real.isEnabled():
            return
        if not self.journal_ok:
            self.check_real_orders()
            if not self.journal_ok or not self.unresolved:
                return
        venue = (
            self.unresolved.venue
            if self.unresolved
            else self.last_trading_venue or self.feed_source.currentText()
        )
        dialog = self.real_dialog = TradeDialog(
            self.real_page,
            self.worker.profile,
            venue,
            self.worker.failed,
            recovery_only=self.recovery_only(),
        )
        dialog.setWindowFlags(Qt.Widget)
        self.real_layout.addWidget(dialog)
        dialog.header.refresh_icons()
        dialog.finished.connect(self.paper_trading)
        dialog.recovery_finished.connect(self.finish_recovery)
        self.pages.setCurrentWidget(self.real_page)
        self.setWindowTitle(f"{APP_NAME}   /   Real trading")
        dialog.show()

    def finish_recovery(self):
        self.check_real_orders()
        if self.recovery_only() and self.journal_ok and not self.unresolved:
            # Leave the result on screen. The page itself refuses a new session.
            return
        # Recovery alone can interrupt a simulation. Recheck before allowing setup.
        if not self.journal_ok or self.unresolved or not self.real.isEnabled():
            self.real_dialog.invalidate()

    def paper_trading(self):
        if self.real_dialog:
            dialog, self.real_dialog = self.real_dialog, None
            self.real_layout.removeWidget(dialog)
            if dialog.setup_visited and not self.view.live_status:
                if dialog.venue in LIVE_VENUES:
                    self.feed_source.setCurrentText(dialog.venue)
                self.last_trading_venue = dialog.venue
                if not self.worker.failed.is_set():
                    self.save_display(dialog)
            dialog.deleteLater()
            if self.view.status != "Error" or self.recovery_only():
                self.check_real_orders()
        self.setWindowTitle(f"{APP_NAME}   /   Paper trading")
        self.pages.setCurrentWidget(self.paper_page)

    def show_feed(self, view, previous):
        connected = bool(view.live_status)
        comparing = view.live_venue == "Compare"
        single = view.live_venue if connected and view.live_venue in LIVE_VENUES else ""
        ready = connected and view.live_ready and view.status != "Error"
        book = view.live_book if ready and view.live_book and view.live_book.venue == single else None
        self.setup.set_feed(single, book)
        self.feed.setText("Disconnect" if connected else "Connect")
        may_change = view.status in ("Ready", "Stopped")
        if connected:
            self.feed_source.setCurrentText(view.live_venue)
        elif view.config.live and not may_change:
            self.feed_source.setCurrentText(view.config.venue)
        elif previous and previous.live_venue == "Compare":
            # Restoring a paper feed must preserve a real-only selection such as Biconomy.
            with QSignalBlocker(self.feed_source):
                self.feed_source.setCurrentText(self.single_feed)
        self.feed_source.setEnabled(not connected and may_change)
        self.feed.setEnabled(connected or may_change or (view.config.live and view.status != "Error"))
        self.account.setEnabled(bool(book))
        # The worker publishes only the latest view. A gap can be followed by
        # a new healthy book between two UI polls.
        if self.account_dialog and (
            not book
            or single != self.account_dialog.venue
            or view.live_generation != previous.live_generation
        ):
            self.account_dialog.reject()
        self.feed_status.setVisible(connected or (view.config.live and view.status != "Error"))
        if self.feed_status.property("alert") != (not ready):
            self.feed_status.setProperty("alert", not ready)
            restyle(self.feed_status)
        title = single or view.config.venue
        detail = view.live_status or f"Disconnected. Connect to {title} for current prices."
        if book:
            detail += (
                f"    /    Bid {book.bids[0][0]:f}    Ask {book.asks[0][0]:f}    Mid {book.mid:f} USDT"
            )
        self.feed_status.setText(detail if comparing else f"{title}   /   {detail}")

    def show_depth(self):
        # Give the order and venue tables priority on shorter laptop displays.
        required = 285 if self.candidates_heading.isHidden() else 430
        self.depth.setVisible(
            bool(self.depth.sides) and self.tabs.height() >= required and self.tabs.width() >= 470
        )

    def poll(self):
        view = self.worker.poll()
        if view is None:
            return
        previous, self.view = self.view, view
        self.show_feed(view, previous)
        recovery = self.recovery_only()
        if not previous and view.status != "Error":
            self.restore_display()
            self.check_real_orders()
        elif not previous and recovery:
            # The paper desk failed, but a real order may still be live. Read the journal.
            self.check_real_orders()
            if self.journal_ok and self.unresolved:
                # No page opens by itself here, so nothing else would call for attention.
                QApplication.beep()
                QApplication.alert(self)
        self.enable_trading()
        if not previous:
            self.loading.hide()
            # Recovery waits for a click, so the paper failure is read first.
            if self.journal_ok and self.real.isEnabled() and not recovery:
                self.real_trading()
            else:
                self.paper_trading()
        if self.real_dialog and recovery:
            self.real_dialog.limit_to_recovery()
        elif self.real_dialog and (
            view.status == "Error"
            or view.live_status
            or (not self.unresolved and view.status not in ("Ready", "Stopped"))
        ):
            self.real_dialog.invalidate()
        self.mode.setText(view.mode)
        held = view.buy_hold and view.status == "Running"
        comparing = view.live_venue == "Compare"
        was_comparing = bool(previous and previous.live_venue == "Compare")
        if comparing != was_comparing:
            for tab in range(self.tabs.count()):
                self.tabs.setTabVisible(
                    tab, not comparing or self.tabs.tabText(tab) in ("Overview", "Ladder", "Scanner")
                )
            self.tabs.setCurrentIndex(self.tabs.indexOf(self.sheets["Scanner"]) if comparing else 0)
        if comparing:
            self.status.setText("Monitoring" if view.live_ready else "Waiting")
        else:
            self.status.setText("Running · buys held" if held else view.status)
        watching = bool(view.live_status) and (
            comparing or not view.config.live or view.live_venue != view.config.venue
        )
        show_candidates = not watching and not view.route_frozen
        self.candidates_heading.setVisible(show_candidates)
        self.candidates_heading.setText(
            "Observe   /   Estimated orders only" if view.config.template == "Observe" else "Candidates"
        )
        self.sheets["Candidates"].setVisible(show_candidates)
        self.sheets["Venues"].setMaximumHeight(
            132 if comparing or not (watching or view.config.live) else 75
        )
        self.context.setText(
            "Route estimates only"
            if comparing
            else f"{view.live_venue}  /  Prices only"
            if watching
            else f"{view.config.venue}  /  {view.config.template}"
        )
        stamp = view.live_book.at if watching and view.live_book else view.now
        self.utc.setText(
            ""
            if comparing or (watching and not view.live_ready)
            else datetime.fromtimestamp(stamp / 1000, UTC).strftime("%d %b %H:%M:%S UTC")
        )
        self.show_notice()
        ready = view.status in ("Ready", "Stopped") and not comparing
        if (not previous or was_comparing) and view.first_run and ready:
            self.new_simulation()
        elif not ready:
            self.setup.hide()
        # Restored sessions may never have shown the setup wizard.
        self.actions.setVisible(self.setup.isHidden() and view.status != "Error" and not comparing)
        # A matching preview can arrive while the Real page covers the paper desk.
        if not self.setup.isHidden() and self.setup.pages.currentIndex() == 2:
            matched = (
                view.request_id == self.setup.request_id and view.preview_config == self.setup.draft
            )
            if matched and view.preview and self.setup.preview.toPlainText() != view.preview:
                self.setup.preview.setPlainText(view.preview)
            self.setup.next.setEnabled(
                matched
                and bool(view.preview)
                and view.valid
                and (not self.setup.live or view.live_ready)
            )
        self.configure.setEnabled(ready)
        self.pause.setEnabled(view.status in ("Running", "Suspended"))
        usable = not view.at_end and (not view.config.live or view.live_ready)
        self.resume.setEnabled(
            usable and not view.route_frozen and view.status in ("Paused", "Suspended")
        )
        self.stop.setEnabled(view.status in ("Running", "Paused", "Suspended", "Hard stop"))
        self.review.setEnabled(bool(view.review_prompt) and not comparing)
        can_sell = usable and view.status == "Paused" and view.config.template != "Observe"
        self.loss.setEnabled(can_sell and not view.config.cross and not view.config.scheduled)
        self.hedge_panel.setVisible(view.hedge_waiting)
        self.hedge.setEnabled(can_sell and view.config.cross and view.hedge_waiting)
        if view.hedge_waiting:
            self.hedge_time.setText(
                f"Paper clock paused. {view.hedge_remaining_ms / 1000:.3f} simulated seconds left "
                "to submit a hedge. Holding skips this hedge and lets prices update. The route stays frozen."
            )
        self.record.setText("Stop recording" if view.recording else "Record locally")
        self.record.setEnabled(
            view.recording
            or (not view.config.live and not view.at_end and view.status in ("Running", "Paused"))
        )
        self.export.setEnabled(view.status != "Error" and not watching)
        self.keys.setEnabled(view.status != "Error" and not comparing)
        if (
            previous
            and view.status != previous.status
            and view.status in ("Hard stop", "Suspended", "Error")
        ):
            QApplication.beep()
            QApplication.alert(self)
        if view.status == "Error":
            if dialog := self.findChild(KeyDialog):
                dialog.reject()
            self.timer.stop()
            self.beat.stop()
            self.emergency.setEnabled(False)
            self.utc.clear()
            self.depth.sides = ()
            self.depth.hide()
            for _, value in self.cards:
                value.setText("Unavailable")
            for sheet in self.sheets.values():
                sheet.table = None
                sheet.setRowCount(0)
            return
        for (caption, value), (name, text) in zip(self.cards, view.metrics):
            caption.setText(name)
            value.setText(text)
        self.sheets["Portfolio"].display(Table("Portfolio", ("Measure", "Value"), view.metrics))
        for table in view.tables:
            if table.name == "Ladder":
                venue = view.live_venue if watching else view.config.venue
                healthy = any(
                    r[0] == venue and r[1] == "Healthy"
                    for t in view.tables
                    if t.name == "Venues"
                    for r in t.rows
                )
                if healthy:
                    self.depth.display(venue, table.rows)
                else:
                    self.depth.sides = ()
                self.show_depth()
            if table.name == "Candidates":
                self.sheets[table.name].setMaximumHeight(46 + 26 * min(max(len(table.rows), 2), 4))
            self.sheets[table.name].display(table)

    def emergency_stop(self):
        if self.real_dialog:
            self.real_dialog.halt()
            return
        if self.emergency.isEnabled():
            self.setup.hide()
            self.worker.send(Command("emergency"))

    def confirm(self, text):
        return (
            QMessageBox.question(
                self,
                f"{self.mode.text()}   /   Confirm",
                text,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        )

    def review_stop(self):
        # A scheduled session can end while the confirmation dialog is open.
        prompt = self.view.review_prompt
        if prompt and self.confirm(prompt) and prompt == self.view.review_prompt:
            self.worker.send(Command("review"))

    def manage_keys(self):
        venue = self.view.live_venue or self.view.config.venue
        dialog = KeyDialog(self, self.worker.profile, venue, self.view.mode)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def loss_dialog(self):
        hedge = self.view.config.cross
        action = self.hedge if hedge else self.loss
        dialog = QDialog(self)
        title = "Simulate hedge" if hedge else "Bounded loss simulation"
        dialog.setWindowTitle(f"{self.mode.text()}   /   {title}")
        layout = QVBoxLayout(dialog)
        dialog.setMinimumWidth(410)
        if hedge:
            layout.addWidget(
                label(
                    "The paper clock waits for your decision. Only excess FIRO from the "
                    "unmatched buy can be sold.",
                    "subhead",
                    True,
                )
            )
        layout.addWidget(
            label(
                "This paper sale may go below the protected floor. Quantity and loss caps apply "
                "across all venues for this session. The fixed range, minimum FIRO weight and "
                "safety holds still apply.",
                "warning",
                True,
            )
        )
        form = QFormLayout()
        qty, price, loss = QLineEdit(), QLineEdit(), QLineEdit()
        for field in (qty, price, loss):
            field.setAlignment(Qt.AlignRight)
            field.setFont(number_font(field))
        form.addRow("Maximum FIRO", qty)
        form.addRow("Minimum USDT per FIRO", price)
        form.addRow("Maximum loss (USDT)", loss)
        layout.addLayout(form)
        confirm = QCheckBox("I allow this paper sale at a loss.")
        layout.addWidget(confirm)
        error = label(style="warning", wrap=True)
        error.hide()
        layout.addWidget(error)

        def submit_sale():
            if not action.isEnabled():
                error.setText("The desk changed. Cancel and review the current status.")
                error.show()
                return
            try:
                cfg = replace(
                    self.view.config,
                    exit_confirmed=confirm.isChecked(),
                    exit_qty=number(qty, "quantity"),
                    exit_price=number(price, "minimum price"),
                    exit_loss=number(loss, "loss limit"),
                )
                if min(cfg.exit_qty, cfg.exit_price, cfg.exit_loss) <= 0:
                    raise ValueError("Quantity, minimum price and loss limit must all be positive.")
            except ValueError as exc:
                error.setText(str(exc))
                error.show()
                return
            dialog.accept()
            self.worker.send(Command("exit", cfg))

        submit = button("Simulate sale", submit_sale, style="danger")
        submit.setEnabled(False)
        confirm.toggled.connect(submit.setEnabled)
        layout.addLayout(row(button("Cancel", dialog.reject), None, submit))
        dialog.exec()
        dialog.deleteLater()

    def save_path(self, title, extension):
        return choose_file(self, title, extension, save=True)

    def export_csv(self):
        path = self.save_path("Export redacted paper fills", "csv")
        if path:
            self.worker.send(Command("export", path=path))

    def record_local(self):
        if self.view.recording:
            self.worker.send(Command("record"))
        elif self.confirm(
            "Record market events locally? Only record data you are allowed to keep. "
            "Do not redistribute recordings."
        ):
            path = self.save_path("Save recording locally", "jsonl")
            if path:
                self.worker.send(Command("record", path=path))

    def help(self):
        limits = "\n".join(f"{venue}   /   {note}" for venue, note in CAPABILITIES.items())
        QMessageBox.information(
            self,
            f"{APP_NAME}   /   Paper trading",
            "Paper trading simulates orders and balances. Observe shows estimates only, "
            "without paper orders or fills.\n\n"
            "Choose MEXC or NonKYC and Connect to use public prices if eligible. "
            "Start a new simulation when the "
            "book is fresh. One book halves the order budget. Preview limits expire after "
            "30 seconds. Go back and preview again to refresh them.\n\n"
            "Compare monitors both venues in Scanner. Estimates use assumed costs and do "
            "not check your balances or place orders. Disconnect to return to the desk.\n\n"
            "A stale feed blocks paper starts and resumes. Disconnect to return to offline "
            "sources. Live data cannot be recorded. Read account is a separate read-only check.\n\n"
            "Real trading sends spot orders using a separate trading key. Stop the simulation "
            "and disconnect before opening it. F12 requests cancellation during an active session. "
            "After a crash check the exchange and choose Resolve real orders.\n\n"
            f"{limits}\n\n"
            "Pause and Stop cancel bot orders and retain inventory. A sleeping laptop cannot "
            "cancel orders. Loss limits cannot prevent further losses.\n\n"
            "F12   Stop the active session\n"
            "Ctrl+N   New simulation     Ctrl+Return   Next\n"
            "Ctrl+P   Pause     Ctrl+R   Resume\n"
            "Ctrl+K   Stop     Ctrl+E   Export\n"
            "Use Command on macOS in place of Ctrl.",
        )
