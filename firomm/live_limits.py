"""Persistent FIRO/USDT exposure and equity checks for each exchange in a dedicated profile."""

from dataclasses import dataclass, replace
from decimal import Decimal as D

from .execution import (
    DAY_MS,
    OPERATOR_SETTLED,
    Ledger,
    TradingError,
    _activity_fills,
    _check_day,
    _ensure_days,
    _has_column,
    _has_table,
    _journal,
    _legacy_closure,
    _orders_without_fills,
    _unresolved,
    amount,
    exchange_day,
)
from .risk import ZERO, accounting_precision, down, order_loss


@dataclass(frozen=True)
class Limits:
    min_firo: D
    max_firo: D
    daily_usdt: D
    loss_usdt: D

    def __post_init__(self):
        if not (
            isinstance(self.min_firo, D)
            and self.min_firo.is_finite()
            and -12 <= self.min_firo.as_tuple().exponent <= 12
            and (self.min_firo == 0 or amount(self.min_firo))
            and all(amount(n) for n in (self.max_firo, self.daily_usdt, self.loss_usdt))
            and self.min_firo < self.max_firo
        ):
            raise TradingError("Set a FIRO floor below the cap and positive daily USDT limits.")

    def tighter_than(self, previous):
        return (
            self.min_firo >= previous.min_firo
            and self.max_firo <= previous.max_firo
            and self.daily_usdt <= previous.daily_usdt
            and self.loss_usdt <= previous.loss_usdt
        )

    def capacity(self, levels, *, held, used, fee):
        """Check inventory for each side independently and turnover for both together."""
        low = high = held
        for side, price, qty in levels:
            used += price * qty
            if side == "buy":
                high += qty
            else:
                low -= qty * (1 + fee)
        return low >= self.min_firo and high <= self.max_firo, used <= self.daily_usdt

    @accounting_precision
    def paced_warning(self, mode, total, limit, *, held, touch, step, fee, used=ZERO):
        """Compare a finite session with the inventory and turnover room at this book."""
        if not total or mode not in ("Buyback", "Liquidation"):
            return None
        bid, ask = touch
        if mode == "Buyback":
            price = min(bid, limit)
            inventory = down(self.max_firo - held, step)
            field = "max_firo"
            reason = f"Maximum FIRO held leaves room to buy {inventory.normalize():f} FIRO."
        else:
            price = max(ask, limit)
            inventory = down((held - self.min_firo) / (1 + fee), step)
            field = "min_firo"
            reason = (
                f"Minimum FIRO held leaves room to sell {inventory.normalize():f} FIRO "
                "after reserving fees."
            )
        daily = down((self.daily_usdt - used) / price, step)
        if min(inventory, daily) >= total:
            return None
        message = [f"Review the {total.normalize():f} FIRO session cap."]
        if inventory < total:
            message.append(reason)
        if daily < total:
            message.append(
                f"Daily order value covers up to {daily.normalize():f} FIRO at {price.normalize():f} USDT."
            )
        return ("daily_usdt" if daily < inventory else field), " ".join(message)


def _last(db, ledger):
    if _has_table(db, ledger.days):
        return db.execute(f"SELECT * FROM {ledger.days} ORDER BY day DESC LIMIT 1").fetchone()
    return None


def _limits(row):
    return Limits(*(D(row[k]) for k in ("floor", "cap", "daily", "loss")))


def saved_day(profile, venue="MEXC"):
    """The newest saved limits and the exchange day they belong to. They bind on that day only."""
    ledger = Ledger(venue)
    with _journal(profile) as db:
        if not _has_table(db, ledger.days):
            return None, None
        # A manual closure may have stopped a day before any limits were set.
        row = db.execute(
            f"SELECT * FROM {ledger.days} WHERE floor IS NOT NULL ORDER BY day DESC LIMIT 1"
        ).fetchone()
        return (_limits(row), row["day"]) if row else (None, None)


def saved(profile, venue="MEXC"):
    return saved_day(profile, venue)[0]


def legacy_nonkyc_fills(profile):
    """Earlier releases saved closed quantities without execution timestamps."""
    ledger = Ledger("NonKYC")
    with _journal(profile) as db:
        if db is None or _last(db, ledger):
            return False
        return any(
            D(row["filled"]) > 0 and _legacy_closure(row) for row in _orders_without_fills(db, ledger)
        )


