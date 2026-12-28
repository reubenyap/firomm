"""Display public depth separately from the immutable snapshots used to trade."""

import time
from collections import deque
from queue import Empty, Queue
from threading import Event, Thread

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from .market_data import read_depth
from .reads import ReadError
from .refresh import access_refused
from .risk import accounting_precision, down, positive, up
from .trade_form import FieldError, parse_field
from .trade_setup import button, label, number

_BUY, _SELL = "#7ae3cf", "#ff98ab"
_MUTED, _TEXT, _LINE = "#afbed0", "#edf2f8", "#334354"
_POLL = 5
_LEVELS = 5
_WINDOWS = (60, 300, 900)
_LABELS = [f"{span // 60} min" for span in _WINDOWS]
_PRICES = {"lower": ("Floor", _BUY), "upper": ("Ceiling", _SELL), "limit": ("Limit", "#ffcd86")}


def feed_prompt(venue, *, paper=False):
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
    return (
        f"Connect to {sources} for public FIRO/USDT prices? No API key is needed. "
        f"{purpose}\n\n"
        f"I confirm that I am eligible and outside {exclusions}. {approval}"
        f"I have permission to {permission} in this app under the current terms of {sources}. "
        "I will not record or redistribute the data.\n\n"
        "If unsure, choose No. This consent applies only to this connection."
    )


def _draw(painter, x, y, width, text, color=_TEXT, *, right=False):
    painter.setPen(QColor(color))
    align = Qt.AlignRight if right else Qt.AlignLeft
    rect = QRectF(x, y, width, 17)
    painter.drawText(
        rect, align | Qt.AlignVCenter, painter.fontMetrics().elidedText(text, Qt.ElideRight, int(width))
    )


