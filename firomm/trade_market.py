"""Display public depth separately from the immutable snapshots used to trade."""

import time
from collections import deque
from math import ceil
from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from .market_data import read_depth
from .model import TRADING_VENUES
from .reads import ReadError
from .refresh import access_refused
from .risk import accounting_precision, down, positive, up
from .theme import color, number_font, restyle
from .trade_form import FieldError, parse_field
from .trade_presets import (
    allow_price_feed,
    preferences,
    price_refused,
    refuse_price_feed,
    save_price_preference,
)
from .trade_setup import button, label, number

_POLL = 5
_LEVELS = 5
_WINDOWS = (60, 300, 900)
_LABELS = [f"{span // 60} min" for span in _WINDOWS]
_PRICES = {"lower": ("Floor", "buy"), "upper": ("Ceiling", "sell"), "limit": ("Limit", "warning")}


def feed_prompt(venue, *, paper=False, automatic=False):
    """Separate consent for this public feed from access to trading keys."""
    compare = venue == "Compare"
    sources = "MEXC and NonKYC" if compare else venue
    if compare:
        purpose = "Compare shows estimated routes only. It cannot read accounts or place orders."
    elif paper:
        purpose = "Orders and balances on the desk are simulated."
    else:
        purpose = (
            "You can use prices in your draft. This feed cannot access your account or place orders."
        )
    exclusions = (
        "Malaysia and all other restricted locations"
        if venue in ("MEXC", "Compare")
        else "all restricted locations"
    )
    approval = "I have Biconomy V3 API approval. " if venue == "Biconomy" else ""
    permission = "compare these feeds" if compare else "use this feed"
    scope = (
        f"Remember this choice for {venue} on this profile. Public prices will connect when "
        "you open setup, including at startup, and resume after account checks. "
        "Disconnect turns off auto-connect."
        if automatic
        else "This consent applies only to this connection."
    )
    return (
        f"{'Auto-connect' if automatic else 'Connect'} to {sources} for public FIRO/USDT prices? No API key is needed. "
        f"{purpose}\n\n"
        f"I confirm that I am eligible and outside {exclusions}. {approval}"
        f"I have permission to {permission} in this app under the current terms of {sources}. "
        "I will not record or redistribute the data.\n\n"
        f"{scope} If unsure, choose No."
    )


