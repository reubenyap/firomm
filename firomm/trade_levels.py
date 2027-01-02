"""Risk levels for Provide liquidity: ratios only, never an amount.

Pure data and text. trading.suggest() turns a level and one account check into a Plan, and
explain() restates that plan in sentences, so they cannot promise what the engine does not keep.
"""

from dataclasses import dataclass
from decimal import Decimal as D

from .risk import BP, ZERO, accounting_precision


@dataclass(frozen=True)
class Level:
    # Distance of each order from the market price, in basis points.
    width_bp: D
    # Daily order value: round trips of one pair on top of the resting pair.
    round_trips: int
    # Daily loss stop: a fall of the FIRO price with the most FIRO the day allows.
    day_fall_pct: D
    # Amount on each side when none is entered: a share of the smaller free balance.
    share_pct: D
    minutes: int


LEVELS = {
    "Cautious": Level(D(150), 2, D(4), D(5), 60),
    "Balanced": Level(D(100), 4, D(6), D(10), 240),
    "Active": Level(D(60), 8, D(8), D(20), 720),
}
# A session prices its orders around whatever midpoint the book shows, and on a thin book a
# small order moves that. The range therefore ends this far beyond the order distance: no
# sale is priced more than this below, and no purchase more than this above, the price the
# session was planned at. A wider range needs a second price source or a pause in the engine.
SLACK_PCT = D("0.2")
# The most one order may be worth in Simple at the prices of its check, per exchange, in
# this version.
MAX_SIDE_USDT = {"NonKYC": D(50), "MEXC": D(300)}


def money(value):
    """Rounded to cents for display only. Never used for an order or a limit."""
    return f"{D(value).quantize(D('0.01'))}"


def _percent(value, places=1):
    return f"{D(value).quantize(D(1).scaleb(-places)).normalize():f}"


def each_side(clip, bid, ask):
    """About what one order is worth in USDT, at the midpoint of the checked prices."""
    return money(clip * (bid + ask) / 2)


def describe(name):
    """What choosing a level means, before any balance is known."""
    level = LEVELS[name]
    distance = level.width_bp / 100
    return (
        f"{name} places one buy and one sell order about {distance:f}% from the market price. "
        f"It ends after {level.minutes // 60} h, at midnight UTC, or when the price has moved "
        f"about {distance + SLACK_PCT:f}% either way. For the day it allows one order more or "
        f"less FIRO than you hold and about {level.round_trips + 1} buy and sell pairs, and it stops "
        f"if FIRO falls about {level.day_fall_pct}%. Limits already saved today stay in force "
        "instead. Check balances shows the order size. Preview shows the limits in money and "
        "what you risk."
    )


@accounting_precision
def explain(plan, market, name, *, used=ZERO, saved=False):
    """A level's session in sentences for the review.

    Every figure restates a field of the plan or of its limits at the checked prices.
    `saved` says that today's limits come from an earlier session of this UTC day.
    """
    limits, held = plan.limits, market.total_firo
    mid = (market.bid + market.ask) / 2
    width, rate = plan.width / BP, plan.fee_pct / 100
    each = each_side(plan.clip, market.bid, market.ask)
    more, less = limits.max_firo - held, held - limits.min_firo
    # Both orders fit inside the range while the midpoint stays between these two prices.
    # Other people's best prices must fit it too, so a wide book ends the session sooner and
    # keeps the orders further out. The sentences give the bounds that hold on any book.
    low, high = plan.lower / (1 - width), plan.upper / (1 + width)
    moved = min(1 - low / mid, high / mid - 1) * 100
    # The highest purchase and the lowest sale the range allows, against the price now.
    buy = high * (1 - width)
    worse = max(1 - low * (1 + width) / mid, buy / mid - 1, ZERO) + rate
    # What one full order bought at that price has lost, its fee included, once the price
    # ends this far below it.
    trend = [money(plan.clip * buy * (fall + plan.fee_pct) / 100) for fall in (5, 10)]
    fall = limits.loss_usdt / (limits.max_firo * market.bid) * 100
    return [
        (
            f"{name}: one buy and one sell order of up to {plan.clip.normalize():f} FIRO each, "
            f"about {each} USDT, kept at least {_percent(plan.width / 100, 2)}% from the market price."
        ),
        (
            f"Today's limits: up to {more.normalize():f} FIRO more or {less.normalize():f} FIRO "
            f"less than you hold now, and orders worth about {money(limits.daily_usdt)} USDT at "
            "most, buys and sells together."
            + (f" {money(used)} USDT of that is already used." if used else "")
            + (
                " They were set with today's first order and can only be tightened until "
                f"midnight UTC. {name} sets no new limits today."
                if saved
                else " They are set with today's first order and can then only be tightened "
                "until midnight UTC."
            )
        ),
        (
            f"Loss stop: if this account is worth about {money(limits.loss_usdt)} USDT less than "
            "at today's first order, FiroMM cancels its orders and stays off until midnight UTC."
            # A stop saved earlier today counts from that first order, not from the price now.
            + (
                ""
                if saved
                else f" A fall of about {_percent(fall)}% in the FIRO price alone can do that."
            )
            + " It does not sell your FIRO."
        ),
        (
            f"It ends after {plan.minutes} min, at midnight UTC, when today's order value is used, "
            f"or at the latest when the price has moved about {_percent(moved)}% either way. It "
            "ends sooner if other people's orders are far from the price or disappear. It does "
            "not start again by itself."
        ),
        (
            f"If this computer sleeps or FiroMM crashes: up to two orders of about {each} USDT "
            f"each stay on {plan.venue} and can still fill until you cancel them there."
        ),
        (
            "Not prevented in this version: (1) An order fills and the price keeps going the same "
            f"way. After a buy, the FIRO bought is worth about {trend[0]} USDT less than you paid "
            f"if the price ends 5% below your buy price, or {trend[1]} USDT less at 10% below. A "
            "sale misses a rise in the same way. (2) The price jumps away and comes back. Each "
            f"fill can be up to {_percent(worse * 100, 2)}% worse than the price now, fee "
            f"included, about {money(limits.daily_usdt * worse)} USDT today at most."
        ),
    ]
