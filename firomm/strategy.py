"""Deterministic paper strategies. All book inputs contain external size only."""

from dataclasses import dataclass, field, replace
from decimal import Decimal as D
from itertools import pairwise, permutations
from math import lcm
from statistics import median

from .model import LIVE_VENUES, MAX_FEED_AGE, VENUES, Book, Config, Quote
from .risk import (
    BP,
    ZERO,
    Fee,
    Ledger,
    accounting_precision,
    check_book,
    depth,
    down,
    positive,
    sweep,
    up,
)
from .venues import RULES, restoration


def external(book: Book, visible_orders) -> Book:
    """Subtract resting size when an input includes the simulated account's orders."""
    visible_orders = tuple(visible_orders)

    def strip(levels, side):
        own = {}
        for order in visible_orders:
            if order.venue == book.venue and order.side == side:
                own[order.price] = own.get(order.price, ZERO) + order.qty
        return tuple((p, q - own.get(p, ZERO)) for p, q in levels if q > own.get(p, ZERO))

    return replace(book, bids=strip(book.bids, "buy"), asks=strip(book.asks, "sell"))


def reference(config: Config, books: dict[str, Book], now: int) -> tuple[D, bool]:
    if config.venue not in books:
        raise ValueError(f"No book for {config.venue}")
    mids = []
    for venue, book in books.items():
        try:
            check_book(book, now)
            if min(depth(book)) * book.mid < RULES[venue].min_value:
                raise ValueError(f"{venue} lacks minimum tradable depth within 1%")
        except ValueError:
            if venue == config.venue:
                raise
            continue
        mids.append(book.mid)
    single = len(mids) == 1
    if single and not config.single:
        raise ValueError("Only one valid book. Single-book paper mode requires opt-in")
    mid = median(mids)
    difference = max(mids) - min(mids) if len(mids) == 2 else abs(books[config.venue].mid - mid)
    divergence = BP * difference / mid
    if divergence > 150:
        raise ValueError(f"Reference disagreement {divergence:.2f} bp exceeds 150 bp")
    if not config.lower <= mid <= config.upper:
        raise ValueError(f"Reference {mid} outside {config.lower} to {config.upper}")
    return mid, single


def skew(config: Config, weight: D) -> D:
    low, high = config.target - config.deadband, config.target + config.deadband
    if not 0 <= config.low < low < high < config.high <= 1:
        raise ValueError("Deadband must fit strictly inside weight bounds")
    if weight > high:
        return min(D(1), (weight - high) / (config.high - high))
    if weight < low:
        return max(D(-1), (weight - low) / (low - config.low))
    return ZERO


def prices(reference_price: D, z: D, skew_bp: D, width_bp: D, tick: D):
    center = reference_price * (1 - z * skew_bp / BP)
    bid = down(center * (1 - width_bp / BP), tick)
    ask = up(center * (1 + width_bp / BP), tick)
    return bid, ask, 1 - max(z, ZERO), 1 - max(-z, ZERO)


def spread_shortfall(config: Config, qty: D, bid: D, ask: D, step: D) -> str:
    """Explain a buy and sale that would not cover fees, adverse selection, latency and edge."""
    fee = Fee(config.fee)
    required = (config.adverse_bp + config.latency_bp + config.edge_bp) / BP
    paid = fee.flows(True, qty, bid, step)[1]
    received = fee.flows(False, qty, ask, step)[1]
    if received < paid * (1 + required):
        return f"Net spread {received - paid} below {paid * required} USDT"
    return ""


def _preview(ledger: Ledger) -> Ledger:
    # Reservation changes do not mutate lots, fills or existing locks.
    return replace(ledger, reserves=ledger.reserves.copy(), order_ids=ledger.order_ids.copy())