class MarketPlot(QWidget):
    """Depth bars show exchange quantities. Our price markers never add to them."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(205)
        self.setMaximumHeight(240)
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
            lines = [(ask, "Best ask", _SELL), (mid, "Midpoint", _TEXT), (bid, "Best bid", _BUY)]
            if bounds:
                lines.extend([(bounds[1], "Ceiling", _MUTED), (bounds[0], "Floor", _MUTED)])
            for t in tickets:
                lines.append((t.price, "Your " + t.side, _BUY if t.side == "buy" else _SELL))
            self.lines = sorted(lines, reverse=True)
        self.describe()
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

    def _chart(self, painter, w, h):
        end = self.samples[-1][0]
        data = [(at, value) for at, value in self.samples if at >= end - self.span]
        lo, hi = min(v for _, v in data), max(v for _, v in data)
        _draw(painter, 0, 0, w, "Midpoint · USDT", _MUTED)
        if self.draft:
            lo, hi = min(lo, *self.draft.values()), max(hi, *self.draft.values())
            padding = (hi - lo) / 4 or hi / 100
            lo, hi = lo - padding, hi + padding
        else:
            _draw(painter, 0, 20, w, number(hi))
            _draw(painter, 0, h - 35, w, number(lo) if lo != hi else "", _MUTED)
        _draw(painter, 0, h - 16, w, f"−{self.span // 60} min", _MUTED)
        _draw(painter, 0, h - 16, w, "Latest", _MUTED, right=True)
        top, base = 41, h - 40

        def ordinate(price):
            return base - (base - top) * (float((price - lo) / (hi - lo)) if hi != lo else 0.5)

        prices = self.draft | self.trial
        if prices:
            self.per_pixel = (hi - lo) / (base - top)
            self.handles = {key: ordinate(price) for key, price in prices.items()}
            if len(self.handles) == 2:
                start = self.handles["upper"]
                painter.fillRect(
                    QRectF(0, start, w, self.handles["lower"] - start), QColor(122, 227, 207, 22)
                )
        painter.setPen(QColor(_LINE))
        for y in (top, (base + top) // 2, base):
            painter.drawLine(0, y, int(w), y)
        previous = None
        painter.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, top, 0, base)
        gradient.setColorAt(0, QColor(122, 227, 207, 72))
        gradient.setColorAt(1, QColor(122, 227, 207, 3))
        for at, value in data:
            x = 3 + (w - 6) * (1 - (end - at) / self.span)
            y = ordinate(value)
            point = QPointF(x, y)
            painter.setPen(QColor(_BUY))
            max_gap = 30 if self.lines else 2.5 * _POLL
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
        painter.setBrush(QColor(_BUY))
        painter.drawEllipse(point, 2.5, 2.5)
        if len(data) == 1 and not self.draft:
            _draw(painter, 0, top + 8, w, "Collecting samples…", _MUTED)
        for key, y in self.handles.items():
            title, color = _PRICES[key]
            painter.setPen(QColor(color))
            painter.drawLine(QPointF(0, y), QPointF(w, y))
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(w - 5 if key == "upper" else 5, y), 4, 4)
            text = f"{title}  {number(prices[key])}"
            width = min(w, painter.fontMetrics().horizontalAdvance(text) + 6)
            x, y = w - width if key == "upper" else 0, y + 3 if key == "lower" else y - 20
            painter.fillRect(QRectF(x, y, width, 17), QColor(25, 33, 43, 224))
            _draw(painter, x + 3, y, width - 5, text, color)

    def _price_rect(self, side, index):
        middle = (self.height() + 21) // 2
        height = (self.height() - 25) // (2 * _LEVELS)
        y = middle - 2 - (index + 1) * height if side else middle + 2 + index * height
        left = int(self.width() * 0.48) + 12
        return QRectF(left, y, (self.width() - left) * 0.55, height - 1)

    def paintEvent(self, event):
        if not self.levels:
            return
        painter = QPainter(self)
        try:
            font = painter.font()
            font.setPixelSize(12)
            painter.setFont(font)
            w, h = self.width(), self.height()
            split = int(w * 0.48)
            if self.lines and not (self.trend and self.samples):
                _draw(painter, 0, 0, split - 12, "Price levels · USDT", _MUTED)
                for i, (price, title, color) in enumerate(self.lines):
                    y = 24 + i * min(29, (h - 26) // len(self.lines))
                    _draw(painter, 0, y, split * 0.48, title, color)
                    _draw(painter, split * 0.48, y, split * 0.52 - 12, number(price), color, right=True)
            elif self.samples:
                self._chart(painter, split - 15, h)
            left = split + 12
            width = w - left
            painter.setPen(QColor(_LINE))
            painter.drawLine(split, 0, split, h)
            _draw(painter, left, 0, width * 0.6, "Price · USDT", _MUTED)
            _draw(painter, left + width * 0.6, 0, width * 0.4, "FIRO", _MUTED, right=True)
            peak = max(q for levels in self.levels for _, q in levels)
            middle = (h + 21) // 2
            for side, levels in enumerate(self.levels):
                for i, (price, qty) in enumerate(levels):
                    rect = self._price_rect(side, i)
                    y = rect.y()
                    length = width * float(qty / peak)
                    painter.fillRect(
                        QRectF(w - length, y, length, rect.height()),
                        QColor("#20443f" if side == 0 else "#482e3b"),
                    )
                    color = _SELL if side else _BUY
                    if ("sell" if side else "buy", price) in self.markers:
                        painter.fillRect(QRectF(left - 7, y, 3, rect.height()), QColor(color))
                    _draw(painter, left, y, rect.width(), number(price), color)
                    _draw(painter, left + width * 0.55, y, width * 0.45, number(qty), right=True)
            painter.setPen(QColor(_LINE))
            painter.drawLine(left, middle, w, middle)
        finally:
            painter.end()


class DraftPlot(MarketPlot):
    """Only the opt-in public plot can request a local price edit."""

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.setMinimumHeight(185)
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
        width = int(self.width() * 0.48) - 15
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
        delta = round(self.start_y - max(41, min(self.height() - 40, pos.y())))
        tick = self.panel.live_tick()
        if (
            not tick
            or abs(delta) < 2
            or not 0 <= pos.x() < self.width() * 0.48
            or not 0 <= pos.y() < self.height()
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


def _read(venue, stop, output):
    """Worker owns no Qt objects, account state or credentials."""
    try:
        rules = []
        book = read_depth(venue, stop, on_rules=rules.append)
        if not stop.is_set():
            output.put((book, rules[0] if rules else None, None))
    except ReadError as exc:
        output.put((None, None, (exc.status, exc.retry_after)))
    except Exception:  # noqa: BLE001 - never display raw transport errors
        output.put((None, None, (0, 0)))


class MarketPanel(QFrame):
    """One in-flight request. A cancelled worker has no route to the next view."""

    rules_changed = Signal(object)
    prices_edited = Signal(dict)

    def __init__(self):
        super().__init__()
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
        self.toggle = button("Connect", self.toggle_feed)
        self.toggle.setToolTip(
            "Read public FIRO/USDT depth without using the vault. Trading always checks independently."
        )
        row.addWidget(self.state, 1)
        row.addWidget(self.window_size)
        row.addWidget(self.toggle)
        box.addLayout(row)
        self.ticker = label(style="subhead", wrap=True)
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
        pending = "Waiting for live prices" if self.increment else "Tick size unavailable"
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

    def disconnect_feed(self, reason="Public order book   ·   Connect for FIRO/USDT prices"):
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
        self.toggle.setText("Connect")
        self.rules_changed.emit(None)

    def toggle_feed(self):
        if self.stop:
            self.disconnect_feed()
            return
        if not self.venue or not self.isVisible():
            return
        venue = self.venue
        answer = QMessageBox.question(
            self,
            "Public market data",
            feed_prompt(venue),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes or venue != self.venue or not self.isVisible() or self.stop:
            return
        self.stop = Event()
        self.output = Queue()
        self.next_read = 0
        self.offset = time.time() - time.monotonic()
        self.retry = False
        self.toggle.setText("Disconnect")
        self.timer.start()
        self.tick()

    def tick(self):
        if not self.stop:
            return
        now = time.monotonic()
        if (
            abs(time.time() - now - self.offset) > 3
            or not self.isVisible()
            or self.window().isMinimized()
        ):
            self.disconnect_feed()
            return
        try:
            book, rules, error = self.output.get_nowait()
        except Empty:
            pass
        else:
            if error:
                status, delay = error
                if access_refused(status):
                    self.disconnect_feed("Market unavailable · Check exchange access")
                    return
                self.retry = True
                self.next_read = now + max(10, delay or 0)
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
        if now >= self.next_read and (self.thread is None or not self.thread.is_alive()):
            self.thread = Thread(
                target=_read,
                args=(self.venue, self.stop, self.output),
                name="public-depth",
                daemon=True,
            )
            try:
                self.thread.start()
            except RuntimeError:
                self.disconnect_feed("Could not start market updates")
                return
            self.next_read = now + _POLL
        if self.book is None:
            state = "Connecting…" if not self.retry else "No fresh data"
        else:
            age = max(0, int(now - self.book.at / 1000))
            fresh = now * 1000 < self.book.valid_until and not self.retry
            if self.rules_until is not None and (now >= self.rules_until or self.retry):
                self.rules_until = None
                self.rules_changed.emit(None)
            state = f"{'Live' if fresh else 'Stale'} · {age}s ago"
            self.ticker.setStyleSheet("" if fresh else "color: #afbed0;")
        if self.retry:
            state += f" · retry in {max(0, int(self.next_read - now))}s"
        self.state.setText(f"{self.venue} order book   /   {state}")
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
        for item in (self.impact, self.plot):
            box.addWidget(item)
        self.hide()

    def _view_changed(self, index):
        self.plot.trend = index > 0
        if index:
            self.plot.span = _WINDOWS[index - 1]
        self.plot.update()

    def clear(self):
        self.view.setCurrentIndex(0)
        self.plot.clear()
        self.impact.clear()
        self.hide()

    @accounting_precision
    def show_orders(self, plan, book, tickets, *, review=None):
        if book is None:
            self.hide()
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
