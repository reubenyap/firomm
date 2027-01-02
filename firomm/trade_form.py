"""Local real-order form checks. Plan, Limits and the exchange checks remain authoritative."""

import re
from decimal import Decimal as D

from .execution import TradingError
from .live_limits import Limits
from .risk import BP, accounting_precision, down, up

FIELDS = {
    "total": "Total FIRO",
    "limit": "Limit price (USDT)",
    "minutes": "Duration (minutes, 1 to 1,440)",
    "fee_pct": "Maximum fee (%)",
    "clip": "Maximum FIRO per order",
    "participation": "Share of best level (%, up to 10)",
    "lower": "Range floor (USDT)",
    "upper": "Range ceiling (USDT)",
    "width": "Half-width (basis points)",
    "tolerance_bp": "Refresh tolerance (bp)",
    "max_age": "Maximum quote age (seconds)",
    "target_firo": "Target FIRO held",
    "skew_bp": "Maximum price skew (bp)",
}
LIMITS = {
    "min_firo": "Minimum FIRO held",
    "max_firo": "Maximum FIRO held",
    "daily_usdt": "Daily order value (USDT)",
    "loss_usdt": "Daily loss stop (USDT)",
}
# What a risk level asks for. It sizes a plan and is not one of its fields.
LEVEL = {"depth_usdt": "Keep on each side (USDT)"}
_OPTIONAL = ("tolerance_bp", "max_age", "target_firo", "skew_bp")
_BUDGET = {"cash": "Buy budget (USDT)", "inventory": "Sell inventory (FIRO)"}