@accounting_precision
def _activity(db, ledger, day, after, *, rollover=False):
    """Count turnover on both sides. Opening balances include previously imported fills."""
    base = cash = used = ZERO
    since = day * DAY_MS
    for ticket, fill, seq in _activity_fills(db, ledger, since, after):
        if fill.time_ms // DAY_MS > day:
            raise TradingError(f"{ledger.venue} time precedes a recorded fill. Check the exchange.")
        # Count late corrections since the baseline even if dated before midnight.
        if not rollover or fill.time_ms >= since:
            used += fill.qty * ticket.price
            if fill.fee and fill.fee_asset not in ("FIRO", "USDT"):
                raise TradingError(
                    f"Fee in another asset. Review {ledger.venue} fees before the next UTC day."
                )
        if seq > after:
            sign = 1 if ticket.side == "buy" else -1
            base += sign * fill.qty - (fill.fee if fill.fee_asset == "FIRO" else ZERO)
            cash -= sign * fill.quote + (fill.fee if fill.fee_asset == "USDT" else ZERO)
    return base, cash, used


class BalanceMismatch(TradingError):
    """Explain a discrepancy before the first session on a later UTC day."""

    def __init__(self, venue, expected, totals, closed_ids):
        self.closed_ids = closed_ids
        reason = "Only confirm if you independently verified the difference as a transfer."
        if closed_ids:
            reason = (
                f"Check manually closed or settled tickets {', '.join(closed_ids)} at {venue}. "
                "Only confirm fills if their executions and fees explain the change. "
                "Confirm a transfer only if you verified it independently."
            )
        super().__init__(
            f"Expected {expected[0]:f} FIRO and {expected[1]:f} USDT. "
            f"{venue} reports {totals[0]:f} FIRO and {totals[1]:f} USDT including locked funds.\n"
            f"Retry after balances update. {reason} "
            "Confirmation records balances without creating trades or sending orders."
        )


def _totals(market, ledger):
    for asset, total, free in (
        ("FIRO", market.total_firo, market.firo),
        ("USDT", market.total_usdt, market.usdt),
    ):
        if not isinstance(total, D) or not total.is_finite() or total < free:
            raise TradingError(f"Need total {ledger.venue} {asset} balance including locked funds.")
    return market.total_firo, market.total_usdt


def _sequence(db, ledger):
    if not _has_table(db, ledger.fills):
        return 0
    return db.execute(f"SELECT COALESCE(MAX(seq),0) FROM {ledger.fills}").fetchone()[0]


def _manual_closures(db, ledger, since, day):
    # Earlier journals cannot link a manual closure to the exchange's UTC day.
    if not _has_column(db, "orders", "closed_day") or not _has_table(db, ledger.days):
        return ()
    # A hand-settled order lacks trades as well, so its fills can explain the difference too.
    return tuple(
        row["client_id"]
        for row in db.execute(
            f"""SELECT o.client_id FROM orders o JOIN {ledger.days} d ON d.day=o.closed_day
                WHERE o.venue=? AND o.terminal=1 AND o.status IN ('Operator verified closed',?)
                AND d.stopped=2 AND o.closed_day>=? AND o.closed_day<? ORDER BY o.rowid""",
            (ledger.venue, OPERATOR_SETTLED, since, day),
        )
    )


def _rollover(db, ledger, day, totals):
    # Daily counters reset, but expected holdings survive midnight. An explicit
    # balance confirmation can be newer than the last day with trading limits.
    previous = None
    if _has_table(db, ledger.days):
        previous = db.execute(
            f"SELECT * FROM {ledger.days} WHERE base IS NOT NULL ORDER BY day DESC LIMIT 1"
        ).fetchone()
    if _has_table(db, ledger.balances):
        accepted = db.execute(f"SELECT * FROM {ledger.balances} ORDER BY day DESC LIMIT 1").fetchone()
        if accepted and (not previous or accepted["day"] > previous["day"]):
            previous = accepted
    base, cash, used = _activity(
        db, ledger, day, previous["after_fill"] if previous else _sequence(db, ledger), rollover=True
    )
    if previous:
        expected = D(previous["base"]) + base, D(previous["cash"]) + cash
        if totals != expected:
            if used or day == previous["day"]:
                raise TradingError(
                    f"{ledger.venue} balances differ from recorded fills. Check trades and retry after balances update."
                )
            closed_ids = _manual_closures(db, ledger, previous["day"], day)
            raise BalanceMismatch(ledger.venue, expected, totals, closed_ids)
    return used


