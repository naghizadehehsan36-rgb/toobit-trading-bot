"""Risk-budgeted sizing for linear USDT-M contracts; calculation only."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Iterable, Mapping, Any

from .leverage import LeverageTier, select_max_leverage
from .execution_guard import CostBudget, calculate_cost_budget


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



@dataclass(frozen=True, slots=True)
class CostAwarePositionPlan:
    """Position plan whose price stop and explicit cost reserves fit one risk cap."""
    position: PositionPlan
    costs: CostBudget
    total_planned_risk_usdt: Decimal


def calculate_cost_aware_position_plan(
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
    entry_fee_rate: Decimal | str | int | float,
    exit_fee_rate: Decimal | str | int | float,
    slippage_rate_per_leg: Decimal | str | int | float,
    funding_rate_per_period: Decimal | str | int | float,
    funding_periods_reserved: int,
    initial_stop_roi_percent: Decimal | str | int | float = -32,
) -> CostAwarePositionPlan:
    """Find the largest step-valid position within the all-in planned loss cap.

    The caller must supply actual account fee rates and an explicit funding
    reserve horizon. This does not guarantee future funding for an unlimited
    holding period; it only reserves the configured number of periods.
    """
    total_risk = dec(risk_budget_usdt, "risk_budget_usdt")
    if total_risk <= 0:
        raise ValueError("risk_budget_usdt must be positive")

    tiers = list(leverage_tiers)
    common = dict(
        symbol=symbol,
        available_margin_usdt=available_margin_usdt,
        max_margin_fraction=max_margin_fraction,
        entry_price=entry_price,
        contract_multiplier=contract_multiplier,
        quantity_step=quantity_step,
        minimum_quantity=minimum_quantity,
        leverage_tiers=tiers,
        initial_stop_roi_percent=initial_stop_roi_percent,
    )
    # If even the full risk budget cannot meet exchange minimum quantity,
    # no smaller price-loss allocation can work either.
    calculate_position_plan(risk_budget_usdt=total_risk, **common)

    low = Decimal("0")
    high = total_risk
    best: CostAwarePositionPlan | None = None

    # Binary search allocates part of the total cap to stop-price loss;
    # the remainder is reserved for fees, slippage and funding.
    for _ in range(64):
        price_budget = (low + high) / Decimal("2")
        try:
            position = calculate_position_plan(
                risk_budget_usdt=price_budget, **common
            )
        except ValueError:
            # Too little price-loss allocation to reach exchange minimum size.
            low = price_budget
            continue
        try:
            costs = calculate_cost_budget(
                risk_budget_usdt=total_risk,
                position_notional_usdt=position.notional_usdt,
                leverage=position.leverage,
                entry_fee_rate=entry_fee_rate,
                exit_fee_rate=exit_fee_rate,
                slippage_rate_per_leg=slippage_rate_per_leg,
                funding_rate_per_period=funding_rate_per_period,
                funding_periods_reserved=funding_periods_reserved,
                initial_stop_roi_percent=initial_stop_roi_percent,
            )
        except ValueError:
            high = price_budget
            continue
        all_in = position.planned_stop_loss_usdt + costs.total_reserved_costs_usdt
        if all_in <= total_risk:
            best = CostAwarePositionPlan(position, costs, all_in)
            low = price_budget
        else:
            high = price_budget
        if high - low <= max(Decimal("1e-18"), total_risk * Decimal("1e-12")):
            break

    if best is None:
        raise ValueError("No minimum-quantity position fits the all-in risk budget and cost reserves")
    return best
