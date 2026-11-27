"""Risk-budgeted sizing for linear USDT-M contracts; calculation only."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Iterable, Mapping, Any

from .leverage import LeverageTier, select_max_leverage


def dec(value: Decimal | str | int | float, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


@dataclass(frozen=True, slots=True)
class PositionPlan:
    leverage: int
    quantity_contracts: Decimal
    notional_usdt: Decimal
    margin_usdt: Decimal
    planned_stop_loss_usdt: Decimal
    stop_roi_percent: Decimal


def calculate_position_plan(
    *,
    symbol: str,
    risk_budget_usdt: Decimal | str | int | float,
    available_margin_usdt: Decimal | str | int | float,
    max_margin_fraction: Decimal | str | int | float,
    entry_price: Decimal | str | int | float,
    contract_multiplier: Decimal | str | int | float,
    quantity_step: Decimal | str | int | float,
    minimum_quantity: Decimal | str | int | float,
    leverage_tiers: Iterable[LeverageTier],
    initial_stop_roi_percent: Decimal | str | int | float = -32,
) -> PositionPlan:
    """Choose the highest tier-valid leverage without exceeding risk/margin caps.

    Risk budget is the maximum planned loss at the agreed initial stop. The
    stop is -32% of allocated initial margin ROI. Fees, funding, slippage,
    maintenance margin and liquidation effects are excluded, so callers must
    apply separate buffers before any live order is considered.
    """
    risk = dec(risk_budget_usdt, "risk_budget_usdt")
    available = dec(available_margin_usdt, "available_margin_usdt")
    fraction = dec(max_margin_fraction, "max_margin_fraction")
    entry = dec(entry_price, "entry_price")
    multiplier = dec(contract_multiplier, "contract_multiplier")
    step = dec(quantity_step, "quantity_step")
    minimum = dec(minimum_quantity, "minimum_quantity")
    stop_roi = dec(initial_stop_roi_percent, "initial_stop_roi_percent")
    tiers = list(leverage_tiers)
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    if risk <= 0 or available <= 0 or entry <= 0 or multiplier <= 0 or step <= 0 or minimum <= 0:
        raise ValueError("risk, margin, entry, multiplier, step and minimum quantity must be positive")
    if not (Decimal("0") < fraction <= Decimal("1")):
        raise ValueError("max_margin_fraction must be in (0, 1]")
    if stop_roi >= 0 or stop_roi <= -100:
        raise ValueError("initial_stop_roi_percent must be between -100 and 0")
    if not tiers:
        raise ValueError("leverage_tiers cannot be empty")

    margin_cap = min(risk / (abs(stop_roi) / Decimal("100")), available * fraction)
    candidates = sorted({tier.max_leverage for tier in tiers}, reverse=True)
    for leverage in candidates:
        target_notional = margin_cap * Decimal(leverage)
        raw_quantity = target_notional / (entry * multiplier)
        quantity = (raw_quantity / step).to_integral_value(rounding=ROUND_DOWN) * step
        if quantity < minimum:
            continue
        notional = quantity * multiplier * entry
        try:
            allowed = select_max_leverage(symbol, notional, tiers)
        except ValueError:
            continue
        if leverage > allowed:
            continue
        margin = notional / Decimal(leverage)
        planned_loss = margin * abs(stop_roi) / Decimal("100")
        if margin > available * fraction or planned_loss > risk:
            continue
        return PositionPlan(
            leverage=leverage,
            quantity_contracts=quantity,
            notional_usdt=notional,
            margin_usdt=margin,
            planned_stop_loss_usdt=planned_loss,
            stop_roi_percent=stop_roi,
        )
    raise ValueError("No position size satisfies the risk budget and current Toobit leverage tiers")

def contract_quantity_rules(
    contract: Mapping[str, Any],
) -> tuple[Decimal, Decimal]:
    """Return (minimum contracts, contract step) from Toobit contract metadata."""
    try:
        multiplier = dec(contract["contractMultiplier"], "contractMultiplier")
        precision_step = dec(contract["minTradePrecision"], "minTradePrecision")
        filters = contract["filters"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Contract metadata lacks quantity precision or filters") from exc
    if multiplier <= 0 or precision_step <= 0 or not isinstance(filters, list):
        raise ValueError("Invalid contract multiplier, precision, or filters")
    lot = next((row for row in filters if isinstance(row, dict) and row.get("filterType") == "LOT_SIZE"), None)
    if lot is None:
        raise ValueError("LOT_SIZE filter missing; refusing to guess quantity rules")
    min_underlying = dec(lot.get("minQty"), "LOT_SIZE.minQty")
    step_underlying = dec(lot.get("stepSize"), "LOT_SIZE.stepSize")
    if min_underlying <= 0 or step_underlying <= 0:
        raise ValueError("LOT_SIZE minQty and stepSize must be positive")
    minimum_contracts = min_underlying / multiplier
    underlying_step_contracts = step_underlying / multiplier
    larger = max(precision_step, underlying_step_contracts)
    smaller = min(precision_step, underlying_step_contracts)
    if larger % smaller != 0:
        raise ValueError("Contract precision and LOT_SIZE step are incompatible")
    return minimum_contracts, larger