@accounting_precision
def confirm_balances(profile, market, fresh_market, *, venue="MEXC", external_ids=()):
    """Record verified totals and the manually closed or settled tickets matched to fills."""
    ledger = Ledger(venue)
    day = exchange_day(market.server_ms)
    totals = _totals(market, ledger)
    if (
        exchange_day(fresh_market.server_ms) != day
        or fresh_market.server_ms <= market.server_ms
        or _totals(fresh_market, ledger) != totals
    ):
        raise TradingError(f"{ledger.venue} balances or day changed. Preview again.")
    with _journal(profile) as db:
        if db is None:
            raise TradingError("Missing real order journal.")
        db.execute("BEGIN IMMEDIATE")
        row = _last(db, ledger)
        if _unresolved(db) or not row or day <= row["day"]:
            raise TradingError(f"Resolve pending orders and check the current {ledger.venue} day.")
        _check_day(db, ledger, day)
        try:
            _rollover(db, ledger, day, totals)
        except BalanceMismatch as mismatch:
            if external_ids and external_ids != mismatch.closed_ids:
                raise TradingError("Manually closed or settled tickets changed. Preview again.")
            db.execute(f"""CREATE TABLE IF NOT EXISTS {ledger.balances} (
                day INTEGER PRIMARY KEY, base TEXT NOT NULL, cash TEXT NOT NULL,
                after_fill INTEGER NOT NULL, external_ids TEXT
            )""")
            if not _has_column(db, ledger.balances, "external_ids"):
                db.execute(f"ALTER TABLE {ledger.balances} ADD COLUMN external_ids TEXT")
            db.execute(
                f"INSERT INTO {ledger.balances}(day,base,cash,after_fill,external_ids) VALUES(?,?,?,?,?)",
                (
                    day,
                    str(totals[0]),
                    str(totals[1]),
                    _sequence(db, ledger),
                    ",".join(external_ids) or None,
                ),
            )
        else:
            raise TradingError("Balances already match. Preview again.")


_STOP = "Daily loss stop. Check {venue} orders and wait until the next UTC day."
# A setup check or a preview met the stop. It saves nothing, so the day stays open.
_AT_STOP = (
    "Daily loss stop: at a bid of {bid:f} USDT the account is worth no more than today's loss "
    "stop allows, so no order can be placed now. Check again if the price recovers. Only a "
    "running session blocks trading until midnight UTC."
)
# The same at a bid that a session saved before its orders were settled. Only a session
# clears that bid, and none can start, so these checks refuse until the next UTC day.
_AT_SAVED_BID = (
    "Daily loss stop: a session saved a bid of {bid:f} USDT before its orders were settled. "
    "At that bid the account is worth no more than today's loss stop allows, so no order can "
    "be placed until the next UTC day."
)
# A preview met only the tighter stop entered for it. The stop saved today is not met.
_AT_OWN_STOP = (
    "Daily loss stop: at a bid of {bid:f} USDT the account is worth no more than the loss stop "
    "entered for this preview allows. It is tighter than the one saved today. No order can "
    "be placed with it now."
)


class WorkingOrderRisk(TradingError):
    """A possible fill would reach the stop, but the observed holdings have not."""


