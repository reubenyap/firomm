"""Bounded, one-venue real spot sessions. No paper balances, fill models or restart automation."""

import time
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from decimal import Decimal as D
from math import ceil
from threading import Event

from . import biconomy_trade, live_limits, mexc_trade, nonkyc_trade
from .execution import (
    UNVERIFIED_STATUSES,
    BookRejected,
    Fill,
    Ledger,
    Market,
    MissingOrders,
    Report,
    Ticket,
    TradingError,
    amount,
    last_report,
    mark_rejected,
    mark_unsent,
    new_id,
    outstanding,
    pending,
    pending_fee,
    reconcile,
    reserve,
    validate_ticket,
)
from .mexc_http import can_poll_orders, depth_delay
from .mexc_http import check_key as check_mexc_read
from .mexc_http import setup_delay as mexc_setup_delay
from .mexc_private import THROTTLED, PrivateStream
from .model import TRADING_VENUES, Book
from .nonkyc_http import check_key as check_nonkyc_read
from .nonkyc_http import read_delay
from .reads import ReadError
from .risk import BP, ZERO, accounting_precision, down, up
from .strategy import prices

CLIENTS = {"MEXC": mexc_trade.Client, "NonKYC": nonkyc_trade.Client, "Biconomy": biconomy_trade.Client}
MODES = ("Limit buy", "Limit sell", "Buyback", "Liquidation", "Two-sided range")
# Leave the venue request windows clear for emergency cancellation.
INTERVAL = 12
_QUOTE_EXPIRED = (
    "Scheduled refresh. Quote lifetime reached. Cancelling remaining orders before rechecking."
)
CYCLE = 3 * INTERVAL
OPEN_WARNING = "Unresolved real order. An order may still be live. Use Cancel pending or check the exchange directly."


