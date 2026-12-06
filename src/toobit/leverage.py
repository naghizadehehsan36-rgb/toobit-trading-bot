"""Fail-closed leverage selection for Toobit USDT-M futures."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping


@dataclass(frozen=True, slots=True)
class LeverageTier:
    """A quote-notional interval and its exchange-permitted maximum leverage."""
    min_notional: Decimal
    max_notional: Decimal | None
    max_leverage: int

    def __post_init__(self) -> None:
        if self.min_notional < 0:
            raise ValueError("min_notional cannot be negative")
        if self.max_notional is not None and self.max_notional <= self.min_notional:
            raise ValueError("max_notional must be greater than min_notional")
        if self.max_leverage < 1:
            raise ValueError("max_leverage must be at least 1")


def _decimal(value: Decimal | str | int | float, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def tiers_from_risk_limits(
    risk_limits: Iterable[Mapping[str, object]],
    contract_multiplier: Decimal | str | int | float,
    mark_price: Decimal | str | int | float,
) -> list[LeverageTier]:
    """Normalize Toobit risk-limit schemas into quote-notional tiers.

    quantity is contract count and requires conversion; value is an already
    denominated quote-value boundary. Never treat value as contracts.
    """
    multiplier = _decimal(contract_multiplier, "contract_multiplier")
    price = _decimal(mark_price, "mark_price")
    if multiplier <= 0 or price <= 0:
        raise ValueError("contract_multiplier and mark_price must be positive")
    rows = list(risk_limits)
    if not rows:
        raise ValueError("risk_limits cannot be empty")
    parsed = []
    schema = None
    for row in rows:
        try:
            has_q = row.get("quantity") is not None
            has_v = row.get("value") is not None
            if has_q == has_v:
                raise ValueError("exactly one of quantity or value is required")
            current = "quantity" if has_q else "value"
            if schema is not None and current != schema:
                raise ValueError("mixed risk-limit boundary schemas")
            schema = current
            boundary = _decimal(row["quantity"] if has_q else row["value"], "tier boundary")
            leverage = int(row["maxLeverage"])
            level = int(row.get("level", len(parsed) + 1))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Malformed Toobit risk-limit row") from exc
        if boundary <= 0 or leverage < 1 or level < 1:
            raise ValueError("Invalid Toobit risk-limit boundary, level, or leverage")
        notional = boundary * multiplier * price if current == "quantity" else boundary
        parsed.append((notional, leverage, level))
    parsed.sort(key=lambda item: item[2])
    if any(parsed[i][0] <= parsed[i - 1][0] for i in range(1, len(parsed))):
        raise ValueError("Risk-limit boundaries must strictly increase by level")
    if any(parsed[i][2] != parsed[i - 1][2] + 1 for i in range(1, len(parsed))):
        raise ValueError("Risk-limit levels must be consecutive")
    tiers = []
    lower = Decimal("0")
    for upper, leverage, _ in parsed:
        tiers.append(LeverageTier(lower, upper, leverage))
        lower = upper
    last = tiers[-1]
    tiers[-1] = LeverageTier(last.min_notional, None, last.max_leverage)
    return tiers
def select_max_leverage(
    symbol: str,
    position_notional: Decimal | str | int | float,
    tiers: Iterable[LeverageTier],
) -> int:
    """Return the maximum leverage permitted for this exact quote notional."""
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    notional = _decimal(position_notional, "position_notional")
    if notional <= 0:
        raise ValueError("position_notional must be greater than zero")
    ordered = sorted(tiers, key=lambda tier: tier.min_notional)
    if not ordered:
        raise ValueError(f"No leverage tiers returned for {symbol}")
    matches: list[LeverageTier] = []
    previous_max: Decimal | None = None
    for index, tier in enumerate(ordered):
        if index and previous_max is not None and tier.min_notional != previous_max:
            raise ValueError(f"Risk tiers are not contiguous for {symbol}")
        is_last = index == len(ordered) - 1
        in_upper_bound = tier.max_notional is None or notional < tier.max_notional or (
            is_last and notional == tier.max_notional
        )
        if tier.min_notional <= notional and in_upper_bound:
            matches.append(tier)
        previous_max = tier.max_notional
    if len(matches) != 1:
        raise ValueError(f"No unique leverage tier for {symbol} at notional {notional}")
    return matches[0].max_leverage

MIN_BOT_LEVERAGE = 10
MAX_BOT_LEVERAGE = 30


def select_bot_leverage(
    symbol: str,
    position_notional: Decimal | str | int | float,
    tiers: Iterable[LeverageTier],
) -> int:
    """Select the highest tier-permitted leverage within the bot's 10x-30x policy.

    The exchange's position-size risk tier remains authoritative. If that tier
    permits less than 10x, the contract/notional is not eligible for a new
    position; the bot must never force an exchange-disallowed leverage.
    """
    tier_maximum = select_max_leverage(symbol, position_notional, tiers)
    if tier_maximum < MIN_BOT_LEVERAGE:
        raise ValueError(
            f"{symbol} permits at most {tier_maximum}x leverage at the planned "
            f"notional, below the bot minimum of {MIN_BOT_LEVERAGE}x"
        )
    return min(tier_maximum, MAX_BOT_LEVERAGE)
