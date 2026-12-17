"""Bounded, one-venue real spot sessions. No paper balances, fill models or restart automation."""

import time
from dataclasses import dataclass, replace
from decimal import Decimal as D
from threading import Event

from . import live_limits, mexc_trade, nonkyc_trade
from .execution import (
    Ticket,
    TradingError,
    amount,
    mark_unsent,
    new_id,
    outstanding,
    pending,
    reconcile,
    reserve,
    validate_ticket,
)
from .model import LIVE_VENUES
from .reads import ReadError
from .risk import BP, ZERO, accounting_precision, down
from .strategy import prices

CLIENTS = {"MEXC": mexc_trade.Client, "NonKYC": nonkyc_trade.Client}
MODES = ("Limit buy", "Limit sell", "Buyback", "Liquidation", "Two-sided range")
# Leave the venue request windows clear for emergency cancellation.
INTERVAL = 12
CYCLE = 3 * INTERVAL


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

    @property
    def manual(self):
        return self.mode in ("Limit buy", "Limit sell")

    @property
    def paired(self):
        return self.mode == "Two-sided range"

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
        if "buy" in self.sides and self.buy_cost(self.total - filled["buy"]) > market.usdt:
            raise TradingError("Insufficient USDT to cover remaining buys including fees.")
        if "sell" in self.sides and self.total - filled["sell"] > market.firo:
            raise TradingError("Insufficient available FIRO for remaining sales.")

    def __post_init__(self):
        if self.venue not in LIVE_VENUES or self.mode not in MODES:
            raise TradingError("Choose a supported spot venue and strategy.")
        if type(self.minutes) is not int or not 1 <= self.minutes <= 1440:
            raise TradingError("Enter a whole number of minutes from 1 to 1,440.")
        if not amount(self.total) or not amount(self.fee_pct) or self.fee_pct > 1:
            raise TradingError(
                "Enter a positive FIRO amount and a fee ceiling above 0% and at most 1%."
            )
        if not self.manual and not (
            amount(self.clip)
            and self.clip <= self.total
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

    @accounting_precision
    def quotes(self, market, filled, elapsed):
        """Only compute a reference with no outstanding orders, before placing either leg."""
        self.check(market)
        self.cover(market, filled)
        rules = market.rules
        if self.paired:
            bid, ask, _, _ = prices((market.bid + market.ask) / 2, ZERO, ZERO, self.width, rules.tick)
            bid, ask = min(bid, market.bid), max(ask, market.ask)
            if not self.lower <= bid < ask <= self.upper:
                raise TradingError("Both passive quotes must fit inside the confirmed range.")
        elif not self.manual:
            bid, ask = min(market.bid, self.limit), max(market.ask, self.limit)
        else:
            bid = ask = self.limit
        result = []
        for side in self.sides:
            price = bid if side == "buy" else ask
            qty = self.total
            if not self.manual:
                depth = market.bid_qty if side == "buy" else market.ask_qty
                due = self.total
                if not self.paired:
                    due *= min(D(1), D(int(elapsed) + CYCLE) / (60 * self.minutes))
                qty = down(
                    min(due - filled[side], self.clip, depth * self.participation / 100), rules.step
                )
                if qty <= 0 or qty < rules.min_qty or price * qty < rules.min_value:
                    return ()
            ticket = Ticket(
                self.venue, side, price, qty, new_id(), self.venue == "MEXC" and not self.manual
            )
            self.check_order(ticket, market)
            result.append(ticket)
        return tuple(result)

    @accounting_precision
    def check_order(self, ticket, market):
        self.check(market)
        validate_ticket(ticket, market)
        buy = ticket.side == "buy"
        if not self.manual:
            visible = market.bid_qty if buy else market.ask_qty
            if (buy and ticket.price >= market.ask) or (not buy and ticket.price <= market.bid):
                raise TradingError("The quote would cross the new book.")
            if ticket.qty > visible * self.participation / 100:
                raise TradingError("Visible depth fell below the required size.")
        if buy and ticket.price * ticket.qty * (1 + self.fee_pct / 100) > market.usdt:
            raise TradingError("Insufficient USDT at the fee ceiling.")


def _zero():
    return {"buy": ZERO, "sell": ZERO}


def _checked_quotes(plan, market, filled, elapsed, profile, *, commit=False):
    risk = None
    if plan.venue == "MEXC" and profile is not None:
        # A range or funding rejection must not hide a measured daily loss.
        risk = live_limits.assess(profile, plan.limits, market, (), plan.fee_pct / 100, commit=commit)
    orders = plan.quotes(market, filled, elapsed)
    if risk and orders:
        risk = replace(risk, orders=orders)
        risk.check(market.bid)
    return orders, risk


@accounting_precision
def preview(plan, market, profile=None):
    orders, risk = _checked_quotes(plan, market, _zero(), 0, profile)
    # A paced slice can initially be below the minimum. A permanent size or
    # depth shortfall should be visible before the user arms the session.
    if not orders and not plan.quotes(market, _zero(), plan.minutes * 60):
        raise TradingError("Order cap or visible depth is below the exchange minimum.")
    limits = []
    if "buy" in plan.sides:
        limits.append(
            f"Buy up to {plan.total:f} FIRO, budget {plan.buy_cost(plan.total):f} USDT incl. fees"
        )
    if "sell" in plan.sides:
        limits.append(f"Sell up to {plan.total:f} FIRO")
    if risk:
        limits.append(risk.summary(market.bid))
    quotes = "  /  ".join(f"{t.side} {t.qty:f} at {t.price:f}" for t in orders)
    return (
        f"{plan.venue}   /   {plan.mode}   /   {plan.minutes} min\n"
        f"Free {market.firo:f} FIRO, {market.usdt:f} USDT   /   Fee {market.fee * 100:f}%\n"
        f"Bid {market.bid:f}   Ask {market.ask:f}   /   "
        + (quotes or "Waiting for a tradable slice")
        + "\n"
        + "\n".join(limits)
    )


@accounting_precision
def diagnose(entry, control, plan=None):
    """Test a trading key and optionally one ticket. There is no arming step here."""
    if plan is not None and plan.venue != "MEXC":
        raise TradingError("Only MEXC supports this test.")
    client = CLIENTS["MEXC"](entry, control)
    market = client.preflight()
    rules = market.rules
    result = [
        "MEXC trading permissions and FIRO/USDT eligibility verified.",
        (
            f"Tick {rules.tick:f} USDT / step {rules.step:f} FIRO / "
            f"minimum {rules.min_qty:f} FIRO and {rules.min_value:f} USDT"
        ),
        (
            f"Free {market.firo:f} FIRO, {market.usdt:f} USDT / "
            f"higher maker or taker fee {market.fee * 100:f}%"
        ),
    ]
    if market.total_firo is None or market.total_usdt is None:
        result.append("Missing balance totals. Real orders are blocked.")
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
            + (" Only the bid was tested." if plan.paired else "")
        )
    result.append("No order sent to the matching engine.")
    return "\n".join(result)