def _range_prices(market, lower, upper, width, fee_pct, lean=ZERO, skew=ZERO):
    mid = (market.bid + market.ask) / 2
    tick = market.rules.tick
    # Like a reservation price, a long position moves both quotes down and a short one up.
    # ponytail: fixed maximum shift. Scale it by measured volatility once widths adapt.
    bid, ask, _, _ = prices(mid, lean, skew, width, tick)
    if skew:
        # The shift alone never carries a quote outside the range. Stop at the bound.
        flat_bid, flat_ask, _, _ = prices(mid, ZERO, ZERO, width, tick)
        bid, ask = max(bid, min(flat_bid, lower)), min(ask, max(flat_ask, upper))
    bid, ask = min(bid, market.bid), max(ask, market.ask)
    # An ask paying fees in USDT must net strictly above the midpoint.
    net_tick = tick * (1 - fee_pct / 100)
    ask = max(ask, (mid // net_tick + 1) * tick)
    if not lower <= bid < ask <= upper:
        raise TradingError("Both passive quotes must fit inside the confirmed range.")
    return bid, ask


def _minimum(rules, price):
    return up(max(rules.step, rules.min_qty, rules.min_value / price), rules.step)


@dataclass(frozen=True)
class Plan:
    venue: str
    mode: str
    total: D
    minutes: int
    fee_pct: D
    limit: D = ZERO
    clip: D = ZERO
    participation: D = ZERO
    lower: D = ZERO
    upper: D = ZERO
    width: D = ZERO
    limits: live_limits.Limits | None = None
    private_updates: bool = False
    tolerance_bp: D = D(10)
    max_age: int = 180
    target_firo: D | None = None
    skew_bp: D = ZERO
    one_sided: bool = False
    fixed_size: bool = False

    @property
    def manual(self):
        return self.mode in ("Limit buy", "Limit sell")

    @property
    def paired(self):
        return self.mode == "Two-sided range"

    @property
    def unlimited(self):
        return not self.manual and self.total == ZERO

    def remaining(self, side, filled, elapsed=None):
        """An uncapped session funds a fresh order each cycle, never an infinite reservation."""
        if self.unlimited:
            return self.clip
        released = self.total if elapsed is None else self._released(elapsed)
        return released - filled[side]

    def exhausted(self, filled, rules):
        """A thin book can recover. A remainder below the best possible minimum cannot."""
        if self.unlimited:
            return ""
        for side in self.sides:
            left = self.remaining(side, filled)
            if left <= 0:
                return f"Reached the {side} cap."
            if not filled[side]:
                continue
            price = self.buy_limit
            if self.paired and side == "buy":
                # The ask must also fit. Even the largest upward inventory
                # shift cannot lift the bid beyond this tick.
                price = down(
                    self.upper * (BP + self.skew_bp) * (BP - self.width) / (BP * (BP + self.width)),
                    rules.tick,
                )
            elif not self.paired and side == "sell":
                price = None  # A one-way sale has a floor but no ceiling.
            minimum = (
                _minimum(rules, price) if price else up(max(rules.min_qty, rules.step), rules.step)
            )
            if left < minimum:
                return (
                    f"Only {left:f} FIRO left on the {side} side. "
                    f"No allowed price can meet the {minimum:f} FIRO minimum."
                )
        return ""

    @property
    def sides(self):
        if self.paired:
            return ("buy", "sell")
        return ("buy",) if self.mode in ("Limit buy", "Buyback") else ("sell",)

    @property
    def buy_limit(self):
        return self.upper if self.paired else self.limit

    def buy_cost(self, qty):
        return qty * self.buy_limit * (1 + self.fee_pct / 100)

    def cover(self, market, filled):
        # Do not depend on proceeds from the other side to finish a cycle.
        if "buy" in self.sides and self.buy_cost(self.remaining("buy", filled)) > market.usdt:
            raise TradingError("Insufficient USDT to cover remaining buys including fees.")
        if "sell" in self.sides and self.remaining("sell", filled) > market.firo:
            raise TradingError("Insufficient available FIRO for remaining sales.")

    def __post_init__(self):
        if self.venue not in TRADING_VENUES or self.mode not in MODES:
            raise TradingError("Choose a supported spot venue and strategy.")
        if type(self.private_updates) is not bool or (self.private_updates and self.venue != "MEXC"):
            raise TradingError("Private order updates require MEXC.")
        if not (
            isinstance(self.tolerance_bp, D)
            and self.tolerance_bp.is_finite()
            and (self.tolerance_bp == 0 or amount(self.tolerance_bp))
            and self.tolerance_bp <= 100
        ):
            raise TradingError("Set refresh tolerance between 0 and 100 bp.")
        if type(self.max_age) is not int or not 24 <= self.max_age <= 600:
            raise TradingError("Set maximum quote age between 24 and 600 seconds.")
        if self.target_firo is not None and not (
            self.paired
            and isinstance(self.limits, live_limits.Limits)
            and amount(self.target_firo)
            and self.limits.min_firo < self.target_firo < self.limits.max_firo
        ):
            raise TradingError(f"Set a target strictly between the {self.venue} inventory limits.")
        if type(self.minutes) is not int or not 1 <= self.minutes <= 1440:
            raise TradingError("Enter a whole number of minutes from 1 to 1,440.")
        if type(self.fixed_size) is not bool or (self.fixed_size and not self.paired):
            raise TradingError("Fixed order sizing requires a two-sided range.")
        if not amount(self.total) and not (
            isinstance(self.total, D)
            and self.total.is_zero()
            and not self.total.is_signed()
            and not self.manual
        ):
            raise TradingError("Enter a positive FIRO amount or 0 for an uncapped automated session.")
        if not amount(self.fee_pct) or self.fee_pct > 1:
            raise TradingError("Enter a fee ceiling above 0% and at most 1%.")
        if not self.manual and not (
            amount(self.clip)
            and (self.unlimited or self.clip <= self.total)
            and amount(self.participation)
            and self.participation <= 10
        ):
            raise TradingError("Set a positive order cap within the total and a depth share up to 10%.")
        if self.paired:
            if not (
                amount(self.lower)
                and amount(self.upper)
                and self.lower < self.upper
                and amount(self.width)
                and self.fee_pct * 100 < self.width < BP
            ):
                raise TradingError("Set lower < upper and a half-width above the fee ceiling in bp.")
        elif not amount(self.limit):
            raise TradingError("Set a positive limit price.")
        if self.skew_bp != ZERO and not (
            self.target_firo is not None
            and amount(self.skew_bp)
            and self.skew_bp <= self.width - self.fee_pct * 100
        ):
            raise TradingError(
                "Price skew needs a FIRO target and at most the half-width less the fee ceiling in bp."
            )
        if type(self.one_sided) is not bool or (self.one_sided and self.target_firo is None):
            raise TradingError("Quoting one side alone needs a FIRO target.")

    @accounting_precision
    def check_fees(self, fills):
        # A stale rate endpoint or rounding can make the actual fee higher.
        # Keep the booked execution, but never authorize the next slice.
        for fill in fills:
            if fill.fee_asset in ("FIRO", "USDT"):
                basis = fill.qty if fill.fee_asset == "FIRO" else fill.quote
                if fill.fee > basis * self.fee_pct / 100:
                    raise TradingError("The exchange charged more than the confirmed fee ceiling.")

    def check(self, market):
        if market.fee > self.fee_pct / 100:
            raise TradingError("The exchange fee exceeds the confirmed ceiling.")
        rules = market.rules
        if self.total % rules.step or (not self.manual and self.clip % rules.step):
            raise TradingError(f"FIRO sizes must be multiples of {rules.step:f}.")
        if any(x % rules.tick for x in ((self.lower, self.upper) if self.paired else (self.limit,))):
            raise TradingError(f"Prices must be multiples of {rules.tick:f} USDT.")
        if self.paired and not self.lower <= (market.bid + market.ask) / 2 <= self.upper:
            raise TradingError("Midpoint outside the confirmed range.")

    def _inventory_scale(self, market, side):
        held = market.total_firo
        if held is None:
            raise TradingError(f"Need the total {self.venue} FIRO balance for inventory sizing.")
        if side == "buy":
            room = self.limits.max_firo - held
            span = self.limits.max_firo - self.target_firo
        else:
            room = held - self.limits.min_firo
            span = self.target_firo - self.limits.min_firo
        return max(ZERO, min(room, span)), span

    def _slice_size(self, market, side, remaining):
        step = market.rules.step
        depth = market.bid_qty if side == "buy" else market.ask_qty
        cap = self.clip if self.fixed_size else min(self.clip, depth * self.participation / 100)
        if self.target_firo is None:
            return down(min(remaining, cap), step)
        # Floor once in whole steps so a repeating room/span ratio cannot
        # lose a step at an exact exchange boundary.
        room, span = self._inventory_scale(market, side)
        return (min(remaining * span, cap * room) // (step * span)) * step

    def _omit_for_inventory(self, market, side, price):
        """Only inventory sizing may turn a tradable full order into an omitted leg."""
        if not self.one_sided:
            return False
        minimum = _minimum(market.rules, price)
        if self.clip < minimum:
            return False
        room, span = self._inventory_scale(market, side)
        # The minimum is already rounded up to a whole step. Compare before
        # division so an exact boundary cannot be lost to decimal rounding.
        return room < span and self.clip * room < minimum * span

    def _lean(self, market):
        """Share of the room between target and limit in use. Positive above target."""
        if not self.skew_bp:
            return ZERO
        (buy, above), (sell, below) = (self._inventory_scale(market, side) for side in self.sides)
        return sell / below - buy / above

    def _prices(self, market):
        if self.paired:
            return _range_prices(
                market,
                self.lower,
                self.upper,
                self.width,
                self.fee_pct,
                self._lean(market),
                self.skew_bp,
            )
        if self.manual:
            return self.limit, self.limit
        return min(market.bid, self.limit), max(market.ask, self.limit)

    def _released(self, elapsed):
        if self.paired:
            return self.total
        # Dividing the time first can round an exact size just below a whole step.
        duration = 60 * self.minutes
        return self.total * min(int(elapsed) + CYCLE, duration) / duration

    def _levels(self, market, filled, elapsed):
        """Size active sides without reserving funds or creating order IDs."""
        rules = market.rules
        bid, ask = self._prices(market)
        result = []
        for side in self.sides:
            price = bid if side == "buy" else ask
            qty = self.total
            if not self.manual:
                qty = self._slice_size(market, side, self.remaining(side, filled, elapsed))
                if qty <= 0 or qty < rules.min_qty or price * qty < rules.min_value:
                    if self._omit_for_inventory(market, side, price):
                        continue
                    return ()
            result.append((side, price, qty))
        return tuple(result)

    @accounting_precision
    def quotes(self, market, filled, elapsed):
        """Use a book excluding our quotes and balances before our own reservations."""
        self.check(market)
        # A finite plan must cover all remaining volume. With no volume cap,
        # check_order funds each actual ticket independently at the fee ceiling.
        if not self.unlimited:
            self.cover(market, filled)
        result = []
        for side, price, qty in self._levels(market, filled, elapsed):
            ticket = Ticket(
                self.venue, side, price, qty, new_id(), self.venue == "MEXC" and not self.manual
            )
            self.check_order(ticket, market)
            result.append(ticket)
        return tuple(result)

    @accounting_precision
    def next_cycle_estimate(self, market, risk):
        """Reprice after each possible first fill, without reserving orders or writing a policy."""

        def outcome(held, used):
            try:
                levels = self._levels(replace(market, total_firo=held), _zero(), 0)
            except TradingError:
                return "no quote fits the price range."
            if not levels:
                return "no pair meets the order minimums."
            inventory, daily = risk.limits.capacity(levels, held=held, used=used, fee=risk.fee)
            order = "next pair" if len(levels) == 2 else f"next {levels[0][0]}"
            if inventory and daily:
                return order + " fits inventory and daily turnover limits."
            blocked = " and ".join(
                name for name, ok in (("inventory", inventory), ("daily turnover", daily)) if not ok
            )
            return order + f" exceeds {blocked} limits."

        lines = ["Estimated next cycle at this book, including fee reserves"]
        for ticket in risk.orders:
            held = risk.firo + (ticket.qty if ticket.side == "buy" else -ticket.qty)
            used = risk.used + ticket.price * ticket.qty
            result = outcome(held, used)
            # An inventory target can change which orders qualify if the fee
            # comes out of FIRO. NonKYC settlement requires USDT fees.
            if self.venue != "NonKYC":
                with_fee = outcome(held - ticket.qty * risk.fee, used)
                if with_fee != result:
                    result = f"With a USDT fee, {result} With a FIRO fee at the ceiling, {with_fee}"
            lines.append(f"After a full {ticket.side} → {result}")
        lines.append("Once set, you can only tighten these limits until midnight UTC.")
        return "\n".join(lines)

    @accounting_precision
    def retain(self, market, filled, pair, *, bid_only=False):
        """Compare intact maker orders to a fresh plan without spending locked funds."""
        bid, ask = pair
        # Add back only our own reservations, exclusively for comparison.
        # Another submission always requires a fresh authorization snapshot.
        reserved = bid.price * bid.qty
        if self.venue == "NonKYC":
            # NonKYC can hold USDT fees with the remaining bid principal.
            reserved *= 1 + market.fee
        available = replace(
            market,
            firo=min(market.total_firo, market.firo + (ZERO if bid_only else ask.qty)),
            usdt=min(market.total_usdt, market.usdt + reserved),
        )
        planned = self.quotes(available, filled, 0)
        if len(planned) != len(pair):
            return False
        mid = (market.bid + market.ask) / 2
        for old, new in zip(pair, planned, strict=True):
            edge = mid - old.price if old.side == "buy" else old.price - mid
            if (
                old.qty != new.qty
                or old.side != new.side
                or abs(new.price - old.price) * BP > old.price * self.tolerance_bp
                or edge <= max(mid, old.price) * self.fee_pct / 100
            ):
                return False
            self.check_order(old, available)
        return True

    @accounting_precision
    def check_order(self, ticket, market):
        self.check(market)
        validate_ticket(ticket, market)
        buy = ticket.side == "buy"
        if not self.manual:
            if ticket.qty > self.clip:
                raise TradingError("Order exceeds the confirmed maximum per order.")
            visible = market.bid_qty if buy else market.ask_qty
            if (buy and ticket.price >= market.ask) or (not buy and ticket.price <= market.bid):
                raise TradingError("The quote would cross the new book.")
            if not self.fixed_size and ticket.qty > visible * self.participation / 100:
                raise TradingError("Visible depth fell below the required size.")
        if buy and ticket.price * ticket.qty * (1 + self.fee_pct / 100) > market.usdt:
            raise TradingError("Insufficient USDT at the fee ceiling.")
        if not buy and not self.manual and ticket.qty * (1 + self.fee_pct / 100) > market.firo:
            raise TradingError("Insufficient available FIRO at the fee ceiling.")


class OrderSizeError(TradingError):
    """Let setup offer a review of fixed sizing without parsing a message."""

    def __init__(self, message, *, depth_limited=False):
        super().__init__(message)
        self.depth_limited = depth_limited


class IncompleteSuggestion(OrderSizeError):
    """Keep usable form fields separate from a plan that can be previewed."""

    def __init__(self, message, fields, *, depth_limited=False):
        super().__init__(message, depth_limited=depth_limited)
        self.fields = fields


def _size_line(side, qty, price, minimum):
    return f"\nYour {side} at {price:f} USDT · {qty:f} FIRO · minimum {minimum:f} FIRO"


def _depth_line(level, share, depth, needed):
    return (
        f"{share.normalize():f}% of the best {level} depth · "
        f"{depth.normalize():f} FIRO shown, {needed:f} FIRO needed"
    )


def _size_warning(venue, rules, lines, *, depth, paired):
    minimums = []
    if rules.min_qty:
        minimums.append(f"{rules.min_qty.normalize():f} FIRO")
    if rules.min_value:
        minimums.append(f"{rules.min_value.normalize():f} USDT")
    minimum = " and ".join(minimums) or f"{rules.step:f} FIRO"
    message = [f"{venue} · Minimum per order {minimum}", *lines]
    if depth:
        message.append("")
        message.append(
            "Wait for more depth or review Fixed size, which ignores depth."
            if paired
            else "Wait for more depth and check again."
        )
    return "\n".join(message)


@accounting_precision
def suggest(venue, mode, market, limits=None, *, entered=None, include_target=True) -> Plan:
    """Draft editable settings from one preflight. Preview still checks the day's journal."""
    held, cash = live_limits._totals(market, Ledger(venue))
    rules = market.rules
    if market.bid % rules.tick or market.ask % rules.tick:
        raise TradingError("Best prices do not match the exchange tick. Refresh the book.")
    if market.fee > D(".01"):
        raise TradingError("The reported fee exceeds 1%. Check the exchange fee schedule.")
    paired = mode == "Two-sided range"
    entered = entered or {}
    manual = mode in ("Limit buy", "Limit sell")
    manual_total = entered.get("total") if manual else None
    fixed = paired and entered.get("fixed_size", False)
    include_target = paired and include_target and not fixed
    unlimited = not manual and entered.get("total") == ZERO
    session_cap = entered.get("total") if paired and not unlimited else None
    reported_pct = market.fee * 100
    fee_pct = entered.get("fee_pct")
    if fee_pct is None:
        fee_pct = max(D(".01"), up(reported_pct, D(".01")))
    elif not amount(fee_pct) or fee_pct > 1:
        raise TradingError("Enter a fee ceiling above 0% and at most 1%.")
    elif fee_pct < reported_pct:
        raise TradingError(
            f"The exchange fee of {reported_pct.normalize():f}% exceeds your maximum fee "
            f"of {fee_pct:f}%. Review the maximum fee before sizing orders."
        )
    rate = fee_pct / 100
    minutes = 5 if manual else 10
    share = entered.get("participation", D(5))
    funds_fraction = D(".05")
    buy = paired or mode in ("Limit buy", "Buyback")
    sell = paired or not buy
    limit = market.bid if buy else market.ask
    if not paired:
        limit = entered.get("limit", limit)
        if not amount(limit) or limit % rules.tick:
            raise TradingError(f"Set the limit price in multiples of {rules.tick:f} USDT.")
    ask = market.ask
    lower = upper = width = ZERO
    settings = {}
    if manual and "budget" in entered:
        # Use whole exchange steps, just as Apply size does. Returning price
        # and fee even on a shortfall keeps the calculator up to date.
        settings = {"minutes": minutes, "fee_pct": fee_pct, "limit": limit}
        step_cost = rules.step * (limit if buy else 1) * (1 + rate)
        manual_total = (entered["budget"] // step_cost) * rules.step
    if paired:
        if include_target and held.normalize().as_tuple().exponent < -12:
            raise TradingError("The FIRO total exceeds 12 decimal places. Set a target manually.")
        mid = (market.bid + market.ask) / 2
        lower = entered.get("lower", down(mid * D(".95"), rules.tick))
        upper = entered.get("upper", up(mid * D("1.05"), rules.tick))
        width = entered.get("width", max(D(100), fee_pct * 100 + 5))
        settings = {"minutes": minutes, "fee_pct": fee_pct, "width": width, "participation": share}
        if lower <= 0 or market.bid < lower or market.ask > upper:
            raise IncompleteSuggestion(
                f"The range cannot fit the current bid {market.bid:f} and "
                f"ask {market.ask:f} USDT. Review both bounds or wait for a narrower book.",
                settings,
            )
        if width <= fee_pct * 100:
            raise IncompleteSuggestion(
                f"Set the target spread above {fee_pct * 2:f}% to cover fees on both sides.",
                settings,
            )
        limit, ask = _range_prices(market, lower, upper, width, fee_pct)
        settings.update(lower=lower, upper=upper)

    # Fund either leg independently, including a possible FIRO fee on sales.
    # The total must cover the higher minimum at the lower-priced quote.
    price = upper if paired else limit
    turnover = 2 * upper if paired else limit
    order_price = limit
    if mode == "Liquidation":
        order_price = turnover = max(limit, market.ask)
    elif mode == "Buyback":
        order_price = min(limit, market.bid)
    minimum = _minimum(rules, order_price)
    amounts, depths = [], []
    if buy:
        amounts.append(market.usdt * funds_fraction / (price * (1 + rate)))
        depths.append(("bid", market.bid_qty, order_price))
    if sell:
        amounts.append(market.firo * funds_fraction / (1 + rate))
        depths.append(("ask", market.ask_qty, ask if paired else order_price))
    shortfalls = []
    # Only an automatic size suggestion needs the depth allocation on a
    # manual order. The retained quantity must match the proposed limits.
    depth_caps = {}
    for side, depth, quote in () if fixed or manual_total is not None else depths:
        if share <= 0:
            raise TradingError("Set a depth share above 0% and at most 10%.")
        required = _minimum(rules, quote)
        available = down(depth * share / 100, rules.step)
        depth_caps[side] = available
        if available < required:
            direction = "buy" if side == "bid" else "sell"
            shortfalls.append(_size_line(direction, available, quote, required))
            needed = up(required * 100 / share, rules.step)
            shortfalls.append(_depth_line(side, share, depth, needed))

    def incomplete(message):
        return IncompleteSuggestion(message, settings)

    total = down(min(amounts), rules.step)
    order_cap = entered.get("clip") if unlimited else manual_total
    if order_cap is not None:
        label = "Order size" if manual else "Max per order"
        if not amount(order_cap) or order_cap % rules.step or order_cap < minimum:
            raise incomplete(
                f"{label} must be at least {minimum:f} FIRO at {order_price:f} USDT, "
                f"in steps of {rules.step:f} FIRO."
            )
        # Check the actual quote. Finite strategies also fund the remaining
        # volume at the ceiling before an order can be submitted.
        bid_size = min(order_cap, depth_caps.get("bid", order_cap))
        ask_size = min(order_cap, depth_caps.get("ask", order_cap))
        sell_reserve = ask_size * (1 + rate)
        if (buy and bid_size * order_price * (1 + rate) > market.usdt) or (
            sell and (ask_size > market.firo or sell_reserve > (held if manual else market.firo))
        ):
            if paired:
                raise incomplete(
                    "Free funds cannot cover both full-size orders with fees. "
                    "If inventory sizing reduces or omits an order, Preview checks the actual sizes."
                )
            raise incomplete("Free funds cannot cover the entered order with fees.")
        # A manual order has an exact size. An uncapped session can fund more than one.
        total = order_cap if manual else max(total, order_cap)
    if paired and session_cap is not None:
        # An operator can explicitly choose a size instead of the 5% default.
        # Never increase it to meet a minimum or rely on either order filling first.
        if session_cap % rules.step or session_cap < minimum:
            raise incomplete(
                f"Session cap {session_cap:f} FIRO per side. Minimum {minimum:f} FIRO "
                f"at {limit:f} USDT, in steps of {rules.step:f} FIRO."
            )
        if session_cap * (1 + rate) > market.firo or session_cap * price * (1 + rate) > market.usdt:
            raise incomplete("Free funds cannot cover the entered session cap on both sides with fees.")
        total = session_cap
    elif total < minimum:
        asset = "USDT" if buy and amounts[0] == min(amounts) else "FIRO"
        advice = "Check your balances or enter the order settings manually."
        if paired or unlimited:
            field = "Max per order" if unlimited else "the session size"
            advice = f"Review {field}, then try Suggest from balances again."
        raise incomplete(
            f"5% of free funds after fees allows {total:f} FIRO, limited by {asset}. "
            f"The order minimum {minimum:f} FIRO at {order_price:f} USDT is higher. {advice}"
            + ("\n" + "\n".join(shortfalls) if shortfalls else "")
        )
    if limits is not None:
        if not limits.min_firo <= held <= limits.max_firo:
            raise incomplete("Current FIRO is outside the saved limits. Review your inventory.")
        if buy:
            total = min(total, limits.max_firo - held)
        if sell:
            total = min(total, (held - limits.min_firo) / (1 + rate))
        # A loss equal to the stop already blocks an order. Reserve for fees
        # without assuming any spread income or unused intraday profit.
        fee_cap = up(limits.loss_usdt / (turnover * rate), rules.step) - rules.step
        total = down(min(total, fee_cap), rules.step)
        if total < minimum:
            raise incomplete(
                f"Saved inventory or daily limits leave less than the minimum {minimum:f} FIRO."
            )
        if session_cap is not None and total < session_cap:
            raise incomplete(
                f"Saved limits allow at most {total:f} FIRO per side for this draft. "
                f"Review the entered session cap of {session_cap:f} FIRO."
            )

    daily = entered.get("daily_usdt") if paired else None
    if limits is not None:
        daily = min(daily, limits.daily_usdt) if daily is not None else limits.daily_usdt
    if daily is not None:
        daily_size = down(daily / turnover, rules.step)
        requested = entered.get("clip", minimum) if fixed else minimum
        if paired and daily_size < max(requested, minimum):
            # A pair can fit today even if it would not fit near the ceiling.
            # Preview and every submission still reserve both actual prices.
            daily_size = down(daily / (limit + ask), rules.step)
        if daily_size < minimum:
            what = "a pair" if paired else "an order"
            raise incomplete(
                f"Daily order value of {daily:f} USDT cannot cover {what} at the current minimum. "
                "Review Limits."
            )
        if session_cap is None and not unlimited:
            total = min(total, daily_size)
    if shortfalls and not paired:
        raise TradingError(_size_warning(venue, rules, shortfalls, depth=True, paired=False))
    # Prefer equal sizes. A thinner ask can qualify below the bid minimum.
    # Plan._slice_size still caps each order by its own side's depth.
    # A fixed quote can cover the venue minimum even at the bottom of the range.
    common = min(depth_caps.values(), default=total)
    clip = min(total, _minimum(rules, lower) if fixed else max(minimum, common))
    if daily is not None:
        clip = min(clip, daily_size)
    if manual:
        if manual_total is not None and clip < manual_total:
            raise incomplete(
                f"Saved limits allow at most {clip:f} FIRO for this order. "
                f"Review the entered amount of {manual_total:f} FIRO."
            )
        total = clip
    elif (cap := entered.get("clip")) and minimum <= cap <= total and not cap % rules.step:
        # A smaller manual cap can make an otherwise oversized quote eligible.
        clip = cap if fixed or unlimited else min(clip, cap)
    unit = D("1e-12")
    if limits is None:
        # Preserve sub-cent limits on small accounts within the form's precision.
        limits = live_limits.Limits(
            down(max(ZERO, held - (total * (1 + rate) if sell else ZERO)), unit).normalize(),
            up(held + (total if buy else ZERO), unit).normalize(),
            daily if daily is not None else up(total * turnover, unit).normalize(),
            up((cash + held * market.bid) / 100, unit).normalize(),
        )
    if fixed and daily is not None and clip * (limit + ask) > daily:
        raise IncompleteSuggestion(
            f"Two fixed orders of {clip:f} FIRO exceed the daily order value of {daily:f} USDT. "
            "Reduce Max per order or review Limits.",
            dict(settings, total=ZERO if unlimited else total, **vars(limits)),
        )
    if shortfalls:
        settings.update(total=ZERO if unlimited else total, **vars(limits))
        raise IncompleteSuggestion(
            _size_warning(venue, rules, shortfalls, depth=True, paired=True),
            settings,
            depth_limited=True,
        )
    target = held.normalize() if include_target else None
    skew = ZERO
    if target is not None:
        room = width - fee_pct * 100
        if "width" not in entered or room >= 20:
            skew = down(min(D(20), room / 2), unit).normalize()
    return Plan(
        venue,
        mode,
        ZERO if unlimited else total,
        minutes,
        fee_pct,
        limit=ZERO if paired else limit,
        clip=ZERO if manual else clip,
        participation=ZERO if manual else share,
        lower=lower,
        upper=upper,
        width=width,
        limits=limits,
        target_firo=target,
        skew_bp=skew,
        fixed_size=fixed,
    )


def _zero():
    return {"buy": ZERO, "sell": ZERO}


def _slice_error(plan, market, filled):
    """Explain both sides after even a fully released schedule fails to quote."""
    rules = market.rules
    bid, ask = plan._prices(market)
    details = []
    depth_limited = False
    for side in plan.sides:
        buy = side == "buy"
        price = bid if buy else ask
        minimum = _minimum(rules, price)
        remaining = plan.remaining(side, filled)
        qty = plan._slice_size(market, side, remaining)
        if qty >= minimum or plan._omit_for_inventory(market, side, price):
            continue
        details.append(_size_line(side, qty, price, minimum))
        if filled[side] and remaining < minimum:
            details.append(f"Check the remaining total of {remaining:f} FIRO.")
        room = span = D(1)
        if plan.target_firo is not None:
            room, span = plan._inventory_scale(market, side)
            if room < span:
                details.append(
                    f"Inventory sizing applies {room:f}/{span:f} of the order size. "
                    f"Review the {plan.target_firo:f} FIRO target against {market.total_firo:f} held."
                )
        if room:
            # Sizing scales the smaller of the cap and depth share, before step rounding.
            required = minimum * span
            if plan.clip * room < required:
                cap = up(required / room, rules.step)
                total = (
                    f"total of {plan.total:f} FIRO and "
                    if not plan.unlimited and plan.total < cap
                    else ""
                )
                details.append(
                    f"Check the {total}order cap of {plan.clip:f} FIRO. "
                    f"At least {cap:f} FIRO is needed."
                )
            level, depth = ("bid", market.bid_qty) if buy else ("ask", market.ask_qty)
            share = depth * plan.participation / 100
            if not plan.fixed_size and share * room < required:
                needed = up(required * 100 / (room * plan.participation), rules.step)
                details.append(_depth_line(level, plan.participation, depth, needed))
                depth_limited = True
    return OrderSizeError(
        _size_warning(plan.venue, rules, details, depth=depth_limited, paired=plan.paired),
        depth_limited=depth_limited and plan.paired,
    )


def _wait_reason(plan, market, filled, elapsed):
    """Explain a skipped cycle using the same book and clock as the order decision."""
    bid, ask = plan._prices(market)
    for side in plan.sides:
        price, level, depth = (
            (bid, "bid", market.bid_qty) if side == "buy" else (ask, "ask", market.ask_qty)
        )
        minimum = _minimum(market.rules, price)
        qty = plan._slice_size(market, side, plan.remaining(side, filled, elapsed))
        if qty >= minimum or plan._omit_for_inventory(market, side, price):
            continue
        remaining = plan.remaining(side, filled)
        if not plan.unlimited and remaining < minimum:
            reason = f"Only {remaining:f} FIRO left on the {side} side."
        elif plan._slice_size(market, side, remaining) >= minimum:
            reason = f"Waiting for the {side} schedule to release more FIRO."
        elif plan.clip < minimum:
            reason = f"The {side} order cap is {plan.clip:f} FIRO."
        elif not plan.fixed_size and depth * plan.participation / 100 < minimum:
            reason = f"Waiting for more {level} depth at the {plan.participation:f}% share."
        else:
            reason = f"Inventory sizing reduced the {side} with {market.total_firo:f} FIRO held."
        return f"{reason} Current {side} size {qty:f} FIRO, minimum {minimum:f} FIRO at {price:f} USDT."
    return "Waiting for a tradable order within the confirmed limits."


def _checked_quotes(plan, market, filled, elapsed, profile, *, session_client=None, initial=True):
    check_limits = profile is not None
    try:
        orders = checked = plan.quotes(market, filled, elapsed)
        if initial and not orders:
            # A paced first slice can be below the exchange minimum. Check
            # whether even one tradable slice can fit the proposed policy.
            eventual = plan.quotes(market, filled, plan.minutes * 60)
            if not eventual:
                raise _slice_error(plan, market, filled)
            if not plan.paired:
                (ticket,) = eventual
                minimum = _minimum(market.rules, ticket.price)
                checked = (replace(ticket, qty=minimum),)
        # Reject a known-invalid pair before committing policy or posting the bid.
        # The ask still needs a fresh preflight after the first submission.
        for ticket in checked:
            if session_client is not None and orders:
                session_client.validate(ticket)
            elif market.check_order_limits is not None:
                market.check_order_limits(ticket)
    except (TradingError, ReadError):
        # A rejected proposal must not hide a measured daily loss.
        if check_limits:
            live_limits.assess(profile, plan.limits, market, (), plan.fee_pct / 100, venue=plan.venue)
        raise
    risk = None
    if check_limits:
        # A waiting schedule can jump past the minimum on the next tick.
        # Check existing stops now, but only save limits for an actual slice.
        risk = live_limits.assess(
            profile,
            plan.limits,
            market,
            checked,
            plan.fee_pct / 100,
            commit=session_client is not None and bool(orders),
            venue=plan.venue,
        )
        if not orders:
            risk = replace(risk, orders=())
    return orders, risk


def preview(plan, market, profile=None):
    return preview_details(plan, market, profile)[0]


@accounting_precision
def preview_details(plan, market, profile=None, *, dashboard=False):
    """Build the text and dashboard from one quote calculation and daily limit check."""
    orders, risk = _checked_quotes(plan, market, _zero(), 0, profile)
    limits = []
    if plan.unlimited:
        limits.append(
            f"No session volume cap. Up to {plan.clip:f} FIRO per order until time or limits stop trading."
        )
    elif "buy" in plan.sides:
        limits.append(
            f"Buy up to {plan.total:f} FIRO, budget {plan.buy_cost(plan.total):f} USDT incl. fees"
        )
    if not plan.unlimited and "sell" in plan.sides:
        limits.append(f"Sell up to {plan.total:f} FIRO")
    if plan.fixed_size:
        limits.append("Fixed size ignores best-level depth. Either side can fill independently.")
    if risk:
        limits.append(risk.summary(market.bid))
        warning = risk.limits.paced_warning(
            plan.mode,
            plan.total,
            plan.limit,
            fee=risk.fee,
            held=risk.firo,
            touch=(market.bid, market.ask),
            step=market.rules.step,
            used=risk.used,
        )
        if warning:
            limits.append(warning[1])
        if plan.unlimited and orders and not dashboard:
            limits.append(plan.next_cycle_estimate(market, risk))
        if plan.venue == "NonKYC" and live_limits.legacy_nonkyc_fills(profile):
            limits.append(
                "Older NonKYC fills lack timestamps and are excluded from daily turnover. "
                "If you traded today, wait until midnight UTC."
            )
    if plan.paired:
        target = "" if plan.target_firo is None else f" / target {plan.target_firo:f} FIRO"
        if plan.skew_bp:
            target += f" / price skew up to {plan.skew_bp:f} bp"
        if plan.one_sided:
            target += " / one side alone at an inventory limit"
        limits.append(f"Refresh beyond {plan.tolerance_bp:f} bp or at {plan.max_age}s{target}")
    if plan.private_updates:
        limits.append("Private MEXC updates enabled for this session. REST checks continue.")
    quotes = "  /  ".join(f"{t.side} {t.qty:f} at {t.price:f}" for t in orders)
    # The desktop already has separate order and balance cards. Keep every
    # session cap, risk warning and skipped-order explanation in both views.
    text = (
        f"{plan.venue}   /   {plan.mode}   /   {plan.minutes} min\n"
        + ("" if dashboard else f"Free {market.firo:f} FIRO, {market.usdt:f} USDT   /   ")
        + f"Fee {market.fee * 100:f}%   /   Bid {market.bid:f}   Ask {market.ask:f}"
        + (
            ""
            if dashboard and orders
            else "   /   " + (quotes or _wait_reason(plan, market, _zero(), 0))
        )
        + "\n"
        + "\n".join(limits)
    )
    return text, orders, risk


def _nonkyc_delay(count):
    # Allow one public clock retry for the entire batch, even for a pair.
    return read_delay(count + 1)


def setup_preflight(venue, client, control):
    """Wait for a whole account check without spending the cancellation reserve."""
    while venue in ("NonKYC", "MEXC"):
        delay = (
            _nonkyc_delay(nonkyc_trade.PREFLIGHT_REQUESTS) if venue == "NonKYC" else mexc_setup_delay()
        )
        if not delay:
            break
        control.notify(f"Waiting for {venue} request capacity. Checking in {ceil(delay)}s.")
        if control.wait(min(1, delay)):
            raise TradingError(f"{venue} check stopped.")
    control.checked_at = time.monotonic()
    market = client.preflight()
    control.checked_market = market
    return market


def check_key(venue, entry, cancelled, *, trading):
    """Authenticate the selected key using only signed reads."""
    if trading:
        CLIENTS[venue](entry, cancelled).check_key()
    elif venue == "MEXC":
        check_mexc_read(entry, cancelled)
    elif venue == "NonKYC":
        check_nonkyc_read(entry, cancelled)
    else:
        raise TradingError("Choose a supported account reader.")


def balance_warning(market):
    missing = [
        asset
        for asset, total in (("FIRO", market.total_firo), ("USDT", market.total_usdt))
        if total is None
    ]
    return f"Missing {' and '.join(missing)} balance. Real orders are blocked." if missing else ""


@accounting_precision
def diagnose(client, market, control, plan=None):
    """Describe the checked MEXC account and optionally test one ticket."""
    if plan is not None and plan.venue != "MEXC":
        raise TradingError("Only MEXC supports this test.")
    rules = market.rules
    result = [
        "MEXC trading permissions and FIRO/USDT eligibility verified.",
        (
            f"Tick {rules.tick:f} USDT / step {rules.step:f} FIRO / "
            f"minimum {rules.min_qty:f} FIRO and {rules.min_value:f} USDT"
        ),
        balance_warning(market) or f"Free {market.firo:f} FIRO, {market.usdt:f} USDT",
        f"Higher maker or taker fee {market.fee * 100:f}%",
    ]
    if plan is not None:
        orders = plan.quotes(market, _zero(), 0)
        if not orders:
            raise TradingError("No tradable first slice. Adjust the size, price or duration.")
        ticket = orders[0]
        if control.is_set():
            raise TradingError("MEXC test canceled.")
        client.test_order(ticket)
        result.append(
            f"Test accepted for {ticket.side} {ticket.qty:f} FIRO at {ticket.price:f} USDT."
            + (" Only the bid was tested." if len(orders) > 1 else "")
        )
    result.append("No order sent to the matching engine.")
    return "\n".join(result)


def _client(venue, entry, stop, profile):
    return CLIENTS[venue](entry, stop, profile)


def _cancel_unsent(client):
    """Only an explicit pre-dispatch failure proves that no cancel could have been sent."""
    return client is None or getattr(client, "cancel_attempted", None) is False


def _saved_report(profile, ticket):
    """A failed request can still record a partial fill or contradict a closure."""
    try:
        return last_report(profile, ticket)
    except TradingError:
        return None


def _settle(profile, entry, reports, *, possibly_live=False, skipped=(), on_revision=None):
    """Attempt both cancellations first. A live order always outranks a ledger error."""
    warning = OPEN_WARNING
    if skipped:
        warning += f" No cancellation request was sent for the {' or '.join(skipped)}."
    if not reports:
        if possibly_live:
            raise TradingError(warning)
        return ()
    settled = []
    venue = reports[0][0].venue
    failed = False
    for ticket, report in reports:
        try:
            fills = _client(ticket.venue, entry, Event(), profile).fills(ticket, report)
            reconcile(profile, ticket, report, fills=fills)
            settled.extend((ticket.side, fill) for fill in fills)
        except Exception:  # noqa: BLE001 - keep the reservation, try every order
            failed = True
            saved = _saved_report(profile, ticket)
            if saved is None:
                saved = replace(report, terminal=False, status="Check status")
            possibly_live |= not saved.terminal
            if on_revision and (not saved.terminal or saved.filled != report.filled):
                on_revision(ticket, saved)
    if possibly_live:
        extra = f" {venue} fills also need reconciliation." if failed else ""
        raise TradingError(warning + extra)
    if failed:
        raise TradingError(f"Unresolved {venue} fills. Check trades and retry Check status.")
    if any(ticket.venue == "Biconomy" and pending_fee(profile, ticket) for ticket, _ in reports):
        raise TradingError("Verify the Biconomy fee currency before continuing.")
    return settled


def resolve(profile, entry, venue, *, cancel):
    """Attempt each side even if the other side cannot be identified."""
    tickets = outstanding(profile, entry.key)
    if not tickets or any(t.venue != venue for t in tickets):
        raise TradingError("No matching unresolved orders in this profile.")
    if venue == "MEXC" and not cancel and not can_poll_orders(len(tickets)):
        raise TradingError("MEXC status check paused to leave capacity for cancellation. Retry later.")
    possibly_live = False
    reports = []
    skipped = []
    for ticket in tickets:
        client = None
        try:
            # Final order reports outlive the venue's order lookup window.
            report = last_report(profile, ticket)
            if report is None or not report.terminal:
                client = _client(venue, entry, Event(), profile)
                report = client.cancel(ticket) if cancel else client.query(ticket)
                reconcile(profile, ticket, report)
            possibly_live |= not report.terminal
            if not report.terminal and report.fee:
                continue  # Leave cancellation capacity available for the live remainder.
            if report.filled and not (venue == "Biconomy" and pending_fee(profile, ticket)):
                reports.append((ticket, report))
        except Exception:  # noqa: BLE001 - preserve both reservations on uncertainty
            possibly_live = True
            if cancel and _cancel_unsent(client):
                skipped.append(ticket.side)
    _settle(profile, entry, reports, possibly_live=possibly_live, skipped=skipped)
    remaining = pending(profile)
    if remaining:
        if pending_fee(profile, remaining):
            raise TradingError("Verify the Biconomy fee currency before continuing.")
        raise TradingError("Order still open or unknown. Check the exchange and reconcile again.")


@dataclass(frozen=True)
class SessionUpdate:
    """Read-only progress for display. Order reports can precede trade and fee reconciliation.

    checked_at dates the last account preflight in monotonic seconds. The
    external book has its own monotonic timestamp in ms. Reports line up with
    active tickets, with None until a verified response. Turnover includes open
    reservations at their limits. Bought and sold include reported partial fills.
    Attempt/report times are local monotonic timestamps aligned with active.
    next_check is a planned wake-up, not a promise of a completed network check.
    """

    started: float | None
    checked_at: float | None
    market: Market | None
    exposure: live_limits.Exposure | None
    bought: D
    sold: D
    active: tuple[Ticket, ...]
    active_reports: tuple[Report | None, ...] = ()
    turnover: D | None = None
    deadline: float | None = None
    book: Book | None = None
    # Only executions newly reconciled for closed tickets, once per batch.
    settled: tuple[tuple[str, Fill], ...] = ()
    phase: str = ""
    reason: str = ""
    next_check: float | None = None
    # Local attempt times and verified report times line up with active tickets.
    active_since: tuple[float | None, ...] = ()
    active_checked_at: tuple[float | None, ...] = ()
    quote_deadline: float | None = None
    # Display only. Closed tickets no longer reserve funds or count as live orders.
    closed: tuple[tuple[Ticket, Report], ...] = ()
    reconciling: tuple[str, ...] = ()
    cancel_unsent: tuple[str, ...] = ()

    @property
    def verified_orders(self):
        """Price markers require a working order report, not just a reservation."""
        if self.phase == "Check status":
            return ()
        return tuple(
            ticket
            for ticket, report in zip(self.active, self.active_reports, strict=True)
            if report
            and not report.terminal
            and report.status not in UNVERIFIED_STATUSES
            and ticket.side not in self.cancel_unsent
        )


_CANCELED = (
    mexc_trade.OperationCanceled,
    nonkyc_trade.OperationCanceled,
    biconomy_trade.OperationCanceled,
)


class _BalanceChange(TradingError):
    def __init__(self, venue, totals):
        super().__init__(f"{venue} balances changed while quoting. Check fills and transfers.")
        self.totals = totals


class Session:
    """Single-use real order loop. Stop requests interrupt reads, never cleanup."""

    def __init__(
        self, profile, entry, plan, stop, notify, *, preview_ms=None, preview_depth=None, on_update=None
    ):
        self.profile, self.entry, self.plan = profile, entry, plan
        self.stop, self.notify = stop, notify
        self.on_update = on_update
        self._market = self._checked_at = self._book = self._closed_turnover = None
        self._latest_reports = {}
        self._active_since = {}
        self._active_checked_at = {}
        self._closed = {}
        self._skipped_cancels = []
        self._phase, self._reason, self._next_check = "Checking", "Checking balances and prices.", None
        self.filled = _zero()
        self.active = {}
        self.reports = []
        self.exposure = None
        self.day = preview_ms // live_limits.DAY_MS if preview_ms is not None else None
        self.midnight = None
        self.bounds = (plan.lower, plan.upper) if plan.paired else None
        self.started = None
        self.quote_until = None
        self.deferred_bid = None
        self.rules = None
        self.stream = None
        self._market_client = None
        self._preview_depth = preview_depth

    def _session_deadline(self):
        until = self.started + self.plan.minutes * 60
        return min(until, self.midnight) if self.midnight is not None else until

    def _publish(self, reserved=None, *, settled=(), phase=None, reason="", next_check=None):
        if phase is not None:
            self._phase, self._reason, self._next_check = phase, reason, next_check
        if self.on_update is None:
            return
        active = tuple(self.active.values())
        if reserved is not None:
            active += (reserved,)
        totals = self.filled.copy()
        turnover = self._closed_turnover
        closed = []
        for ticket, report in self._closed.values():
            # History can revise a fill or contradict closure. Correct only the
            # snapshot. Do not put the order back into the cancellation loop.
            latest = self._latest_reports.get(ticket.client_id, report)
            if latest.terminal:
                closed.append((ticket, latest))
                change = latest.filled - report.filled
            else:
                active += (ticket,)
                change = -report.filled  # Count the entire reservation below.
            totals[ticket.side] += change
            if turnover is not None:
                turnover += ticket.price * change
        reports = tuple(self._latest_reports.get(t.client_id) for t in active)
        for ticket, report in zip(active, reports, strict=True):
            if report is not None:
                totals[ticket.side] += report.filled
            # Count the original size once, even if part is already in fill history.
            if turnover is not None:
                turnover += ticket.qty * ticket.price
        update = SessionUpdate(
            self.started,
            self._checked_at,
            self._market,
            self.exposure,
            totals["buy"],
            totals["sell"],
            active,
            reports,
            turnover,
            self._session_deadline(),
            self._book,
            settled,
            self._phase,
            self._reason,
            self._next_check,
            tuple(self._active_since.get(t.client_id) for t in active),
            tuple(self._active_checked_at.get(t.client_id) for t in active),
            min(self.quote_until, self._session_deadline()) if self.quote_until is not None else None,
            closed=tuple(closed),
            reconciling=tuple(t.side for t, _ in self.reports) if self._phase == "Reconciling" else (),
            cancel_unsent=tuple(self._skipped_cancels),
        )
        try:
            self.on_update(update)
        except Exception:  # noqa: BLE001 - never interrupt cancellation or mask a failed settlement
            self.on_update = None
            self.stop.set()
            with suppress(Exception):
                self.notify("Session monitoring failed. Stopping and checking outstanding orders.")

    def _client(self, stop):
        # Keep raw depth continuity across preflights and price checks.
        # Cleanup always uses fresh clients independent of the session stop.
        if stop is self and self._market_client is not None:
            return self._market_client
        client = _client(self.plan.venue, self.entry, stop, self.profile)
        if stop is self and self.plan.venue in ("MEXC", "NonKYC"):
            # The approved depth is for comparison only. Sending an order
            # still requires a fresh signed preflight.
            client.last_depth = self._preview_depth
            self._market_client = client
        if self.plan.venue == "NonKYC" and self.on_update is not None:
            client.on_partial = self._pending_report
        return client

    def is_set(self):
        now = time.monotonic()
        return (
            self.stop.is_set()
            or (self.midnight is not None and now >= self.midnight)
            or (self.quote_until is not None and now >= self.quote_until)
            or (self.started is not None and now - self.started >= self.plan.minutes * 60)
        )

    def _early_check(self):
        # A private message is only a wake-up signal. Use the signed status
        # lookup for identity and quantities, even on duplicates or reconnect.
        self.stream.changed.clear()
        self._publish(phase="Checking", reason="Checking working orders after a private update.")
        for ticket in tuple(self.active.values()):
            report = self._client(self).query(ticket)
            self._observe(ticket, report)
            if report.filled and not self.plan.manual:
                return False  # cancel remaining size before settling the cycle
        return bool(self.active)

    def _nonkyc_capacity(self, count):
        """Wait only between orders, with room for one extra public clock read."""
        delay = _nonkyc_delay(count)
        if not delay:
            return True
        self._publish(phase="Waiting", reason="Waiting for exchange request capacity.")
        return self._wait(delay)

    def _wait(self, seconds=INTERVAL):
        if self.is_set():
            return False
        now = time.monotonic()
        until = min(now + seconds, self._session_deadline())
        if self.quote_until is not None:
            until = min(until, self.quote_until)
        self._publish(
            phase="Quoting" if self.active else "Waiting",
            reason=(
                "Working orders last verified by the exchange."
                if self.active
                else self._reason
                if self._phase == "Waiting"
                else "Waiting for the next quote cycle."
            ),
            next_check=until,
        )
        # Coalesce bursts into at most one extra status pass. A stream cannot
        # postpone normal polling, spend cancellation capacity or skip cooldown.
        while self.stream and self.active and not self.is_set() and now < until:
            if self.stream.changed.is_set() and can_poll_orders(len(self.active)):
                if not self._early_check():
                    return False
                self._publish(
                    phase="Quoting",
                    reason="Working order status verified after a private update.",
                    next_check=until,
                )
                break
            if self.stop.wait(min(0.25, until - now)):
                return False
            now = time.monotonic()
        if self.stop.wait(max(0, until - time.monotonic())):
            return False
        if self.quote_until is not None and time.monotonic() >= self.quote_until:
            self.notify(_QUOTE_EXPIRED)
            return False
        return not self.is_set()

    def _record(self, ticket, report):
        reconcile(self.profile, ticket, report)
        if report.terminal:
            del self.active[ticket.client_id]
            self._closed[ticket.side] = (ticket, report)
            self._latest_reports.pop(ticket.client_id, None)
            self._active_since.pop(ticket.client_id, None)
            self._active_checked_at.pop(ticket.client_id, None)
            if self._closed_turnover is not None:
                self._closed_turnover += ticket.price * report.filled
            if report.filled:
                self.reports.append((ticket, report))
            self.filled[ticket.side] += report.filled
        elif self.on_update is not None:
            self._latest_reports[ticket.client_id] = report
            self._active_checked_at[ticket.client_id] = time.monotonic()
        if self._phase == "Cancelling" and self.active:
            self._publish()
        elif report.terminal and self.active:
            self._publish(
                phase="Checking", reason="An order closed. Other tracked orders may still be live."
            )
        elif report.terminal and self.reports:
            self._publish(phase="Reconciling", reason="Order closure verified. Fills and fees pending.")
        elif self.active:
            self._publish(phase="Quoting", reason="Working order status verified by the exchange.")
        else:
            self._publish(phase="Waiting", reason="Order closure verified.")
        state = f"closed ({report.status})" if report.terminal else "open"
        self.notify(
            f"{ticket.side} order {state} at {ticket.price:f} USDT   ·   "
            f"Filled {report.filled:f} of {ticket.qty:f} FIRO"
        )

    def _revision(self, ticket, saved):
        self._latest_reports[ticket.client_id] = saved
        if saved.terminal:
            self._publish()
        else:
            self._publish(phase="Check status", reason=OPEN_WARNING)

    def _settle_reports(self, *, possibly_live=False):
        if self.reports and not (possibly_live or self.active):
            self._publish(
                phase="Reconciling", reason="Order closure verified. Reconciling fills and fees."
            )
        reports, self.reports = self.reports, []
        fills = _settle(
            self.profile,
            self.entry,
            reports,
            possibly_live=possibly_live,
            skipped=self._skipped_cancels,
            on_revision=self._revision,
        )
        self.plan.check_fees(fill for _, fill in fills)
        if reports:
            self._publish(settled=tuple(fills), phase="Reconciled", reason="Fills and fees reconciled.")
        return reports

    def _pending_report(self, ticket, report, *, publish=True):
        # Watch for fills between status checks. A failed cancellation also
        # invalidates the marker even if the journal quantity did not change.
        prior = self._latest_reports.get(ticket.client_id)
        if prior and prior.filled > report.filled:
            report = prior
        if report != prior:
            self._active_checked_at.pop(ticket.client_id, None)
        if report.status not in UNVERIFIED_STATUSES:
            report = replace(report, status="Check status")
        self._latest_reports[ticket.client_id] = report
        if publish and report != prior:
            self._publish()

    def _cleanup(self):
        failed = False
        closed_early = False
        if self.active:
            self._publish(
                phase="Cancelling",
                reason="Checking and cancelling orders. Waiting for verified closure.",
            )
        for ticket in tuple(self.active.values()):
            client = None
            try:
                client = self._client(Event())
                report = client.cancel(ticket)
                closed_early |= (
                    report.terminal and report.filled < ticket.qty and _cancel_unsent(client)
                )
                self._record(ticket, report)
            except Exception:  # noqa: BLE001 - still cancel the other side
                failed = True
                saved = _saved_report(self.profile, ticket) or self._latest_reports.get(
                    ticket.client_id
                )
                if saved and not saved.terminal:
                    self._pending_report(ticket, saved, publish=False)
                if _cancel_unsent(client):
                    self._skipped_cancels.append(ticket.side)
                    self._publish(
                        phase="Cancelling",
                        reason=f"No cancellation request was sent for the {ticket.side}. Check the exchange.",
                    )
                else:
                    self._publish()
        return self._settle_reports(possibly_live=failed or bool(self.active)), closed_early

    def _defer_mark(self, bid, totals=None):
        self.exposure.defer_mark(self.profile, bid, totals)
        self.deferred_bid = bid

    def _check_exposure(self, bid):
        try:
            self.exposure.check(bid, profile=self.profile)
        except live_limits.WorkingOrderRisk:
            # Both account and order status can lag a fill. Recheck the same
            # bid once cancellation establishes how much actually traded.
            self._defer_mark(bid)
            raise

    def _mark(self):
        # Strip only the confirmed remainder. Keep original tickets intact for
        # order lookup, cancellation and validating subsequent executions.
        client = self._client(self)
        self._publish(phase="Checking", reason="Checking market prices.")
        if self.active:
            book = client.prices(self.exposure.orders, self.bounds)
        else:
            book = client.prices(rules=self.rules)
        if book.venue != self.plan.venue or not book.healthy:
            raise TradingError("Cannot verify the exchange order book.")
        # Reuse the external levels already fetched for the risk check. Neither
        # order notifications nor a price-only poll refresh the account clock.
        self._book = book
        self._check_exposure(book.bids[0][0])
        if self.plan.paired and not self.plan.lower <= book.mid <= self.plan.upper:
            raise TradingError("Range crossed. Stopping both quotes.")
        self._publish()

    def _retain_pair(self):
        pair = tuple(self.active.values())
        market = self._preflight(self._client(self), resting=pair, bounds=self.bounds)
        self._check_exposure(market.bid)
        if not self.plan.retain(market, self.filled, pair):
            self.notify("The planned prices or sizes changed. Canceling the pair.")
            return False
        self.notify(
            f"Keeping both {self.plan.venue} quotes. Bid {pair[0].price:f} / ask {pair[1].price:f}."
        )
        self._publish(phase="Quoting", reason="Keeping both verified quotes.")
        return True

    def _rest(self):
        polls = 0
        partials = {}
        while self.active and self._wait():
            polls += 1
            if not self.plan.manual and self.quote_until is None and polls >= 2:
                return
            self._publish(phase="Checking", reason="Checking working order status.")
            for ticket in tuple(self.active.values()):
                client = self._client(self)
                report = client.query(ticket)
                self._observe(ticket, report)
                if report.filled and (self.plan.paired or report.fee):
                    return  # Retire range quotes and fee-bearing remainders before trade history.
                if report.terminal or report.filled <= partials.get(ticket, ZERO):
                    continue
                self._publish(
                    phase="Reconciling",
                    reason="Verifying partial fills and fees. The remaining order may still be live.",
                )
                fills = client.fills(ticket, report)
                reconcile(self.profile, ticket, report, fills=fills)
                self.plan.check_fees(fills)
                partials[ticket] = report.filled
                self.exposure = self.exposure.after_partial(self.profile, ticket, report.filled)
                self._publish(phase="Quoting", reason="Partial fills verified; the order remains open.")
            if self.active and not self.is_set():
                if len(self.active) == 2:
                    if not self._retain_pair():
                        return
                else:
                    self._mark()

    def _observe(self, ticket, result):
        self._record(ticket, result)
        if result.terminal and result.filled < ticket.qty:
            raise TradingError("Order closed early. Check the venue before restarting.")

    def _preflight(self, client, **kwargs):
        self._publish(phase="Checking", reason="Checking balances, prices and existing orders.")
        start = time.monotonic()
        market = client.preflight(**kwargs)
        day = live_limits.exchange_day(market.server_ms)
        if self.day is not None and self.day != day:
            raise TradingError(
                f"{self.plan.venue} UTC day changed. Check daily limits and preview again."
            )
        self.day = day
        self.rules = market.rules
        # Never extend an existing deadline. Charge all preflight latency
        # to the session, including the server clock request's round trip.
        until = live_limits.DAY_MS - market.server_ms % live_limits.DAY_MS
        deadline = start + until / 1000
        self.midnight = deadline if self.midnight is None else min(self.midnight, deadline)
        totals = market.total_firo, market.total_usdt
        if self.active and self.exposure and totals != (self.exposure.firo, self.exposure.usdt):
            # The account and open-orders responses may straddle a fill.
            # Value the actual position after cancellation, even on restart.
            self._defer_mark(market.bid, totals)
            self.plan.check(market)
            raise _BalanceChange(self.plan.venue, totals)
        if self.on_update is not None:
            self._market = market
            self._checked_at = start
            self._book = market.display_book(self.plan.venue, start)
            self._publish()
        return market

    def _cycle(self):
        client = self._client(self)
        market = self._preflight(client)
        if self.is_set():
            # Stopping after the account check cannot undo an observed loss.
            # No order or new policy may be authorized on this path.
            live_limits.check_saved_stop(self.profile, market, venue=self.plan.venue)
            return
        now = time.monotonic()
        elapsed = now - self.started
        orders, self.exposure = _checked_quotes(
            self.plan,
            market,
            self.filled,
            elapsed,
            self.profile,
            session_client=client,
            initial=self.exposure is None,
        )
        if self.exposure is None:
            raise TradingError("Cannot confirm daily limits. No new orders sent.")
        if self.on_update is not None:
            self._closed_turnover = self.exposure.used
        self._publish()
        if not orders:
            reason = _wait_reason(self.plan, market, self.filled, elapsed)
            self._publish(phase="Waiting", reason=reason)
            message = f"{reason} No order sent this cycle."
            if now + INTERVAL < self._session_deadline():
                message += f" Next check in about {INTERVAL} seconds."
            self.notify(message)
            return
        alone = self.plan.paired and len(orders) == 1
        if alone:
            self.notify(
                f"Inventory sizing left no {'sell' if orders[0].side == 'buy' else 'buy'}. "
                f"Quoting only the {orders[0].side} toward the target."
            )
        for index, ticket in enumerate(orders):
            if self.is_set():
                return
            allow = next(iter(self.active.values()), None)
            if index:
                if self._settle_reports():
                    # The first bid filled completely. Even a rejected book or
                    # lagging account snapshot must mark the settled position.
                    self.exposure = self.exposure.after_fills(self.profile)
                    # Fill history used two slots. Only wait once the bid is closed.
                    if (
                        allow is None
                        and self.plan.venue == "NonKYC"
                        and not self._nonkyc_capacity(nonkyc_trade.PREFLIGHT_REQUESTS)
                    ):
                        return
                client = self._client(self)
                market = self._preflight(client, allow=allow, bounds=self.bounds)
                if allow is None:
                    self.exposure.check(market.bid, profile=self.profile)
                else:
                    self._check_exposure(market.bid)
                if self.is_set():
                    return
                if allow is None:
                    # The bid filled before the ask. Reconcile the new
                    # holdings, then replan instead of selling alone.
                    self.exposure = live_limits.assess(
                        self.profile,
                        self.plan.limits,
                        market,
                        (),
                        self.plan.fee_pct / 100,
                        commit=True,
                        venue=self.plan.venue,
                    )
                    self.plan.check(market)
                    self._publish()
                    self.notify("Bid filled before the ask. Rechecking both quotes next cycle.")
                    return
                if not self.plan.retain(market, self.filled, orders, bid_only=True):
                    self.notify("The book changed before the ask. Canceling the bid.")
                    return
                self.plan.check_order(ticket, market)
                client.validate(ticket)
            if self.is_set():
                return
            reserve(self.profile, ticket, self.entry.key, allow, server_ms=market.server_ms)
            self._closed.pop(ticket.side, None)
            self._active_since[ticket.client_id] = time.monotonic()
            self._publish(
                reserved=ticket,
                phase="Submitting",
                reason=f"Submitting the {ticket.side}. Waiting for an exchange response.",
            )
            if self.is_set():
                mark_unsent(self.profile, ticket)
                self._active_since.pop(ticket.client_id, None)
                return
            if self.plan.paired and not self.active:
                # A lone order rests for two intervals including submission and
                # polling time. Only a complete pair can pass a retention check.
                lifetime = min(2 * INTERVAL, self.plan.max_age) if alone else self.plan.max_age
                self.quote_until = time.monotonic() + lifetime
            self.active[ticket.client_id] = ticket
            try:
                result = client.submit(ticket)
            except biconomy_trade.OrderRejected as exc:
                mark_rejected(self.profile, ticket, exc.code)
                del self.active[ticket.client_id]
                self._active_since.pop(ticket.client_id, None)
                raise
            except (TradingError, ReadError):
                # A deadline or local request budget can expire during the journal commit.
                if client.post_attempted is False:
                    del self.active[ticket.client_id]
                    mark_unsent(self.profile, ticket)
                    self._active_since.pop(ticket.client_id, None)
                raise
            self._observe(ticket, result)
            if self.active and result.filled and (self.plan.paired or result.fee):
                # Cancel remaining size before waiting or fetching history.
                # A fully filled first bid has no live remainder to cancel.
                return
        self._rest()

    @accounting_precision
    def run(self):
        if self.started is not None or pending(self.profile):
            raise TradingError("Resolve open orders and start a new session.")
        if not isinstance(self.plan.limits, live_limits.Limits):
            raise TradingError(f"Set daily and inventory limits for {self.plan.venue}.")
        self.started = time.monotonic()
        self._publish()
        try:
            return self._run_session()
        finally:
            self._market_client = None
            self._next_check = None
            self._publish()

    def _run_session(self):
        if not self.plan.private_updates or self.is_set():
            return self._run()
        self.stream = PrivateStream(self.entry, self.stop, self.notify)
        try:
            with closing(self.stream):
                self.stream.start()
                result = self._run()
        except (TradingError, ReadError) as exc:
            # Key deletion can itself trigger a cooldown after an order error.
            if self.stream.throttled:
                raise TradingError(f"{exc} {THROTTLED}") from None
            raise
        if self.stream.throttled:
            raise TradingError(THROTTLED)
        return result

    def _run(self):
        try:
            reason = self._run_cycles()
        except _CANCELED:
            # A request can straddle expiry even on the final settled price
            # check. Cleanup and settlement errors must still take precedence.
            if self.stop.is_set() or time.monotonic() < self._session_deadline():
                raise
            reason = ""
        summary = (
            f"Session ended. Bought {self.filled['buy']:f} FIRO, sold {self.filled['sell']:f} FIRO."
        )
        return f"{summary} {reason}" if reason else summary

    def _run_cycles(self):
        reason = ""
        while not self.is_set():
            # A quick confirmation can share NonKYC's ten-second window with
            # the preview. Leave room for both legs before placing the bid.
            if self.plan.venue == "NonKYC":
                legs = 2 if self.plan.paired else 1
                if not self._nonkyc_capacity(legs * nonkyc_trade.ORDER_REQUESTS):
                    break
            missing = ()
            change = None
            try:
                self._cycle()
            except _BalanceChange as exc:
                # Only NonKYC reads balances AFTER checking open orders.
                # A fill between those calls can explain the entire difference.
                if self.plan.venue != "NonKYC":
                    raise
                change = exc
            except MissingOrders as exc:
                # A full fill can race the ask preflight or a resting-pair check.
                # Cleanup looks up each exact ticket before canceling any remainder.
                missing = exc.tickets
                self.notify(str(exc))
            except (mexc_trade.PartialFill, nonkyc_trade.PartialFill, biconomy_trade.PartialFill):
                # The open-orders snapshot verified the entire expected set.
                # Any conflicting status or identity still stops the session.
                self.notify("Range fill confirmed. Canceling remaining orders.")
            except _CANCELED:
                # Age can expire during a signed check, not just while waiting.
                # Cleanup must confirm both orders before a new cycle can start.
                if self.quote_until is None or time.monotonic() < self.quote_until:
                    raise
                self.notify(_QUOTE_EXPIRED)
            except BookRejected as exc:
                # Both the second preflight and a resting book can have a
                # usable external bid even when the range guard refuses them.
                if self.exposure and self.active:
                    # Check any observed balance now and the final position
                    # again after cancellation.
                    self._defer_mark(exc.bid, exc.totals)
                elif self.exposure:
                    self.exposure.check(exc.bid, profile=self.profile)
                raise
            finally:
                self.quote_until = None
                settled, closed_early = self._cleanup()
                if self.deferred_bid is not None:
                    self.exposure = self.exposure.after_fills(self.profile)
                    self.exposure.check(self.deferred_bid, profile=self.profile)
                    self.deferred_bid = None
            if closed_early:
                raise TradingError(
                    "Order closed early without a verified full fill. "
                    "Check the venue before restarting."
                )
            if change and (not settled or change.totals != (self.exposure.firo, self.exposure.usdt)):
                raise change
            if missing and not set(missing) <= {
                t for t, report in settled if report.terminal and report.filled == t.qty
            }:
                raise TradingError(
                    f"A {self.plan.venue} quote closed without a verified full fill. Check the order history."
                )
            if settled and self.plan.paired and not self.is_set():
                # Both cancellations and all fills are final. Revalue the
                # settled balances without subtracting either closed order.
                if change is None:
                    self.exposure = self.exposure.after_fills(self.profile)
                self._publish()
                if self.plan.venue == "MEXC":
                    if (delay := depth_delay()) and not self._wait(delay):
                        break
                elif self.plan.venue == "NonKYC" and not self._nonkyc_capacity(
                    nonkyc_trade.PRICE_REQUESTS
                ):
                    break
                self._mark()
            if self.plan.manual:
                break
            if reason := self.plan.exhausted(self.filled, self.rules):
                self.notify(reason)
                break
            if not self._wait():
                break
        return reason