@accounting_precision
def scheduled_plan(
    config: Config,
    ledger: Ledger,
    books: dict[str, Book],
    now: int,
    caution: bool,
    typical,
    due: D,
    *,
    remaining: dict[str, Book] | None = None,
) -> tuple[tuple[Quote, ...], tuple[str, ...]]:
    """Preview one passive order from released FIRO or fee-inclusive USDT."""
    try:
        if not config.scheduled or config.ordinary or config.exit_confirmed:
            raise ValueError("Scheduled orders require maker-only simulation without loss exits.")
        if not positive(due):
            raise ValueError("No scheduled amount is due yet.")
        if not positive(config.participation) or config.participation > D(".10"):
            raise ValueError("The share of visible depth must be above 0% and at most 10%.")
        if any(r.quote.strategy == "schedule" for r in ledger.reserves.values()):
            raise ValueError("Wait for the previous scheduled order to settle.")
        _, single = reference(config, books, now)
        venue = config.venue
        book = (books if remaining is None else remaining).get(venue)
        if not book or not book.bids or not book.asks:
            raise ValueError(f"{venue} snapshot liquidity exhausted")
        check_book(book, now)
        rules, fee = RULES[venue], Fee(config.fee)
        buy = config.template == "Buyback"
        side = 0 if buy else 1
        current = depth(book)[side]
        size_cap = min(current, typical[side] if typical else current) * config.participation
        gross = sum(r.remaining * r.quote.price for r in ledger.reserves.values())
        headroom = config.budget * D(".02") - gross
        if headroom <= 0:
            raise ValueError(f"Open orders worth {gross} USDT use the 2% limit.")
        budget = config.order_cap(single=single, caution=caution)
        bid, ask = book.bids[0][0], book.asks[0][0]
        improve = rules.tick if ask - bid >= 2 * rules.tick else ZERO
        limit = config.price_limit
        if limit is not None and (not positive(limit) or not config.lower <= limit <= config.upper):
            raise ValueError(f"Price limit {limit} outside {config.lower} to {config.upper}")
        if buy:
            price = down(min(bid + improve, limit or config.upper), rules.tick)
            if price < config.lower or price <= 0:
                raise ValueError(
                    f"Passive bid {price} below the bracket minimum {config.lower}. "
                    "Buyback improves the best bid by at most one tick."
                )
            locked = ledger.cash - ledger.free_cash
            funds = min(due, budget, ledger.free_cash, config.buy_budget - ledger.spent - locked)
            if funds <= 0:
                raise ValueError("No free USDT or acquisition budget remains.")
            reserved = sum(r.remaining for r in ledger.reserves.values() if r.quote.side == "buy")
            capacity = config.max_qty - ledger.firo - reserved
            if capacity <= 0:
                raise ValueError(f"The {config.max_qty} FIRO ceiling is already committed.")
            unit_cost = fee.flows(True, D(1), price)[1]
            qty = down(min(size_cap, capacity, funds / unit_cost, headroom / price), rules.step)
        else:
            price = up(max(ask - improve, limit or config.lower), rules.tick)
            if price > config.upper:
                raise ValueError(
                    f"Passive ask {price} above the bracket maximum {config.upper}. "
                    "Liquidation improves the best ask by at most one tick."
                )
            size_cap = min(size_cap, due)
            budget = min(budget, headroom)
            free = ZERO
            for floor, _, amount in sorted(ledger.floors(config, fee, venue), key=lambda row: row[0]):
                if floor > config.upper:
                    if not free:
                        raise ValueError(f"Lot floor {floor} above ceiling {config.upper}")
                    break
                price = max(price, floor)
                free += amount
                if free >= down(min(size_cap, budget / price), rules.step):
                    break
            if not free:
                raise ValueError(f"No free known-basis lots among {ledger.free_firo} FIRO")
            qty = down(min(size_cap, free, budget / price), rules.step)
        if qty <= 0:
            raise ValueError(f"Below {rules.step} FIRO after schedule, inventory and depth limits.")
        quote = Quote(venue, "buy" if buy else "sell", price, qty, "maker", "schedule")
        _preview(ledger).reserve("preview/schedule", quote, config, book, now, typical=typical)
        return (quote,), ()
    except ValueError as error:
        return (), (str(error),)


