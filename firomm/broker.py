"""Deterministic exchange simulator. There is no transport or exchange client."""

from dataclasses import dataclass, replace
from decimal import Decimal as D

from .model import MAX_FEED_AGE, Book, LiveTrade, Quote
from .risk import check_book, down, exit_room
from .venues import RULES

TERMINAL = {"filled", "canceled", "rejected"}
TIMEOUT = 2000


@dataclass(frozen=True)
class Latency:
    submit: int = 150
    second_leg: int = 280
    cancel: int = 350
    lost_ack: bool = False
    reject_second: bool = False

    def __post_init__(self):
        if any(type(ms) is not int or ms <= 0 for ms in (self.submit, self.second_leg, self.cancel)):
            raise ValueError("Latency must be a positive integer number of milliseconds.")


@dataclass
class Order:
    id: str
    q: Quote
    created: int
    arrival: int
    state: str = "pending"
    done: D = D(0)
    ahead: D = D(0)
    live: bool = False
    cancel_at: int = 0
    resolve_at: int = 0
    fills: int = 0

    @property
    def active(self):
        return self.state not in TERMINAL

    @property
    def manual(self):
        return self.q.strategy == "manual"


class Broker:
    def __init__(self, latency, log, *, live=False):
        self.latency = latency
        self.log = log
        self.live = live
        self.orders = {}
        self.serial = 0
        self.executions = []
        self.consumed = {}

    def restore(self, data):
        self.serial = data["serial"]
        self.orders = {k: Order(**{**o, "q": Quote(**o["q"])}) for k, o in data["orders"].items()}
        self.executions = data.get("executions", [])
        self.consumed = data["consumed"]

    @property
    def active(self):
        return [o for o in self.orders.values() if o.active and not o.manual]

    def _same_book(self, used, book):
        # Live REST confirmations of the same version change receipt time only.
        return used and (self.live or used["at"] == book.at) and used["seq"] == book.seq

    def update_live_depth(self, previous: Book, book: Book):
        """Carry simulated taker deductions forward through incremental books."""
        used = self.consumed.get(book.venue)
        if not used or used["seq"] == book.seq:
            return
        for side, before, after in (
            ("sell", previous.bids, book.bids),
            ("buy", previous.asks, book.asks),
        ):
            if not used[side]:
                continue
            old, new = dict(before), dict(after)
            outstanding = {}
            for key, taken in used[side].items():
                price = D(key)
                if price not in new:
                    continue
                # Only an observed decrease can absorb our previous fill.
                # After a disconnect no old ladder is available for comparison.
                decrease = max(D(0), old.get(price, new[price]) - new[price])
                if taken > decrease:
                    outstanding[key] = taken - decrease
            used[side] = outstanding
        used["seq"] = book.seq

    def remaining(self, book: Book) -> Book:
        """Executable liquidity after our taker fills on the current book."""
        used = self.consumed.get(book.venue)
        if not self._same_book(used, book):
            return book

        def subtract(levels, fills):
            if not fills:
                return levels
            return tuple(
                (price, size - taken)
                for price, size in levels
                if (taken := fills.get(str(price.normalize()), D(0))) < size
            )

        return replace(
            book, bids=subtract(book.bids, used["sell"]), asks=subtract(book.asks, used["buy"])
        )

    def submit(
        self,
        quotes,
        config,
        ledgers,
        books,
        now,
        typical=None,
        *,
        hedge_order_id=None,
        raise_on_rejection=False,
    ):
        """Lock an entire pair or neither. No simulator action until the next committed tick."""
        pending = []
        try:
            for i, q in enumerate(quotes):
                if q.venue not in RULES or q.venue not in ledgers or q.venue not in books:
                    raise ValueError(f"No supported book and ledger for {q.venue}")
                self.serial += 1
                order_id = f"P{self.serial:08}"
                limits = config
                if q.strategy in ("exit", "hedge"):
                    # The selected venue deducts its own fills and locks inside reserve().
                    others = (ledger for v, ledger in ledgers.items() if v != q.venue)
                    quantity, loss = exit_room(config, others)
                    limits = replace(config, exit_qty=quantity, exit_loss=loss)
                ledgers[q.venue].reserve(
                    order_id,
                    q,
                    limits,
                    self.remaining(books[q.venue]),
                    now,
                    typical=typical,
                    hedge_order_id=hedge_order_id,
                )
                delay = self.latency.second_leg if i else self.latency.submit
                pending.append(Order(order_id, q, now, now + delay))
        except ValueError as exc:
            for o in pending:
                ledgers[o.q.venue].release(o.id)
            if raise_on_rejection:
                raise
            self.log("rejected", str(exc))
            return []
        for o in pending:
            self.orders[o.id] = o
            self.log("intent", {"id": o.id, "reservation": ledgers[o.q.venue].reserves[o.id]})
        return pending

    def cancel(self, now, orders=None):
        for o in self.active if orders is None else orders:
            if not o.active or o.manual or o.cancel_at:
                continue
            o.cancel_at = now + self.latency.cancel
            if o.state != "unknown":
                o.state = "cancel pending"
            self.log("cancel", o.id)

    def _finish(self, o, ledger, state):
        o.live = False
        o.state = state
        if o.id in ledger.reserves:
            ledger.release(o.id)
        self.log(state, o.id)
        # Keep the recent history in the same completion order as the journal.
        self.orders[o.id] = self.orders.pop(o.id)

    def _fill(self, o, ledger, qty, price, now):
        fill_id = f"{o.id}.{o.fills + 1}"
        fee = ledger.reserves[o.id].fee
        if not ledger.fill(o.id, fill_id, qty, price, now):
            return
        o.fills += 1
        o.done += qty
        data = {
            "id": fill_id,
            "at": now,
            "venue": o.q.venue,
            "side": o.q.side,
            "qty": qty,
            "price": price,
            "fee": fee.charge(qty, price),
            "currency": fee.currency,
            "partial": o.done < o.q.qty,
        }
        self.executions.append(data)
        self.log("fill", data)
        if o.done == o.q.qty:
            self._finish(o, ledger, "filled")
        elif o.state not in ("unknown", "cancel pending"):
            o.state = "partially filled"

    def trade(self, trade, ledgers):
        # Synthetic tape is external. Only actual prints at or through our price
        # consume the queue. No advance on depth deletion or a touch.
        buy = trade.side == "sell"
        volume = trade.qty
        execution = trade.executed_at if isinstance(trade, LiveTrade) else trade.at
        latest = execution + trade.uncertainty_ms if isinstance(trade, LiveTrade) else execution
        orders = [
            o
            for o in self.orders.values()
            if o.live
            and o.q.venue == trade.venue
            and (o.q.side == "buy") == buy
            and (not isinstance(trade, LiveTrade) or o.arrival < execution <= trade.at)
            and (not o.cancel_at or latest < o.cancel_at)
        ]
        for o in sorted(orders, key=lambda o: (-o.q.price if buy else o.q.price, o.id)):
            if trade.price > o.q.price if buy else trade.price < o.q.price:
                break
            used = min(o.ahead, volume)
            volume -= used
            o.ahead -= used
            take = min(o.q.qty - o.done, down(volume, RULES[trade.venue].step))
            if take:
                self._fill(o, ledgers[trade.venue], take, o.q.price, execution)
                volume -= take

    def _arrive(self, o, ledger, book, now, config):
        q = o.q
        buy = q.side == "buy"
        book = self.remaining(book)
        try:
            check_book(book, now)
        except ValueError as exc:
            self.log("reason", str(exc))
            return self._finish(o, ledger, "rejected")
        if config and q.kind != "maker":
            violation = ledger.exposure_breaches(config, book).get(q.side)
            if violation:
                self.log("reason", violation)
                return self._finish(o, ledger, "rejected")
        levels = [
            (p, size)
            for p, size in (book.asks if buy else book.bids)
            if (p <= q.price if buy else p >= q.price)
        ]
        if (
            q.kind == "maker"
            and levels
            or q.kind == "fok"
            and sum(s for _, s in levels) < q.qty
            or self.latency.reject_second
            and q.strategy == "cross"
            and not buy
        ):
            self.log("reason", f"{o.id} {q.kind} unavailable at {q.price} on arrival")
            return self._finish(o, ledger, "rejected")
        if not o.cancel_at and o.state != "unknown":
            o.state = "acknowledged"
        self.log("acknowledged", o.id)
        if self.latency.lost_ack and q.kind == "maker":
            o.state = "unknown"
            o.resolve_at = now + TIMEOUT * 2
            self.log("unknown", o.id)
        # Keep only the sequence and our taker fills for live recovery. An
        # unfilled arrival must not replace the last consumed version.
        depth = self.consumed.get(book.venue)
        for p, size in levels:
            if not self._same_book(depth, book):
                depth = {"seq": book.seq, "buy": {}, "sell": {}}
                if not self.live:
                    depth["at"] = book.at
                self.consumed[book.venue] = depth
            taken = depth[q.side]
            take = min(q.qty - o.done, size)
            self._fill(o, ledger, take, p, now)
            key = str(p.normalize())
            taken[key] = taken.get(key, D(0)) + take
            if not o.active:
                return
        if q.kind in ("ioc", "fok"):
            return self._finish(o, ledger, "canceled")
        o.live = True
        o.ahead = sum((s for p, s in (book.bids if buy else book.asks) if p == q.price), D(0))

    def _cancel_settled_at(self, o):
        # The order stops matching at cancel_at. Keep its queue and lock until
        # the last admissible live report for a pre-cancel execution can arrive.
        delay = MAX_FEED_AGE if self.live and o.live and o.arrival < o.cancel_at else 0
        return max(o.cancel_at + delay, o.resolve_at)

    def deadlines(self, now):
        for o in self.orders.values():
            if not o.active or o.manual:
                continue
            if not o.live:
                yield o.arrival
                if o.state == "pending":
                    yield o.created + TIMEOUT
            if o.cancel_at:
                yield self._cancel_settled_at(o)
                if o.state != "unknown":
                    yield o.cancel_at - self.latency.cancel + TIMEOUT
            if o.resolve_at:
                yield o.resolve_at

    def settle(self, now, books, ledgers, config=None):
        for o in tuple(self.orders.values()):
            if not o.active or o.manual:
                continue
            ledger = ledgers[o.q.venue]
            if (
                o.cancel_at
                and now >= self._cancel_settled_at(o)
                and (o.live or o.cancel_at <= o.arrival)
            ):
                self._finish(o, ledger, "canceled")
                continue
            if not o.live and now >= o.arrival:
                self._arrive(o, ledger, books[o.q.venue], now, config)
            if not o.active:
                continue
            if o.resolve_at and now >= o.resolve_at:
                o.resolve_at = 0
                o.state = "cancel pending" if o.cancel_at else "acknowledged"
                self.log("reconciled", o.id)
            if o.cancel_at and now >= self._cancel_settled_at(o):
                self._finish(o, ledger, "canceled")
            elif o.state != "unknown" and (
                (not o.live and now - o.created >= TIMEOUT)
                or (now < o.cancel_at and now - o.cancel_at + self.latency.cancel >= TIMEOUT)
            ):
                o.state = "unknown"
                self.log("unknown", o.id)
