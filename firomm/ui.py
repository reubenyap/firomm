"""Native paper desk. Only commands and immutable snapshots cross the worker boundary."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from PySide6.QtCore import QDir, QEvent, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen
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

from .key_dialog import KeyDialog
from .model import TEMPLATES, VENUES, Command, Config, Table, preset
from .venues import CAPABILITIES
from .worker import Worker

STYLE = """
QMainWindow, QDialog, QMessageBox { background: #10151b; }
QWidget { color: #edf2f8; font-size: 13px; }
QFrame#card, QFrame#setup { background: #19212b; border-radius: 10px; }
QFrame#setup { border: 1px solid #344150; }
QLabel#title { font-size: 20px; font-weight: 700; }
QLabel#value { font-size: 18px; font-weight: 600; }
QLabel#muted { color: #b2c0d1; }
QLabel#subhead { color: #7ae3cf; font-weight: 600; }
QLabel#mode, QLabel#state { padding: 5px 11px; border-radius: 5px; font-weight: 700; }
QLabel#mode { background: #23473f; color: #8ff4d7; }
QLabel#state { background: #283647; color: #d0e2f8; }
QLabel#warning { color: #ffcd86; background: #3c3022; border-radius: 6px; padding: 7px; }
QPushButton, QLineEdit, QComboBox, QRadioButton {
    background: #232e3c; border: 1px solid #38485b; border-radius: 6px; padding: 7px 10px;
}
QPushButton { font-weight: 600; }
QPushButton:hover, QRadioButton:hover { background: #304158; }
QPushButton:pressed { background: #3a536c; }
QPushButton#primary { background: #80e6ca; color: #0c2824; border-color: #80e6ca; }
QPushButton#primary:hover { background: #a3f2dc; }
QPushButton#danger { background: #682633; color: #fff0f3; border-color: #bd4e61; }
QPushButton#danger:hover { background: #962c42; }
QPushButton:disabled, QPushButton#primary:disabled { background: #202935; color: #8290a5; border-color: #2b3746; }
QRadioButton { spacing: 10px; padding: 10px; }
QRadioButton:checked { background: #1c3a38; border-color: #71d9c3; }
QComboBox QAbstractItemView, QLineEdit, QTextEdit { background: #10171e; selection-background-color: #326359; }
QFileDialog QAbstractItemView { background: #19212b; selection-background-color: #326359; }
QTextEdit { padding: 6px; border: 1px solid #344150; border-radius: 6px; }
QScrollArea, QScrollArea > QWidget > QWidget { border: 0; background: transparent; }
QTabWidget::pane { border: 0; background: #151d26; }
QTabBar::tab { color: #afbed0; padding: 10px; border-bottom: 2px solid #293541; }
QTabBar::tab:selected { color: #83e8ce; border-bottom-color: #83e8ce; }
QTabBar::tab:hover { background: #243141; }
QTableWidget { background: #151d26; alternate-background-color: #19232e; border: 0;
    selection-background-color: #24564f; selection-color: white; }
QHeaderView, QHeaderView::section { background: #222e3c; border: 0; color: #bccee0; }
QHeaderView::section { padding: 6px; }
QTableWidget::item { padding: 0 5px; }
QScrollBar { background: #15212a; }
QScrollBar:vertical { width: 10px; }
QScrollBar:horizontal { height: 10px; }
QScrollBar::handle { background: #546274; border-radius: 4px; min-width: 16px; min-height: 16px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QToolTip { background: #243244; color: #f6f7f9; border: 1px solid #455166; }
QAbstractButton:focus, QComboBox:focus, QLineEdit:focus, QTabBar::tab:focus { border: 1px solid #f9ce75; }
"""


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
        self.setRowCount(len(table.rows))
        for i, values in enumerate(table.rows):
            for j, text in enumerate(values):
                item = self.item(i, j)
                if item and item.text() == text:
                    continue
                item = QTableWidgetItem(text)
                if text.lower() in ("ask", "sell", "disconnected", "unknown", "rejected"):
                    item.setForeground(QColor("#ff9aa8"))
                elif text.lower() in ("bid", "buy", "healthy", "filled"):
                    item.setForeground(QColor("#80e6ca"))
                self.setItem(i, j, item)
            if table.name == "Venues":
                self.item(i, 0).setToolTip(values[-1])
        self.table = table
        self.fit_columns()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.table and not self.table.rows:
            note = {
                "Orders": "No paper orders yet.",
                "Fills": "No simulated fills yet.",
                "Scanner": "Use Observe or Cross-venue lab to compare routes.",
                "Candidates": "No eligible orders yet.",
                "Activity": "Waiting for a simulation.",
                "Lots": "No FIRO lots.",
            }.get(self.table.name, "No data.")
            with QPainter(self.viewport()) as painter:
                painter.setPen(QColor("#b2c0d1"))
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
            painter.fillRect(self.rect(), QColor("#151d26"))
            painter.setPen(QPen(QColor("#46566a"), 1, Qt.DashLine))
            painter.drawLine(center, 24, center, base)
            painter.setPen(QColor("#c4d1de"))
            painter.drawText(area, Qt.AlignTop | Qt.AlignHCenter, f"{self.venue}   /   Ladder depth")
            painter.drawText(area, Qt.AlignBottom | Qt.AlignHCenter, f"Mid {mid:f} USDT")
            for i, (levels, total) in enumerate(zip(self.sides, totals, strict=True)):
                color = QColor("#73e0c4" if not i else "#ff9aa8")
                align = Qt.AlignRight if i else Qt.AlignLeft
                painter.setPen(QPen(color, 2))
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
                color.setAlpha(48)
                painter.fillPath(path, color)


# Percent fields are shown in human units and converted once, at the form boundary.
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
PERCENT = {"target", "daily_loss", "drawdown", "low", "high", "deadband", "fee"}


class Setup(QFrame):
    def __init__(self, send):
        super().__init__()
        self.send = send
        self.request_id = 0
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
        self.source = QComboBox()
        self.source.addItems(["Synthetic demo", "Local replay"])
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
                "Show candidates without fills.",
                "One level per side · 10% FIRO target",
                "Two levels per side · 20% FIRO target",
                "Compare six pre-funded routes.",
            ),
            strict=True,
        ):
            choice = QRadioButton(f"{name}\n{hint}")
            choice.toggled.connect(lambda checked, key=name: checked and self.load(preset(key)))
            self.templates[name] = choice
            layout.addWidget(choice)
        layout.addWidget(
            label("All venues are simulated. No exchange access or real orders.", "muted", True)
        )
        layout.addStretch()

    def source_changed(self):
        for field in self.file, self.browse, self.permission:
            field.setVisible(bool(self.source.currentIndex()))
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
        self.advanced = QCheckBox("Edit advanced settings")
        self.extras = QWidget()
        self.routes = QWidget()
        for pane, fields in ((None, CORE), (self.extras, EXTRA), (self.routes, LAB)):
            form = QFormLayout(pane)
            form.setContentsMargins(0, 0, 0, 0)
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            for key, title in fields:
                field = QLineEdit()
                field.setAccessibleName(title)
                field.setMinimumWidth(94)
                self.fields[key] = field
                form.addRow(title, field)
            if pane is None:
                layout.addLayout(form)
                self.fields["basis"].setPlaceholderText("Unknown")
                self.fields["lower"].setPlaceholderText("Opening mid − 10%")
                self.fields["upper"].setPlaceholderText("Opening mid + 10%")
                layout.addWidget(
                    label(
                        "Leave cost blank for unknown basis. Protected lots may stay unsold indefinitely. "
                        "100 basis points (bp) = 1%.",
                        "muted",
                        True,
                    )
                )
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
        self.advanced.toggled.connect(self.show_advanced)
        layout.addStretch()

    def show_advanced(self):
        self.extras.setVisible(self.advanced.isChecked())
        self.routes.setVisible(self.advanced.isChecked() and self.config.template == "Cross-venue lab")

    def reset(self, config, *, saved=False):
        self.templates[config.template].setChecked(True)
        self.venue.setCurrentText(config.venue)
        self.source.setCurrentIndex(int(bool(config.replay)))
        self.source_changed()
        self.file.setText(config.replay)
        self.load(config, saved=saved)
        self.go(0)

    def load(self, config, *, saved=False):
        self.config = config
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
        self.ordinary.setChecked(config.ordinary)
        self.single.setChecked(config.single)
        self.advanced.setChecked(False)
        self.show_advanced()

    def read(self):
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
            ):
                values[key] = None
            else:
                value = number(field, field.accessibleName())
                values[key] = value / 100 if key in PERCENT else value
        draft = replace(
            preset(self.config.template),
            **values,
            venue=self.venue.currentText(),
            replay=self.file.text() if self.source.currentIndex() else "",
            route_kind=self.route_kind.currentText().lower(),
            ordinary=self.ordinary.isChecked(),
            single=self.single.isChecked(),
        )
        derived = draft.derive()
        automatic = ("buy_budget",) if draft.replay else ("max_qty", "buy_budget")
        return replace(
            draft, **{key: getattr(derived, key) for key in automatic if values[key] is None}
        )

    def go(self, index):
        self.pages.setCurrentIndex(index)
        mode = "REPLAY" if self.source.currentIndex() else "PAPER"
        self.step.setText(f"{mode} SETUP     /     {index + 1} OF 3")
        self.title.setText(("Choose a market", "Set your limits", "Review simulation")[index])
        self.error.hide()
        self.back.setText("Close" if index == 0 else "Back")
        self.next.setText(("Set limits", "Preview orders", "Start")[index])
        self.next.setShortcut(QKeySequence("Ctrl+Return"))
        self.next.setEnabled(index != 2)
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
            if self.source.currentIndex() and not (self.file.text() and self.permission.isChecked()):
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
            self.preview.setPlainText("Checking limits and simulated fills…")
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
        self.setWindowTitle("FIRO / USDT   ·   Paper desk")
        self.setStyleSheet(STYLE)
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 20, 1220), min(screen.height() - 48, 790))
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)
        self.mode = label("PAPER", "mode")
        self.status = label("Loading", "state")
        self.context = label("", "muted")
        self.utc = label("", "muted")
        self.emergency = button("Emergency stop all   F12", self.emergency_stop, "F12", "danger")
        layout.addLayout(
            row(
                label("FIRO / USDT", "title"),
                self.mode,
                self.status,
                self.context,
                None,
                self.utc,
                self.emergency,
            )
        )
        self.notice = label(style="warning", wrap=True)
        self.notice.hide()
        self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.notice)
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
        self.loss.setToolTip("Pause and reconcile first. Observe cannot simulate a sale.")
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
            markets.addWidget(label(name, "subhead"))
            markets.addWidget(sheet)
            if name == "Venues":
                sheet.setMaximumHeight(132)
                self.depth = Depth()
                markets.addWidget(self.depth, 1)
            else:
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
        self.keys.setEnabled(False)
        self.export.setEnabled(False)
        self.record.setEnabled(False)
        layout.addLayout(
            row(
                label("Offline only   /   Virtual funds", "muted"),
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
        QApplication.instance().removeEventFilter(self)
        self.timer.stop()
        self.beat.stop()
        super().closeEvent(event)

    def new_simulation(self):
        self.setup.reset(self.view.config, saved=not self.view.first_run)
        self.setup.show()

    def show_depth(self):
        # Give the order and venue tables priority on shorter laptop displays.
        self.depth.setVisible(
            bool(self.depth.sides) and self.tabs.height() >= 430 and self.tabs.width() >= 470
        )

    def poll(self):
        view = self.worker.poll()
        if view is None:
            return
        previous, self.view = self.view, view
        self.mode.setText(view.mode)
        self.status.setText(view.status)
        self.context.setText(f"{view.config.venue}  /  {view.config.template}")
        self.utc.setText(datetime.fromtimestamp(view.now / 1000, UTC).strftime("%d %b %H:%M:%S UTC"))
        self.notice.setText(view.message)
        self.notice.setVisible(bool(view.message))
        ready = view.status in ("Ready", "Stopped")
        if not previous and view.first_run and ready:
            self.new_simulation()
        elif not ready:
            self.setup.hide()
        if (
            self.setup.isVisible()
            and self.setup.pages.currentIndex() == 2
            and view.request_id == self.setup.request_id
            and view.preview_config == self.setup.draft
            and view.preview
        ):
            if self.setup.preview.toPlainText() != view.preview:
                self.setup.preview.setPlainText(view.preview)
            self.setup.next.setEnabled(view.valid)
        self.configure.setEnabled(ready)
        self.pause.setEnabled(view.status in ("Running", "Suspended"))
        self.resume.setEnabled(not view.at_end and view.status in ("Paused", "Suspended"))
        self.stop.setEnabled(view.status in ("Running", "Paused", "Suspended", "Hard stop"))
        self.review.setEnabled(view.status in ("Stopped", "Paused", "Hard stop"))
        self.loss.setEnabled(
            not view.at_end and view.config.template != "Observe" and view.status == "Paused"
        )
        self.record.setText("Stop recording" if view.recording else "Record locally")
        self.record.setEnabled(
            view.recording or (not view.at_end and view.status in ("Running", "Paused"))
        )
        self.export.setEnabled(view.status != "Error")
        self.keys.setEnabled(view.status != "Error")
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
                healthy = any(
                    r[0] == view.config.venue and r[1] == "Healthy"
                    for t in view.tables
                    if t.name == "Venues"
                    for r in t.rows
                )
                if healthy:
                    self.depth.display(view.config.venue, table.rows)
                else:
                    self.depth.sides = ()
                self.show_depth()
            if table.name == "Candidates":
                self.sheets[table.name].setMaximumHeight(46 + 26 * min(max(len(table.rows), 2), 4))
            self.sheets[table.name].display(table)

    def emergency_stop(self):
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
        message = (
            "Confirm you have reviewed the fills, limits and losses. "
            "This clears the buy streak. After a loss stop it also resets the "
            "loss reference to current marked equity. Resume separately."
        )
        if self.view.status == "Stopped" and self.view.at_end:
            message = (
                "Confirm you reviewed the final fills, limits and losses. If the last book "
                "cannot price the holdings, the loss stop will be archived without resetting "
                "equity. This replay stays stopped. You can start a fresh simulation."
            )
        if self.confirm(message):
            self.worker.send(Command("review"))

    def manage_keys(self):
        dialog = KeyDialog(self, self.worker.profile, self.view.config.venue, self.view.mode)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def loss_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{self.mode.text()}   /   Bounded loss simulation")
        layout = QVBoxLayout(dialog)
        dialog.setMinimumWidth(410)
        layout.addWidget(
            label(
                "This paper sale may go below the protected floor. Quantity and loss caps are "
                "cumulative for this session. A hedge can only reduce excess FIRO within five "
                "seconds of a mismatch.",
                "warning",
                True,
            )
        )
        form = QFormLayout()
        qty, price, loss = QLineEdit(), QLineEdit(), QLineEdit()
        form.addRow("Maximum FIRO", qty)
        form.addRow("Minimum USDT per FIRO", price)
        form.addRow("Maximum loss (USDT)", loss)
        layout.addLayout(form)
        confirm = QCheckBox("I allow this paper sale at a loss.")
        layout.addWidget(confirm)
        submit = button("Simulate sale", dialog.accept, style="danger")
        submit.setEnabled(False)
        confirm.toggled.connect(submit.setEnabled)
        layout.addLayout(row(button("Cancel", dialog.reject), None, submit))
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            try:
                cfg = replace(
                    self.view.config,
                    exit_confirmed=True,
                    exit_qty=number(qty, "quantity"),
                    exit_price=number(price, "minimum price"),
                    exit_loss=number(loss, "loss limit"),
                )
            except ValueError as exc:
                QMessageBox.warning(self, "Check loss limits", str(exc))
                return
            self.worker.send(Command("exit", cfg))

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
            "FIRO / USDT   /   Offline desk",
            f"All orders and balances are simulated.\n\n{limits}\n\n"
            "Pause and Stop cancel bot orders and retain inventory. A sleeping laptop cannot "
            "cancel orders. Loss limits cannot prevent further losses.\n\n"
            "F12   Emergency stop across all venues\n"
            "Ctrl+N   New simulation     Ctrl+Return   Next\n"
            "Ctrl+P   Pause     Ctrl+R   Resume\n"
            "Ctrl+K   Stop     Ctrl+E   Export\n"
            "Use Command on macOS in place of Ctrl.",
        )