def range_plan(
    config: Config,
    ledger: Ledger,
    books: dict[str, Book],
    now: int,
    caution: bool = False,
    typical=None,
    *,
    remaining: dict[str, Book] | None = None,
) -> tuple[tuple[Quote, ...], tuple[str, ...]]:
    try:
        mid, single = reference(config, books, now)
        book = (books if remaining is None else remaining)[config.venue]
        if not book.bids or not book.asks:
            raise ValueError(f"{book.venue} snapshot liquidity exhausted")
        fee = Fee(config.fee)
        proceeds, missing = ledger.mark(book, fee)
        if missing or proceeds + ledger.cash == 0:
            raise ValueError(f"Cannot price portfolio, {missing} FIRO unpriced")
        z = skew(config, proceeds / (proceeds + ledger.cash))
    except ValueError as error:
        return (), (str(error),)
    rules = RULES[config.venue]
    shadow = _preview(ledger)
    result, reasons = [], []
    budget = config.order_cap(single=single, caution=caution)
    required = (config.adverse_bp + config.latency_bp + config.edge_bp) / BP
    # Solve (1+h)(1-fee) >= (1-h)(1+fee)(1+required) for h as well
    # as imposing the explicit sum-of-budgets floor on the full width.
    cost = (1 + fee.rate) * (1 + required)
    net = 1 - fee.rate
    minimum = BP * max(fee.rate + required / 2, (cost - net) / (cost + net))
    current = depth(book)
    for level, width in enumerate(config.widths, start=1):
        width = max(width, minimum) * (D("1.5") if caution else 1)
        bid, ask, buy_size, sell_size = prices(mid, z, config.skew_bp, width, rules.tick)
        for side, price, size, i in (("buy", bid, buy_size, 0), ("sell", ask, sell_size, 1)):
            try:
                if price <= 0 or not size:
                    raise ValueError(f"Blocked at skew {z:.3f}, price {price}")
                available = min(current[i], typical[i] if typical else current[i]) / 10
                qty = down(min(budget * size / price, available), rules.step)
                if side == "sell":
                    # Use the cheapest free lots first. Require the highest floor
                    # used, even when only a tiny portion of that lot is needed.
                    # Never raise the price for a dearer lot once the cheaper
                    # ones cover a minimum order. Quote that smaller size instead.
                    # ponytail: the dearer lot goes unquoted meanwhile. Add a second
                    # ask at its floor if resting there matters.
                    free = ZERO
                    for floor, _, amount in sorted(
                        shadow.floors(config, fee, book.venue), key=lambda r: r[0]
                    ):
                        if floor > config.upper:
                            if not free:
                                raise ValueError(f"Lot floor {floor} above ceiling {config.upper}")
                            break
                        cheap = down(free, rules.step)
                        if (
                            floor > price
                            and cheap >= max(rules.step, rules.min_qty)
                            and cheap * price >= rules.min_value
                        ):
                            break
                        price = max(price, floor)
                        free += amount
                        if free >= qty:
                            break
                    if not free:
                        raise ValueError(f"No free known-basis lots among {shadow.free_firo} FIRO")
                    qty = down(min(qty, free, budget * size / price), rules.step)
                if qty <= 0:
                    raise ValueError(f"Below {rules.step} FIRO after size and depth limits")
                shortfall = spread_shortfall(config, qty, bid, max(price, ask), rules.step)
                if shortfall:
                    raise ValueError(shortfall)
                quote = Quote(config.venue, side, price, qty, "limit" if config.ordinary else "maker")
                shadow.reserve(f"preview/{level}/{side}", quote, config, book, now, typical=typical)
                result.append(quote)
            except ValueError as error:
                reasons.append(f"{side.title()} {level}: {error}")
    return tuple(result), tuple(reasons)


@dataclass(frozen=True)
class Route:
    buy: Quote
    sell: Quote
    buy_vwap: D = ZERO
    sell_vwap: D = ZERO
    buy_fee: D = ZERO
    sell_fee: D = ZERO
    restoration: D = ZERO
    risk: D = ZERO
    surplus: D = ZERO
    edge_bp: D = ZERO
    reason: str = ""
    price_signal: bool = False


def common_step(a: D, b: D) -> D:
    scale = 10 ** max(0, -a.as_tuple().exponent, -b.as_tuple().exponent)
    return D(lcm(int(a * scale), int(b * scale))) / scale


def leg_cash(levels, qty, buy, fee, step):
    """Apply the ceiling per executed level and minimum fill, once."""
    cash = ZERO
    for price, size in levels:
        take = min(size, qty)
        cash += fee.flows(buy, take, price, step)[1]
        qty -= take
        if not qty:
            return cash
    raise ValueError(f"Insufficient liquidity for {qty} FIRO")


def economics(cost, proceeds, restore, reserve):
    surplus = proceeds - cost - restore - reserve
    return surplus, BP * surplus / cost


