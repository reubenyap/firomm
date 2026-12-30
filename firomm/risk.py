"""Decimal cash flows and the common order gate. Amounts are in FIRO or USDT."""

import itertools
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, getcontext, localcontext
from decimal import Decimal as D
from functools import wraps

from .model import Book, Config, Quote
from .venues import RULES

BP = D(10000)
ZERO = D(0)


def accounting_precision(method):
    """Keep price × quantity × fee exact across reservation and partial fills.

    Two 12-digit integer parts, up to 24 decimals for inventory and rate,
    and five price decimals need up to 77 digits. Never round a shortfall away.
    """

    @wraps(method)
    def call(*args, **kwargs):
        if getcontext().prec >= 80:
            return method(*args, **kwargs)
        with localcontext(prec=80):
            return method(*args, **kwargs)

    return call


def down(value: D, step: D) -> D:
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def up(value: D, step: D) -> D:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def positive(value) -> bool:
    return isinstance(value, D) and value.is_finite() and value > 0


def order_loss(buy, price, qty, bid, fee):
    """Worst loss at the current bid, without credit for a possible gain."""
    gain = (bid - price if buy else price - bid) * qty
    return max(ZERO, max(bid, price) * qty * fee - gain)


@dataclass(frozen=True)
class Fee:
    """A paper fee ceiling. Token fees are covered from cash at a fixed conversion."""

    rate: D
    currency: str = "USDT"
    quantum: D = ZERO
    usdt_per_token: D | None = None

    def __post_init__(self):
        if not (isinstance(self.rate, D) and self.rate.is_finite() and 0 <= self.rate < 1):
            raise ValueError("Missing or invalid fee ceiling")
        if (
            not self.currency
            or not isinstance(self.quantum, D)
            or not self.quantum.is_finite()
            or self.quantum < 0
        ):
            raise ValueError("Missing fee currency or invalid rounding increment")
        if self.currency not in ("FIRO", "USDT") and not positive(self.usdt_per_token):
            raise ValueError(f"Missing USDT conversion for {self.currency}")

    @property
    def fx(self) -> D:
        return D(1) if self.currency in ("FIRO", "USDT") else self.usdt_per_token

    @accounting_precision
    def charge(self, qty: D, price: D) -> D:
        amount = qty * self.rate
        if self.currency != "FIRO":
            amount = amount * price / self.fx
        return up(amount, self.quantum) if self.quantum else amount

    @accounting_precision
    def flows(self, buy: bool, qty: D, price: D, step: D | None = None) -> tuple[D, D]:
        """Positive FIRO and cash amounts exchanged, including fees once.

        For reservations use one fee rounded up per smallest possible execution.
        For settlements round the single reported charge.
        """
        side = 1 if buy else -1
        if self.currency != "FIRO" and not self.quantum:
            return qty, qty * price * (1 + side * self.rate)
        unit = step or qty
        charge = self.charge(unit, price) * (qty / unit)
        if self.currency == "FIRO":
            return qty - side * charge, qty * price
        return qty, qty * price + side * charge * self.fx

    @accounting_precision
    def floor(self, cost: D | None, target: D, tick: D, step: D, buffer: D = ZERO) -> D:
        if not positive(cost):
            raise ValueError("No known lot cost basis")
        if not target.is_finite() or target < 0 or not buffer.is_finite() or buffer < 0:
            raise ValueError("Protected return and fee buffer must be nonnegative")
        required = cost * (1 + target) + buffer
        if self.currency == "FIRO":
            base, _ = self.flows(False, step, D(1))
            return up(required * base / step, tick)
        # One extra fee quantum per step bounds rounding on *every* partial.
        extra = self.quantum * self.fx / step if self.rate else ZERO
        return up((required + extra) / (1 - self.rate), tick)


def sweep(levels, qty: D) -> tuple[D, D, D]:
    """Return executed value, last price and unmatched quantity in book order."""
    value = last = ZERO
    for price, available in levels:
        if not qty:
            break
        amount = min(qty, available)
        value += price * amount
        last = price
        qty -= amount
    return value, last, qty


def walk(levels, qty: D) -> D:
    value, _, missing = sweep(levels, qty)
    if missing:
        raise ValueError(f"Depth is short by {missing} FIRO")
    return value