class FieldError(TradingError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def field_names(mode: str) -> tuple[str, ...]:
    """Return the underlying strategy inputs, independent of the current form layout."""
    if mode == "Two-sided range":
        return (
            "total",
            "minutes",
            "fee_pct",
            "clip",
            "participation",
            "lower",
            "upper",
            "width",
            *_OPTIONAL,
        )
    manual = ("total", "limit", "minutes", "fee_pct")
    if mode in ("Limit buy", "Limit sell"):
        return manual
    if mode in ("Buyback", "Liquidation"):
        return (*manual, "clip", "participation")
    raise TradingError("Choose a supported spot strategy.")


def zero_total(raw: str) -> bool:
    return re.fullmatch(r"0{1,12}(?:\.0{1,12})?", raw.strip()) is not None


def parse_field(name: str, raw: str, mode: str) -> D | int | None:
    """Validate one edit without requiring the rest of the form to be complete."""
    text = raw.strip()
    if not text and name in _OPTIONAL:
        return None
    title = FIELDS.get(name) or LIMITS.get(name) or LEVEL.get(name) or _BUDGET[name]
    if name == "total" and mode == "Two-sided range":
        title = "Total FIRO per side"
    if not text:
        raise FieldError(name, f"{title} is required.")
    if name in ("minutes", "max_age"):
        if not re.fullmatch(r"[0-9]{1,4}", text):
            raise FieldError(name, f"Enter a whole number for {title}.")
        number = int(text)
        if name == "minutes" and not 1 <= number <= 1440:
            raise FieldError(name, "Enter a duration from 1 to 1,440 minutes.")
        if name == "max_age" and not 24 <= number <= 600:
            raise FieldError(name, "Set maximum quote age between 24 and 600 seconds.")
        return number
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", text):
        raise FieldError(name, f"{title} accepts up to 12 digits before and after the decimal point.")
    value = D(text)
    session = name == "total" and mode in ("Two-sided range", "Buyback", "Liquidation")
    if value == 0 and not session and name not in ("min_firo", "tolerance_bp", "skew_bp"):
        raise FieldError(name, f"{title} must be greater than zero.")
    if name == "fee_pct" and value > 1:
        raise FieldError(name, "Enter a maximum fee of at most 1%. Enter 0.2 for 0.2%.")
    if name == "participation" and value > 10:
        raise FieldError(name, "Use at most 10% of the best price level per order.")
    if name == "tolerance_bp" and value > 100:
        raise FieldError(name, "Set refresh tolerance between 0 and 100 bp.")
    if name == "width" and value >= BP:
        raise FieldError(name, "Set half-width below 10,000 bp (100%).")
    return value


@accounting_precision
def _order_cap_error(mode, total, clip, *, budget=False):
    total, clip = total.normalize(), clip.normalize()
    source = "budget estimate" if budget else "session cap"
    side = " per side" if mode == "Two-sided range" else ""
    return FieldError(
        "clip",
        f"Max per order is {clip:f} FIRO. Your {source} is {total:f} FIRO{side}. "
        "Max per order must fit the cap and meet the exchange minimum.",
    )


@accounting_precision
def sizing_issue(mode, values, rules=None, free=None, *, budget=False):
    """Check the entered sizes against known facts, even on a partially filled form."""
    pair = mode == "Two-sided range"
    key = "upper" if pair else "limit"
    price = values.get(key)
    total = values.get("total")
    clip = values.get("clip")
    size_field = "budget" if budget else "total"
    if rules:
        for name in ("lower", "upper") if pair else ("limit",):
            if values.get(name) and values[name] % rules.tick:
                return FieldError(name, f"Set {FIELDS[name]} in multiples of {rules.tick:f} USDT.")
        # A liquidation can sell above its floor. Only the quantity minimum
        # is conclusive until preview knows the actual ask.
        # The bid at the chosen spread can require more FIRO than the ceiling implies.
        quote = values.get("bid_quote") if pair else None
        order_price = min(quote, price) if quote and price else price
        check_value = order_price and mode != "Liquidation"
        for name, title, qty in (
            (size_field, "Budget size" if budget else "Total", total),
            ("clip", "Order cap", clip),
        ):
            if qty and qty % rules.step:
                return FieldError(name, f"{title} must be a multiple of {rules.step:f} FIRO.")
            if qty and (qty < rules.min_qty or check_value and qty * order_price < rules.min_value):
                value_floor = rules.min_value / order_price if check_value else 0
                minimum = up(max(rules.min_qty, value_floor), rules.step)
                at = f" at {order_price:f} USDT" if check_value else ""
                if quote and order_price == quote:
                    at += " (estimated bid at last balance check)"
                elif pair and check_value:
                    at += " (range ceiling). A lower bid may require more FIRO"
                return FieldError(
                    name, f"{title} is below the exchange minimum of {minimum.normalize():f} FIRO{at}."
                )
    if clip and total and clip > total:
        return _order_cap_error(mode, total, clip, budget=budget)
    if total == 0:
        total, size_field = clip, "clip"
        if pair or mode == "Buyback":
            price = values.get("bid_quote")
    if free is not None and total and values.get("fee_pct"):
        fee = 1 + values["fee_pct"] / 100
        cash, inventory = free
        buy_size = sell_size = total
        if rules and values.get("depth"):
            buy_size, sell_size = (
                min(total, down(qty * values["participation"] / 100, rules.step))
                for qty in values["depth"]
            )
        buy = mode in ("Limit buy", "Buyback") or (pair and values.get("reduced") != "buy")
        sell = mode in ("Limit sell", "Liquidation") or (pair and values.get("reduced") != "sell")
        if buy and price and buy_size * price * fee > cash:
            return FieldError(
                "cash" if budget else size_field,
                f"Only {cash:f} USDT free at last check. Reduce the buy size to cover fees.",
            )
        if sell and sell_size * fee > inventory:
            if mode == "Limit sell" and total <= inventory:
                return FieldError(
                    "inventory" if budget else size_field,
                    f"{inventory:f} FIRO free at last check. Consider keeping "
                    f"{(total * fee).normalize():f} FIRO free if fees are charged in FIRO.",
                )
            return FieldError(
                "inventory" if budget else size_field,
                f"Only {inventory:f} FIRO free at last check. Reduce the sell size to cover fees.",
            )
    return None


@accounting_precision
def budget_size(mode, fields, cash, inventory, rules=None, *, bid_quote=None):
    """Convert independent spending caps to the common FIRO total, rounding down once.

    Never rely on proceeds from the other side. Allow for a USDT buy fee and a
    FIRO sell fee, even if the exchange ultimately takes fees in another asset.
    """
    pair = mode == "Two-sided range"
    buy = pair or mode in ("Limit buy", "Buyback")
    sell = pair or mode in ("Limit sell", "Liquidation")
    if not (buy or sell):
        raise FieldError("budget", "Choose a supported spot strategy.")
    fee = 1 + parse_field("fee_pct", fields.get("fee_pct", ""), mode) / 100
    key = "upper" if pair else "limit"
    price = parse_field(key, fields.get(key, ""), mode)
    step = rules.step if rules else D("1e-12")
    units = []
    if buy:
        units.append(parse_field("cash", cash, mode) // (step * price * fee))
    if sell:
        units.append(parse_field("inventory", inventory, mode) // (step * fee))
    qty = min(units) * step
    if not qty:
        raise FieldError("budget", f"Budget cannot cover {step:f} FIRO including fees.")
    if qty >= 10**12:
        raise FieldError("budget", "Reduce the budget to fit the 12-digit FIRO quantity limit.")
    if rules:
        values = {key: price, "total": qty, "bid_quote": bid_quote}
        if pair and fields.get("lower"):
            values["lower"] = parse_field("lower", fields["lower"], mode)
        if issue := sizing_issue(mode, values, rules, budget=True):
            raise issue
    return qty, qty * price * fee if buy else None, qty * fee if sell else None


def strategy_values(mode: str, fields: dict[str, str]) -> dict:
    """Check the strategy step independently of the account limits."""
    values = {}
    for name in field_names(mode):
        value = parse_field(name, fields.get(name, ""), mode)
        if value is not None:
            values[name] = value
    if "clip" in values and values["total"] and values["clip"] > values["total"]:
        raise _order_cap_error(mode, values["total"], values["clip"])
    if mode == "Two-sided range":
        if values["upper"] <= values["lower"]:
            raise FieldError("upper", "Set the range ceiling above the range floor.")
        fee_bp = values["fee_pct"] * 100
        if values["width"] <= fee_bp:
            raise FieldError("width", f"Set half-width above the fee ceiling of {fee_bp:f} bp.")
        if values.get("skew_bp"):
            if "target_firo" not in values:
                raise FieldError("skew_bp", "Price skew needs a target FIRO held.")
            if values["skew_bp"] > values["width"] - fee_bp:
                raise FieldError(
                    "skew_bp",
                    f"Set price skew to at most {values['width'] - fee_bp:f} bp, "
                    "the half-width less the fee ceiling.",
                )
    return values


def limit_values(mode, fields):
    limits = {name: parse_field(name, fields.get(name, ""), mode) for name in LIMITS}
    if limits["min_firo"] >= limits["max_firo"]:
        raise FieldError("max_firo", "Maximum FIRO held must exceed minimum FIRO held.")
    return Limits(**limits)


def plan_values(
    venue: str,
    mode: str,
    fields: dict[str, str],
    *,
    test_order=False,
    private_updates=False,
    one_sided=False,
    fixed_size=False,
) -> dict:
    """Build the constructor arguments for one Plan, ignoring inputs for other strategies."""
    values = strategy_values(mode, fields)
    if mode == "Two-sided range" and fixed_size:
        values["fixed_size"] = True
    if mode == "Two-sided range" and one_sided:
        if "target_firo" not in values:
            raise FieldError("target_firo", "Enter a target FIRO held to quote one side alone.")
        values["one_sided"] = True
    # MEXC can test a single quote without daily limits unless inventory sizing needs them.
    if not test_order or venue != "MEXC" or "target_firo" in values:
        policy = limit_values(mode, fields)
        if "target_firo" in values and not policy.min_firo < values["target_firo"] < policy.max_firo:
            raise FieldError("target_firo", "Set a target strictly between the two FIRO limits.")
        values["limits"] = policy
    values["private_updates"] = venue == "MEXC" and not test_order and private_updates
    return dict(venue=venue, mode=mode, **values)
