"""Margin-ROI stop policy calculations for linear futures positions.

These pure helpers calculate stop levels only. They do not place or modify
exchange orders, and they do not guarantee stop execution. Production order
integration must use Toobit's Mark Price trigger and verify the accepted order.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_FLOOR


def _decimal(value: Decimal | str | int | float, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def stop_roi_for_peak(peak_roi_percent: Decimal | str | int | float) -> Decimal:
    """Return the stop's locked ROI for the highest observed margin ROI.

    Below +64% peak ROI, retain the initial -32% stop.
    At +64%, move the stop to 0%; then lock the previous 64-point
    profit milestone (128 -> 64, 192 -> 128, and so on).
    """
    peak = _decimal(peak_roi_percent, "peak_roi_percent")
    if peak < 64:
        return Decimal("-32")
    milestones = (peak / Decimal("64")).to_integral_value(rounding=ROUND_FLOOR)
    return (milestones - 1) * Decimal("64")


def stop_price_from_entry(
    entry_price: Decimal | str | int | float,
    leverage: Decimal | str | int | float,
    side: str,
    stop_roi_percent: Decimal | str | int | float,
) -> Decimal:
    """Convert a margin-ROI stop level to a linear-contract trigger price.

    Assumes constant position quantity and initial margin = entry notional /
    leverage. Fees, funding, maintenance margin and slippage are excluded.
    The caller must use the exchange's Mark Price as the trigger reference.
    """
    entry = _decimal(entry_price, "entry_price")
    lev = _decimal(leverage, "leverage")
    roi = _decimal(stop_roi_percent, "stop_roi_percent")
    normalized_side = side.strip().lower() if isinstance(side, str) else ""
    if entry <= 0:
        raise ValueError("entry_price must be greater than zero")
    if lev < 1:
        raise ValueError("leverage must be at least 1")
    if normalized_side not in {"long", "short"}:
        raise ValueError("side must be 'long' or 'short'")
    if roi <= -100 * lev:
        raise ValueError("stop ROI would produce a zero or negative trigger price")
    direction = Decimal("1") if normalized_side == "long" else Decimal("-1")
    return entry * (Decimal("1") + direction * roi / (Decimal("100") * lev))