def check_book(book: Book, now: int) -> None:
    if not book.healthy or not book.at <= now <= book.valid_until:
        raise ValueError(f"{book.venue} {book.reason or 'stale or disconnected'} ({now - book.at} ms)")
    for levels, sign in ((book.bids, 1), (book.asks, -1)):
        if not levels or any(not positive(p) or not positive(q) for p, q in levels):
            raise ValueError(f"{book.venue} missing or invalid depth")
        if any(sign * p <= sign * n for (p, _), (n, _) in itertools.pairwise(levels)):
            raise ValueError(f"{book.venue} unsorted or duplicate levels")
    if book.bids[0][0] >= book.asks[0][0]:
        raise ValueError(f"{book.venue} crossed at {book.bids[0][0]} / {book.asks[0][0]}")


def depth(book: Book) -> tuple[D, D]:
    mid = book.mid
    bids = sum((q for p, q in book.bids if p >= mid * D(".99")), ZERO)
    asks = sum((q for p, q in book.asks if p <= mid * D("1.01")), ZERO)
    return bids, asks


@dataclass
class Lot:
    id: str
    qty: D
    cost: D | None
    at: int
    order_id: str | None = None


@dataclass
class Reservation:
    quote: Quote
    remaining: D
    cash: D
    lots: dict[str, D]
    at: int
    fee: Fee
    loss: D = ZERO


@accounting_precision
def exit_room(config: Config, ledgers) -> tuple[D, D]:
    """Deduct fills and still-reserved exits from the operator's session caps."""
    quantity, loss = config.exit_qty, config.exit_loss
    for ledger in ledgers:
        quantity -= ledger.exit_used
        loss -= ledger.exit_loss
        for lock in ledger.reserves.values():
            if lock.quote.strategy in ("exit", "hedge"):
                quantity -= lock.remaining
                loss -= lock.loss
    return quantity, loss


