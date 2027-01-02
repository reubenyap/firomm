"""Display the real desk's local draft, signed snapshots and journal results.

No timers, clients or credentials here. A market snapshot is never extrapolated
from later fills. Recovery and receipts use the journal, not the progress log.
"""

import time
from decimal import Decimal as D
from math import ceil

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .execution import OPERATOR_SETTLED, UNVERIFIED_STATUSES
from .risk import accounting_precision
from .theme import color, number_font, restyle
from .trade_form import FieldError, parse_field
from .trade_levels import each_side
from .trade_performance import SessionPerformance, fees_priced, performance
from .trade_setup import button, estimate, label, number, signed_estimate


def duration(seconds):
    mins, secs = divmod(max(0, ceil(seconds)), 60)
    return f"{mins:02}:{secs:02}"


# A session values the account about every 12 s. A receipt whose last bid is older than
# this when the session ended, as after long cancellation retries, says how old it was.
_STALE_BID = 60


class SessionSummary(QFrame):
    """The entire authorization, independent of the first orders and any later draft edits."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.setAccessibleName("Whole session")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        grid = QGridLayout(self)
        grid.setContentsMargins(16, 10, 16, 10)
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(3)
        self.venue = label(style="subhead")
        self.cap_title = label(style="muted")
        self.amount_title = label(style="muted")
        self.cap = label(style="value")
        self.amount = label(style="value")
        self.duration = label(style="value")
        self.countdown = label(style="state")
        grid.addWidget(label("Whole session", "muted"), 0, 0)
        grid.addWidget(self.venue, 1, 0)
        grid.addWidget(self.cap_title, 0, 1)
        grid.addWidget(self.cap, 1, 1)
        grid.addWidget(label("Duration", "muted"), 0, 3)
        grid.addWidget(self.duration, 1, 3)
        grid.addWidget(self.countdown, 0, 4, 2, 1, Qt.AlignRight | Qt.AlignVCenter)
        for column in (0, 1, 3):
            grid.setColumnStretch(column, 1)
        for item in (self.cap, self.amount, self.duration, self.countdown):
            item.setFont(number_font(item))

    @accounting_precision
    def display(self, plan, each=""):
        """`each` is the most one order of a risk level is worth, in USDT, in place of a cap."""
        buy = "buy" in plan.sides
        self.venue.setText(f"{plan.venue} · {plan.mode}")
        self.cap_title.setText("Cap per side" if plan.paired else "Buy cap" if buy else "Sell cap")
        self.cap.setText("Unlimited" if plan.unlimited else f"{number(plan.total)} FIRO")
        if each:
            self.cap_title.setText("Each side")
            self.cap.setText(f"Up to {each} USDT")
        if plan.unlimited:
            self.amount_title.setText("Max per order")
            self.amount.setText(f"{number(plan.clip)} FIRO")
        else:
            self.amount_title.setText("Max buy incl. fees" if buy else "Full sale at floor before fees")
            amount = plan.buy_cost(plan.total) if buy else plan.limit * plan.total
            self.amount.setText(f"{number(amount)} USDT")
        self.duration.setText(f"{plan.minutes} min")
        self.countdown.clear()
        self.cap.setAccessibleName(f"{self.cap_title.text()} {self.cap.text()}")
        self.amount.setAccessibleName(f"{self.amount_title.text()} {self.amount.text()}")
        self.duration.setAccessibleName(f"Duration {self.duration.text()}")

        # A price × size × fee product can have over 60 digits. Give long values
        # a separate line instead of clipping or rounding the authorized amount.
        grid = self.layout()
        wide = self.cap.sizeHint().width() + self.amount.sizeHint().width() > 360
        row, column, span = (2, 0, 5) if wide else (0, 2, 1)
        grid.addWidget(self.amount_title, row, column, 1, span)
        grid.addWidget(self.amount, row + 1, column, 1, span)
        grid.setColumnStretch(2, 0 if wide else 1)

    def set_countdown(self, text):
        self.countdown.setText(text)


class Tile(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(5)
        self.title = label(style="muted", wrap=True)
        self.value = label(style="value", wrap=True)
        self.value.setFont(number_font(self.value))
        self.note = label(style="muted", wrap=True)
        for widget in (self.title, self.value, self.note):
            box.addWidget(widget)
        self.copy_id = None
        box.addStretch()

    def display(self, title, value, note="", *, order_id=None):
        self.title.setText(title)
        self.value.setText(value)
        self.base_note = note
        self.note.setText(note)
        self.note.setVisible(bool(note))
        self.order_id = order_id
        if order_id and self.copy_id is None:
            self.copy_id = button("Copy ID", lambda: QApplication.clipboard().setText(self.order_id))
            self.layout().addWidget(self.copy_id, alignment=Qt.AlignLeft)
        if self.copy_id:
            self.copy_id.setVisible(bool(order_id))

    def pnl(self, title, amount, note):
        text = signed_estimate(amount)
        sign = "" if text in ("—", "0") else "loss" if amount < 0 else "gain"
        self.display(title, text, note)
        if self.value.property("change") != sign:
            self.value.setProperty("change", sign)
            restyle(self.value)


def tiles(layout, count):
    line = QHBoxLayout()
    line.setSpacing(10)
    result = [Tile() for _ in range(count)]
    for tile in result:
        line.addWidget(tile, 1)
    layout.addLayout(line)
    return result


def _from_mid(price, mid):
    if price == mid:
        return "at mid"
    pct = abs(price - mid) * 100 / mid
    distance = "<0.01" if pct < D(".01") else f"{pct:.2f}"
    return f"{distance}% {'below' if price < mid else 'above'} mid"


class QuoteMap(QWidget):
    """One horizontal price scale for the checked market and this session's limits."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(70)
        self.setFont(number_font(self))
        self.clear()

    def clear(self):
        self.market = self.orders = ()
        self.setAccessibleName("")
        self.setToolTip("")
        self.hide()

    @accounting_precision
    def display(self, bid, ask, tickets, *, proposed=False):
        if not 0 < bid < ask:
            self.clear()
            return
        mid = (bid + ask) / 2
        self.market = (
            (bid, f"Bid {number(bid)}", "buy"),
            (mid, f"Mid {number(mid)}", "text"),
            (ask, f"Ask {number(ask)}", "sell"),
        )
        title = "Proposed" if proposed else "Your"
        self.orders = [
            (t.price, f"{title} {t.side}  ·  {_from_mid(t.price, mid)}", t.side) for t in tickets
        ]
        lines = [f"{name} USDT" for _, name, _ in self.market]
        lines += [f"{name} at {number(price)} USDT" for price, name, _ in self.orders]
        description = "Last external market check. " + ". ".join(lines)
        self.setAccessibleName(description)
        self.setToolTip(description)
        self.show()
        self.update()

    def paintEvent(self, event):
        if not self.market:
            return
        mid = self.market[1][0]
        width = self.width()
        half = width / 2
        radius = max(abs(p - mid) for p, _, _ in (*self.market, *self.orders))

        def x(price):
            return half + (half - 14) * float((price - mid) / radius)

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(color(self, "line"), 2))
            painter.drawLine(14, 35, width - 14, 35)
            metrics = painter.fontMetrics()

            def caption(name, pos, y, start, end):
                # Keep the mark at its true price even if the label needs to move.
                span = min(end - start, metrics.horizontalAdvance(name) + 4)
                left = max(start, min(pos - span / 2, end - span))
                text = metrics.elidedText(name, Qt.ElideRight, int(span))
                painter.drawText(QRectF(left, y, span, 21), Qt.AlignCenter, text)

            gap = min(width / 6, metrics.horizontalAdvance(self.market[1][1]) / 2 + 4)
            columns = ((0, half - gap - 8), (half - gap, half + gap), (half + gap + 8, width))
            for (price, name, role), limits in zip(self.market, columns, strict=True):
                pos = x(price)
                painter.setPen(QPen(color(self, role), 2))
                painter.drawLine(QPointF(pos, 27), QPointF(pos, 40))
                caption(name, pos, 1, *limits)
            for price, name, side in self.orders:
                pos = x(price)
                painter.setPen(QPen(color(self, "base"), 2))
                painter.setBrush(color(self, side))
                painter.drawEllipse(QPointF(pos, 35), 6, 6)
                painter.setPen(color(self, side))
                limits = (0, width)
                if len(self.orders) > 1:
                    limits = (0, half - 3) if side == "buy" else (half + 3, width)
                caption(name, pos, 46, *limits)


