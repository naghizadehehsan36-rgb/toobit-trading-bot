"""One-cycle manager for up to five isolated positions with persisted structural exits."""
from __future__ import annotations

import os
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any

from .daily_risk import (
    daily_loss_limit_hit, daily_net_pnl, load_daily_state,
    save_daily_state, update_daily_snapshot,
)
from .position_state import load_position_states, position_key, save_position_states
from .position_limits import MAX_OPEN_POSITIONS
from .risk import stop_price_from_entry


class PositionManagementError(RuntimeError):
    """Raised when a live position cannot be reconciled safely."""


MAX_MANAGED_POSITIONS = MAX_OPEN_POSITIONS
DEFAULT_STOP_LOSS_ROI_PERCENT = Decimal("-32")
DEFAULT_TAKE_PROFIT_ROI_PERCENT = Decimal("100")


def manage_position_once(
    client: Any,
    *,
    position_state_path: str | os.PathLike[str] | None = None,
    daily_state_path: str | os.PathLike[str] | None = None,
    timestamp_ms: int | None = None,
    daily_loss_limit_usdt: str | Decimal = "12.00",
) -> dict[str, Any]:
    """Reconcile both full-position Mark Price exits for every tracked position."""
    now_ms = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    if now_ms <= 0:
        raise ValueError("timestamp_ms must be positive")
    state_path = Path(position_state_path or os.getenv(
        "TOOBIT_POSITION_STATE_PATH", ".state/open_position.json"
    ))
    daily_path = Path(daily_state_path or os.getenv(
        "TOOBIT_DAILY_STATE_PATH", ".state/daily_risk.json"
    ))

    snapshot = client.get_daily_risk_snapshot(timestamp_ms=now_ms)
    daily = load_daily_state(daily_path, timestamp_ms=now_ms)
    daily = update_daily_snapshot(daily, **snapshot)
    save_daily_state(daily_path, daily)
    limit_hit = daily_loss_limit_hit(daily, limit_usdt=Decimal(str(daily_loss_limit_usdt)))

    open_positions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in client.get_futures_positions():
        if not isinstance(row, dict):
            raise PositionManagementError("Malformed position row; refusing management")
        try:
            quantity = Decimal(str(row.get("position", "0")))
        except Exception as exc:
            raise PositionManagementError("Malformed position quantity; refusing management") from exc
        if not quantity.is_finite() or quantity < 0:
            raise PositionManagementError("Invalid position quantity; refusing management")
        if quantity == 0:
            continue
        try:
            key = position_key(row.get("symbol"), row.get("side"))
        except ValueError as exc:
            raise PositionManagementError("Open position identity is malformed") from exc
        if key in seen:
            raise PositionManagementError("Duplicate exchange position identity; refusing management")
        seen.add(key)
        open_positions.append(row)
    if len(open_positions) > MAX_MANAGED_POSITIONS:
        raise PositionManagementError(
            f"Exchange reports {len(open_positions)} open positions; manager cap is {MAX_MANAGED_POSITIONS}"
        )

    try:
        persisted = load_position_states(state_path)
    except ValueError as exc:
        raise PositionManagementError(f"Persisted position state is invalid: {exc}") from exc

    if not open_positions:
        save_position_states(state_path, {})
        return {
            "position_open": False, "open_position_count": 0,
            "managed_position_count": 0, "managed_positions": [],
            "unmanaged_position_count": 0, "unmanaged_positions": [],
            "daily_net_pnl_usdt": daily_net_pnl(daily),
            "daily_loss_limit_hit": limit_hit, "new_entries_allowed": not limit_hit,
            "stop_loss_roi_percent": DEFAULT_STOP_LOSS_ROI_PERCENT,
            "take_profit_roi_percent": DEFAULT_TAKE_PROFIT_ROI_PERCENT,
        }

    unmanaged = [
        {"symbol": str(row["symbol"]), "side": str(row["side"]).upper(),
         "reason": "No persisted bot state; bot does not modify this position's exit orders"}
        for row in open_positions
        if position_key(row["symbol"], row["side"]) not in persisted
    ]
    working = {
        key: persisted[key] for key in persisted
        if any(position_key(row["symbol"], row["side"]) == key for row in open_positions)
    }
    managed: list[dict[str, Any]] = []

    for position in open_positions:
        symbol = str(position["symbol"])
        side = str(position["side"]).upper()
        key = position_key(symbol, side)
        if key not in working:
            continue
        if position.get("marginType") != "ISOLATED":
            raise PositionManagementError(f"Open position {key} is not ISOLATED; refusing exit management")
        try:
            quantity = Decimal(str(position["position"]))
            entry = Decimal(str(position["avgPrice"]))
            position_value = Decimal(str(position["positionValue"]))
            margin = Decimal(str(position["margin"]))
            unrealized = Decimal(str(position["unrealizedPnL"]))
            values = (quantity, entry, position_value, margin, unrealized)
            if any(not value.is_finite() for value in values):
                raise ValueError("non-finite position metric")
            if quantity <= 0 or entry <= 0 or position_value <= 0 or margin <= 0:
                raise ValueError("non-positive position metric")
            leverage = position_value / margin
            if not leverage.is_finite() or leverage < 1:
                raise ValueError("invalid effective leverage")
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise PositionManagementError(f"Invalid exit inputs for {key}: {exc}") from exc

        contract = client.get_contract(symbol)
        price_filters = [row for row in contract.get("filters", [])
                         if row.get("filterType") == "PRICE_FILTER"]
        if len(price_filters) != 1:
            raise PositionManagementError(f"Missing/ambiguous PRICE_FILTER for {key}")
        tick = Decimal(str(price_filters[0].get("tickSize", "0")))
        if not tick.is_finite() or tick <= 0:
            raise PositionManagementError(f"Invalid price tick for {key}")

        if working[key].get("stop_loss_price") is not None and working[key].get("take_profit_price") is not None:
            # Keep the absolute structure-based exit levels created at entry.
            stop_price = Decimal(str(working[key]["stop_loss_price"]))
            target_price = Decimal(str(working[key]["take_profit_price"]))
            if side == "LONG" and not stop_price < entry < target_price:
                raise PositionManagementError(f"Persisted adaptive exits do not bracket {key}")
            if side == "SHORT" and not target_price < entry < stop_price:
                raise PositionManagementError(f"Persisted adaptive exits do not bracket {key}")
        else:
            raw_stop = stop_price_from_entry(entry, leverage, side, DEFAULT_STOP_LOSS_ROI_PERCENT)
            raw_target = stop_price_from_entry(entry, leverage, side, DEFAULT_TAKE_PROFIT_ROI_PERCENT)
            stop_rounding = ROUND_FLOOR if side == "LONG" else ROUND_CEILING
            target_rounding = ROUND_CEILING if side == "LONG" else ROUND_FLOOR
            stop_price = (raw_stop / tick).to_integral_value(rounding=stop_rounding) * tick
            target_price = (raw_target / tick).to_integral_value(rounding=target_rounding) * tick
        if not stop_price.is_finite() or not target_price.is_finite() or stop_price <= 0 or target_price <= 0:
            raise PositionManagementError(f"Invalid exit trigger price for {key}")

        active_orders = [
            order for order in client.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
            if order.get("symbol") == symbol
            and order.get("positionSide") == side
            and order.get("stopType", "FIXED_STOP") == "FIXED_STOP"
            and order.get("status") == "ORDER_NEW"
            and order.get("triggerBy") == "MARK_PRICE"
        ]
        verified = {"STOP_LOSS": [], "TAKE_PROFIT": []}
        for order in active_orders:
            order_type = order.get("stopOrderType")
            if order_type not in verified:
                continue
            try:
                price = Decimal(str(order.get("stopPrice", "0")))
                qty = Decimal(str(order.get("origQty", "0")))
            except Exception:
                continue
            expected = stop_price if order_type == "STOP_LOSS" else target_price
            if price == expected and (qty == 0 or qty >= quantity):
                verified[order_type].append(order)

        exits_updated = len(verified["STOP_LOSS"]) != 1 or len(verified["TAKE_PROFIT"]) != 1
        if exits_updated:
            exit_result = client.set_position_exit_orders(
                symbol, side, stop_price, target_price, trigger_by="MARK_PRICE"
            )
            if exit_result.get("verified") is not True:
                raise PositionManagementError(f"Exchange exit verification failed for {key}")

        state = dict(working[key])
        state["quantity_contracts"] = format(quantity, "f")
        state["entry_price"] = format(entry, "f")
        if state.get("stop_loss_price") is None:
            state["take_profit_roi_percent"] = format(DEFAULT_TAKE_PROFIT_ROI_PERCENT, "f")
            state["stop_roi_percent"] = format(DEFAULT_STOP_LOSS_ROI_PERCENT, "f")
        state["stop_loss_enabled"] = True
        working[key] = state
        save_position_states(state_path, working)

        managed.append({
            "symbol": symbol, "side": side,
            "current_roi_percent": unrealized / margin * Decimal("100"),
            "stop_loss_roi_percent": None if state.get("stop_loss_price") is not None else DEFAULT_STOP_LOSS_ROI_PERCENT,
            "stop_loss_price": stop_price,
            "stop_loss_active": True,
            "take_profit_roi_percent": None if state.get("take_profit_price") is not None else DEFAULT_TAKE_PROFIT_ROI_PERCENT,
            "take_profit_price": target_price,
            "take_profit_verified": True,
            "exits_updated": exits_updated,
            "position_open": True,
        })

    save_position_states(state_path, working)
    return {
        "position_open": bool(open_positions),
        "open_position_count": len(open_positions),
        "managed_position_count": len(managed),
        "managed_positions": managed,
        "unmanaged_position_count": len(unmanaged),
        "unmanaged_positions": unmanaged,
        "daily_net_pnl_usdt": daily_net_pnl(daily),
        "daily_loss_limit_hit": limit_hit,
        "new_entries_allowed": not limit_hit,
        "stop_loss_enabled": True,
        "exit_policy": "persisted adaptive structure-based absolute prices for new strategy positions; fixed ROI only for legacy states",
        "stop_loss_roi_percent": DEFAULT_STOP_LOSS_ROI_PERCENT,
        "take_profit_roi_percent": DEFAULT_TAKE_PROFIT_ROI_PERCENT,
    }
