"""Mark portfolios on executable external bids. Cash flows alter both benchmarks."""

from dataclasses import dataclass, field
from decimal import Decimal as D

from .risk import Ledger, accounting_precision, check_book

DAY = 86_400_000


@dataclass
class Account:
    ledgers: dict[str, Ledger]
    holding: dict[str, list[D]]
    peak: D = D(0)
    opening: D = D(0)
    day: int = -1
    drawdown: D = D(0)
    equity: D = D(0)
    benchmark: D = D(0)
    benchmark_missing: D = D(0)
    missing: D = D(0)
    daily: D = D(0)
    latch: str = ""
    flows: D = D(0)
    stale: list[str] = field(default_factory=list)

    @classmethod
    def setup(cls, config, books, now):
        local = config.local()
        venues = books.keys() if config.cross else (config.venue,)
        account = cls({}, {})
        for venue in venues:
            cash = local.budget - local.inventory * books[venue].mid
            if cash < 0:
                raise ValueError(f"Negative starting cash on {venue} at {books[venue].mid}")
            ledger = Ledger(cash)
            if local.inventory:
                ledger.deposit("start", local.inventory, config.basis, now)
            account.ledgers[venue] = ledger
            account.holding[venue] = [cash, local.inventory]
        account.mark(books, config, now)
        return account

    @classmethod
    def restore(cls, data):
        return cls(**{**data, "ledgers": {v: Ledger.from_dict(l) for v, l in data["ledgers"].items()}})

    @accounting_precision
    def mark(self, books, config, now, remaining=None):
        equity = benchmark = missing = D(0)
        self.benchmark_missing = D(0)
        self.stale = []
        for v, l in self.ledgers.items():
            cash, qty = self.holding[v]
            try:
                check_book(books[v], now)
            except ValueError:
                self.stale.append(v)
                missing += l.firo
                continue
            # Only the real paper portfolio has consumed simulated liquidity.
            # The identical holding portfolio never submitted those orders.
            value, short = l.mark(books[v] if remaining is None else remaining[v], config.fee)
            held, short_held = l.mark(books[v], config.fee, qty)
            equity += l.cash + value
            benchmark += cash + held
            missing += short
            self.benchmark_missing += short_held
        self.missing = missing
        if missing or self.stale:
            return False
        if self.day != now // DAY:
            # A gap crossing UTC midnight must not erase a loss on the first
            # complete mark of the new day.
            self.opening = self.equity if self.day >= 0 else equity
            self.day = now // DAY
        self.equity, self.benchmark = equity, benchmark
        self.peak = max(self.peak, equity)
        self.daily = 1 - equity / self.opening if self.opening else D(0)
        self.drawdown = 1 - equity / self.peak if self.peak else D(0)
        if not self.latch and (self.daily >= config.daily_loss or self.drawdown >= config.drawdown):
            self.latch = (
                f"Daily loss {self.daily:.3%}, peak drawdown {self.drawdown:.3%}. Review required."
            )
        return True

    @accounting_precision
    def credit(self, venue, cash, qty, basis, lot_id, books, config, now):
        """An external paper deposit, valued at its incremental liquidation value."""
        if cash < 0 or qty < 0 or not self.mark(books, config, now):
            raise ValueError("Deposits require nonnegative amounts and a complete mark")
        l = self.ledgers[venue]
        book = books[venue]
        new, missing = l.mark(book, config.fee, l.firo + qty)
        if missing or l.mark(book, config.fee, self.holding[venue][1] + qty)[1]:
            raise ValueError("Deposit cannot be fully priced")
        flow = cash + new - l.mark(book, config.fee)[0]
        if qty:
            l.deposit(lot_id, qty, basis, now)
        l.cash += cash
        self.holding[venue][0] += cash
        self.holding[venue][1] += qty
        self.peak += flow
        self.opening += flow
        self.flows += flow
        self.mark(books, config, now)

    def review(self):
        if self.missing or self.stale:
            raise ValueError("Wait for a complete executable mark before review.")
        if self.latch:
            self.latch = ""
            self.peak = self.opening = self.equity
            self.drawdown = self.daily = D(0)
        for ledger in self.ledgers.values():
            ledger.consecutive_buys = 0