@accounting_precision
def _balances(market):
    """Spendable funds come from the account check, never from projected fills."""
    return [
        (asset, number(free), number(total - free if total is not None else None), number(total))
        for asset, free, total in (
            ("FIRO", market.firo, market.total_firo),
            ("USDT", market.usdt, market.total_usdt),
        )
    ]


def _fees(p):
    return ", ".join(f"{number(fee)} {asset}" for asset, fee in p.fees) or "0"


@accounting_precision
def receipt(rows, p):
    """Totals for one session only. Never treat missing trades as zero."""
    parts = []
    for side, verb in (("buy", "Bought"), ("sell", "Sold")):
        orders = [r for r in rows if r.side == side]
        if not orders:
            continue
        if p is not None:
            volume, avg = (p.bought, p.buy_vwap) if side == "buy" else (p.sold, p.sell_vwap)
        elif any(r.filled is None or not r.terminal for r in orders):
            parts.append(f"{verb} quantity unknown")
            continue
        else:
            # One side can still be known after a manual closure on the other.
            volume = sum(r.filled for r in orders)
            avg = None
            if volume and all(r.gross is not None for r in orders):
                avg = sum(r.gross for r in orders) / volume
        line = f"{verb} {number(volume)} FIRO"
        if avg is not None:
            line += f" at {estimate(avg)} USDT on average"
        parts.append(line)
    if not parts:
        return "No orders recorded for this session."
    parts.append(f"Fees paid {_fees(p)}" if p is not None else "Final fees unavailable")
    return "   /   ".join(parts)


