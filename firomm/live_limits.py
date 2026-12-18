"""Persistent FIRO/USDT exposure and equity checks for each exchange in a dedicated profile."""

from dataclasses import dataclass, replace
from decimal import Decimal as D

from .execution import (
    DAY_MS,
    Ledger,
    TradingError,
    _check_day,
    _ensure_days,
    _has_table,
    _journal,
    _unresolved,
    amount,
    exchange_day,
)
from .risk import ZERO, accounting_precision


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


def _last(db, ledger):
    if _has_table(db, ledger.days):
        return db.execute(f"SELECT * FROM {ledger.days} ORDER BY day DESC LIMIT 1").fetchone()
    return None


def _limits(row):
    return Limits(*(D(row[k]) for k in ("floor", "cap", "daily", "loss")))


def saved(profile, venue="MEXC"):
    ledger = Ledger(venue)
    with _journal(profile) as db:
        if not _has_table(db, ledger.days):
            return None
        # A manual closure may have stopped a day before any limits were set.
        row = db.execute(
            f"SELECT * FROM {ledger.days} WHERE floor IS NOT NULL ORDER BY day DESC LIMIT 1"
        ).fetchone()
        return _limits(row) if row else None


def legacy_nonkyc_fills(profile):
    """Earlier releases saved closed quantities without execution timestamps."""
    ledger = Ledger("NonKYC")
    with _journal(profile) as db:
        if db is None or _last(db, ledger):
            return False
        query = "SELECT filled FROM orders WHERE venue='NonKYC' AND terminal=1"
        if _has_table(db, ledger.fills):
            query += " AND NOT EXISTS (SELECT 1 FROM nonkyc_fills f WHERE f.client_id=orders.client_id)"
        return any(D(row["filled"]) > 0 for row in db.execute(query))


def _activity(db, ledger, day, after, *, rollover=False):
    """Count turnover on both sides. Opening balances include previously imported fills."""
    base = cash = used = ZERO
    if _has_table(db, ledger.fills):
        for row in db.execute(
            f"""SELECT f.*, o.side, o.price AS limit_price
               FROM {ledger.fills} f JOIN orders o USING(client_id)
               WHERE f.time_ms >= ? OR f.seq > ?""",
            (day * DAY_MS, after),
        ):
            if row["time_ms"] // DAY_MS > day:
                raise TradingError(f"{ledger.venue} time precedes a recorded fill. Check the exchange.")
            qty, fee = D(row["qty"]), D(row["fee"])
            # A late correction since the baseline must also consume budget
            # even if the exchange dates the fill before the UTC boundary.
            if not rollover or row["time_ms"] >= day * DAY_MS:
                used += qty * D(row["limit_price"])
                if fee and row["fee_asset"] not in ("FIRO", "USDT"):
                    raise TradingError(
                        f"Fee in another asset. Review {ledger.venue} fees before the next UTC day."
                    )
            if row["seq"] > after:
                sign = 1 if row["side"] == "buy" else -1
                base += sign * qty - (fee if row["fee_asset"] == "FIRO" else ZERO)
                cash -= sign * D(row["quote"]) + (fee if row["fee_asset"] == "USDT" else ZERO)
    return base, cash, used