def _probe(config, ledgers, books, now, fees, funding, src, dst, amount, remaining, rules=RULES):
    buy = Quote(src, "buy", ZERO, amount, config.route_kind, "cross")
    sell = Quote(dst, "sell", ZERO, amount, config.route_kind, "cross")
    route = Route(buy, sell)
    try:
        if src not in books or dst not in books or src not in remaining or dst not in remaining:
            raise ValueError("Missing book for one leg")
        a, b = remaining[src], remaining[dst]
        check_book(a, now)
        check_book(b, now)
        delta = abs(a.at - b.at)
        if delta > 500:
            raise ValueError(f"Books differ by {delta} ms, limit 500 ms")
        buy_mid, sell_mid = books[src].mid, books[dst].mid
        if not config.lower <= buy_mid <= config.upper or not config.lower <= sell_mid <= config.upper:
            raise ValueError(f"Midpoints {buy_mid} and {sell_mid} must stay within the fixed range")
        buy_fee, sell_fee = fees.get(src), fees.get(dst)
        if not isinstance(buy_fee, Fee) or not isinstance(sell_fee, Fee):
            return replace(route, reason=f"Missing fee ceiling for {src} or {dst}")
        restore = (
            restoration(src, dst, a.asks[0][0], config.restoration)
            if funding is None
            else funding.get((src, dst))
        )
        if not isinstance(restore, D) or not restore.is_finite() or restore < 0:
            raise ValueError(f"No verified restoration cost for {src} to {dst}")
        # Match net base flows, not gross order quantities. Never silently
        # resize the user's exact probe or rely on fractional exchange steps.
        left, right = rules[src].step, rules[dst].step
        for fee, step in ((buy_fee, left), (sell_fee, right)):
            if fee.currency == "FIRO" and fee.quantum and (step * fee.rate) % fee.quantum:
                raise ValueError(
                    "FIRO fee rounding depends on partial fills. Net size cannot be matched"
                )
        net_left = buy_fee.flows(True, left, D(1))[0]
        net_right = sell_fee.flows(False, right, D(1))[0]
        if net_left <= 0 or amount % common_step(net_left, net_right):
            raise ValueError(f"{amount} FIRO cannot match net tradable steps {net_left} / {net_right}")
        buy_qty, sell_qty = amount / net_left * left, amount / net_right * right
        buy_value, cap, short_buy = sweep(a.asks, buy_qty)
        sell_value, floor, short_sell = sweep(b.bids, sell_qty)
        if short_buy or short_sell:
            raise ValueError(f"Depth short by {short_buy} buy / {short_sell} sell FIRO")
        buy = replace(buy, qty=buy_qty, price=cap)
        sell = replace(sell, qty=sell_qty, price=floor)
        bv, sv = buy_value / buy_qty, sell_value / sell_qty
        cost = leg_cash(a.asks, buy_qty, True, buy_fee, left)
        proceeds = leg_cash(b.bids, sell_qty, False, sell_fee, right)
        surplus, edge = economics(cost, proceeds, restore, config.risk_reserve)
        route = Route(
            buy,
            sell,
            bv,
            sv,
            cost - buy_value,
            sell_value - proceeds,
            restore,
            config.risk_reserve,
            surplus,
            edge,
        )
        if config.template == "Observe":
            # A sweep may pay more than the proposed sell limit. Apply the
            # order minimum at the limit, just as the paper broker does.
            for leg in (buy, sell):
                rule = rules[leg.venue]
                if leg.qty < rule.min_qty or leg.qty * leg.price < rule.min_value:
                    raise ValueError(f"Below the {leg.venue} quantity or value minimum")
        if edge <= 50 or surplus <= D(".10"):
            raise ValueError(f"Need >50 bp and >0.10 USDT, got {edge:.2f} bp / {surplus:.5f}")
        if config.template == "Observe":
            return replace(
                route,
                reason="Meets price and cost thresholds. Observe only, balances unchecked.",
                price_signal=True,
            )
        for leg, book, fee in ((buy, a, buy_fee), (sell, b, sell_fee)):
            if leg.venue not in ledgers:
                raise ValueError(f"No separate paper balance for {leg.venue}")
            _preview(ledgers[leg.venue]).reserve("probe", leg, config, book, now, fee)
        if cost + restore + config.risk_reserve > ledgers[src].free_cash:
            raise ValueError(f"{src} lacks cash for {cost} plus restoration and risk reserve")
        return route
    except ValueError as error:
        return replace(route, reason=str(error))


def scan(config, ledgers, books, now, fees=None, funding=None, *, remaining=None) -> tuple[Route, ...]:
    pairs = tuple(permutations(VENUES, 2))
    if remaining is None:
        remaining = books
    if fees is None:
        fees = {v: Fee(config.fee) for v in VENUES} if config.fee is not None else {}
    return tuple(
        _probe(config, ledgers, books, now, fees, funding, src, dst, D(amount), remaining)
        for src, dst in pairs
        for amount in (2, 10, 50)
    )


