"""Risk-budgeted sizing for linear USDT-M contracts; calculation only."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Iterable, Mapping, Any

from .leverage import (
    MAX_BOT_LEVERAGE, MIN_BOT_LEVERAGE, LeverageTier,
    select_bot_leverage, select_max_leverage,
)
from .execution_guard import CostBudget, calculate_cost_budget

D = Decimal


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
    target_margin_usdt: Decimal | str | int | float | None = None,
    max_position_margin_usdt: Decimal | str | int | float | None = None,
    max_stop_loss_usdt: Decimal | str | int | float | None = None,
    entry_price: Decimal | str | int | float,
    contract_multiplier: Decimal | str | int | float,
    quantity_step: Decimal | str | int | float,
    minimum_quantity: Decimal | str | int | float,
    leverage_tiers: Iterable[LeverageTier],
    initial_stop_roi_percent: Decimal | str | int | float = -32,
    stop_loss_enabled: bool = True,
) -> PositionPlan:
    """Choose an exchange-valid quantity using the highest tier leverage capped at 30x, with a 10x floor."""
    risk = dec(risk_budget_usdt, "risk_budget_usdt")
    available = dec(available_margin_usdt, "available_margin_usdt")
    fraction = dec(max_margin_fraction, "max_margin_fraction")
    entry = dec(entry_price, "entry_price")
    multiplier = dec(contract_multiplier, "contract_multiplier")
    step = dec(quantity_step, "quantity_step")
    minimum = dec(minimum_quantity, "minimum_quantity")
    stop_roi = dec(initial_stop_roi_percent, "initial_stop_roi_percent")
    target_margin = (
        None if target_margin_usdt is None
        else dec(target_margin_usdt, "target_margin_usdt")
    )
    max_position_margin = (
        None if max_position_margin_usdt is None
        else dec(max_position_margin_usdt, "max_position_margin_usdt")
    )
    max_stop_loss = (
        None if max_stop_loss_usdt is None
        else dec(max_stop_loss_usdt, "max_stop_loss_usdt")
    )
    tiers = list(leverage_tiers)
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    if risk <= 0 or available <= 0 or entry <= 0 or multiplier <= 0 or step <= 0 or minimum <= 0:
        raise ValueError("risk, margin, entry, multiplier, step and minimum quantity must be positive")
    if not (Decimal("0") < fraction <= Decimal("1")):
        raise ValueError("max_margin_fraction must be in (0, 1]")
    if stop_roi >= 0 or stop_roi <= -100:
        raise ValueError("initial_stop_roi_percent must be between -100 and 0")
    if target_margin is not None and target_margin <= 0:
        raise ValueError("target_margin_usdt must be positive")
    if max_position_margin is not None and max_position_margin <= 0:
        raise ValueError("max_position_margin_usdt must be positive")
    if max_stop_loss is not None and max_stop_loss <= 0:
        raise ValueError("max_stop_loss_usdt must be positive")
    if not tiers:
        raise ValueError("leverage_tiers cannot be empty")

    # Round the exchange minimum upward to a valid quantity step.
    minimum_valid_quantity = (minimum / step).to_integral_value(rounding=ROUND_CEILING) * step
    if target_margin is None:
        quantity = minimum_valid_quantity
    else:
        # Size toward the requested margin while respecting available-margin
        # allocation, the hard position cap, exchange quantity steps, and
        # the leverage tier applicable to the resulting notional.
        margin_target = min(target_margin, available * fraction)
        if max_position_margin is not None:
            margin_target = min(margin_target, max_position_margin)
        candidates = [minimum_valid_quantity]
        for tier in tiers:
            tier_leverage = min(tier.max_leverage, MAX_BOT_LEVERAGE)
            if tier_leverage < MIN_BOT_LEVERAGE:
                continue
            tier_quantity = (
                margin_target * Decimal(tier_leverage) / (entry * multiplier)
            )
            rounded = (tier_quantity / step).to_integral_value(rounding=ROUND_DOWN) * step
            if rounded >= minimum_valid_quantity:
                candidates.append(rounded)
            # Also test the largest step-valid quantity strictly below each
            # tier's exclusive upper boundary; exact-boundary leverage can drop.
            if tier.max_notional is not None:
                boundary_units = (
                    tier.max_notional / (entry * multiplier * step)
                ).to_integral_value(rounding=ROUND_CEILING)
                below_boundary = (boundary_units - 1) * step
                if below_boundary >= minimum_valid_quantity:
                    candidates.append(below_boundary)
        valid_candidates = []
        for candidate_quantity in set(candidates):
            candidate_notional = candidate_quantity * multiplier * entry
            tier_maximum = select_max_leverage(symbol, candidate_notional, tiers)
            if tier_maximum < MIN_BOT_LEVERAGE:
                continue
            candidate_leverage = min(tier_maximum, MAX_BOT_LEVERAGE)
            candidate_margin = candidate_notional / Decimal(candidate_leverage)
            if candidate_margin <= margin_target:
                valid_candidates.append((candidate_margin, candidate_quantity))
        if not valid_candidates:
            raise ValueError(
                "No exchange-valid position fits the target margin budget and the bot's 10x-30x leverage policy"
            )
        quantity = max(valid_candidates, key=lambda item: item[0])[1]
    notional = quantity * multiplier * entry
    leverage = select_bot_leverage(symbol, notional, tiers)
    margin = notional / Decimal(leverage)
    planned_loss = margin * abs(stop_roi) / Decimal("100") if stop_loss_enabled else Decimal("0")
    if margin > available * fraction or planned_loss > risk:
        raise ValueError("Exchange minimum quantity exceeds the approved risk or margin budget")
    if max_position_margin is not None and margin > max_position_margin:
        raise ValueError("Exchange minimum quantity exceeds the per-position margin cap")
    if stop_loss_enabled and max_stop_loss is not None and planned_loss > max_stop_loss:
        raise ValueError("Exchange minimum quantity exceeds the per-trade stop-loss cap")
    return PositionPlan(
        leverage=leverage, quantity_contracts=quantity, notional_usdt=notional,
        margin_usdt=margin, planned_stop_loss_usdt=planned_loss,
        stop_roi_percent=stop_roi,
    )


def contract_quantity_rules(contract: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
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
    """Minimum-size position whose stop and explicit cost reserves fit one risk cap."""
    position: PositionPlan
    costs: CostBudget
    total_planned_risk_usdt: Decimal


def calculate_cost_aware_position_plan(
    *,
    symbol: str,
    risk_budget_usdt: Decimal | str | int | float,
    available_margin_usdt: Decimal | str | int | float,
    max_margin_fraction: Decimal | str | int | float,
    target_margin_usdt: Decimal | str | int | float | None = None,
    max_position_margin_usdt: Decimal | str | int | float | None = None,
    max_stop_loss_usdt: Decimal | str | int | float | None = None,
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
    stop_loss_enabled: bool = True,
) -> CostAwarePositionPlan:
    """Use exchange-minimum quantity and maximum permitted leverage, fail-closed on costs."""
    total_risk = dec(risk_budget_usdt, "risk_budget_usdt")
    if total_risk <= 0:
        raise ValueError("risk_budget_usdt must be positive")
    def evaluate(target: Decimal | None) -> CostAwarePositionPlan | None:
        try:
            position = calculate_position_plan(
                symbol=symbol, risk_budget_usdt=total_risk,
                available_margin_usdt=available_margin_usdt,
                max_margin_fraction=max_margin_fraction,
                target_margin_usdt=target,
                max_position_margin_usdt=max_position_margin_usdt,
                max_stop_loss_usdt=max_stop_loss_usdt,
                entry_price=entry_price,
                contract_multiplier=contract_multiplier, quantity_step=quantity_step,
                minimum_quantity=minimum_quantity, leverage_tiers=leverage_tiers,
                initial_stop_roi_percent=initial_stop_roi_percent,
                stop_loss_enabled=stop_loss_enabled,
            )
        except ValueError as exc:
            if target is not None and (
                "target margin budget" in str(exc)
                or "per-position margin cap" in str(exc)
                or "per-trade stop-loss cap" in str(exc)
                or "approved risk or margin budget" in str(exc)
            ):
                return None
            raise
        try:
            costs = calculate_cost_budget(
                risk_budget_usdt=total_risk,
                position_notional_usdt=position.notional_usdt,
                leverage=position.leverage,
                entry_fee_rate=entry_fee_rate, exit_fee_rate=exit_fee_rate,
                slippage_rate_per_leg=slippage_rate_per_leg,
                funding_rate_per_period=funding_rate_per_period,
                funding_periods_reserved=funding_periods_reserved,
                initial_stop_roi_percent=initial_stop_roi_percent,
                stop_loss_enabled=stop_loss_enabled,
            )
        except ValueError as exc:
            if "exceeds total risk budget" in str(exc):
                return None
            raise
        all_in = position.planned_stop_loss_usdt + costs.total_reserved_costs_usdt
        if all_in > total_risk:
            return None
        return CostAwarePositionPlan(position, costs, all_in)

    minimum_plan = evaluate(None)
    if minimum_plan is None:
        raise ValueError("Exchange minimum quantity exceeds the all-in risk budget")
    if target_margin_usdt is None:
        return minimum_plan

    target = dec(target_margin_usdt, "target_margin_usdt")
    available = dec(available_margin_usdt, "available_margin_usdt")
    fraction = dec(max_margin_fraction, "max_margin_fraction")
    upper = min(target, available * fraction)
    if max_position_margin_usdt is not None:
        upper = min(upper, dec(max_position_margin_usdt, "max_position_margin_usdt"))
    lower = minimum_plan.position.margin_usdt
    if upper < lower:
        raise ValueError("Exchange minimum quantity exceeds the target margin budget")

    highest = evaluate(upper)
    if highest is not None:
        return highest

    # Cost-aware binary search finds the largest feasible margin below target
    # instead of rejecting an otherwise valid contract outright.
    best = minimum_plan
    low, high = lower, upper
    for _ in range(32):
        midpoint = (low + high) / Decimal("2")
        candidate = evaluate(midpoint)
        if candidate is not None:
            if candidate.position.margin_usdt >= best.position.margin_usdt:
                best = candidate
            low = midpoint
        else:
            high = midpoint
    return best


def calculate_structure_position_plan(
    *, symbol: str, risk_budget_usdt: Decimal | str | int | float,
    available_margin_usdt: Decimal | str | int | float,
    max_margin_fraction: Decimal | str | int | float,
    target_margin_usdt: Decimal | str | int | float,
    max_position_margin_usdt: Decimal | str | int | float,
    entry_price: Decimal | str | int | float,
    stop_price: Decimal | str | int | float,
    contract_multiplier: Decimal | str | int | float,
    quantity_step: Decimal | str | int | float,
    minimum_quantity: Decimal | str | int | float,
    leverage_tiers: Iterable[LeverageTier],
    entry_fee_rate: Decimal | str | int | float,
    exit_fee_rate: Decimal | str | int | float,
    slippage_rate_per_leg: Decimal | str | int | float,
    funding_rate_per_period: Decimal | str | int | float,
    funding_periods_reserved: int,
) -> CostAwarePositionPlan:
    """Size against structural stop distance and all-in risk, with a liquidation buffer."""
    risk = dec(risk_budget_usdt, "risk_budget_usdt")
    available = dec(available_margin_usdt, "available_margin_usdt")
    fraction = dec(max_margin_fraction, "max_margin_fraction")
    target_margin = min(dec(target_margin_usdt, "target_margin_usdt"),
                        dec(max_position_margin_usdt, "max_position_margin_usdt"),
                        available * fraction)
    entry, stop = dec(entry_price, "entry_price"), dec(stop_price, "stop_price")
    multiplier = dec(contract_multiplier, "contract_multiplier")
    step, minimum = dec(quantity_step, "quantity_step"), dec(minimum_quantity, "minimum_quantity")
    tiers = list(leverage_tiers)
    if risk <= 0 or target_margin < 1 or entry <= 0 or stop <= 0 or multiplier <= 0 or step <= 0 or minimum <= 0:
        raise ValueError("invalid structural sizing inputs or less than 1 USDT margin available")
    if not (D("0") < fraction <= D("1")) or not tiers:
        raise ValueError("invalid margin fraction or missing leverage tiers")
    distance = abs(entry-stop)
    if distance <= 0:
        raise ValueError("structural stop must differ from entry")
    min_valid = (minimum/step).to_integral_value(rounding=ROUND_CEILING)*step
    # Keep planned stop loss at <=50% of isolated margin ROI as a conservative
    # buffer before liquidation; exchange maintenance-margin tiers remain authoritative.
    stop_safe_leverage = int((D("0.50")/(distance/entry)).to_integral_value(rounding=ROUND_DOWN))
    best = None
    for tier in tiers:
        leverage = min(int(tier.max_leverage), MAX_BOT_LEVERAGE, stop_safe_leverage)
        if leverage < MIN_BOT_LEVERAGE:
            continue
        per_contract_notional = entry*multiplier
        max_by_margin = (target_margin*D(leverage)/per_contract_notional/step).to_integral_value(rounding=ROUND_DOWN)
        max_by_risk = (risk/(distance*multiplier)/step).to_integral_value(rounding=ROUND_DOWN)
        max_units = int(min(max_by_margin, max_by_risk))
        if max_units <= 0:
            continue
        lo, hi, valid = 1, max_units, None
        while lo <= hi:
            units = (lo+hi)//2
            qty = step*D(units)
            notional = qty*per_contract_notional
            try:
                actual_tier = select_max_leverage(symbol, notional, tiers)
                actual_lev = min(actual_tier, MAX_BOT_LEVERAGE, stop_safe_leverage)
                if actual_lev != leverage or actual_lev < MIN_BOT_LEVERAGE:
                    raise ValueError("candidate falls outside its selected leverage tier")
                margin = notional/D(actual_lev)
                stop_roi = -(distance/entry)*D(actual_lev)*D(100)
                position = PositionPlan(
                    leverage=actual_lev, quantity_contracts=qty, notional_usdt=notional,
                    margin_usdt=margin, planned_stop_loss_usdt=qty*multiplier*distance,
                    stop_roi_percent=stop_roi,
                )
                costs = calculate_cost_budget(
                    risk_budget_usdt=risk, position_notional_usdt=notional,
                    leverage=actual_lev, entry_fee_rate=entry_fee_rate,
                    exit_fee_rate=exit_fee_rate, slippage_rate_per_leg=slippage_rate_per_leg,
                    funding_rate_per_period=funding_rate_per_period,
                    funding_periods_reserved=funding_periods_reserved,
                    initial_stop_roi_percent=stop_roi, stop_loss_enabled=True,
                )
                all_in = position.planned_stop_loss_usdt + costs.total_reserved_costs_usdt
                if margin <= target_margin and position.planned_stop_loss_usdt <= risk and all_in <= risk:
                    valid = CostAwarePositionPlan(position, costs, all_in)
                    lo = units+1
                else:
                    hi = units-1
            except ValueError:
                hi = units-1
        if valid and valid.position.quantity_contracts >= min_valid:
            if best is None or valid.position.margin_usdt > best.position.margin_usdt:
                best = valid
    if best is None:
        raise ValueError("no exchange-valid quantity fits 1-2 USDT isolated margin and the all-in structural-stop risk cap")
    return best