class BalanceMismatch(TradingError):
    """Explain a discrepancy before the first session on a later UTC day."""

    def __init__(self, venue, expected, totals, closed_ids):
        self.closed_ids = closed_ids
        reason = "Only confirm if you independently verified the difference as a transfer."
        if closed_ids:
            reason = (
                f"Check manually closed tickets {', '.join(closed_ids)} at {venue}. "
                f"Use FILLS {venue} only if you verified their executions and fees explain the change. "
                f"Use BALANCES {venue} only for a verified transfer."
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


def _has_column(db, table, name):
    return any(row["name"] == name for row in db.execute(f"PRAGMA table_info({table})"))


def _manual_closures(db, ledger, since, day):
    # Earlier journals cannot link a manual closure to the exchange's UTC day.
    if not _has_column(db, "orders", "closed_day") or not _has_table(db, ledger.days):
        return ()
    return tuple(
        row["client_id"]
        for row in db.execute(
            f"""SELECT o.client_id FROM orders o JOIN {ledger.days} d ON d.day=o.closed_day
                WHERE o.venue=? AND o.terminal=1 AND o.status='Operator verified closed'
                AND d.stopped=2 AND o.closed_day>=? AND o.closed_day<? ORDER BY o.rowid""",
            (ledger.venue, since, day),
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
    """Record verified totals and any manually closed tickets the operator matched to fills."""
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
                raise TradingError("Manually closed tickets changed. Preview again.")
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

    def after_partial(self, profile, ticket, filled):
        """Mark the confirmed position, reserving only the remainder of this order."""
        remaining = tuple(
            replace(ticket, qty=ticket.qty - filled) if t.client_id == ticket.client_id else t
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
        low = high = self.firo
        value = self.used
        for t in self.orders:
            notional = t.price * t.qty
            value += notional
            if t.side == "buy":
                high += t.qty
                gain = (bid - t.price) * t.qty
            else:
                low -= t.qty * (1 + self.fee)
                gain = (t.price - bid) * t.qty
            worst += min(ZERO, gain - max(bid, t.price) * t.qty * self.fee)
        self._check_loss(equity, profile)
        if worst <= self.opening - self.limits.loss_usdt:
            raise WorkingOrderRisk("Working orders could reach the daily loss stop.")
        if low < self.limits.min_firo or high > self.limits.max_firo:
            raise TradingError("FIRO inventory including possible fills exceeds the confirmed range.")
        if value > self.limits.daily_usdt:
            raise TradingError(f"Daily {self.venue} limit value would be exceeded.")

    def summary(self, bid):
        return (
            f"FIRO {self.limits.min_firo:f} to {self.limits.max_firo:f}   /   "
            f"UTC day {self.used:f} of {self.limits.daily_usdt:f} USDT at limits\n"
            f"Equity change {self.equity(bid) - self.opening:+f} USDT at bid   /   "
            f"Loss stop {self.limits.loss_usdt:f} USDT"
        )


@accounting_precision
def assess(profile, limits, market, orders, rate, *, commit=False, venue="MEXC"):
    """Only confirmed sessions may set a daily baseline or change limits."""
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
        bid = market.bid
        if new_day:
            firo, usdt = _totals(market, ledger)
            used = _rollover(db, ledger, day, (firo, usdt))
            after = _sequence(db, ledger)
            opening = usdt + firo * market.bid
        else:
            if row["stopped"] == 2:
                raise TradingError(
                    f"Manual closure. Verify {ledger.venue} activity before the next UTC day."
                )
            if row["stopped"] != 0:
                raise TradingError(_STOP.format(venue=ledger.venue))
            prior = _limits(row)
            after = row["after_fill"]
            opening = D(row["opening"])
            base, cash, used = _activity(db, ledger, day, after)
            firo, usdt = D(row["base"]) + base, D(row["cash"]) + cash
            # Cancellation or settlement may have been interrupted. Before any
            # new orders, value the reconciled holdings at the missed mark too.
            columns = row.keys()
            if "pending_bid" in columns and row["pending_bid"] is not None:
                if _unresolved(db):
                    raise TradingError(
                        f"Resolve pending {ledger.venue} orders before checking the loss stop."
                    )
                prior_bid = D(row["pending_bid"])
                if not amount(prior_bid):
                    raise TradingError(
                        f"Invalid saved {ledger.venue} bid. Check the real order journal."
                    )
                bid = min(bid, prior_bid)
                db.execute(f"UPDATE {ledger.days} SET pending_bid=NULL WHERE day=?", (day,))
        # A missing or lagging balance cannot hide a loss on settled holdings.
        # Still require both account totals before authorizing any order.
        breached = not new_day and usdt + firo * bid <= opening - prior.loss_usdt
        if breached:
            limits = prior
        elif not new_day and _totals(market, ledger) != (firo, usdt):
            raise TradingError(
                f"{ledger.venue} balances differ from recorded fills. Review trades and transfers."
            )
        elif not new_day and not limits.tighter_than(prior):
            raise TradingError(f"{ledger.venue} limits can only be tightened until midnight UTC.")
        exposure = Exposure(day, limits, opening, firo, usdt, used, orders, rate, venue)
        if breached:
            # Persist the observed stop before raising, even during a preview.
            db.execute(f"UPDATE {ledger.days} SET stopped=1 WHERE day=?", (day,))
        else:
            # Never lock in a proposed policy which the order cannot satisfy.
            exposure.check(market.bid)
        if commit and not breached:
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
    if breached:
        raise TradingError(_STOP.format(venue=ledger.venue))
    return exposure