@dataclass(frozen=True)
class Exposure:
    day: int
    limits: Limits
    opening: D
    firo: D
    usdt: D
    used: D
    orders: tuple
    fee: D
    venue: str = "MEXC"

    def equity(self, bid):
        return self.usdt + self.firo * bid

    def _check_loss(self, equity, profile):
        ledger = Ledger(self.venue)
        if equity <= self.opening - self.limits.loss_usdt:
            if profile is not None:
                with _journal(profile) as db:
                    if db is None:
                        raise TradingError("Missing real order journal.")
                    db.execute(f"UPDATE {ledger.days} SET stopped=1 WHERE day=?", (self.day,))
            raise TradingError(_STOP.format(venue=ledger.venue))

    def defer_mark(self, profile, bid, totals=None):
        """Preserve the observed bid until a racing fill can be reconciled."""
        # A later fill during cancellation can improve equity. Latch a loss
        # already visible in the account before checking the final position.
        firo, usdt = totals if totals and None not in totals else (self.firo, self.usdt)
        ledger = Ledger(self.venue)
        self._check_loss(usdt + firo * bid, profile)
        with _journal(profile) as db:
            if db is None:
                raise TradingError("Missing real order journal.")
            db.execute("BEGIN IMMEDIATE")
            row = _last(db, ledger)
            if not row or row["day"] != self.day or row["stopped"]:
                raise TradingError(f"Cannot verify active {ledger.venue} daily limits.")
            columns = row.keys()
            if "pending_bid" not in columns:
                db.execute(f"ALTER TABLE {ledger.days} ADD COLUMN pending_bid TEXT")
            db.execute(f"UPDATE {ledger.days} SET pending_bid=? WHERE day=?", (str(bid), self.day))

    @accounting_precision
    def after_partial(self, profile, ticket, filled):
        """Mark the confirmed position, reserving only the remainder of this order."""
        remaining = tuple(
            replace(ticket, qty=(ticket.qty - filled).normalize())
            if t.client_id == ticket.client_id
            else t
            for t in self.orders
            if t.client_id != ticket.client_id or filled < ticket.qty
        )
        return self.after_fills(profile, remaining)

    def after_fills(self, profile, remaining=()):
        """Rebuild holdings from settled history and reserve only orders still working."""
        ledger = Ledger(self.venue)
        with _journal(profile) as db:
            row = _last(db, ledger)
            if not row or row["day"] != self.day or row["stopped"]:
                raise TradingError(f"Cannot verify active {ledger.venue} daily limits.")
            base, cash, used = _activity(db, ledger, self.day, row["after_fill"])
        return replace(
            self,
            firo=D(row["base"]) + base,
            usdt=D(row["cash"]) + cash,
            used=used,
            orders=remaining,
        )

    def check(self, bid, *, profile=None):
        # Either side can fill alone. Budget the least favorable outcome of each
        # independently, without funding a bid from the proceeds of the ask.
        worst = equity = self.equity(bid)
        levels = []
        for t in self.orders:
            levels.append((t.side, t.price, t.qty))
            worst -= order_loss(t.side == "buy", t.price, t.qty, bid, self.fee)
        self._check_loss(equity, profile)
        if worst <= self.opening - self.limits.loss_usdt:
            raise WorkingOrderRisk("Working orders could reach the daily loss stop.")
        inventory, daily = self.limits.capacity(levels, held=self.firo, used=self.used, fee=self.fee)
        if not inventory:
            raise TradingError("FIRO inventory including possible fills exceeds the confirmed range.")
        if not daily:
            raise TradingError(f"Daily {self.venue} limit value would be exceeded.")

    def summary(self, bid):
        return (
            f"FIRO {self.limits.min_firo:f} to {self.limits.max_firo:f}   /   "
            f"UTC day {self.used:f} of {self.limits.daily_usdt:f} USDT at limits\n"
            f"Equity change {self.equity(bid) - self.opening:+f} USDT at bid   /   "
            f"Loss stop {self.limits.loss_usdt:f} USDT"
        )


