"""Local real-trading journal. No exchange requests or credentials."""

import csv
import os
from contextlib import closing, suppress
from datetime import UTC, datetime

from PySide6.QtCore import QDir, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .execution import OrderFilter, TradingError, order_records
from .model import TRADING_VENUES
from .risk import accounting_precision
from .trade_setup import button, label, number
from .venues import local_path

_PAGE = 50
_BASE = ("created_utc", "exchange", "side", "client_id", "order_id", "status", "resolved")
_ORDER = ("limit_usdt", "quantity_firo", "reported_firo", "settled_gross_usdt", "settled_fees")
_FILL = (
    "trade_id",
    "fill_utc",
    "price_usdt",
    "quantity_firo",
    "gross_usdt",
    "fee",
    "fee_asset",
    "role",
)


def _when(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M:%S")


def _reported(order):
    if order.filled is None or (not order.terminal and not order.filled and order.status == "Unknown"):
        return ""
    return number(order.filled)


def _fill_values(fill):
    seconds, ms = divmod(fill.time_ms, 1000)
    return (
        fill.trade_id,
        f"{_when(seconds)}.{ms:03d}",
        number(fill.price),
        number(fill.qty),
        number(fill.quote),
        number(fill.fee),
        fill.fee_asset,
        "Maker" if fill.maker else "Taker",
    )


def _csv_rows(record, fills):
    order = record.order
    base = (
        _when(record.created),
        order.venue,
        order.side,
        order.client_id,
        order.order_id,
        order.status,
        "yes" if order.terminal else "no",
    )
    if fills:
        for fill in record.fills:
            yield (*base, *_fill_values(fill))
        return
    fees = ", ".join(f"{number(value)} {asset}" for asset, value in order.fees)
    yield (
        *base,
        number(order.price),
        number(order.qty),
        _reported(order),
        number(order.gross) if order.gross is not None else "",
        (fees or "0") if order.gross is not None else "",
    )


def _safe_cell(text):
    # Even an otherwise valid exchange ID can start with a minus sign.
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def export_rows(profile, target, filters, *, fills=False):
    """Write all matching rows in bounded batches. Closing the generator cancels the export."""
    path = local_path(target)
    if path.suffix.lower() != ".csv":
        raise ValueError("Choose a new CSV file.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    created = os.fstat(fd)
    complete = False
    try:
        count = incomplete = 0
        with os.fdopen(fd, "w", encoding="utf8", newline="") as stream:
            out = csv.writer(stream)
            out.writerow((*_BASE, *(_FILL if fills else _ORDER)))
            with closing(order_records(profile, filters)) as records:
                for index, record in enumerate(records, 1):
                    # Open, manually reconciled and legacy orders can all lack
                    # complete executions. A confirmed zero-fill closure is complete.
                    if fills and record.order.gross is None:
                        incomplete += 1
                    for row in _csv_rows(record, fills):
                        out.writerow([_safe_cell(value) for value in row])
                        count += 1
                    if index % _PAGE == 0:
                        yield count
        complete = True
        return count, incomplete
    finally:
        if not complete:
            with suppress(OSError):
                if os.path.samestat(created, path.lstat()):
                    path.unlink()


def _table(name, headings):
    table = QTableWidget(0, len(headings))
    table.setAccessibleName(name)
    table.setHorizontalHeaderLabels(headings)
    table.setEditTriggers(QTableWidget.NoEditTriggers)
    table.setSelectionBehavior(QTableWidget.SelectRows)
    table.setSelectionMode(QTableWidget.SingleSelection)
    table.setHorizontalScrollMode(QTableWidget.ScrollPerPixel)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(27)
    table.horizontalHeader().setStretchLastSection(True)
    return table


def _display(table, rows, numeric):
    table.setRowCount(0)
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, text in enumerate(row):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            if j in numeric:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            table.setItem(i, j, item)
    table.resizeColumnsToContents()
    table.scrollToTop()


class TradeHistory(QDialog):
    def __init__(self, parent, profile, venue):
        super().__init__(parent)
        self.profile = profile
        self.page = 0
        self.records = ()
        self.writer = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._write_batch)
        self.setWindowTitle("FiroMM   /   Real order history")
        screen = self.screen().availableGeometry()
        self.resize(min(1050, screen.width() - 24), min(690, screen.height() - 56))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        title = QHBoxLayout()
        title.addWidget(label("Order history", "title"))
        title.addWidget(label("REAL", "realMode"))
        title.addStretch()
        title.addWidget(label("FIRO/USDT   ·   Local journal   ·   UTC", "muted"))
        layout.addLayout(title)
        filters = QHBoxLayout()
        layout.addLayout(filters)

        def selector(name, items):
            box = QComboBox()
            box.setAccessibleName(name)
            for text, data in items:
                box.addItem(text, data)
            filters.addWidget(box, 1)
            return box

        self.exchange = selector(
            "Exchange", [("All exchanges", None), *((v, v) for v in TRADING_VENUES)]
        )
        self.exchange.setCurrentText(venue)
        self.side = selector("Order side", [("Both sides", None), ("Buy", "buy"), ("Sell", "sell")])
        self.state = selector(
            "Reconciliation", [("All states", None), ("Unresolved", False), ("Closed", True)]
        )
        self.period = selector(
            "Order creation date in UTC",
            [("All dates", None), ("Today UTC", 1), ("Last 7 days", 7), ("Last 30 days", 30)],
        )
        self.selectors = (self.exchange, self.side, self.state, self.period)
        for box in self.selectors:
            box.currentIndexChanged.connect(self._filter)

        self.orders = _table(
            "Real orders",
            (
                "Created UTC",
                "Exchange",
                "Side",
                "Limit USDT",
                "Qty FIRO",
                "Filled FIRO",
                "Gross USDT",
                "Status",
            ),
        )
        self.orders.itemSelectionChanged.connect(self._select)
        layout.addWidget(self.orders, 3)
        pages = QHBoxLayout()
        self.position = label(style="muted", wrap=True)
        self.newer = button("Newer", lambda: self._load(self.page - 1))
        self.older = button("Older", lambda: self._load(self.page + 1))
        pages.addWidget(self.position, 1)
        pages.addWidget(self.newer)
        pages.addWidget(self.older)
        layout.addLayout(pages)

        details = QFrame()
        details.setObjectName("card")
        box = QVBoxLayout(details)
        ids = QHBoxLayout()
        self.identity = label(style="subhead", wrap=True)
        self.identity.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ids.addWidget(self.identity, 1)
        self.copy_ticket = button("Copy ticket", lambda: self._copy("client_id"))
        self.copy_order = button("Copy order ID", lambda: self._copy("order_id"))
        ids.addWidget(self.copy_ticket)
        ids.addWidget(self.copy_order)
        box.addLayout(ids)
        self.details = label(style="muted", wrap=True)
        box.addWidget(self.details)
        self.trades = _table(
            "Recorded fills",
            ("Trade ID", "Filled UTC", "Price USDT", "Qty FIRO", "Gross USDT", "Fee", "Asset", "Role"),
        )
        self.trades.setMaximumHeight(146)
        box.addWidget(self.trades, 1)
        layout.addWidget(details, 2)

        self.notice = label(style="muted", wrap=True)
        layout.addWidget(self.notice)
        actions = QHBoxLayout()
        self.orders_csv = button("Export orders CSV", lambda: self._export(False))
        self.fills_csv = button("Export fills CSV", lambda: self._export(True))
        self.cancel_export = button("Cancel export", self._cancel)
        self.cancel_export.hide()
        for widget in (self.orders_csv, self.fills_csv, self.cancel_export):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(button("Close", self.accept, "primary"))
        layout.addLayout(actions)
        self._filter()

    def _filter(self):
        venue, side, terminal, days = (box.currentData() for box in self.selectors)
        start = end = None
        if days:
            end = (int(datetime.now(UTC).timestamp()) // 86_400 + 1) * 86_400
            start = end - days * 86_400
        self.filters = OrderFilter(venue, side, terminal, start, end)
        self._load(0)

    def _load(self, page):
        self.page = page
        self.notice.setText(
            "Exports include every page matching the filters. Dates use order creation time. "
            "CSV files contain private trading details."
        )
        try:
            records = list(
                order_records(self.profile, self.filters, limit=_PAGE + 1, offset=page * _PAGE)
            )
        except TradingError:
            records = []
            self.notice.setText("Cannot read this journal. Check real orders directly on the exchange.")
        self.records = records[:_PAGE]
        rows = []
        for record in self.records:
            order = record.order
            rows.append(
                (
                    _when(record.created),
                    order.venue,
                    order.side.upper(),
                    number(order.price),
                    number(order.qty),
                    _reported(order) or "Unknown",
                    number(order.gross),
                    order.status if order.terminal else f"Unresolved · {order.status}",
                )
            )
        _display(self.orders, rows, (3, 4, 5, 6))
        for i, record in enumerate(self.records):
            color = "#7ae3cf" if record.order.side == "buy" else "#ff98ab"
            self.orders.item(i, 2).setForeground(QColor(color))
            if not record.order.terminal:
                self.orders.item(i, 7).setForeground(QColor("#ffcd86"))
        self.newer.setEnabled(page > 0)
        self.older.setEnabled(len(records) > _PAGE)
        self.position.setText(
            f"Page {page + 1}   ·   Newest first   ·   Select an order to see its fills."
            if rows
            else "No orders match these filters."
        )
        if rows:
            self.orders.selectRow(0)
        else:
            self._select()
        self.orders_csv.setEnabled(bool(rows))
        self.fills_csv.setEnabled(bool(rows))

    def _selected(self):
        indexes = self.orders.selectionModel().selectedRows()
        return self.records[indexes[0].row()] if indexes else None

    @accounting_precision
    def _select(self):
        record = self._selected()
        self.copy_order.setEnabled(bool(record and record.order.order_id))
        self.copy_ticket.setEnabled(bool(record))
        if not record:
            self.identity.setText("Recorded fills")
            self.identity.setToolTip("")
            self.details.clear()
            self.trades.setRowCount(0)
            return
        order = record.order
        # Long venue IDs should not force this window beyond the screen.
        short_id = self.identity.fontMetrics().elidedText(order.order_id or "—", Qt.ElideMiddle, 290)
        self.identity.setText(f"Ticket   {order.client_id}\nExchange order   {short_id}")
        self.identity.setToolTip(order.order_id)
        if order.filled is None:
            message = "Manual closure. Verify fills and fees directly on the exchange."
        elif order.awaiting_settlement:
            message = "Order closed. Fills or fee currency still need verification in Real trading."
        elif order.possibly_live:
            message = "Possibly live. Recorded fills can be incomplete. Check the exchange."
        elif order.gross is None:
            message = "Complete fill details are unavailable for this order."
        else:
            total = len(record.fills)
            message = f"{total} recorded fill{'s' if total != 1 else ''}   ·   {number(order.gross)} USDT gross"
            if order.filled:
                average = number(round(order.gross / order.filled, 12))
                message += f"   ·   Average price {average} USDT"
        self.details.setText(message)
        _display(self.trades, [_fill_values(fill) for fill in record.fills], (2, 3, 4, 5))
        self.trades.setColumnWidth(0, min(self.trades.columnWidth(0), 185))

    def _copy(self, field):
        record = self._selected()
        if record and (value := getattr(record.order, field)):
            QApplication.clipboard().setText(value)
            self.notice.setText("Copied local ticket." if field == "client_id" else "Copied order ID.")

    def _export(self, fills):
        kind = "fills" if fills else "orders"
        dialog = QFileDialog(self, f"Save matching {kind} to a new CSV", QDir.homePath(), "*.csv")
        dialog.setOptions(
            QFileDialog.DontUseNativeDialog
            | QFileDialog.DontUseCustomDirectoryIcons
            | QFileDialog.DontConfirmOverwrite
        )
        dialog.setSupportedSchemes(["file"])
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setDefaultSuffix("csv")
        dialog.selectFile(f"FiroMM-{kind}.csv")
        path = dialog.selectedFiles()[0] if dialog.exec() else ""
        dialog.deleteLater()
        if path:
            self.writer = export_rows(self.profile, path, self.filters, fills=fills)
            self._busy(True)
            self.timer.start(5)

    def _busy(self, busy):
        if busy:
            controls = (*self.selectors, self.newer, self.older, self.orders_csv, self.fills_csv)
            self.disabled = [widget for widget in controls if widget.isEnabled()]
        for widget in self.disabled:
            widget.setDisabled(busy)
        self.cancel_export.setVisible(busy)

    def _write_batch(self):
        try:
            count = next(self.writer)
        except StopIteration as result:
            count, incomplete = result.value
            message = f"Exported {count} row{'s' if count != 1 else ''}. Keep the CSV private."
            if incomplete:
                orders = "order" if incomplete == 1 else "orders"
                message += (
                    f" Fill or fee details may be incomplete for {incomplete} matching {orders}."
                    " Check the orders CSV."
                )
        except FileExistsError:
            message = "File already exists. Choose a new name to keep both files."
        except TradingError:
            message = "Could not verify the journal. Export stopped. Check trades on the exchange."
        except (OSError, ValueError):
            message = "Could not export. Choose a new local CSV filename and check the journal."
        else:
            self.notice.setText(f"Exporting…   {count} rows written.")
            return
        self.timer.stop()
        self.writer = None
        self._busy(False)
        self.notice.setText(message)

    def _cancel(self):
        if self.writer is not None:
            self.timer.stop()
            with suppress(OSError):
                self.writer.close()
            self.writer = None
            self._busy(False)
            self.notice.setText("Export cancelled.")

    def hideEvent(self, event):
        self._cancel()
        super().hideEvent(event)
