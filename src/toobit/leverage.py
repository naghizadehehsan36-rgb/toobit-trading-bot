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
    """Convert Toobit's cumulative contract-quantity brackets into USDT notionals.

    Toobit documents riskLimits.quantity as the tier quantity. For linear
    contracts, this adapter treats it as contract count and converts it to
    quote notional using contracts * contractMultiplier * markPrice.
    If Toobit changes the quantity unit or required fields are absent, fail
    closed rather than guessing.
    """
    multiplier = _decimal(contract_multiplier, "contract_multiplier")
    price = _decimal(mark_price, "mark_price")
    if multiplier <= 0 or price <= 0:
        raise ValueError("contract_multiplier and mark_price must be positive")
    rows = list(risk_limits)
    if not rows:
        raise ValueError("risk_limits cannot be empty")
    parsed: list[tuple[Decimal, int]] = []
    for row in rows:
        try:
            quantity = _decimal(row["quantity"], "risk tier quantity")
            leverage = int(row["maxLeverage"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Malformed Toobit risk-limit row") from exc
        if quantity <= 0 or leverage < 1:
            raise ValueError("Invalid Toobit risk-limit quantity or leverage")
        parsed.append((quantity * multiplier * price, leverage))
    if any(parsed[i][0] <= parsed[i - 1][0] for i in range(1, len(parsed))):
        raise ValueError("Toobit risk-limit quantities must be strictly increasing")
    tiers: list[LeverageTier] = []
    lower = Decimal("0")
    previous = Decimal("0")
    for upper, leverage in parsed:
        if upper <= previous:
            raise ValueError("Toobit risk-limit quantities must be strictly increasing")
        tiers.append(LeverageTier(lower, upper, leverage))
        lower = upper
        previous = upper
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
