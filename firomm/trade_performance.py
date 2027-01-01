"""Display-only accounting for one FIRO/USDT session, using verified executions."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal as D

from .execution import Fill, OrderRecord, amount
from .risk import ZERO, accounting_precision


@dataclass(frozen=True)
class Performance:
    bought: D
    sold: D
    buy_vwap: D | None
    sell_vwap: D | None
    volume: D  # USDT traded across both sides
    makers: int
    takers: int
    fees: tuple[tuple[str, D], ...]
    firo_change: D
    usdt_change: D
    matched: D  # FIRO traded on both sides
    gross: D | None
    net: D | None
    equity_change: D | None
    vs_hold: D | None


@accounting_precision
def performance(records: Iterable[OrderRecord], *, start=None, bid=None) -> Performance | None:
    """Require a complete session receipt. Manual, hand-settled and legacy closures can lack trades."""
    session = SessionPerformance()
    venue = None
    for record in records:
        order = record.order
        if (
            not order.terminal
            or order.filled != sum((f.qty for f in record.fills), ZERO)
            or order.gross != sum((f.quote for f in record.fills), ZERO)
            or (venue is not None and venue != order.venue)
        ):
            return None
        venue = order.venue
        session.add((order.side, fill) for fill in record.fills)
    return session.snapshot(start=start, bid=bid)


@dataclass
class _Side:
    qty: D = ZERO
    quote: D = ZERO
    fee_usdt: D = ZERO


def _covered(total, free, change):
    return isinstance(total, D) and total.is_finite() and total >= free and total + change >= 0


def fees_priced(fees):
    return all(asset in ("FIRO", "USDT") for asset, _ in fees)


@accounting_precision
def holding_delta(firo_change, usdt_change, fees, bid):
    """The opening portfolio cancels out when both portfolios use the same bid."""
    if not amount(bid) or not fees_priced(fees):
        return None
    return usdt_change + firo_change * bid


class SessionPerformance:
    """Aggregate newly settled orders without replaying the session on every price update."""

    def __init__(self):
        self._sides = {"buy": _Side(), "sell": _Side()}
        self._fees = defaultdict(D)
        self._makers = self._takers = 0
        self._complete = True

    @accounting_precision
    def add(self, pairs: Iterable[tuple[str, Fill]]):
        """Append each verified fill once, after its order has settled."""
        for side, fill in pairs:
            totals = self._sides[side]
            totals.qty += fill.qty
            totals.quote += fill.quote
            self._makers += fill.maker
            self._takers += not fill.maker
            if fill.fee:
                asset = fill.fee_asset
                if not asset or asset in ("UNKNOWN", "NONE"):
                    self._complete = False
                    return
                self._fees[asset] += fill.fee
                if asset == "FIRO":
                    totals.fee_usdt += fill.fee * fill.price
                elif asset == "USDT":
                    totals.fee_usdt += fill.fee

    @accounting_precision
    def snapshot(self, *, start=None, bid=None) -> Performance | None:
        """Match the smaller gross quantity at each side's VWAP, regardless of trade order.

        Allocate each side's fees in proportion to the quantity matched, valuing FIRO
        fees at their execution prices. Balance changes instead deduct each fee once
        in its actual currency. Marks value those balances at the last bid.
        """
        if not self._complete:
            return None
        buy, sell = self._sides["buy"], self._sides["sell"]
        firo = buy.qty - sell.qty - self._fees.get("FIRO", ZERO)
        usdt = sell.quote - buy.quote - self._fees.get("USDT", ZERO)
        fees = tuple(sorted(self._fees.items()))
        matched = min(buy.qty, sell.qty)
        gross = net = None
        if matched:
            # Cancel the matched quantity in matched × (sell VWAP - buy VWAP)
            # before dividing so repeating averages cannot create a phantom gain.
            divisor = max(buy.qty, sell.qty)
            gross = (sell.quote * buy.qty - buy.quote * sell.qty) / divisor
            if fees_priced(fees):
                proceeds = sell.quote - sell.fee_usdt
                cost = buy.quote + buy.fee_usdt
                net = (proceeds * buy.qty - cost * sell.qty) / divisor

        equity_change = vs_hold = None
        if (
            start is not None
            and _covered(start.total_firo, start.firo, firo)
            and _covered(start.total_usdt, start.usdt, usdt)
        ):
            vs_hold = holding_delta(firo, usdt, fees, bid)
            if vs_hold is not None:
                equity_change = vs_hold + start.total_firo * (bid - start.bid)

        return Performance(
            bought=buy.qty,
            sold=sell.qty,
            buy_vwap=buy.quote / buy.qty if buy.qty else None,
            sell_vwap=sell.quote / sell.qty if sell.qty else None,
            volume=buy.quote + sell.quote,
            makers=self._makers,
            takers=self._takers,
            fees=fees,
            firo_change=firo,
            usdt_change=usdt,
            matched=matched,
            gross=gross,
            net=net,
            equity_change=equity_change,
            vs_hold=vs_hold,
        )
