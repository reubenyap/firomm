"""Persistent FIRO/USDT exposure and equity checks for one dedicated MEXC profile."""

from dataclasses import dataclass, replace
from decimal import Decimal as D

from .execution import DAY_MS, TradingError, _ensure_days, _has_table, _journal, amount, exchange_day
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


def _last(db):
    if _has_table(db, "mexc_days"):
        return db.execute("SELECT * FROM mexc_days ORDER BY day DESC LIMIT 1").fetchone()
    return None


def _limits(row):
    return Limits(*(D(row[k]) for k in ("floor", "cap", "daily", "loss")))


def saved(profile):
    with _journal(profile) as db:
        if not _has_table(db, "mexc_days"):
            return None
        # A manual closure may have stopped a day before any limits were set.
        row = db.execute(
            "SELECT * FROM mexc_days WHERE floor IS NOT NULL ORDER BY day DESC LIMIT 1"
        ).fetchone()
        return _limits(row) if row else None


def _activity(db, day, after):
    """Count turnover on both sides. Opening balances include previously imported fills."""
    base = cash = used = ZERO
    if _has_table(db, "mexc_fills"):
        for row in db.execute(
            """SELECT f.*, o.side, o.price AS limit_price
               FROM mexc_fills f JOIN orders o USING(client_id)
               WHERE f.time_ms >= ? OR f.seq > ?""",
            (day * DAY_MS, after),
        ):
            if row["time_ms"] // DAY_MS > day:
                raise TradingError("MEXC time precedes a recorded fill. Check the exchange.")
            qty, fee = D(row["qty"]), D(row["fee"])
            # A late correction since the baseline must also consume budget
            # even if the exchange dates the fill before the UTC boundary.
            used += qty * D(row["limit_price"])
            if fee and row["fee_asset"] not in ("FIRO", "USDT"):
                raise TradingError("Fee in another asset. Review MEXC fees before the next UTC day.")
            if row["seq"] > after:
                sign = 1 if row["side"] == "buy" else -1
                base += sign * qty - (fee if row["fee_asset"] == "FIRO" else ZERO)
                cash -= sign * D(row["quote"]) + (fee if row["fee_asset"] == "USDT" else ZERO)
    return base, cash, used


_STOP = "Daily loss stop. Check MEXC orders and wait until the next UTC day."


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

    def equity(self, bid):
        return self.usdt + self.firo * bid

    def after_partial(self, profile, ticket, filled):
        """Mark the confirmed position, reserving only the remainder of this order."""
        with _journal(profile) as db:
            row = _last(db)
            if not row or row["day"] != self.day or row["stopped"]:
                raise TradingError("Cannot verify active MEXC daily limits.")
            base, cash, used = _activity(db, self.day, row["after_fill"])
        return replace(
            self,
            firo=D(row["base"]) + base,
            usdt=D(row["cash"]) + cash,
            used=used,
            orders=tuple(
                replace(ticket, qty=ticket.qty - filled) if t.client_id == ticket.client_id else t
                for t in self.orders
            ),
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
        if equity <= self.opening - self.limits.loss_usdt:
            if profile is not None:
                with _journal(profile) as db:
                    db.execute("UPDATE mexc_days SET stopped=1 WHERE day=?", (self.day,))
            raise TradingError(_STOP)
        if worst <= self.opening - self.limits.loss_usdt:
            raise TradingError("Working orders could reach the daily loss stop.")
        if low < self.limits.min_firo or high > self.limits.max_firo:
            raise TradingError("FIRO inventory including possible fills exceeds the confirmed range.")
        if value > self.limits.daily_usdt:
            raise TradingError("Daily MEXC limit value would be exceeded.")

    def summary(self, bid):
        return (
            f"FIRO {self.limits.min_firo:f} to {self.limits.max_firo:f}   /   "
            f"UTC day {self.used:f} of {self.limits.daily_usdt:f} USDT at limits\n"
            f"Equity change {self.equity(bid) - self.opening:+f} USDT at bid   /   "
            f"Loss stop {self.limits.loss_usdt:f} USDT"
        )


@accounting_precision
def assess(profile, limits, market, orders, rate, *, commit=False):
    """Only confirmed sessions may set a daily baseline or change limits."""
    if not isinstance(limits, Limits):
        raise TradingError("Set daily and inventory limits for MEXC.")
    day = exchange_day(market.server_ms)
    firo, usdt = market.total_firo, market.total_usdt
    if not all(
        isinstance(total, D) and total.is_finite() and total >= free
        for total, free in ((firo, market.firo), (usdt, market.usdt))
    ):
        raise TradingError("Need total MEXC FIRO and USDT balances including locked funds.")
    with _journal(profile, create=commit) as db:
        if commit:
            db.execute("BEGIN IMMEDIATE")
            _ensure_days(db)
        row = _last(db)
        if row and day < row["day"]:
            raise TradingError("MEXC clock went backwards. Verify server time.")
        new_day = not row or day != row["day"]
        if new_day:
            after = 0
            if _has_table(db, "mexc_fills"):
                after = db.execute("SELECT COALESCE(MAX(seq),0) FROM mexc_fills").fetchone()[0]
            opening = usdt + firo * market.bid
        else:
            if row["stopped"] == 2:
                raise TradingError("Manual closure. Verify MEXC activity before the next UTC day.")
            if row["stopped"] != 0:
                raise TradingError(_STOP)
            prior = _limits(row)
            after = row["after_fill"]
            opening = D(row["opening"])
        base, cash, used = _activity(db, day, after)
        if not new_day and (D(row["base"]) + base != firo or D(row["cash"]) + cash != usdt):
            raise TradingError("MEXC balances differ from recorded fills. Review trades and transfers.")
        # A rejected edit must not hide a breach of the already confirmed stop.
        breached = not new_day and usdt + firo * market.bid <= opening - prior.loss_usdt
        if breached:
            limits = prior
        elif not new_day and not limits.tighter_than(prior):
            raise TradingError("MEXC limits can only be tightened until midnight UTC.")
        exposure = Exposure(day, limits, opening, firo, usdt, used, orders, rate)
        if commit and not breached:
            db.execute(
                """INSERT INTO mexc_days(day,floor,cap,daily,loss,opening,base,cash,after_fill)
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
    # A preview cannot set a new policy. An observed breach of the existing
    # stop still latches, even if the bid recovers before the next preview.
    exposure.check(market.bid, profile=profile if commit or breached else None)
    return exposure