def _saved_day(db, ledger, row, bid, *, consume_pending=False, latch=True):
    """Value settled holdings before accepting any new policy or order.

    Only a session saves the stop. A setup check or a preview refuses at it with
    latch=False and writes nothing. Neither can consume a deferred mark, reset the
    opening balance or change the operator's limits.
    """
    if row["stopped"] == 2:
        raise TradingError(
            f"Manual closure or settlement. Verify {ledger.venue} activity before the next UTC day."
        )
    if row["stopped"] != 0:
        raise TradingError(_STOP.format(venue=ledger.venue))
    day = row["day"]
    prior = _limits(row)
    opening = D(row["opening"])
    base, cash, used = _activity(db, ledger, day, row["after_fill"])
    firo, usdt = D(row["base"]) + base, D(row["cash"]) + cash
    # Check a missed mark after settlement, even across a restart.
    columns = row.keys()
    prior_bid = None
    if "pending_bid" in columns and row["pending_bid"] is not None:
        if _unresolved(db):
            raise TradingError(f"Resolve pending {ledger.venue} orders before checking the loss stop.")
        prior_bid = D(row["pending_bid"])
        if not amount(prior_bid):
            raise TradingError(f"Invalid saved {ledger.venue} bid. Check the real order journal.")
        bid = min(bid, prior_bid)
        if consume_pending:
            db.execute(f"UPDATE {ledger.days} SET pending_bid=NULL WHERE day=?", (day,))
    # Missing or lagging account totals must not hide a loss on settled holdings.
    if usdt + firo * bid <= opening - prior.loss_usdt:
        if not latch:
            # The saved bid stays for the day, so it is named whenever the stop is met there too.
            if prior_bid is not None and usdt + firo * prior_bid <= opening - prior.loss_usdt:
                raise TradingError(_AT_SAVED_BID.format(bid=prior_bid))
            raise TradingError(_AT_STOP.format(bid=bid))
        db.execute(f"UPDATE {ledger.days} SET stopped=1 WHERE day=?", (day,))
        # Persist the stop before raising. No proposed limit has been written.
        db.commit()
        raise TradingError(_STOP.format(venue=ledger.venue))
    return prior, opening, firo, usdt, used


@accounting_precision
def check_saved_stop(profile, market, *, venue, latch=True):
    """Apply an authenticated check to an existing UTC day only. A setup check never latches."""
    ledger = Ledger(venue)
    day = exchange_day(market.server_ms)
    with _journal(profile) as db:
        if db is None:
            return
        db.execute("BEGIN IMMEDIATE")
        _check_day(db, ledger, day)
        row = _last(db, ledger)
        if row and row["day"] == day:
            _saved_day(db, ledger, row, market.bid, latch=latch)


@accounting_precision
def assess(profile, limits, market, orders, rate, *, commit=False, venue="MEXC", latch=True):
    """Only confirmed sessions may set a daily baseline, change limits or latch the stop."""
    if any(ticket.venue != venue for ticket in orders):
        raise TradingError("Unexpected venue for the daily limits.")
    if not isinstance(limits, Limits):
        raise TradingError(f"Set daily and inventory limits for {venue}.")
    ledger = Ledger(venue)
    day = exchange_day(market.server_ms)
    with _journal(profile, create=commit) as db:
        if commit:
            db.execute("BEGIN IMMEDIATE")
            _ensure_days(db, ledger)
        row = _last(db, ledger)
        _check_day(db, ledger, day)
        new_day = not row or day != row["day"]
        if new_day:
            firo, usdt = _totals(market, ledger)
            used = _rollover(db, ledger, day, (firo, usdt))
            after = _sequence(db, ledger)
            opening = usdt + firo * market.bid
        else:
            prior, opening, firo, usdt, used = _saved_day(
                db, ledger, row, market.bid, consume_pending=latch, latch=latch
            )
            after = row["after_fill"]
            if _totals(market, ledger) != (firo, usdt):
                raise TradingError(
                    f"{ledger.venue} balances differ from recorded fills. Review trades and transfers."
                )
            if not limits.tighter_than(prior):
                raise TradingError(f"{ledger.venue} limits can only be tightened until midnight UTC.")
        exposure = Exposure(day, limits, opening, firo, usdt, used, orders, rate, venue)
        if not latch and exposure.equity(market.bid) <= opening - limits.loss_usdt:
            # A preview meets its own tighter stop. The check below would tell it to wait a day.
            raise TradingError(_AT_OWN_STOP.format(bid=market.bid))
        # Never lock in a proposed policy which the order cannot satisfy.
        exposure.check(market.bid)
        if commit:
            db.execute(
                f"""INSERT INTO {ledger.days}(day,floor,cap,daily,loss,opening,base,cash,after_fill)
                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET
                   floor=excluded.floor, cap=excluded.cap, daily=excluded.daily, loss=excluded.loss""",
                (
                    day,
                    str(limits.min_firo),
                    str(limits.max_firo),
                    str(limits.daily_usdt),
                    str(limits.loss_usdt),
                    str(opening),
                    str(firo),
                    str(usdt),
                    after,
                ),
            )
    return exposure
