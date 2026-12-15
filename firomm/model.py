"""Values shared by the UI, simulator and feed decoders. Timestamps are UTC ms."""

import json
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN
from decimal import Decimal as D
from pathlib import Path

VENUES = ("MEXC", "Biconomy", "NonKYC")
TEMPLATES = ("Observe", "Protected range", "Two-sided range", "Cross-venue lab")
EPOCH = 1796083200000
MAX_FEED_AGE = 2000


@dataclass(frozen=True)
class Book:
    venue: str
    bids: tuple[tuple[D, D], ...]
    asks: tuple[tuple[D, D], ...]
    at: int
    seq: int = 0
    healthy: bool = True
    reason: str = ""
    expires_at: int | None = None

    @property
    def valid_until(self) -> int:
        # A delayed update cannot acquire a second freshness window on receipt.
        local = self.at + MAX_FEED_AGE
        return local if self.expires_at is None else min(local, self.expires_at)

    @property
    def mid(self) -> D:
        return (self.bids[0][0] + self.asks[0][0]) / 2


@dataclass(frozen=True)
class Trade:
    venue: str
    side: str
    price: D
    qty: D
    at: int


@dataclass(frozen=True)
class LiveTrade(Trade):
    # Earliest possible execution and width of the exchange clock estimate.
    executed_at: int
    uncertainty_ms: int = 0


@dataclass(frozen=True)
class Rules:
    tick: D
    step: D
    min_qty: D
    min_value: D


@dataclass(frozen=True)
class Quote:
    venue: str
    side: str
    price: D
    qty: D
    kind: str = "maker"
    strategy: str = "range"


@dataclass(frozen=True)
class Config:
    template: str = "Observe"
    venue: str = "MEXC"
    replay: str = ""
    budget: D = D(1000)
    inventory: D = D("181.8181")
    basis: D | None = D("0.55")
    lower: D | None = D("0.495")
    upper: D | None = D("0.605")
    target: D = D("0.10")
    low: D = D("0.05")
    high: D = D("0.15")
    deadband: D = D("0.02")
    daily_loss: D = D("0.01")
    drawdown: D = D("0.03")
    order_value: D = D(5)
    widths: tuple[D, ...] = (D(100),)
    gain_bp: D = D(50)
    skew_bp: D = D(20)
    fee: D = D("0.002")
    buffer: D = D(0)
    adverse_bp: D = D(10)
    latency_bp: D = D(10)
    edge_bp: D = D(20)
    single: bool = False
    ordinary: bool = False
    max_qty: D | None = D("272.7272")
    buy_budget: D = D(50)
    route_budget: D = D(50)
    restoration: D = D("0.05")
    risk_reserve: D = D("0.02")
    route_kind: str = "ioc"
    exit_qty: D = D(0)
    exit_price: D = D(0)
    exit_loss: D = D(0)
    exit_confirmed: bool = False

    def derive(self, price: D = D(".55")) -> "Config":
        return replace(
            self,
            max_qty=(self.budget * self.high / price).quantize(D(".0001"), rounding=ROUND_DOWN),
            buy_budget=self.budget * (self.high - self.target),
        )

    @property
    def cross(self) -> bool:
        return self.template == "Cross-venue lab"

    def local(self) -> "Config":
        if not self.cross:
            return self
        return replace(
            self,
            budget=self.budget / 3,
            inventory=self.inventory / 3,
            max_qty=self.max_qty / 3,
            buy_budget=self.buy_budget / 3,
        )

    def validate(self, price: D) -> None:
        fields = (*vars(self).values(), *self.widths)
        if any(
            isinstance(n, D)
            and (not n.is_finite() or n < 0 or n > 10**12 or n.as_tuple().exponent < -24)
            for n in fields
        ):
            raise ValueError("Use finite non-negative values up to 1 trillion and 24 decimal places.")
        if (
            self.venue not in VENUES
            or self.template not in TEMPLATES
            or self.route_kind not in ("ioc", "fok")
        ):
            raise ValueError("Select a supported paper template, venue and order type.")
        if self.basis == 0:
            raise ValueError("Enter a positive basis or leave it unknown.")
        if not 0 < self.lower < price < self.upper:
            raise ValueError(f"Initial midpoint {price} must be inside the positive fixed bracket.")
        if (
            not 0
            <= self.low
            < self.target - self.deadband
            < self.target + self.deadband
            < self.high
            <= 1
        ):
            raise ValueError(
                "Keep both ends of the target deadband strictly inside the inventory limits."
            )
        if not (0 < self.daily_loss <= 1 and 0 < self.drawdown <= 1 and self.fee < 1):
            raise ValueError("Loss limits must be above 0 and at most 100%. Fees must be below 100%.")
        if (
            not self.budget
            or self.inventory * price > self.budget
            or self.max_qty is not None
            and self.inventory > self.max_qty
        ):
            raise ValueError(f"Starting inventory at {price} exceeds the budget or FIRO ceiling.")
        if (
            not self.widths
            or len(self.widths) > 10
            or not 0 < min(self.widths) <= max(self.widths) < 10000
        ):
            raise ValueError("Set one to ten half-widths, each greater than 0 and below 10,000 bp.")
        if not self.order_value or not self.route_budget or self.skew_bp >= 10000:
            raise ValueError("Supply positive order and route budgets and skew below 10,000 bp.")
        if self.exit_confirmed and (
            not min(self.exit_qty, self.exit_price, self.exit_loss) or self.template == "Observe"
        ):
            raise ValueError(
                "Bound the exit quantity, minimum sale price and loss. Observe cannot exit."
            )


def preset(name: str) -> Config:
    presets = json.loads(
        Path(__file__).with_name("presets.v1.json").read_text(encoding="utf8"),
        parse_float=D,
        parse_int=D,
    )
    values = presets[name]
    values["widths"] = tuple(values.get("widths", [D(100)]))
    return Config(template=name, **values).derive()


@dataclass(frozen=True)
class Command:
    action: str
    config: Config | None = None
    path: str = ""
    request_id: int = 0


@dataclass(frozen=True)
class Table:
    name: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class View:
    mode: str
    status: str
    first_run: bool
    config: Config
    metrics: tuple[tuple[str, str], ...]
    tables: tuple[Table, ...]
    message: str = ""
    preview: str = ""
    valid: bool = False
    now: int = 0
    preview_config: Config | None = None
    recording: bool = False
    request_id: int = 0
    at_end: bool = False
