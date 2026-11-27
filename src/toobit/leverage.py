"""Fail-closed leverage selection for Toobit futures.

The exchange adapter must convert Toobit current contract risk/leverage
brackets into LeverageTier objects. This module does not invent or cache
maximum leverage values.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable


@dataclass(frozen=True, slots=True)
class LeverageTier:
    """A contract leverage bracket for a position-notional interval."""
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


def _decimal(value: Decimal | str | int | float) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid notional value: {value!r}") from exc
    if not result.is_finite():
        raise ValueError("Notional must be finite")
    return result


def select_max_leverage(
    symbol: str,
    position_notional: Decimal | str | int | float,
    tiers: Iterable[LeverageTier],
) -> int:
    """Return max leverage for this symbol and notional.

    Tiers must come from fresh exchange data and use the same quote currency
    as position_notional. Missing, overlapping, or unmatched brackets fail
    closed: callers must not place an order in those cases.
    """
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    notional = _decimal(position_notional)
    if notional <= 0:
        raise ValueError("position_notional must be greater than zero")
    ordered = sorted(tiers, key=lambda tier: tier.min_notional)
    if not ordered:
        raise ValueError(f"No leverage tiers returned for {symbol}")
    matches: list[LeverageTier] = []
    previous_max: Decimal | None = None
    for index, tier in enumerate(ordered):
        if index and previous_max is not None and tier.min_notional < previous_max:
            raise ValueError(f"Overlapping leverage tiers returned for {symbol}")
        is_last = index == len(ordered) - 1
        in_upper_bound = (
            tier.max_notional is None
            or notional < tier.max_notional
            or (is_last and notional == tier.max_notional)
        )
        if tier.min_notional <= notional and in_upper_bound:
            matches.append(tier)
        previous_max = tier.max_notional
    if len(matches) != 1:
        raise ValueError(
            f"No unique leverage tier for {symbol} at notional {notional}"
        )
    return matches[0].max_leverage