@dataclass
class Ledger:
    """One profile and venue. All nonterminal intents keep their reservations."""

    # The persistent writer supplies a lookup after commit. It isn't part
    # of the serialized ledger or the isolated copies used for quote previews.
    archived = None

    cash: D
    lots: list[Lot] = field(default_factory=list)
    reserves: dict[str, Reservation] = field(default_factory=dict)
    realized: D = ZERO
    fees: dict[str, D] = field(default_factory=dict)
    spent: D = ZERO
    consecutive_buys: int = 0
    buy_hold: bool = False
    exit_used: D = ZERO
    exit_loss: D = ZERO
    venue: str = ""
    order_ids: dict[str, int] = field(default_factory=dict)
    fills: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        data["lots"] = [Lot(**lot) for lot in data["lots"]]
        data["reserves"] = {
            key: Reservation(**{**item, "quote": Quote(**item["quote"]), "fee": Fee(**item["fee"])})
            for key, item in data["reserves"].items()
        }
        return cls(**data)

    @property
    @accounting_precision
    def firo(self):
        return sum((lot.qty for lot in self.lots), ZERO)

    @property
    @accounting_precision
    def free_cash(self):
        return self.cash - sum((res.cash for res in self.reserves.values()), ZERO)

    @property
    @accounting_precision
    def free_firo(self):
        return self.firo - sum((sum(res.lots.values()) for res in self.reserves.values()), ZERO)

    def deposit(self, lot_id: str, qty: D, unit_cost: D | None, now: int, *, order_id=None):
        if not positive(qty) or (unit_cost is not None and not positive(unit_cost)):
            raise ValueError("Deposit requires positive quantity and known positive or absent basis")
        if any(lot.id == lot_id for lot in self.lots):
            raise ValueError(f"Duplicate lot {lot_id}")
        self.lots.append(Lot(lot_id, qty, unit_cost, now, order_id))

    @accounting_precision
    def mark(
        self, book: Book, fee: D | Fee, qty: D | None = None, *, skip_bids: D = ZERO
    ) -> tuple[D, D]:
        """Mark total inventory, including reserved lots, against external bids once."""
        qty = self.firo if qty is None else qty
        fee = fee if isinstance(fee, Fee) else Fee(fee)
        step = RULES[book.venue].step
        value = ZERO
        for price, size in book.bids:
            if qty == 0:
                break
            if skip_bids:
                used = min(skip_bids, size)
                skip_bids -= used
                size -= used
                if not size:
                    continue
            # Mark even odd-lot inventory proportionally, but apply the
            # worst fee rounding of a minimum-size execution at each level.
            base, cash = fee.flows(False, step, price)
            if cash <= 0:
                break
            units = min(qty, size * base / step)
            value += units * cash / base
            qty -= units
        return value, qty

    def available(self):
        for lot in self.lots:
            locked = sum(r.lots.get(lot.id, ZERO) for r in self.reserves.values())
            if lot.qty > locked:
                yield lot, lot.qty - locked

    def floors(self, config: Config, fee: Fee, venue: str):
        rules = RULES[venue]
        for lot, qty in self.available():
            if lot.cost is not None:
                price = fee.floor(lot.cost, config.gain_bp / BP, rules.tick, rules.step, config.buffer)
                yield price, lot, qty

    def _select(self, config, charge, quote, needed, proceeds, hedge_order_id):
        exit_order = quote.strategy in ("exit", "hedge")
        if exit_order:
            if not config.exit_confirmed or quote.kind not in ("ioc", "fok"):
                raise ValueError("A bounded exit needs separate confirmation and immediate execution")
            quantity, allowance = exit_room(config, (self,))
            if quote.qty > quantity:
                raise ValueError(f"Only {max(ZERO, quantity)} FIRO remains under the session exit cap.")
            if quote.price < config.exit_price:
                raise ValueError(f"Exit price {quote.price} is below the minimum {config.exit_price}.")
            if charge.currency != "FIRO" and charge.quantum and charge.rate:
                # An improved price can push the fee across a rounding boundary.
                extra = charge.quantum * charge.fx * quote.qty / RULES[quote.venue].step
                proceeds = quote.qty * quote.price * (1 - charge.rate) - extra
        shares = {}
        loss = ZERO
        remaining = needed
        eligible = self.floors(config, charge, quote.venue)
        if quote.strategy == "hedge":
            if not hedge_order_id or hedge_order_id in self.reserves:
                raise ValueError("A hedge needs a reconciled buy order")
            # A cheaper starting lot must never mask the actual residual loss.
            eligible = (row for row in eligible if row[1].order_id == hedge_order_id)
        floors = sorted(eligible, key=lambda row: row[0])
        for floor_price, lot, free in floors:
            if not exit_order and floor_price > quote.price:
                break
            take = min(free, remaining)
            shares[lot.id] = take
            loss += max(ZERO, lot.cost - proceeds / needed) * take
            remaining -= take
            if not remaining:
                break
        if remaining:
            if exit_order:
                raise ValueError(f"Short {remaining} FIRO in free eligible lots with known basis.")
            detail = next(
                (f"next floor {p}" for p, _, _ in floors if p > quote.price),
                "insufficient free lots with known basis",
            )
            raise ValueError(f"Short {remaining} eligible FIRO at {quote.price}, {detail}")
        if exit_order and loss > allowance:
            raise ValueError(
                f"Loss of up to {loss} USDT exceeds the remaining session allowance of {allowance} USDT."
            )
        return shares, loss

    def _check_exposure(self, config, book, charge, side):
        """Project this entire side filling, with no credit for the opposite side."""
        locks = (r for r in self.reserves.values() if r.quote.side == side)
        if side == "buy":
            committed = self.spent + self.cash - self.free_cash
            if committed > config.buy_budget:
                raise ValueError(f"Acquisition cost {committed} exceeds {config.buy_budget} USDT")
            projected = self.firo + sum(r.remaining for r in locks)
            if projected > config.max_qty:
                raise ValueError(f"All bids yield {projected} above {config.max_qty} FIRO")
            proceeds, missing = self.mark(book, charge, projected)
            if missing:
                raise ValueError(f"All bids leave {missing} unpriced FIRO")
            weight = proceeds / (proceeds + self.free_cash) if proceeds else ZERO
            if weight > config.high:
                raise ValueError(f"All bids raise exposure to {weight:.3%} above {config.high:.3%}")
        else:
            # A better taker execution leaves more cash and therefore a lower
            # FIRO weight. Bound every unit by the best executable price and
            # exclude the bids used in that sale from the remaining FIRO mark.
            all_cash = self.cash
            taker_qty = ZERO
            for r in locks:
                price = r.quote.price
                if r.quote.kind != "maker" and price <= book.bids[0][0]:
                    price = book.bids[0][0]
                    taker_qty += r.remaining
                all_cash += r.fee.flows(False, r.remaining, price)[1]
            proceeds, missing = self.mark(book, charge, self.free_firo, skip_bids=taker_qty)
            if missing:
                raise ValueError(f"All asks leave {missing} unpriced FIRO")
            weight = proceeds / (proceeds + all_cash)
            if weight < config.low:
                raise ValueError(f"All asks cut exposure to {weight:.3%} below {config.low:.3%}")

    @accounting_precision
    def exposure_breaches(self, config: Config, book: Book) -> dict[str, str]:
        """Recheck outstanding locks after a move, including partial remainders."""
        breaches = {}
        # A lower liquidation mark stresses the ask bound, a higher one the
        # bid bound. Check every distinct fee in stable reservation order.
        charges = dict.fromkeys(r.fee for r in self.reserves.values())
        for side in ("buy", "sell"):
            if not any(r.quote.side == side for r in self.reserves.values()):
                continue
            try:
                for charge in charges:
                    self._check_exposure(config, book, charge, side)
            except ValueError as error:
                breaches[side] = str(error)
        return breaches

    @accounting_precision
    def reserve(
        self,
        order_id: str,
        quote: Quote,
        config: Config,
        book: Book,
        now: int,
        fee: Fee | None = None,
        typical=None,
        hedge_order_id: str | None = None,
    ):
        """All checks precede mutation. The caller journals the intent and lock together."""
        check_book(book, now)
        if (
            not order_id
            or order_id in self.order_ids
            or (self.archived and self.archived("order", order_id) is True)
        ):
            raise ValueError(f"Duplicate or empty order ID {order_id}")
        if quote.venue != book.venue or book.venue not in RULES or self.venue not in ("", book.venue):
            raise ValueError("Wrong venue for order")
        if quote.side not in ("buy", "sell") or quote.kind not in ("maker", "limit", "ioc", "fok"):
            raise ValueError("Unsupported side or order type")
        if quote.kind == "limit" and not config.ordinary:
            raise ValueError("Ordinary limit experiment disabled")
        buy = quote.side == "buy"
        if buy and quote.strategy in ("exit", "hedge"):
            raise ValueError("Only bounded inventory sales are supported")
        rules = RULES[book.venue]
        price, qty = quote.price, quote.qty
        if not positive(price) or not positive(qty):
            raise ValueError("Quantity and price must be finite positive decimals")
        if price % rules.tick or qty % rules.step:
            raise ValueError(
                f"Price {price} needs tick {rules.tick}, size {qty} needs step {rules.step}"
            )
        value = price * qty
        if qty < rules.min_qty or value < rules.min_value:
            raise ValueError(
                f"{qty} FIRO / {value} USDT below minimum {rules.min_qty} / {rules.min_value}"
            )
        if not config.lower <= price <= config.upper:
            raise ValueError(f"Price {price} outside {config.lower} to {config.upper}")
        if quote.kind == "maker" and (price >= book.asks[0][0] if buy else price <= book.bids[0][0]):
            raise ValueError(f"Maker at {price} would cross the external book")
        for r in self.reserves.values():
            other = r.quote
            if other.side == quote.side:
                if price == other.price:
                    raise ValueError(f"Duplicate active {quote.side} at {price}")
            elif price >= other.price if buy else price <= other.price:
                raise ValueError(f"Self-cross against {other.strategy} {other.side} at {other.price}")
        gross = value + sum(r.remaining * r.quote.price for r in self.reserves.values())
        if quote.strategy == "cross":
            if value > config.route_budget:
                raise ValueError(f"Route {value} exceeds {config.route_budget} USDT")
        elif quote.strategy not in ("exit", "hedge"):
            if gross > config.budget * D(".02"):
                raise ValueError(f"Open value {gross} exceeds {config.budget * D('.02')} USDT")
            index = 0 if buy else 1
            size = depth(book)[index]
            cap = min(size, typical[index] if typical is not None else size) / 10
            if qty > cap:
                raise ValueError(f"{qty} FIRO above depth allowance {cap}")
        charge = fee or Fee(config.fee)
        base, cash = charge.flows(buy, qty, price, rules.step)
        if min(base, cash) <= 0:
            raise ValueError(f"Rounded fee consumes {qty} FIRO or {value} USDT")
        if self.mark(book, charge)[1]:
            raise ValueError(f"Cannot price all {self.firo} FIRO")
        shares, loss = {}, ZERO
        if buy:
            if config.template == "Two-sided range" and self.buy_hold:
                raise ValueError("Review required after three consecutive buy fills")
            if cash > self.free_cash:
                raise ValueError(f"Need {cash} USDT, only {self.free_cash} free")
            floor = charge.floor(
                cash / base, config.gain_bp / BP, rules.tick, rules.step, config.buffer
            )
            if floor > config.upper:
                raise ValueError(f"Bid {price} needs a sale at {floor} above {config.upper}")
        else:
            shares, loss = self._select(config, charge, quote, base, cash, hedge_order_id)
        reservation = Reservation(quote, qty, cash if buy else ZERO, shares, now, charge, loss)
        proposed = replace(self, reserves={**self.reserves, order_id: reservation})
        breaches = proposed.exposure_breaches(config, book)
        if breaches:
            raise ValueError(next(iter(breaches.values())))
        self.venue = quote.venue
        self.order_ids[order_id] = now
        self.reserves[order_id] = reservation

    def release(self, order_id: str):
        """Caller must have reconciled a terminal outcome, including late fills."""
        del self.reserves[order_id]

    @accounting_precision
    def fill(self, order_id: str, trade_id: str, qty: D, price: D, now: int) -> bool:
        # Ledger scope is exactly one profile, venue and FIRO/USDT market.
        if trade_id in self.fills or (self.archived and self.archived("fill", trade_id) is True):
            return False
        if not trade_id or order_id not in self.reserves:
            raise ValueError("Missing trade ID or order reservation")
        r = self.reserves[order_id]
        buy = r.quote.side == "buy"
        if not positive(price) or not positive(qty) or qty > r.remaining:
            raise ValueError(f"Invalid fill {qty} at {price}, remaining {r.remaining}")
        # The fee ceiling assumes the smallest possible partial is one step.
        # Invalid reports leave the lock intact for reconciliation.
        rules = RULES[r.quote.venue]
        if qty % rules.step or price % rules.tick:
            raise ValueError(f"Fill {qty} at {price} violates step {rules.step} or tick {rules.tick}")
        if price > r.quote.price if buy else price < r.quote.price:
            raise ValueError(f"Fill {price} beyond limit {r.quote.price}")
        base, cash = r.fee.flows(buy, qty, price)
        if min(base, cash) <= 0:
            raise ValueError("Nonpositive net settlement")
        if buy:
            if cash > r.cash:
                raise ValueError(f"Fill {cash} exceeds lock {r.cash}")
            self.deposit(f"buy/{trade_id}", base, cash / base, now, order_id=order_id)
            r.cash -= cash
            self.cash -= cash
            self.spent += cash
            self.consecutive_buys += 1
            if self.consecutive_buys >= 3:
                self.buy_hold = True
        else:
            if base > sum(r.lots.values()):
                raise ValueError(f"Fill {base} exceeds reserved lots")
            remaining, cost, loss = base, ZERO, ZERO
            # Checkpoint JSON sorts object keys. Consume in acquisition order
            # independent of reservation mapping order, even after a crash.
            for lot in self.lots:
                if lot.id not in r.lots:
                    continue
                take = min(remaining, r.lots[lot.id])
                cost += lot.cost * take
                loss += max(ZERO, lot.cost - cash / base) * take
                lot.qty -= take
                r.lots[lot.id] -= take
                remaining -= take
                if not remaining:
                    break
            r.lots = {k: v for k, v in r.lots.items() if v}
            self.lots = [lot for lot in self.lots if lot.qty]
            self.realized += cash - cost
            self.cash += cash
            self.spent = max(ZERO, self.spent - cash)
            if r.quote.strategy in ("exit", "hedge"):
                self.exit_used += qty
                self.exit_loss += loss
                r.loss = max(ZERO, r.loss - loss)
            self.consecutive_buys = 0
        currency = r.fee.currency
        self.fees[currency] = self.fees.get(currency, ZERO) + r.fee.charge(qty, price)
        self.fills[trade_id] = order_id
        r.remaining -= qty
        if not r.remaining:
            self.release(order_id)
        return True