def _settle(profile, entry, reports):
    """Fetch after cancellation attempts so missing trades cannot strand the other leg."""
    failed = False
    for ticket, report in reports:
        try:
            fills = CLIENTS["MEXC"](entry, Event()).fills(ticket, report)
            reconcile(profile, ticket, report, fills=fills)
        except Exception:  # noqa: BLE001 - keep the reservation, try every order
            failed = True
    if failed:
        raise TradingError("Unresolved MEXC fills. Check trades and retry Check status.")


def resolve(profile, entry, venue, *, cancel):
    """Attempt each side even if the other side cannot be identified."""
    tickets = outstanding(profile, entry.key)
    if not tickets or any(t.venue != venue for t in tickets):
        raise TradingError("No matching unresolved orders in this profile.")
    failed = False
    reports = []
    for ticket in tickets:
        try:
            client = CLIENTS[venue](entry, Event())
            report = client.cancel(ticket) if cancel else client.query(ticket)
            reconcile(profile, ticket, report)
            if venue == "MEXC" and report.filled:
                reports.append((ticket, report))
        except Exception:  # noqa: BLE001 - preserve both reservations on uncertainty
            failed = True
    _settle(profile, entry, reports)
    if failed or pending(profile):
        raise TradingError("Order still open or unknown. Check the exchange and reconcile again.")