class TradeDashboard(QWidget):
    def __init__(self):
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(12)
        # The desk pins this compact setup strip above its scrollable content.
        self.balances = QFrame()
        self.balances.setObjectName("card")
        self.balances.setAccessibleName("Available balances")
        self.balances.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        grid = QGridLayout(self.balances)
        grid.setContentsMargins(12, 8, 12, 8)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(3)
        self.balance_age = label(style="muted")
        grid.addWidget(label("Available", "subhead"), 0, 0)
        grid.addWidget(self.balance_age, 1, 0)
        self.available = [label(style="subhead") for _ in range(2)]
        self.unavailable = [label(style="muted") for _ in range(2)]
        for item in (*self.available, *self.unavailable):
            item.setParent(self.balances)
            item.setFont(number_font(item))
            item.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.balances)
        header = QHBoxLayout()
        self.heading = label(style="title", wrap=True)
        header.addWidget(self.heading, 1)
        self.age = label(style="muted")
        header.addWidget(self.age)
        box.addLayout(header)
        self.quote_map = QuoteMap()
        box.addWidget(self.quote_map)
        self.sides = dict(zip(("buy", "sell"), tiles(box, 2), strict=True))
        for name, tile in self.sides.items():
            tile.title.setObjectName(name)
        self.quote_timing = label(style="muted", wrap=True)
        self.quote_timing.setAccessibleName("Planned quote checks")
        self.quote_timing.setToolTip(
            "Planned local checks can be delayed by requests or exchange cooldowns. "
            "A quote deadline requests cancellation; it does not confirm closure."
        )
        box.addWidget(self.quote_timing)
        self.outlook = label(style="subhead", wrap=True)
        box.addWidget(self.outlook)
        # A risk level's own sentences about its session, right below its first orders.
        self.terms = label(wrap=True)
        self.terms.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.terms)
        self.performance_heading = label(style="subhead", wrap=True)
        box.addWidget(self.performance_heading)
        self.results = tiles(box, 3)
        self.metrics = tiles(box, 3)
        self.summary = label(wrap=True)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.summary)
        self.breakdown = label(wrap=True)
        self.breakdown.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.breakdown)
        self.stats = SessionPerformance()
        self.start = self.bid = self.bid_at = None
        self.reset("")

    def set_balances(self, market, now=None):
        if market is None:
            self.balance_checked_at = None
            self.balances.hide()
            for item in (*self.available, *self.unavailable, self.balance_age):
                item.clear()
            return
        current = time.monotonic()
        self.balance_checked_at = current if now is None else now
        self.tick(current)
        grid = self.balances.layout()
        for i, (asset, free, unavailable, _) in enumerate(_balances(market)):
            self.available[i].setText(f"{free} {asset}")
            self.unavailable[i].setText(f"{unavailable} unavailable")
            self.unavailable[i].setToolTip(
                "Includes funds locked in orders or otherwise restricted by the exchange."
            )
        # Reserve room for the age and gutters in a compact 480px panel.
        widths = [
            max(a.sizeHint().width(), b.sizeHint().width())
            for a, b in zip(self.available, self.unavailable)
        ]
        wide = sum(widths) > 300
        for i in range(2):
            row, column = (2 * i, 1) if wide else (0, 1 + i)
            grid.addWidget(self.available[i], row, column)
            grid.addWidget(self.unavailable[i], row + 1, column)
        self.balances.show()

    def reset(self, title, *, keep_balances=False):
        if not keep_balances:
            self.set_balances(None)
        self.heading.setText(title)
        self.quote_map.clear()
        self.age.clear()
        self.checked_at = self.book_at = self.deadline = None
        self._live = None
        self.quote_timing.clear()
        self.quote_timing.hide()
        self.summary.clear()
        self.outlook.hide()
        self.terms.hide()
        self.performance_heading.hide()
        self.breakdown.hide()
        for tile in (*self.metrics, *self.sides.values(), *self.results):
            tile.hide()

    @accounting_precision
    def draft(self, setup):
        mode = setup.mode.currentData()
        self.reset(mode, keep_balances=True)
        data = setup.values()

        def read(name):
            try:
                return parse_field(name, data[name], mode)
            except FieldError:
                return None

        pair = mode == "Two-sided range"
        buy = mode in ("Limit buy", "Buyback") or pair
        pending = setup.budget_pending()
        qty = None if pending else read("total")
        price = read("upper" if pair else "limit")
        fee = read("fee_pct")
        unlimited = qty == 0
        clip = read("clip") if pair or unlimited else None
        size = clip if unlimited else qty
        gross = price * size if size and price else None
        if buy and gross:
            gross = gross * (1 + fee / 100) if fee else None
        self.metrics[0].display(
            "Session cap · FIRO per side" if pair else "Total FIRO",
            "Unlimited" if unlimited else number(qty),
            "Apply size to set the cap"
            if pair and pending
            else f"Max {number(clip)} FIRO per order"
            if clip
            else "",
        )
        if setup.risk_level():
            # What a level keeps on each side: the amount entered, or what its check came to.
            touch = setup.budget.touch
            each = read("depth_usdt")
            self.metrics[0].display(
                "Each side · USDT",
                f"About {each_side(clip, *touch)}" if clip and touch and not each else number(each),
                f"{number(clip)} FIRO per order at the last check" if clip else "",
            )
        self.metrics[1].display(
            ("Max buy · USDT" if buy else "Sale at floor · USDT") + (" per order" if unlimited else ""),
            number(gross),
            "Incl. fee reserve" if buy else "Before fees",
        )
        minutes = read("minutes")
        self.metrics[2].display("Duration", f"{minutes} min" if minutes else "—")
        for tile in self.metrics:
            tile.show()
        rules = setup.rules_text()
        if setup.private_updates.isChecked():
            rules += "   ·   Private MEXC updates on"
        self.summary.setText(rules)

    @accounting_precision
    def _account(self, market, turnover, plan):
        if market is None:
            return
        for tile, (asset, free, unavailable, total) in zip(self.metrics, _balances(market)):
            tile.display(
                f"Available {asset}",
                free,
                f"{unavailable} unavailable   ·   {total} total",
            )
            tile.show()
        daily = self.metrics[2]
        daily.display(
            "Daily turnover · USDT",
            f"{number(turnover)} / {number(plan.limits.daily_usdt)}",
            f"Loss stop {number(plan.limits.loss_usdt)} USDT",
        )
        daily.show()

    @accounting_precision
    def _orders(self, plan, tickets, update=None):
        if update is None:
            orders = {t.side: (t, None) for t in tickets}
        else:
            orders = {t.side: (t, r) for t, r in update.closed}
            for ticket, report in zip(tickets, update.active_reports, strict=True):
                orders[ticket.side] = ticket, report

        for side, tile in self.sides.items():
            if side not in plan.sides:
                tile.hide()
                continue
            tile.show()
            ticket, report = orders.get(side, (None, None))
            unverified = ticket is not None and (
                report is None or (not report.terminal and ticket not in update.verified_orders)
            )
            status, value, note = "Waiting", "No order", ""
            if ticket:
                value = f"{number(ticket.qty)} FIRO at {number(ticket.price)} USDT"
                if update is None:
                    status = "Proposed"
                    note = f"{number(ticket.qty * ticket.price)} USDT before fees"
                elif report is None:
                    status, note = "Awaiting exchange", "Submission may be live"
                elif unverified:
                    status = "Check status"
                    note = (
                        f"Reported fill {number(report.filled)} of {number(ticket.qty)} FIRO"
                        "   ·   Remainder unverified"
                        if report.filled
                        else "Fill quantity unverified"
                    )
                else:
                    remaining = number(ticket.qty - report.filled)
                    note = f"Filled {number(report.filled)} of {number(ticket.qty)} FIRO"
                    if report.terminal:
                        status = (
                            "Reconciling fills" if side in update.reconciling else "Closure verified"
                        )
                        note += f"   ·   {remaining} FIRO unfilled, order closed"
                    else:
                        status = "Partially filled" if report.filled else "Open"
                        note += f"   ·   {remaining} FIRO remaining"
                if update and not (report and report.terminal):
                    if side in update.cancel_unsent:
                        status = "Cancel not sent"
                    elif update.phase == "Cancelling" and status != "Check status":
                        status = "Cancelling"
                    if (
                        status in ("Cancel not sent", "Cancelling")
                        and report
                        and report.status not in UNVERIFIED_STATUSES
                    ):
                        note += f"   ·   Last verified: {report.status}"
            if update:
                total = update.bought if side == "buy" else update.sold
                progress = (
                    f"Session filled {number(total)} FIRO · no session cap"
                    if plan.unlimited
                    else f"Session filled {number(total)} / {number(plan.total)} FIRO"
                )
                if unverified:
                    progress = "Session total awaiting verification"
                note = "\n".join(filter(None, (note, progress)))
            tile.display(f"{side.upper()}   /   {status}", value, note)

    @accounting_precision
    def _quote_distance(self, plan, ticket, book, now):
        if not (
            book
            and book.venue == plan.venue
            and book.healthy
            and book.bids
            and book.asks
            and book.at <= now * 1000 <= book.valid_until
        ):
            return "No fresh external price"
        buy = ticket.side == "buy"
        best = book.bids[0][0] if buy else book.asks[0][0]
        side = "bid" if buy else "ask"
        behind = best - ticket.price if buy else ticket.price - best
        if not behind:
            return f"At best external {side}"
        direction = "behind" if behind > 0 else "ahead of"
        return f"{number(abs(behind))} USDT {direction} best external {side}"

    def _quote_checks(self, now):
        if self._live is None:
            return
        plan, update = self._live
        for index, ticket in enumerate(update.active):
            details = []
            since = update.active_since[index] if index < len(update.active_since) else None
            checked = update.active_checked_at[index] if index < len(update.active_checked_at) else None
            if since is not None and 0 <= since <= now:
                details.append(f"Attempt started {int(now - since)}s ago")
            if update.active_reports[index] is not None:
                details.append(
                    f"Status checked {int(now - checked)}s ago"
                    if checked is not None and 0 <= checked <= now
                    else "Status check time unavailable"
                )
            distance = self._quote_distance(plan, ticket, update.book, now)
            tile = self.sides[ticket.side]
            tile.note.setText(
                "\n".join(filter(None, (tile.base_note, "   ·   ".join(details), distance)))
            )
        timing = []
        if update.next_check is not None:
            timing.append(
                f"Next planned check in {ceil(update.next_check - now)}s"
                if update.next_check > now
                else "Planned check due"
            )
        if update.quote_deadline is not None and update.active:
            timing.append(
                f"Quote lifetime ends in {ceil(update.quote_deadline - now)}s"
                if update.quote_deadline > now
                else "Quote lifetime reached; closure unverified"
            )
        self.quote_timing.setText("   ·   ".join(timing))
        self.quote_timing.setVisible(bool(timing))

    def review(self, plan, market, tickets, risk, *, checked_at=None, terms=()):
        """`terms` are a risk level's own sentences. They replace the general session lines."""
        self.stats = SessionPerformance()
        self.start = self.bid = None
        self.reset("First proposed orders" if tickets else "No immediate order proposed")
        now = time.monotonic()
        self.checked_at = now if checked_at is None else checked_at
        self.tick(now)
        self.quote_map.display(market.bid, market.ask, tickets, proposed=True)
        self._orders(plan, tickets)
        self.terms.setText("\n".join(terms))
        self.terms.setVisible(bool(terms))
        if plan.unlimited and tickets and not terms:
            self.outlook.setText(plan.next_cycle_estimate(market, risk))
            self.outlook.show()
        self._account(market, risk.used, plan)
        if plan.paired:
            price = (
                f"Range {number(plan.lower)} to {number(plan.upper)} USDT   /   "
                f"Target distance from midpoint {number(plan.width / 100)}% per side"
            )
        else:
            side = "Buy ceiling" if "buy" in plan.sides else "Sell floor"
            price = f"{side} {number(plan.limit)} USDT"
        lines = [f"{price}   /   Fee ceiling {number(plan.fee_pct)}%"]
        if not tickets:
            lines.append("If you confirm, this session can place orders later.")
        if not plan.manual and not terms:
            size = f"Up to {number(plan.clip)} FIRO per order"
            size += (
                " · fixed size ignores depth."
                if plan.fixed_size
                else f" and {number(plan.participation)}% of the best level."
            )
            lines.append(size + (" Either side can fill alone." if plan.paired else ""))
            if plan.unlimited:
                lines.append(
                    "Unlimited session volume. Duration, inventory and daily limits still apply."
                )
        self.summary.setText("\n".join(lines))

    @accounting_precision
    def _results(self, p, *, live=False, pending=False, bid_age=None):
        self.performance_heading.show()
        if p is None:
            self.performance_heading.setText("Session performance unavailable")
            for tile in self.results:
                tile.hide()
            self.breakdown.setText("Check the fills and fees in History.")
            self.breakdown.show()
            return

        count = p.makers + p.takers
        heading = f"Session performance   ·   {count} settled fill{'s' if count != 1 else ''}"
        heading += f"   ·   {p.makers} maker   /   {p.takers} taker"
        priced = not pending and p.equity_change is not None
        if priced:
            heading += f"   ·   Last bid {number(self.bid)} USDT"
            if bid_age is not None and bid_age >= _STALE_BID:
                heading += f", checked {int(bid_age // 60)} min before the session ended"
        elif pending:
            heading += "   ·   Settlement pending"
        self.performance_heading.setText(heading)

        volume, holding, equity = self.results
        volume.display(
            "Settled volume · USDT", number(p.volume), f"{number(p.bought + p.sold)} FIRO traded"
        )
        volume.setToolTip(
            "Buy and sell executions before fees. Fills count once the order closes and its fees are verified."
        )
        note = "Waiting for final fills and fees" if pending else "No reliable valuation"
        if live and self.start is None and not pending:
            note = "Waiting for first order"
        if priced:
            held = self.start.total_usdt + self.start.total_firo * self.bid
        holding.pnl(
            "P&L vs holding · USDT",
            p.vs_hold if priced else None,
            f"Hold value {estimate(held)} USDT" if priced else note,
        )
        holding.setToolTip(
            "Estimated gain or loss from trading after fees compared with keeping the starting "
            "FIRO and USDT. Both portfolios use the same last checked bid."
        )
        equity.pnl(
            "Est. account P&L · USDT",
            p.equity_change if priced else None,
            f"Est. value {estimate(held + p.vs_hold)} USDT" if priced else note,
        )
        equity.setToolTip(
            "Change since the first order reservation, including fees and market movement on "
            "the starting FIRO. Excludes transfers and other trading."
        )
        for tile in self.results:
            tile.show()
        lines = []
        if p.matched:
            lines.append(
                f"Matched net {estimate(p.net)} USDT on {number(p.matched)} FIRO"
                f"   ·   {estimate(p.gross)} USDT before fees"
            )
        if p.volume:
            lines.append(
                f"Inventory change {number(p.firo_change)} FIRO   ·   Cash change {number(p.usdt_change)} USDT"
            )
        if live and p.volume:
            lines.append(
                f"Avg buy {estimate(p.buy_vwap)}   /   sell {estimate(p.sell_vwap)} USDT   ·   Fees {_fees(p)}"
            )
        if pending:
            lines.append("Waiting for order closure and final fees. Estimates paused.")
        elif not fees_priced(p.fees):
            lines.append("Net and estimates unavailable for fees paid in another currency.")
        self.breakdown.setText("\n".join(lines))
        self.breakdown.setVisible(bool(lines))

    @accounting_precision
    def running(self, plan, update):
        if update.started is not None:
            self.deadline = update.deadline
        if update.checked_at is not None:
            self.checked_at = update.checked_at
        self.heading.setText(f"Your orders   ·   {plan.venue} FIRO/USDT")
        self._live = plan, update
        self._orders(plan, update.active, update)
        self._account(update.market, update.turnover, plan)
        book = update.book
        if book and book.venue == plan.venue and book.healthy and book.bids and book.asks:
            self.bid = book.bids[0][0]
            self.book_at = book.at / 1000
            self.quote_map.display(self.bid, book.asks[0][0], update.verified_orders)
            self.summary.setText(
                f"{plan.mode}   ·   Inventory limits {number(plan.limits.min_firo)} to {number(plan.limits.max_firo)} FIRO"
                "\nBalances reflect the last account check. Turnover includes working orders at their limits."
            )
        else:
            self.bid = self.book_at = None
            self.quote_map.clear()
            self.summary.clear()
        if update.mark is not None:
            # Value at the bid the session itself last valued at. A book the range guard
            # refused never arrives above, and its bid is the one that ended the session.
            self.bid = update.mark
        self.bid_at = update.mark_at
        # A paced strategy can wait through several account checks before its
        # first reservation. Only then are balances and the daily policy fixed.
        if self.start is None and update.active:
            self.start = update.market
        self.stats.add(update.settled)
        p = self.stats.snapshot(start=self.start, bid=self.bid)
        pending = (
            p is None
            or (p.bought, p.sold) != (update.bought, update.sold)
            or len(update.verified_orders) != len(update.active)
            or (update.phase == "Cancelling" and bool(update.active))
        )
        if not pending and p.equity_change is not None and update.exposure is not None:
            opening = self.start.total_usdt + self.start.total_firo * self.start.bid
            room = plan.limits.loss_usdt + opening + p.equity_change - update.exposure.opening
            self.metrics[2].note.setText(f"Est. to loss stop {number(max(0, room))} USDT at bid")
        self._results(p, live=True, pending=pending)

    def tick(self, now):
        self._quote_checks(now)
        if self.balance_checked_at is not None:
            self.balance_age.setText(f"Checked {max(0, int(now - self.balance_checked_at))}s ago")
        if self.checked_at is not None:
            age = f"Account checked {max(0, int(now - self.checked_at))}s ago"
            if self.book_at is not None:
                age += f"   ·   Book {max(0, int(now - self.book_at))}s ago"
            self.age.setText(age)
        return duration(self.deadline - now) + " left" if self.deadline is not None else "Rechecking…"

    @accounting_precision
    def recovery(self, rows, *, session):
        self.start = self.bid = None
        self.reset("Check outstanding orders")
        for row in rows:
            tile = self.sides[row.side]
            # Only show a closed counterpart if we know it belongs to this session.
            if row.terminal and (not session or not tile.isHidden()):
                continue
            state = row.status if not row.possibly_live else "May still be live"
            if state == "PARTIALLY_CANCELED":
                state = "Partially filled, remainder canceled"
            elif state.isupper():
                state = state.replace("_", " ").capitalize()
            reported = (
                "Fill unknown"
                if row.filled is None
                else f"{number(row.filled)} FIRO reported filled"
                if row.filled
                else "No confirmed fills"
            )
            if row.possibly_live:
                remaining = row.qty - row.filled if row.filled is not None else row.qty
                reported += f"   ·   Up to {number(remaining)} FIRO remaining"
            tile.display(
                f"{row.side.upper()}   /   {state}",
                f"{number(row.qty)} FIRO at {number(row.price)} USDT",
                f"{reported}   ·   {row.order_id or row.client_id}",
                order_id=row.order_id or row.client_id,
            )
            tile.show()
        self.summary.setText(
            "All exchanges are blocked until every order is reconciled. Check open orders and trades directly on the exchange."
        )

    @accounting_precision
    def finished(self, rows, *, session, records=(), interrupted=False, ended=None):
        """Show the reconciled receipt and return its verified bid for History.

        interrupted means sleep, a stalled window or a paper desk failure, after which the
        last bid can be hours old. A session that an error ended keeps its valuation.
        """
        self.reset("Session receipt" if session else "Order check complete")
        for side, tile in self.sides.items():
            orders = [r for r in rows if r.side == side]
            if orders:
                known = all(r.filled is not None for r in orders)
                value = (
                    f"{number(sum(r.filled for r in orders))} FIRO filled" if known else "Fill unknown"
                )
                manual = sum(r.status == "Operator verified closed" for r in orders)
                sent = [r for r in orders if r.order_id and r.status != "Operator verified closed"]
                count = len(sent)
                detail = f"{count} order{'s' if count != 1 else ''}"
                if known and sent:
                    full = sum(r.filled == r.qty for r in sent)
                    partial = sum(0 < r.filled < r.qty for r in sent)
                    detail += f"   ·   {full} fully filled   ·   {partial} partial   ·   {count - full - partial} unfilled"
                # A hand-settled order is counted above, with the quantity the exchange reported.
                if settled := sum(r.status == OPERATOR_SETTLED for r in orders):
                    detail += f"   ·   {settled} manually settled"
                if manual:
                    detail += f"   ·   {manual} manually closed"
                if skipped := len(orders) - count - manual:
                    detail += f"   ·   {skipped} unsent or rejected"
                tile.display(
                    f"{side.upper()}   /   Closed",
                    value,
                    detail,
                )
                tile.show()
        if not session:
            self.summary.setText(
                "No tracked orders remain unresolved. Review the order log before starting again."
            )
            return None
        start = None if interrupted else self.start
        p = performance(records, start=start, bid=self.bid) if len(records) == len(rows) else None
        self.summary.setText(receipt(rows, p))
        self._results(p, bid_age=None if None in (ended, self.bid_at) else ended - self.bid_at)
        return self.bid if p is not None and p.vs_hold is not None else None
