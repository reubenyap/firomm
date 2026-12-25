"""Local real-order form checks. Plan, Limits and the exchange checks remain authoritative."""

import re
from decimal import Decimal as D

from .execution import TradingError
from .live_limits import Limits
from .risk import BP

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
_OPTIONAL = ("tolerance_bp", "max_age", "target_firo", "skew_bp")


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


def parse_field(name: str, raw: str, mode: str) -> D | int | None:
    """Validate one edit without requiring the rest of the form to be complete."""
    text = raw.strip()
    if not text and name in _OPTIONAL:
        return None
    title = FIELDS[name] if name in FIELDS else LIMITS[name]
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
    if value == 0 and name not in ("min_firo", "tolerance_bp", "skew_bp"):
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


def strategy_values(mode: str, fields: dict[str, str]) -> dict:
    """Check the strategy step independently of the account limits."""
    values = {}
    for name in field_names(mode):
        value = parse_field(name, fields.get(name, ""), mode)
        if value is not None:
            values[name] = value
    if "clip" in values and values["clip"] > values["total"]:
        raise FieldError("clip", "Maximum FIRO per order cannot exceed the session total.")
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


def plan_values(
    venue: str,
    mode: str,
    fields: dict[str, str],
    *,
    test_order=False,
    private_updates=False,
    one_sided=False,
) -> dict:
    """Build the constructor arguments for one Plan, ignoring inputs for other strategies."""
    values = strategy_values(mode, fields)
    if mode == "Two-sided range" and one_sided:
        if "target_firo" not in values:
            raise FieldError("target_firo", "Enter a target FIRO held to quote one side alone.")
        values["one_sided"] = True
    # MEXC can test a single quote without daily limits unless inventory sizing needs them.
    if not test_order or venue != "MEXC" or "target_firo" in values:
        limits = {name: parse_field(name, fields.get(name, ""), mode) for name in LIMITS}
        if limits["min_firo"] >= limits["max_firo"]:
            raise FieldError("max_firo", "Maximum FIRO held must exceed minimum FIRO held.")
        policy = Limits(**limits)
        if "target_firo" in values and not policy.min_firo < values["target_firo"] < policy.max_firo:
            raise FieldError("target_firo", "Set a target strictly between the two FIRO limits.")
        values["limits"] = policy
    values["private_updates"] = venue == "MEXC" and not test_order and private_updates
    return dict(venue=venue, mode=mode, **values)
