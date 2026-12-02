"""Fail-closed execution estimates; this module never submits orders."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable, Sequence

D = Decimal
MAX_SLIPPAGE = D("0.003")
MIN_DEPTH_MULTIPLE = D("3")


def _d(value, name: str) -> Decimal:
    try:
        result = D(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {name}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {name}")
    return result


@dataclass(frozen=True)
class BookEstimate:
    side: str
    base_quantity: Decimal
    order_notional_usdt: Decimal
    visible_side_depth_usdt: Decimal
    vwap_price: Decimal
    worst_price: Decimal
    vwap_slippage_pct: Decimal
    worst_level_slippage_pct: Decimal
    depth_multiple: Decimal


def estimate_market_execution(
    *,
    side: str,
    contracts: Decimal | str | int | float,
    contract_multiplier: Decimal | str | int | float,
    bids: Sequence[Sequence[object]],
    asks: Sequence[Sequence[object]],
    max_slippage: Decimal | str = MAX_SLIPPAGE,
    min_depth_multiple: Decimal | str = MIN_DEPTH_MULTIPLE,
) -> BookEstimate:
    """Simulate a market sweep using Toobit depth quantities (underlying units).

    LONG consumes asks; SHORT consumes bids. Requires the full requested size
    to be visible, total visible same-side quote depth >= 3x order notional,
    and both VWAP and worst consumed level within the slippage ceiling.
    """
    normalized = side.upper() if isinstance(side, str) else ""
    if normalized not in {"LONG", "SHORT"}:
        raise ValueError("side must be LONG or SHORT")
    qty_contracts = _d(contracts, "contracts")
    multiplier = _d(contract_multiplier, "contract_multiplier")
    slip_cap = _d(max_slippage, "max_slippage")
    depth_multiple = _d(min_depth_multiple, "min_depth_multiple")
    if qty_contracts <= 0 or multiplier <= 0 or slip_cap <= 0 or depth_multiple < 1:
        raise ValueError("invalid execution limits or quantity")
    levels = asks if normalized == "LONG" else bids
    if not levels:
        raise ValueError("required order-book side is empty")

    parsed: list[tuple[Decimal, Decimal]] = []
    for level in levels:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            raise ValueError("malformed order-book level")
        price = _d(level[0], "book price")
        quantity = _d(level[1], "book quantity")
        if price <= 0 or quantity <= 0:
            raise ValueError("book price and quantity must be positive")
        parsed.append((price, quantity))

    parsed.sort(key=lambda row: row[0], reverse=(normalized == "SHORT"))
    best_price = parsed[0][0]
    base_needed = qty_contracts * multiplier
    remaining = base_needed
    executed_base = D("0")
    quote_cost = D("0")
    worst_price = best_price
    visible_quote_depth = sum((p * q for p, q in parsed), D("0"))
    for price, available_base in parsed:
        take = min(remaining, available_base)
        if take > 0:
            executed_base += take
            quote_cost += take * price
            worst_price = price
            remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        raise ValueError("visible book cannot fully execute requested quantity")

    vwap = quote_cost / executed_base
    order_notional = qty_contracts * multiplier * best_price
    if order_notional <= 0:
        raise ValueError("invalid order notional")
    vwap_slippage = (vwap - best_price) / best_price if normalized == "LONG" else (best_price - vwap) / best_price
    worst_slippage = (worst_price - best_price) / best_price if normalized == "LONG" else (best_price - worst_price) / best_price
    multiple = visible_quote_depth / order_notional
    if multiple < depth_multiple:
        raise ValueError(f"visible same-side depth is only {multiple}x order notional")
    if vwap_slippage < 0 or worst_slippage < 0:
        raise ValueError("order-book levels are not sorted/consistent with best price")
    if vwap_slippage > slip_cap or worst_slippage > slip_cap:
        raise ValueError("estimated execution slippage exceeds configured ceiling")
    return BookEstimate(
        side=normalized,
        base_quantity=base_needed,
        order_notional_usdt=order_notional,
        visible_side_depth_usdt=visible_quote_depth,
        vwap_price=vwap,
        worst_price=worst_price,
        vwap_slippage_pct=vwap_slippage * D("100"),
        worst_level_slippage_pct=worst_slippage * D("100"),
        depth_multiple=multiple,
    )


@dataclass(frozen=True)
class CostBudget:
    risk_budget_usdt: Decimal
    price_loss_budget_usdt: Decimal
    entry_fee_reserve_usdt: Decimal
    exit_fee_reserve_usdt: Decimal
    entry_slippage_reserve_usdt: Decimal
    exit_slippage_reserve_usdt: Decimal
    funding_reserve_usdt: Decimal
    total_reserved_costs_usdt: Decimal


def calculate_cost_budget(
    *,
    risk_budget_usdt: Decimal | str | int | float,
    position_notional_usdt: Decimal | str | int | float,
    leverage: Decimal | str | int | float,
    entry_fee_rate: Decimal | str | int | float,
    exit_fee_rate: Decimal | str | int | float,
    slippage_rate_per_leg: Decimal | str | int | float,
    funding_rate_per_period: Decimal | str | int | float,
    funding_periods_reserved: int,
    initial_stop_roi_percent: Decimal | str | int | float = "-32",
    stop_loss_enabled: bool = True,
) -> CostBudget:
    """Reserve both fees, both execution legs, and an explicit funding horizon.

    Funding is reserved at abs(current rate) for every configured period.
    This is a planning reserve, not a guarantee for an unbounded holding period.
    """
    risk = _d(risk_budget_usdt, "risk_budget_usdt")
    notional = _d(position_notional_usdt, "position_notional_usdt")
    lev = _d(leverage, "leverage")
    fee_in = _d(entry_fee_rate, "entry_fee_rate")
    fee_out = _d(exit_fee_rate, "exit_fee_rate")
    slip = _d(slippage_rate_per_leg, "slippage_rate_per_leg")
    funding = abs(_d(funding_rate_per_period, "funding_rate_per_period"))
    stop_roi = _d(initial_stop_roi_percent, "initial_stop_roi_percent")
    if risk <= 0 or notional <= 0 or lev < 1:
        raise ValueError("risk, notional and leverage must be positive")
    if any(x < 0 for x in (fee_in, fee_out, slip, funding)):
        raise ValueError("cost rates cannot be negative")
    if not isinstance(funding_periods_reserved, int) or funding_periods_reserved < 0:
        raise ValueError("funding_periods_reserved must be a non-negative integer")
    if stop_roi >= 0 or stop_roi <= -100:
        raise ValueError("initial stop ROI must be between -100 and 0")

    price_move = abs(stop_roi) / D("100") / lev if stop_loss_enabled else D("0")
    exit_notional_worst = notional * (D("1") + price_move)
    entry_fee = notional * fee_in
    exit_fee = exit_notional_worst * fee_out
    entry_slippage = notional * slip
    exit_slippage = exit_notional_worst * slip
    funding_reserve = notional * funding * funding_periods_reserved
    total_costs = entry_fee + exit_fee + entry_slippage + exit_slippage + funding_reserve
    price_loss = notional * price_move
    if price_loss + total_costs > risk:
        label = "planned stop loss plus reserved costs" if stop_loss_enabled else "reserved trading costs"
        raise ValueError(f"{label} exceeds total risk budget")
    return CostBudget(
        risk_budget_usdt=risk,
        price_loss_budget_usdt=price_loss,
        entry_fee_reserve_usdt=entry_fee,
        exit_fee_reserve_usdt=exit_fee,
        entry_slippage_reserve_usdt=entry_slippage,
        exit_slippage_reserve_usdt=exit_slippage,
        funding_reserve_usdt=funding_reserve,
        total_reserved_costs_usdt=total_costs,
    )


@dataclass(frozen=True)
class IocLimitPlan:
    side: str
    exchange_side: str
    position_side: str
    limit_price: Decimal
    best_price: Decimal
    max_allowed_price: Decimal
    max_slippage_pct: Decimal
    book_estimate: BookEstimate


def build_ioc_limit_plan(
    *,
    side: str,
    contracts: Decimal | str | int | float,
    contract_multiplier: Decimal | str | int | float,
    bids: Sequence[Sequence[object]],
    asks: Sequence[Sequence[object]],
    price_tick: Decimal | str | int | float,
    max_slippage: Decimal | str = MAX_SLIPPAGE,
    min_depth_multiple: Decimal | str = MIN_DEPTH_MULTIPLE,
) -> IocLimitPlan:
    """Build a marketable LIMIT cap that cannot breach the slippage ceiling.

    LONG buys are capped at floor(best ask * (1 + cap), tick).
    SHORT sells are floored at ceil(best bid * (1 - cap), tick).
    Tick rounding is deliberately toward a less aggressive price.
    """
    normalized = side.upper() if isinstance(side, str) else ""
    if normalized not in {"LONG", "SHORT"}:
        raise ValueError("side must be LONG or SHORT")
    tick = _d(price_tick, "price_tick")
    cap = _d(max_slippage, "max_slippage")
    if tick <= 0 or cap <= 0 or cap >= 1:
        raise ValueError("price_tick and max_slippage must be positive and below 100%")
    levels = asks if normalized == "LONG" else bids
    if not levels or not isinstance(levels[0], (list, tuple)) or len(levels[0]) < 2:
        raise ValueError("best executable book level is missing")
    best = _d(levels[0][0], "best executable price")
    if best <= 0:
        raise ValueError("best executable price must be positive")

    estimate = estimate_market_execution(
        side=normalized, contracts=contracts,
        contract_multiplier=contract_multiplier,
        bids=bids, asks=asks,
        max_slippage=cap, min_depth_multiple=min_depth_multiple,
    )
    rounding = "ROUND_FLOOR" if normalized == "LONG" else "ROUND_CEILING"
    raw_cap = best * (D("1") + cap) if normalized == "LONG" else best * (D("1") - cap)
    units = (raw_cap / tick).to_integral_value(rounding=rounding)
    limit_price = units * tick
    if limit_price <= 0:
        raise ValueError("rounded IOC limit price is not positive")
    if normalized == "LONG" and limit_price < best:
        raise ValueError("tick size prevents a marketable LONG IOC within the slippage ceiling")
    if normalized == "SHORT" and limit_price > best:
        raise ValueError("tick size prevents a marketable SHORT IOC within the slippage ceiling")
    effective_slippage = (
        (limit_price - best) / best if normalized == "LONG"
        else (best - limit_price) / best
    )
    if effective_slippage < 0 or effective_slippage > cap:
        raise ValueError("rounded IOC limit price violates slippage ceiling")
    return IocLimitPlan(
        side=normalized,
        exchange_side="BUY" if normalized == "LONG" else "SELL",
        position_side=normalized,
        limit_price=limit_price,
        best_price=best,
        max_allowed_price=raw_cap,
        max_slippage_pct=effective_slippage * D("100"),
        book_estimate=estimate,
    )
