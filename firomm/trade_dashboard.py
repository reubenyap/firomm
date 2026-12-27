"""Display the real desk's local draft, signed snapshots and journal results.

No timers, clients or credentials here. A market snapshot is never extrapolated
from later fills. Recovery and receipts use the journal, not the progress log.
"""

from collections import defaultdict
from decimal import Decimal as D
from math import ceil

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget

from .risk import accounting_precision
from .trade_form import FieldError, parse_field
from .trade_setup import label, number


def duration(seconds):
    mins, secs = divmod(max(0, ceil(seconds)), 60)
    return f"{mins:02}:{secs:02}"


class Tile(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(5)
        self.title = label(style="muted", wrap=True)
        self.value = label(style="value", wrap=True)
        self.note = label(style="muted", wrap=True)
        for widget in (self.title, self.value, self.note):
            box.addWidget(widget)
        box.addStretch()

    def display(self, title, value, note=""):
        self.title.setText(title)
        self.value.setText(value)
        self.note.setText(note)
        self.note.setVisible(bool(note))


def tiles(layout, count):
    line = QHBoxLayout()
    line.setSpacing(10)
    result = [Tile() for _ in range(count)]
    for tile in result:
        line.addWidget(tile, 1)
    layout.addLayout(line)
    return result


@accounting_precision
def receipt(rows):
    """Totals for one session only. Never treat missing trades as zero."""
    parts = []
    fees = defaultdict(D)
    for side, verb in (("buy", "Bought"), ("sell", "Sold")):
        orders = [r for r in rows if r.side == side]
        if not orders:
            continue
        if any(r.filled is None or not r.terminal for r in orders):
            parts.append(f"{verb} quantity unknown")
            continue
        volume = sum(r.filled for r in orders)
        line = f"{verb} {number(volume)} FIRO"
        if volume and all(r.gross is not None for r in orders):
            avg = sum(r.gross for r in orders) / volume
            line += f" at {number(round(avg, 12))} USDT on average"
        parts.append(line)
    if not parts:
        return "No orders recorded for this session."
    if any(r.gross is None or not r.terminal for r in rows):
        parts.append("Final fees unavailable")
    else:
        for row in rows:
            for asset, paid in row.fees:
                fees[asset] += paid
        paid = ", ".join(f"{number(total)} {asset}" for asset, total in sorted(fees.items()))
        parts.append("Fees paid " + (paid or "0"))
    return "   /   ".join(parts)


class TradeDashboard(QWidget):
    def __init__(self):
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(12)
        header = QHBoxLayout()
        self.heading = label(style="title", wrap=True)
        header.addWidget(self.heading, 1)
        self.age = label(style="muted")
        header.addWidget(self.age)
        box.addLayout(header)
        self.sides = dict(zip(("buy", "sell"), tiles(box, 2), strict=True))
        for name, tile in self.sides.items():
            tile.title.setObjectName(name)
        self.metrics = tiles(box, 3)
        self.summary = label(wrap=True)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.summary)
        self.checked_at = self.book_at = None
        self.deadline = None

    def reset(self, title):
        self.heading.setText(title)
        self.age.clear()
        self.checked_at = self.book_at = self.deadline = None
        self.summary.clear()
        for tile in (*self.metrics, *self.sides.values()):
            tile.hide()

    @accounting_precision
    def draft(self, setup):
        mode = setup.mode.currentText()
        self.reset(mode)
        data = setup.values()

        def read(name):
            try:
                return parse_field(name, data[name], mode)
            except FieldError:
                return None

        pair = mode == "Two-sided range"
        buy = mode in ("Limit buy", "Buyback") or pair
        qty = None if setup.budget_pending() else read("total")
        price = read("upper" if pair else "limit")
        fee = read("fee_pct")
        gross = price * qty if qty and price else None
        if buy and gross:
            gross = gross * (1 + fee / 100) if fee else None
        self.metrics[0].display("FIRO per side" if pair else "Total FIRO", number(qty))
        self.metrics[1].display(
            "Max buy · USDT" if buy else "Sale at floor · USDT",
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
        for tile, asset, total, free in (
            (self.metrics[0], "FIRO", market.total_firo, market.firo),
            (self.metrics[1], "USDT", market.total_usdt, market.usdt),
        ):
            tile.display(
                f"{asset} balance",
                number(total),
                f"{number(free)} free   ·   {number(total - free) if total is not None else '—'} locked",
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
    def _orders(self, plan, tickets, reports=None, totals=None):
        for side, tile in self.sides.items():
            if side not in plan.sides:
                tile.hide()
                continue
            tile.show()
            ticket = next((t for t in tickets if t.side == side), None)
            status = "Waiting"
            value = "No order"
            note = ""
            if ticket:
                value = f"{number(ticket.qty)} FIRO at {number(ticket.price)} USDT"
                if reports is None:
                    status = "Proposed"
                    note = f"{number(ticket.qty * ticket.price)} USDT before fees"
                else:
                    report = reports.get(ticket)
                    status = (
                        "Awaiting exchange"
                        if report is None
                        else "Partially filled"
                        if report.filled
                        else "Open"
                    )
                    note = (
                        f"Filled {number(report.filled)} of {number(ticket.qty)} FIRO"
                        if report
                        else "Submission may be live"
                    )
            if totals is not None:
                progress = f"Session {number(totals[side])} / {number(plan.total)} FIRO"
                note = "   ·   ".join(filter(None, (note, progress)))
            tile.display(f"{side.upper()}   /   {status}", value, note)

    def review(self, plan, market, tickets, risk):
        self.reset("Review the whole session")
        self._orders(plan, tickets)
        self._account(market, risk.used, plan)
        if plan.paired:
            price = (
                f"Range {number(plan.lower)} to {number(plan.upper)} USDT   /   "
                f"Distance from midpoint {number(plan.width / 100)}% per side"
            )
        else:
            side = "Buy ceiling" if "buy" in plan.sides else "Sell floor"
            price = f"{side} {number(plan.limit)} USDT"
        lines = [f"{price}   /   Fee ceiling {number(plan.fee_pct)}%"]
        if not plan.manual:
            lines.append(
                f"Up to {number(plan.clip)} FIRO per order and {number(plan.participation)}% of the best level."
                + (" Either side can fill alone." if plan.paired else "")
            )
        self.summary.setText("\n".join(lines))

    def running(self, plan, update):
        if update.started is not None:
            self.deadline = update.deadline
        if update.checked_at is not None:
            self.checked_at = update.checked_at
        self.heading.setText(plan.mode + "   /   Session monitor")
        self._orders(
            plan,
            update.active,
            dict(zip(update.active, update.active_reports, strict=True)),
            {"buy": update.bought, "sell": update.sold},
        )
        self._account(update.market, update.turnover, plan)
        book = update.book
        if book:
            self.book_at = book.at / 1000
            self.summary.setText(
                f"Last market check    Bid {number(book.bids[0][0])}   /   Ask {number(book.asks[0][0])} USDT"
                f"     •     Inventory limits {number(plan.limits.min_firo)} to {number(plan.limits.max_firo)} FIRO"
                "\nBalances reflect the last account check. Turnover includes working orders at their limits."
            )

    def tick(self, now):
        if self.checked_at is not None:
            age = f"Account checked {max(0, int(now - self.checked_at))}s ago"
            if self.book_at is not None:
                age += f"   ·   Book {max(0, int(now - self.book_at))}s ago"
            self.age.setText(age)
        return duration(self.deadline - now) + " left" if self.deadline is not None else "Rechecking…"

    def recovery(self, rows, *, session):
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
            tile.display(
                f"{row.side.upper()}   /   {state}",
                f"{number(row.qty)} FIRO at {number(row.price)} USDT",
                f"{reported}   ·   {row.order_id or row.client_id}",
            )
            tile.show()
        self.summary.setText(
            "All exchanges are blocked until every order is reconciled. Check open orders and trades directly on the exchange."
        )

    def finished(self, rows, *, session):
        self.reset("Session receipt" if session else "Order check complete")
        for side, tile in self.sides.items():
            orders = [r for r in rows if r.side == side]
            if orders:
                known = all(r.filled is not None for r in orders)
                value = (
                    f"{number(sum(r.filled for r in orders))} FIRO filled" if known else "Fill unknown"
                )
                count = len(orders)
                tile.display(
                    f"{side.upper()}   /   Closed",
                    value,
                    f"{count} order" + ("s" if count != 1 else ""),
                )
                tile.show()
        self.summary.setText(
            receipt(rows)
            if session
            else "No tracked orders remain unresolved. Review the order log before starting again."
        )