def compare_prices(books, rules, now):
    """Read-only estimates. No portfolio, fixture network metadata or execution path."""
    assumptions = Config(lower=ZERO, upper=D("1e12"))
    if not all(venue in books and rules.get(venue) for venue in LIVE_VENUES):
        return assumptions, None, ()
    # The actual source time can precede receipt. Include the full uncertainty
    # charged to each book's expiry when deciding whether the pair is aligned.
    skew = max(b.at for b in books.values()) - min(b.valid_until - MAX_FEED_AGE for b in books.values())
    if skew > 500:
        return assumptions, skew, ()
    fees = {v: Fee(assumptions.fee) for v in LIVE_VENUES}
    funding = {pair: assumptions.restoration for pair in permutations(LIVE_VENUES, 2)}
    routes = tuple(
        _probe(assumptions, {}, books, now, fees, funding, src, dst, D(amount), books, rules)
        for src, dst in funding
        for amount in (2, 10, 50)
    )
    return assumptions, skew, routes


@dataclass
class Shock:
    """Prior observations only. Sample the rolling baseline every 15 seconds.

    Every event is compared with that baseline before sampling. Realized
    volatility uses the square root of summed squared simple returns over
    five minutes. Retain a 30-minute history of one-minute observations.
    """

    samples: list = field(default_factory=list)
    closes: list = field(default_factory=list)
    vols: list = field(default_factory=list)
    until: int = 0
    healthy_since: int | None = None
    last: int | None = None
    reason: str = ""
    typical: tuple[D, D] | None = None

    @classmethod
    def from_dict(cls, data):
        return cls(**{**data, "typical": tuple(data["typical"]) if data["typical"] else None})

    def _measure(self, book: Book, now: int):
        self.samples = [row for row in self.samples if row[0] >= now - 1_800_000]
        self.vols = [row for row in self.vols if row[0] >= now - 1_800_000]
        mid = book.mid
        sizes = depth(book)
        self.typical = (
            tuple(median(r[i] for r in self.samples) for i in (2, 3)) if self.samples else sizes
        )

        # Preserve one-second closes for price moves, independent of the coarser
        # depth baseline. Keep one anchor at or before the five-minute boundary.
        while len(self.closes) > 1 and self.closes[1][0] <= now - 300_000:
            self.closes.pop(0)
        # The first depth sample keeps the opening midpoint even as ticks
        # replace the first second's close. Use it until each window fills.
        opening = self.samples[0][1] if self.samples else mid
        minute = next(
            (p for t, p in reversed(self.closes) if t <= now - 60_000),
            opening,
        )
        if self.closes and self.closes[-1][0] // 1000 == now // 1000:
            self.closes[-1] = [now, mid]
        else:
            self.closes.append([now, mid])
        five = [p for _, p in self.closes]
        fast = abs(mid / minute - 1)
        baseline = five[0] if self.closes[0][0] <= now - 300_000 else opening
        slow = abs(mid / baseline - 1)
        volatility = sum((((b - a) / a) ** 2 for a, b in pairwise(five)), ZERO).sqrt()
        caution = slow >= D(".01")
        if self.vols:
            # A flat baseline cannot distinguish a single price increment
            # from a burst of volatility. Ignore up to one tick in that case.
            prior = median(r[1] for r in self.vols)
            threshold = 2 * prior if prior else RULES[book.venue].tick / five[0]
            caution |= volatility > threshold
        failure = ""
        if fast >= D(".01") or slow >= D(".02"):
            failure = f"Midpoint moved {fast:.3%} in 60 s and {slow:.3%} in 5 min"
        for side, size, typical in zip(("Bid", "Ask"), sizes, self.typical):
            if size <= typical * D(".4"):
                failure = f"{side} depth {size} FIRO, prior median {typical}"
        if not self.samples or now - self.samples[-1][0] >= 15_000:
            self.samples.append([now, mid, *sizes])
        if now - self.samples[0][0] >= 300_000 and (not self.vols or now - self.vols[-1][0] >= 60_000):
            self.vols.append([now, volatility])
        return caution, failure

    def trip(self, now: int, reason: str):
        """Start or extend a cooldown without recording an observation."""
        self.healthy_since = None
        self.until = max(self.until, now + 1_800_000)
        self.reason = reason

    def update(self, book: Book, now: int, failure: str = "") -> tuple[bool, str]:
        if self.last is not None and not 0 <= now - self.last <= 2000:
            self.healthy_since = None
        self.last = now
        try:
            check_book(book, now)
        except ValueError as error:
            self.healthy_since = None
            return False, str(error)
        caution, measured = self._measure(book, now)
        if failure or measured:
            self.trip(now, failure or measured)
            return False, self.reason
        if self.healthy_since is None:
            self.healthy_since = now
        if self.until:
            left = max(self.until, self.healthy_since + 300_000) - now
            if left > 0:
                return False, f"{self.reason}. Cooldown {(left + 999) // 1000} s"
            self.until, self.reason = 0, ""
        return caution, ""