class MarketPlot(QWidget):
    """Depth bars show exchange quantities. Our price markers never add to them."""

    def __init__(self):
        super().__init__()
        self.setMinimumWidth(320)
        self.samples = deque(maxlen=200)
        self.span = 300
        self.draft = {}
        self.clear()

    def clear(self):
        self.samples.clear()
        self.trend = False
        self.levels = ()
        self.markers = set()
        self.lines = ()
        self.handles = {}
        self.trial = {}
        self.setAccessibleName("")
        self.setToolTip("")
        self.hide()

    def snapshot(self, bid, ask, bids, asks, *, at=None, tickets=(), bounds=None, checked=False):
        self.levels = (bids[:_LEVELS], asks[:_LEVELS])
        self.markers = {(t.side, t.price) for t in tickets}
        mid = (bid + ask) / 2
        # Order reports can arrive several times for the same market check.
        if at is not None and (not self.samples or at > self.samples[-1][0]):
            self.samples.append((at, mid))
        self.lines = ()
        if checked:
            lines = [(ask, "Best ask", "sell"), (mid, "Midpoint", "text"), (bid, "Best bid", "buy")]
            if bounds:
                lines.extend([(bounds[1], "Ceiling", "muted"), (bounds[0], "Floor", "muted")])
            for t in tickets:
                lines.append((t.price, "Your " + t.side, "buy" if t.side == "buy" else "sell"))
            self.lines = sorted(lines, reverse=True)
        self.describe()
        self._fit()
        self.show()
        self.update()

    def describe(self):
        description = [
            f"{side} {number(p)} USDT × {number(q)} FIRO"
            for side, levels in zip(("Bid", "Ask"), self.levels, strict=True)
            for p, q in levels
        ]
        description += [f"{title} {number(p)} USDT" for p, title, _ in self.lines]
        description += [f"Draft {_PRICES[key][0]} {number(p)} USDT" for key, p in self.draft.items()]
        self.setAccessibleName(". ".join(description))
        self.setToolTip("\n".join(description))

    def _draw(self, painter, x, y, width, text, role="text", *, right=False):
        painter.setPen(color(self, role))
        align = Qt.AlignRight if right else Qt.AlignLeft
        painter.drawText(QRectF(x, y, width, 17), align | Qt.AlignVCenter, text)

    def _chart(self, painter, w, h):
        def tint(alpha):
            shade = color(self, "text")
            shade.setAlpha(alpha)
            return shade

        end = self.samples[-1][0]
        data = [(at, value) for at, value in self.samples if at >= end - self.span]
        lo, hi = min(v for _, v in data), max(v for _, v in data)
        self._draw(painter, 0, 0, w, "Midpoint · USDT", "muted")
        limits = [p for _, p in self.markers]
        if limits:
            lo, hi = min(lo, *limits), max(hi, *limits)
        if self.draft:
            lo, hi = min(lo, *self.draft.values()), max(hi, *self.draft.values())
            padding = (hi - lo) / 4 or hi / 100
            lo, hi = lo - padding, hi + padding
        else:
            if hi not in limits:
                self._draw(painter, 0, 20, w, number(hi))
            if lo != hi and lo not in limits:
                self._draw(painter, 0, h - 35, w, number(lo), "muted")
        self._draw(painter, 0, h - 16, w, f"−{self.span // 60} min", "muted")
        self._draw(painter, 0, h - 16, w, "Latest", "muted", right=True)
        top, base = 41, h - 40

        def ordinate(price):
            return base - (base - top) * (float((price - lo) / (hi - lo)) if hi != lo else 0.5)

        prices = self.draft | self.trial
        if prices:
            self.per_pixel = (hi - lo) / (base - top)
            self.handles = {key: ordinate(price) for key, price in prices.items()}
            if len(self.handles) == 2:
                start = self.handles["upper"]
                painter.fillRect(QRectF(0, start, w, self.handles["lower"] - start), tint(22))
        painter.setPen(color(self, "line"))
        for y in (top, (base + top) // 2, base):
            painter.drawLine(0, y, int(w), y)
        previous = None
        painter.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, top, 0, base)
        gradient.setColorAt(0, tint(72))
        gradient.setColorAt(1, tint(3))
        painter.setPen(color(self, "text"))
        max_gap = 30 if self.lines else 2.5 * _POLL
        for at, value in data:
            x = 3 + (w - 6) * (1 - (end - at) / self.span)
            y = ordinate(value)
            point = QPointF(x, y)
            if previous is not None and at - previous[0] <= max_gap:
                last = previous[1]
                area = QPainterPath(last)
                area.lineTo(point)
                area.lineTo(x, base)
                area.lineTo(last.x(), base)
                painter.fillPath(area, gradient)
                painter.drawLine(last, point)
            else:
                painter.drawEllipse(point, 1.5, 1.5)
            previous = at, point
        painter.setBrush(color(self, "text"))
        painter.drawEllipse(point, 2.5, 2.5)
        if len(data) == 1 and not self.draft and not self.markers:
            self._draw(painter, 0, top + 8, w, "Collecting samples…", "muted")
        # Current limits are references, not a time series of historical orders.
        # Label opposite sides of the lines even for a one-tick spread.
        for side, price in self.markers:
            y = ordinate(price)
            ink = color(self, side)
            painter.setPen(QPen(ink, 1, Qt.DashLine))
            painter.drawLine(QPointF(0, y), QPointF(w - 7, y))
            painter.setPen(ink)
            painter.setBrush(ink)
            painter.drawEllipse(QPointF(w - 7, y), 3, 3)
            text = f"Your {side}  {number(price)}"
            width = painter.fontMetrics().horizontalAdvance(text) + 6
            label_y = y - 20 if side == "sell" else y + 3
            painter.fillRect(QRectF(w - width, label_y, width, 17), color(self, "panel"))
            self._draw(painter, 0, label_y, w, text, side, right=True)
        for key, y in self.handles.items():
            title, role = _PRICES[key]
            painter.setPen(color(self, role))
            painter.drawLine(QPointF(0, y), QPointF(w, y))
            painter.setBrush(color(self, role))
            painter.drawEllipse(QPointF(w - 5 if key == "upper" else 5, y), 4, 4)
            text = f"{title}  {number(prices[key])}"
            width = min(w, painter.fontMetrics().horizontalAdvance(text) + 6)
            x, y = w - width if key == "upper" else 0, y + 3 if key == "lower" else y - 20
            painter.fillRect(QRectF(x, y, width, 17), color(self, "panel"))
            self._draw(painter, x + 3, y, width - 5, text, role)

    def _fit(self):
        """Measure both panes before laying out paint and click targets.

        Stack the book below the chart when a price would be clipped. Even
        full-precision quantities fit on a separate line at minimum width.
        """
        font = number_font(self)
        font.setPixelSize(12)
        self._font = font
        advance = QFontMetrics(font).horizontalAdvance
        depth = [level for levels in self.levels for level in levels]
        price = max(advance("Price · USDT"), *(advance(number(p)) for p, _ in depth)) + 6
        qty = max(advance("FIRO"), *(advance(number(q)) for _, q in depth)) + 6
        self._side_width = advance("Side") + 12
        book_min = self._side_width + price + 12 + qty
        levels = self.lines and not (self.trend and self.samples)
        if levels:
            chart_min = max(
                advance("Price levels · USDT"),
                max(advance(name) for _, name, _ in self.lines)
                + 16
                + max(advance(number(p)) for p, _, _ in self.lines),
            )
        else:
            # Keep enough room for a full precision draft price during a drag.
            chart_min = advance("Ceiling  999999999999.999999999999") + 10
        w = self.width()
        stacked = w < chart_min + 24 + book_min
        self._chart_width = w if stacked else max(chart_min, min(int(w * 0.48), w - 24 - book_min))
        self._chart_height = 24 + 24 * len(self.lines) if levels else 228
        self._book_left = 0 if stacked else self._chart_width + 24
        self._book_top = self._chart_height + 12 if stacked else 0
        self._wrap_qty = w < book_min
        self._row = 40 if self._wrap_qty else 20
        space = w - self._book_left - self._side_width
        self._price_width = space if self._wrap_qty else max(price, min(space // 2, space - 12 - qty))
        height = max(self._chart_height, self._book_top + 28 + len(depth) * self._row)
        if self.minimumHeight() != height:
            self.setFixedHeight(height)

    def resizeEvent(self, event):
        if self.levels:
            self._fit()
        super().resizeEvent(event)

    def _price_rect(self, side, index):
        middle = self._book_top + 24 + len(self.levels[1]) * self._row
        y = middle - (index + 1) * self._row if side else middle + 4 + index * self._row
        return QRectF(self._book_left + self._side_width, y, self._price_width, 19)

    def _book(self, painter):
        left, top, w = self._book_left, self._book_top, self.width()
        start = left + self._side_width
        end = start + self._price_width
        self._draw(painter, left, top, self._side_width, "Side", "muted")
        self._draw(painter, start, top, self._price_width, "Price · USDT", "muted", right=True)
        if not self._wrap_qty:
            self._draw(painter, end, top, w - end, "FIRO", "muted", right=True)
        peak = max(q for levels in self.levels for _, q in levels)
        for side, levels in enumerate(self.levels):
            role, title = ("sell", "Ask") if side else ("buy", "Bid")
            fill = color(self, "ask_fill" if side else "bid_fill")
            for i, (price, qty) in enumerate(levels):
                rect = self._price_rect(side, i)
                y = rect.y()
                length = (w - start) * float(qty / peak)
                painter.fillRect(QRectF(w - length, y, length, self._row - 1), fill)
                if (role, price) in self.markers:
                    painter.fillRect(QRectF(start - 7, y, 3, self._row - 1), color(self, role))
                self._draw(painter, left, y, self._side_width, title, role)
                self._draw(painter, start, y, rect.width(), number(price), role, right=True)
                if self._wrap_qty:
                    self._draw(painter, left, y + 20, w - left, number(qty) + " FIRO", right=True)
                else:
                    self._draw(painter, end, y, w - end, number(qty), right=True)
        painter.setPen(color(self, "line"))
        middle = top + 26 + len(self.levels[1]) * self._row
        painter.drawLine(left, middle, w, middle)
        if left:
            painter.drawLine(left - 12, 0, left - 12, self.height())
        else:
            painter.drawLine(0, top - 6, w, top - 6)

    def paintEvent(self, event):
        if not self.levels:
            return
        with QPainter(self) as painter:
            painter.setFont(self._font)
            width = self._chart_width
            if self.lines and not (self.trend and self.samples):
                self._draw(painter, 0, 0, width, "Price levels · USDT", "muted")
                for i, (price, title, role) in enumerate(self.lines):
                    y = 24 + i * 24
                    if title.startswith("Your "):
                        fill = "bid_fill" if role == "buy" else "ask_fill"
                        painter.fillRect(QRectF(0, y - 3, width, 23), color(self, fill))
                    self._draw(painter, 0, y, width, title, role)
                    self._draw(painter, 0, y, width, number(price), role, right=True)
            elif self.samples:
                self._chart(painter, width, self._chart_height)
            self._book(painter)


class DraftPlot(MarketPlot):
    """Only the opt-in public plot can request a local price edit."""

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.setMouseTracking(True)
        self.cancel()

    def cancel(self):
        self.press = None
        self.unsetCursor()
        if self.trial:
            self.trial.clear()
            self.update()

    def _hit(self, pos):
        if not self.panel.live_tick():
            return None
        for side, levels in enumerate(self.levels):
            for i, (price, _) in enumerate(levels):
                if self._price_rect(side, i).contains(pos):
                    key = ("lower", "upper")[side] if self.panel.paired else "limit"
                    return key, price
        width = self._chart_width
        if 0 <= pos.x() <= width:
            hits = [key for key, y in self.handles.items() if abs(pos.y() - y) <= 10]
            if hits:
                # Opposite ends stay selectable even when the two edges nearly coincide.
                return hits[-1 if pos.x() > width / 2 else 0], None
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.press = self._hit(event.position())
            self.start_y = event.position().y()

    @accounting_precision
    def _drag(self, pos):
        key, _ = self.press
        delta = round(self.start_y - max(41, min(self._chart_height - 40, pos.y())))
        tick = self.panel.live_tick()
        if (
            not tick
            or abs(delta) < 2
            or not 0 <= pos.x() < self._chart_width
            or not 0 <= pos.y() < self._chart_height
        ):
            return {}
        price = down(self.draft[key] + self.per_pixel * delta + tick / 2, tick)
        return {key: price} if self.panel.valid({key: price}) else {}

    def mouseMoveEvent(self, event):
        if self.press and self.press[1] is None:
            self.trial = self._drag(event.position())
            self.update()
        else:
            hit = self._hit(event.position())
            if hit:
                self.setCursor(Qt.SizeVerCursor if hit[1] is None else Qt.PointingHandCursor)
            else:
                self.unsetCursor()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or not self.press:
            return
        key, price = self.press
        edits = {}
        if price is None:
            edits = self._drag(event.position())
        elif self._hit(event.position()) == self.press:
            edits = {key: price}
        self.cancel()
        self.panel.apply_prices(edits)


def _read(venue, stop, output, profile=None):
    """Worker owns no Qt objects, account state or credentials."""
    try:
        rules = []
        book = read_depth(venue, stop, on_rules=rules.append)
        if not stop.is_set():
            output.put((venue, stop, book, rules[0] if rules else None, None))
    except ReadError as exc:
        if access_refused(exc.status):
            refuse_price_feed(profile, venue)
        output.put((venue, stop, None, None, (exc.status, exc.retry_after)))
    except Exception:  # noqa: BLE001 - never display raw transport errors
        output.put((venue, stop, None, None, (0, 0)))


class MarketPanel(QFrame):
    """One in-flight request. Only venue restrictions survive a cancelled connection."""

    rules_changed = Signal(object)
    prices_edited = Signal(dict)

    def __init__(self, profile=None, *, prefs=None):
        super().__init__()
        self.profile = profile
        if prefs is None:
            prefs = preferences(profile) if profile is not None else {}
        self.auto_venues = set(prefs.get("auto_prices", ()))
        self.paused = set()
        self.retry_at = {}
        self.output = Queue()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 12, 8)
        box.setSpacing(5)
        row = QHBoxLayout()
        self.state = label(style="muted", wrap=True)
        self.window_size = QComboBox()
        self.window_size.setAccessibleName("Midpoint chart window")
        self.window_size.addItems(_LABELS)
        self.window_size.setCurrentIndex(1)
        self.window_size.currentIndexChanged.connect(self._span)
        self.toggle = button("Connect prices", self.toggle_feed)
        self.toggle.setToolTip(
            "Read public FIRO/USDT depth without using the vault. Trading always checks independently."
        )
        self.auto_connect = QCheckBox("Auto-connect")
        self.auto_connect.setToolTip(
            "Connect public prices whenever this exchange opens in setup. "
            "No key needed. Disconnect turns this off."
        )
        self.auto_connect.clicked.connect(self._auto_clicked)
        box.addWidget(self.state)
        row.addWidget(self.auto_connect)
        row.addStretch()
        row.addWidget(self.window_size)
        row.addWidget(self.toggle)
        box.addLayout(row)
        self.save_warning = label(
            "Could not save auto-connect. The previous setting may return on restart.",
            "warning",
            wrap=True,
        )
        self.save_warning.hide()
        box.addWidget(self.save_warning)
        self.ticker = label(style="subhead", wrap=True)
        self.ticker.setFont(number_font(self.ticker))
        box.addWidget(self.ticker)
        self.mode = ""
        self.draft_venue = ""
        self.instruction = ""
        self.paired = False
        self.prices = {}
        self.plot = DraftPlot(self)
        box.addWidget(self.plot)
        self.tools = QWidget()
        self.tools.setStyleSheet("QPushButton { padding: 5px 4px; }")
        row = QHBoxLayout(self.tools)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.hint = label(style="muted", wrap=True)
        row.addWidget(self.hint, 1)
        self.presets = {}
        for pct in (2, 5, 10):
            item = button(f"±{pct}%", lambda _, p=pct: self.apply_prices(self._range(p)))
            item.setMinimumWidth(52)
            item.setToolTip(
                f"Set draft floor and ceiling {pct}% either side of the midpoint, rounded out to the tick."
            )
            self.presets[pct] = item
            row.addWidget(item)
        self.recenter = button("Recenter", lambda: self.apply_prices(self._range()))
        self.recenter.setToolTip(
            "Move the current range to the nearest midpoint without changing its width."
        )
        row.addWidget(self.recenter)
        box.addWidget(self.tools)
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.tick)
        self.venue = ""
        self.thread = None
        self.stop = None
        self.disconnect_feed()

    def set_draft(self, mode, values):
        """Mirror valid price fields. Only explicit gestures can send edits back."""
        self.paired = mode == "Two-sided range"
        prices = {}
        for key in ("lower", "upper") if self.paired else ("limit",):
            try:
                prices[key] = parse_field(key, values.get(key, ""), mode)
            except FieldError:
                pass
        if self.draft_venue == self.venue and self.mode == mode and self.prices == prices:
            return
        self.draft_venue = self.venue
        self.mode, self.prices = mode, prices
        self.plot.cancel()
        self.plot.handles.clear()
        self.plot.draft = prices if self._ordered(prices) else {}
        if self.plot.levels:
            self.plot.describe()
            self.plot.update()
        target = {"Buyback": "buy ceiling", "Liquidation": "sell floor"}.get(mode, "limit")
        self.instruction = (
            "Click prices or drag edges"
            if self.paired
            else f"Click a bid or ask price to set your draft {target}."
        )
        self.hint.setToolTip("A bid sets the floor. An ask sets the ceiling." if self.paired else "")
        self._tools()

    def live_tick(self):
        """Recheck the book deadline at the gesture, even between timer ticks."""
        now = time.monotonic()
        if (
            self.mode
            and self.stop
            and not self.stop.is_set()
            and self.book
            and self.isVisible()
            and self.isEnabled()
            and not self.window().isMinimized()
            and not self.retry
            and self.book.venue == self.venue == self.draft_venue
            and self.book.healthy
            and self.book.at <= now * 1000 < self.book.valid_until
            and abs(time.time() - now - self.offset) <= 3
        ):
            return self.increment
        return None

    @staticmethod
    def _ordered(prices):
        return "lower" not in prices or "upper" not in prices or prices["lower"] < prices["upper"]

    @accounting_precision
    def valid(self, edits):
        return bool(
            self.increment
            and edits
            and self._ordered(self.prices | edits)
            and all(0 < p < 10**12 and not p % self.increment for p in edits.values())
        )

    def apply_prices(self, edits):
        edits = {key: price for key, price in edits.items() if self.prices.get(key) != price}
        if self.live_tick() and self.valid(edits):
            self.prices_edited.emit({key: number(price) for key, price in edits.items()})

    @accounting_precision
    def _range(self, pct=None):
        tick = self.increment
        if not self.paired or not tick:
            return {}
        mid = self.book.mid
        if pct:
            lower = down(mid * (100 - pct) / 100, tick)
            upper = up(mid * (100 + pct) / 100, tick)
        elif len(self.prices) == 2 and self.valid(self.prices):
            width = self.prices["upper"] - self.prices["lower"]
            lower = down(mid - width / 2 + tick / 2, tick)
            upper = lower + width
        else:
            return {}
        return {"lower": lower, "upper": upper}

    def _tools(self):
        self.tools.setVisible(bool(self.mode and self.book))
        live = bool(self.live_tick())
        pending = "Chart paused" if self.increment else "Tick size unavailable"
        pending += ". Type prices manually."
        self.hint.setText(self.instruction if live else pending)
        self.plot.setAccessibleDescription(self.hint.text() + " " + self.hint.toolTip())
        for pct, item in [*self.presets.items(), (None, self.recenter)]:
            item.setVisible(self.paired)
            item.setEnabled(live and self.valid(self._range(pct)))
        if not live:
            self.plot.cancel()

    def _span(self, index):
        self.plot.cancel()
        self.plot.span = _WINDOWS[index]
        self.plot.update()

    def disconnect_feed(self, reason="Public FIRO/USDT order book   ·   No API key required"):
        if self.stop:
            self.stop.set()
        self.stop = None
        self.timer.stop()
        self.book = None
        self.increment = None
        self._tools()
        self.rules_until = None
        self.plot.clear()
        self.window_size.hide()
        self.ticker.clear()
        self.ticker.hide()
        self.state.setText(reason)
        self.toggle.setText("Connect prices")
        self.rules_changed.emit(None)

    def _can_connect(self):
        return (
            self.venue in TRADING_VENUES
            and self.isVisible()
            and self.isEnabled()
            and not self.window().isMinimized()
        )

    def _confirm(self, *, automatic):
        venue = self.venue
        connection = self.stop
        answer = QMessageBox.question(
            self,
            "Public market data",
            feed_prompt(venue, automatic=automatic),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return (
            answer == QMessageBox.Yes
            and venue == self.venue
            and self.stop is connection
            and self._can_connect()
        )

    def _set_auto(self, venue, enabled):
        if venue == self.venue:
            self.auto_connect.setChecked(enabled)
        if enabled == (venue in self.auto_venues):
            return
        if enabled:
            self.auto_venues.add(venue)
        else:
            self.auto_venues.discard(venue)
        if self.profile is not None:
            self.save_warning.setVisible(not save_price_preference(self.profile, self.auto_venues))

    def _auto_clicked(self, checked):
        if not checked:
            self.disconnect_feed()
            self._set_auto(self.venue, False)
        elif self._can_connect() and self._confirm(automatic=True):
            if self.profile is not None:
                allow_price_feed(self.profile, self.venue)
            self._set_auto(self.venue, True)
            self._start()
        else:
            self.auto_connect.setChecked(self.venue in self.auto_venues)

    def toggle_feed(self):
        if self.stop:
            self.disconnect_feed()
            self._set_auto(self.venue, False)
        elif self._can_connect():
            if self.venue in self.auto_venues and not price_refused(self.profile, self.venue):
                self._start()
            elif self._confirm(automatic=False):
                if self.profile is not None:
                    allow_price_feed(self.profile, self.venue)
                self._start()

    def pause_feed(self):
        """An explicit stop suppresses auto-connect until a new setup visit or manual restart."""
        self.paused.add(self.venue)
        self.disconnect_feed("Prices paused · Connect prices to resume")

    def resume_feed(self):
        if self.venue in self.auto_venues:
            if self.venue in self.paused:
                self.state.setText("Prices paused · Connect prices to resume")
            else:
                self._start()

    def showEvent(self, event):
        super().showEvent(event)
        self.auto_connect.setChecked(self.venue in self.auto_venues)
        self.resume_feed()

    def _start(self):
        if self.stop or not self._can_connect():
            return
        if price_refused(self.profile, self.venue):
            self._set_auto(self.venue, False)
            self.state.setText("Market unavailable · Check exchange access")
            return
        self.paused.discard(self.venue)
        self.connected_venue = self.venue
        self.stop = Event()
        self.next_read = self.retry_at.get(self.venue, 0)
        self.offset = time.time() - time.monotonic()
        self.retry = self.next_read > time.monotonic()
        self.toggle.setText("Disconnect")
        self.timer.start()
        self.tick()

    def tick(self):
        if not self.stop:
            return
        now = time.monotonic()
        if abs(time.time() - now - self.offset) > 3:
            self.pause_feed()
            return
        if self.connected_venue != self.venue or not self._can_connect():
            self.disconnect_feed()
            return
        if price_refused(self.profile, self.venue):
            self._set_auto(self.venue, False)
            self.disconnect_feed("Market unavailable · Check exchange access")
            return
        # A private check may have interrupted the last price request. Inspect
        # its access result before allowing another worker to start.
        idle = self.thread is None or not self.thread.is_alive()
        try:
            venue, token, book, rules, error = self.output.get_nowait()
        except Empty:
            pass
        else:
            if error:
                status, delay = error
                # New explicit consent can retire an already queued refusal.
                # A later refusal sets the profile flag again in the worker.
                if access_refused(status) and (
                    self.profile is None or token is self.stop or price_refused(self.profile, venue)
                ):
                    self._set_auto(venue, False)
                    if venue == self.venue:
                        self.disconnect_feed("Market unavailable · Check exchange access")
                        return
                elif token is self.stop or delay:
                    self.retry_at[venue] = now + max(10, delay or 0)
                    if venue == self.venue:
                        self.retry = True
                        self.next_read = self.retry_at[venue]
            elif token is not self.stop:
                pass  # Never accept prices or rules from a previous connection.
            elif book.venue == self.venue and book.healthy and book.at <= now * 1000 < book.valid_until:
                self.retry = False
                self.book = book
                self.increment = rules.tick if rules and positive(rules.tick) else None
                self.plot.cancel()
                # The price expires before our next poll. Keep the instrument's
                # size step between polls so the budget estimate stays steady.
                self.rules_until = now + 2 * _POLL
                self.rules_changed.emit(rules)
                bid, ask = book.bids[0][0], book.asks[0][0]
                spread = (ask - bid) * 100 / book.mid
                self.ticker.setText(
                    f"Bid {number(bid)}    Ask {number(ask)}    Mid {number(book.mid)}    Spread {number(round(spread, 4))}%"
                )
                self.ticker.show()
                self.window_size.show()
                self.plot.snapshot(bid, ask, book.bids, book.asks, at=book.at / 1000)
            else:
                self.retry = True
        if idle and now >= self.next_read:
            self.thread = Thread(
                target=_read,
                args=(self.venue, self.stop, self.output, self.profile),
                name="public-depth",
                daemon=True,
            )
            try:
                self.thread.start()
            except RuntimeError:
                self.disconnect_feed("Could not start market updates")
                return
            self.next_read = now + _POLL
        fresh = False
        if self.book is None:
            state = "Connecting…" if not self.retry else "No fresh data"
        else:
            age = max(0, int(now - self.book.at / 1000))
            fresh = now * 1000 < self.book.valid_until and not self.retry
            if self.rules_until is not None and (now >= self.rules_until or self.retry):
                self.rules_until = None
                self.rules_changed.emit(None)
            state = f"Live · {age}s ago" if fresh else f"Stale {age}s"
            style = "subhead" if fresh else "muted"
            if self.ticker.objectName() != style:
                self.ticker.setObjectName(style)
                restyle(self.ticker)
        if self.retry or (self.book and not fresh):
            seconds = ceil(self.next_read - now)
            reading = self.thread is not None and self.thread.is_alive()
            if self.retry:
                state += " · retrying…" if reading or seconds <= 0 else f" · retry in {seconds}s"
            else:
                state += " · refreshing…" if reading or seconds <= 0 else f" · refresh in {seconds}s"
        self.state.setText(f"{self.venue} · {state}")
        self._tools()

    def hideEvent(self, event):
        self.disconnect_feed()
        super().hideEvent(event)


class CheckedMarket(QFrame):
    """Display only the checked prices that accompanied this plan or progress report."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        self.heading = label(style="subhead", wrap=True)
        self.plot = MarketPlot()
        self.view = QComboBox()
        self.view.setAccessibleName("Session price levels or midpoint chart window")
        self.view.addItems(["Levels", *_LABELS])
        self.view.currentIndexChanged.connect(self._view_changed)
        row = QHBoxLayout()
        row.addWidget(self.heading, 1)
        row.addWidget(self.view)
        box.addLayout(row)
        self.impact = label(wrap=True)
        self.legend = label(
            "Depth shows up to five external levels per side. Your orders are shown separately.",
            "muted",
            wrap=True,
        )
        for item in (self.impact, self.legend, self.plot):
            box.addWidget(item)
        self.hide()

    def _view_changed(self, index):
        self.plot.trend = index > 0
        if index:
            self.plot.span = _WINDOWS[index - 1]
        if self.plot.levels:
            self.plot._fit()
        self.plot.update()

    def clear(self):
        self.view.setCurrentIndex(0)
        self.plot.clear()
        self.impact.clear()
        self.hide()

    @accounting_precision
    def show_orders(self, plan, book, tickets, *, review=None):
        if not (book and book.venue == plan.venue and book.healthy and book.bids and book.asks):
            self.clear()
            return
        bid, ask = book.bids[0][0], book.asks[0][0]
        bounds = (plan.lower, plan.upper) if plan.paired else None
        self.view.setVisible(review is None)
        self.plot.snapshot(
            bid,
            ask,
            book.bids,
            book.asks,
            at=book.at / 1000 if review is None else None,
            tickets=tickets,
            bounds=bounds,
            checked=True,
        )
        spread = (ask - bid) * 100 / book.mid
        title = "Proposed" if review is not None else "Tracked"
        self.heading.setText(
            f"{title} prices   /   Last external book   ·   Spread {number(round(spread, 4))}%"
        )
        self.impact.setVisible(review is not None)
        if review is not None:
            gross = sum(t.qty * t.price for t in tickets)
            room = plan.limits.daily_usdt - review.used - gross
            lines = [
                f"First orders at limits   ·   Fee allowance {number(gross * plan.fee_pct / 100)} USDT equivalent   ·   {number(room)} USDT daily turnover left after reservation"
            ]
            for t in tickets:
                buy = t.side == "buy"
                held = review.firo + (t.qty if buy else -t.qty)
                crosses = t.price >= ask if buy else t.price <= bid
                note = "   ·   May fill immediately" if crosses else ""
                lines.append(
                    f"{t.side.capitalize()} alone fills   →   {number(held)} FIRO held before fees{note}"
                )
            self.impact.setText(
                "\n".join(lines)
                if tickets
                else "Waiting for a tradable first order. Nothing to reserve yet."
            )
        self.show()