class Session:
    """Single-use real order loop. Stop requests interrupt reads, never cleanup."""

    def __init__(self, profile, entry, plan, stop, notify, *, preview_ms=None):
        self.profile, self.entry, self.plan = profile, entry, plan
        self.stop, self.notify = stop, notify
        self.filled = _zero()
        self.active = {}
        self.reports = []
        self.exposure = None
        self.day = preview_ms // live_limits.DAY_MS if preview_ms is not None else None
        self.midnight = None
        self.client = CLIENTS[plan.venue]
        self.bounds = (plan.lower, plan.upper) if plan.paired else None
        self.started = None

    def is_set(self):
        if self.midnight is not None and time.monotonic() >= self.midnight:
            return True
        return self.stop.is_set() or (
            self.started is not None and time.monotonic() - self.started >= self.plan.minutes * 60
        )

    def _wait(self):
        remaining = self.plan.minutes * 60 - (time.monotonic() - self.started)
        if self.midnight is not None:
            remaining = min(remaining, self.midnight - time.monotonic())
        return not self.stop.wait(min(INTERVAL, max(remaining, 0))) and not self.is_set()

    def _record(self, ticket, report):
        reconcile(self.profile, ticket, report)
        if report.terminal:
            del self.active[ticket.client_id]
            if ticket.venue == "MEXC" and report.filled:
                self.reports.append((ticket, report))
            self.filled[ticket.side] += report.filled
        self.notify(
            f"{ticket.side} {ticket.qty:f} at {ticket.price:f}   /   {report.status}   /   "
            f"Filled {report.filled:f} FIRO"
        )

    def _settle_reports(self):
        reports, self.reports = self.reports, []
        _settle(self.profile, self.entry, reports)

    def _cleanup(self):
        failed = False
        for ticket in tuple(self.active.values()):
            try:
                self._record(ticket, self.client(self.entry, Event()).cancel(ticket))
            except Exception:  # noqa: BLE001 - still cancel the other side
                failed = True
        self._settle_reports()
        if failed or self.active:
            raise TradingError(
                "Unresolved real order. Check the exchange and use Check status or Cancel pending."
            )

    def _rest(self):
        polls = 0
        partials = {}
        while self.active and self._wait():
            polls += 1
            if not self.plan.manual and polls >= 2:
                return
            if self.plan.paired or self.exposure:
                bid, ask = self.client(self.entry, self).prices(
                    tuple(self.active.values()), self.bounds
                )
                if self.exposure:
                    self.exposure.check(bid, profile=self.profile)
                if self.plan.paired and not self.plan.lower <= (bid + ask) / 2 <= self.plan.upper:
                    raise TradingError("Range crossed. Stopping both quotes.")
            for ticket in tuple(self.active.values()):
                client = self.client(self.entry, self)
                report = client.query(ticket)
                self._observe(ticket, report)
                if (
                    ticket.venue == "MEXC"
                    and not report.terminal
                    and report.filled > partials.get(ticket, ZERO)
                ):
                    fills = client.fills(ticket, report)
                    reconcile(self.profile, ticket, report, fills=fills)
                    partials[ticket] = report.filled
                    self.exposure = self.exposure.after_partial(self.profile, ticket, report.filled)
                    self.exposure.check(bid, profile=self.profile)

    def _observe(self, ticket, result):
        self._record(ticket, result)
        if result.terminal and result.filled < ticket.qty:
            raise TradingError("Order closed early. Check the venue before restarting.")

    def _preflight(self, client, **kwargs):
        start = time.monotonic()
        market = client.preflight(**kwargs)
        if self.plan.venue == "MEXC":
            day = live_limits.exchange_day(market.server_ms)
            if self.day is not None and self.day != day:
                raise TradingError("MEXC UTC day changed. Check daily limits and preview again.")
            self.day = day
            # Never extend an existing deadline. Charge all preflight latency
            # to the session, including the server clock request's round trip.
            until = live_limits.DAY_MS - market.server_ms % live_limits.DAY_MS
            deadline = start + until / 1000
            self.midnight = deadline if self.midnight is None else min(self.midnight, deadline)
        return market

    def _cycle(self):
        client = self.client(self.entry, self)
        market = self._preflight(client)
        if self.is_set():
            return
        orders, self.exposure = _checked_quotes(
            self.plan, market, self.filled, time.monotonic() - self.started, self.profile, commit=True
        )
        if not orders:
            self.notify("Waiting for a tradable slice within the confirmed limits.")
            return
        for index, ticket in enumerate(orders):
            if self.is_set():
                return
            allow = next(iter(self.active.values()), None)
            if index:
                self._settle_reports()
                client = self.client(self.entry, self)
                market = self._preflight(client, allow=allow, bounds=self.bounds)
                if self.is_set():
                    return
                if self.exposure:
                    if allow is None:
                        # The bid already filled. Check its exact settlement before
                        # authorizing a sale against the new account snapshot.
                        self.exposure = live_limits.assess(
                            self.profile,
                            self.plan.limits,
                            market,
                            (ticket,),
                            self.plan.fee_pct / 100,
                            commit=True,
                        )
                    else:
                        # Locked funds are included. A change can be a racing
                        # partial fill or external account activity. Cancel first.
                        if (market.total_firo, market.total_usdt) != (
                            self.exposure.firo,
                            self.exposure.usdt,
                        ):
                            raise TradingError("MEXC balances changed before the ask. Check fills.")
                        self.exposure.check(market.bid, profile=self.profile)
                self.plan.check_order(ticket, market)
            if self.plan.venue == "MEXC":
                client.validate(ticket)
            if self.is_set():
                return
            reserve(self.profile, ticket, self.entry.key, allow)
            if self.is_set():
                mark_unsent(self.profile, ticket)
                return
            self.active[ticket.client_id] = ticket
            try:
                result = client.submit(ticket)
            except (TradingError, ReadError):
                # A deadline or local request budget can expire during the journal commit.
                if client.post_attempted is False:
                    del self.active[ticket.client_id]
                    mark_unsent(self.profile, ticket)
                raise
            self._observe(ticket, result)
        self._rest()

    @accounting_precision
    def run(self):
        if self.started is not None or pending(self.profile):
            raise TradingError("Resolve open orders and start a new session.")
        if self.plan.venue == "MEXC" and not isinstance(self.plan.limits, live_limits.Limits):
            raise TradingError("Set daily and inventory limits for MEXC.")
        self.started = time.monotonic()
        while not self.is_set():
            try:
                self._cycle()
            finally:
                self._cleanup()
            if self.plan.manual or any(
                self.filled[side] >= self.plan.total for side in self.plan.sides
            ):
                break
            if not self._wait():
                break
        return f"Session ended. Bought {self.filled['buy']:f} FIRO, sold {self.filled['sell']:f} FIRO."
