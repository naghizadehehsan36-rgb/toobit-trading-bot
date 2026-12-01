"""One-cycle live manager for up to five isolated positions with Mark Price trailing stops."""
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
from .position_state import (
    load_position_states, position_key, save_position_states, update_position_peak,
)
from .position_limits import MAX_OPEN_POSITIONS
from .risk import stop_price_from_entry


class PositionManagementError(RuntimeError):
    """Raised when a live position cannot be reconciled safely."""


MAX_MANAGED_POSITIONS = MAX_OPEN_POSITIONS


def manage_position_once(
    client: Any,
    *,
    position_state_path: str | os.PathLike[str] | None = None,
    daily_state_path: str | os.PathLike[str] | None = None,
    timestamp_ms: int | None = None,
    daily_loss_limit_usdt: str | Decimal = "6.00",
) -> dict[str, Any]:
    """Reconcile and independently manage up to five open isolated positions.

    Each position has its own persisted peak ROI and stop milestone. The daily
    account loss lock remains account-wide and blocks new entries; it does not
    automatically liquidate existing positions or cancel their protective stops.
    """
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

    positions = client.get_futures_positions()
    open_positions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in positions:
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
        symbol = row.get("symbol")
        side = row.get("side")
        try:
            key = position_key(symbol, side)
        except ValueError as exc:
            raise PositionManagementError("Open position identity is malformed") from exc
        if key in seen:
            raise PositionManagementError("Duplicate exchange position identity; refusing management")
        seen.add(key)
        open_positions.append(row)

    if len(open_positions) > MAX_MANAGED_POSITIONS:
        raise PositionManagementError(
            f"Exchange reports {len(open_positions)} open positions; manager safety cap is {MAX_MANAGED_POSITIONS}"
        )

    try:
        persisted = load_position_states(state_path)
    except ValueError as exc:
        raise PositionManagementError(f"Persisted per-position state is invalid: {exc}") from exc

    if not open_positions:
        save_position_states(state_path, {})
        return {
            "position_open": False,
            "open_position_count": 0,
            "managed_position_count": 0,
            "managed_positions": [],
            "unmanaged_position_count": 0,
            "unmanaged_positions": [],
            "daily_net_pnl_usdt": daily_net_pnl(daily),
            "daily_loss_limit_hit": limit_hit,
            "new_entries_allowed": not limit_hit,
        }

    # Only positions tracked by this bot have persisted trailing state. Leave
    # foreign/bonus positions and their exchange-side stops untouched, but do
    # not let one such position block management of the bot's own positions.
    unmanaged_positions = [
        {
            "symbol": str(row["symbol"]),
            "side": str(row["side"]).upper(),
            "reason": "No persisted bot state; exchange-side stop left untouched",
        }
        for row in open_positions
        if position_key(row["symbol"], row["side"]) not in persisted
    ]
    active_keys = {
        position_key(row["symbol"], row["side"])
        for row in open_positions
        if position_key(row["symbol"], row["side"]) in persisted
    }
    working_states = {key: persisted[key] for key in active_keys}
    managed: list[dict[str, Any]] = []

    for position in open_positions:
        symbol = str(position["symbol"])
        side = str(position["side"]).upper()
        key = position_key(symbol, side)
        if key not in working_states:
            continue
        state = working_states[key]
        if position.get("marginType") != "ISOLATED":
            raise PositionManagementError(
                f"Open position {key} is not ISOLATED; refusing trailing-stop management"
            )

        try:
            quantity = Decimal(str(position["position"]))
            entry = Decimal(str(position["avgPrice"]))
            position_value = Decimal(str(position["positionValue"]))
            margin = Decimal(str(position["margin"]))
            unrealized = Decimal(str(position["unrealizedPnL"]))
            metrics = (quantity, entry, position_value, margin, unrealized)
            if any(not value.is_finite() for value in metrics):
                raise ValueError("non-finite position metric")
            if quantity <= 0 or entry <= 0 or position_value <= 0 or margin <= 0:
                raise ValueError("non-positive position metric")
            effective_leverage = position_value / margin
            if not effective_leverage.is_finite() or effective_leverage < 1:
                raise ValueError("invalid effective leverage derived from position value / margin")
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise PositionManagementError(
                f"Position ROI inputs are incomplete or invalid for {key}: {exc}"
            ) from exc

        current_roi = unrealized / margin * Decimal("100")
        updated = update_position_peak(state, current_roi)
        stop_advanced = Decimal(updated["stop_roi_percent"]) > Decimal(state["stop_roi_percent"])

        active_stops = [
            order for order in client.get_open_algo_orders(symbol, stop_category="STOP_PROFIT_LOSS")
            if order.get("symbol") == symbol
            and order.get("positionSide") == side
            and order.get("stopOrderType") == "STOP_LOSS"
            and order.get("stopType", "FIXED_STOP") == "FIXED_STOP"
            and order.get("status") == "ORDER_NEW"
            and order.get("triggerBy") == "MARK_PRICE"
        ]
        if len(active_stops) != 1:
            raise PositionManagementError(
                f"{key} requires exactly one active Mark Price protective stop"
            )
        active_stop = active_stops[0]
        try:
            active_stop_price = Decimal(str(active_stop["stopPrice"]))
            active_stop_qty = Decimal(str(active_stop.get("origQty", "0")))
        except Exception as exc:
            raise PositionManagementError(f"Active protective stop for {key} is malformed") from exc
        if not active_stop_price.is_finite() or active_stop_price <= 0:
            raise PositionManagementError(f"Active Mark Price stop for {key} is invalid")
        if not active_stop_qty.is_finite() or active_stop_qty < 0:
            raise PositionManagementError(f"Active Mark Price stop quantity for {key} is invalid")
        if active_stop_qty != 0 and active_stop_qty < quantity:
            raise PositionManagementError(f"Active Mark Price stop for {key} does not cover the full position")

        current_mark = client.get_mark_price(symbol)
        if not current_mark.is_finite() or current_mark <= 0:
            raise PositionManagementError(f"Current Mark Price for {key} is invalid")
        if not limit_hit and (
            (side == "LONG" and active_stop_price >= current_mark)
            or (side == "SHORT" and active_stop_price <= current_mark)
        ):
            raise PositionManagementError(f"Active Mark Price stop for {key} is on the wrong side of Mark Price")

        contract = client.get_contract(symbol)
        price_filters = [
            item for item in contract.get("filters", [])
            if item.get("filterType") == "PRICE_FILTER"
        ]
        if len(price_filters) != 1:
            raise PositionManagementError(f"Missing or ambiguous PRICE_FILTER for {key}; stop not amended")
        tick = Decimal(str(price_filters[0].get("tickSize", "0")))
        if not tick.is_finite() or tick <= 0:
            raise PositionManagementError(f"Invalid PRICE_FILTER tick size for {key}")
        raw_stop = stop_price_from_entry(entry, effective_leverage, side, updated["stop_roi_percent"])
        rounding = ROUND_CEILING if side == "LONG" else ROUND_FLOOR
        desired_stop = (raw_stop / tick).to_integral_value(rounding=rounding) * tick
        needs_repair = (
            desired_stop > active_stop_price if side == "LONG" else desired_stop < active_stop_price
        )
        if needs_repair:
            crossed = (
                desired_stop >= current_mark if side == "LONG"
                else desired_stop <= current_mark
            )
            if crossed:
                if not limit_hit:
                    raise PositionManagementError(
                        f"Required Mark Price stop for {key} is already crossed; urgent reconciliation required"
                    )
            else:
                protection = client.set_position_stop_loss(
                    symbol, side, desired_stop, trigger_by="MARK_PRICE"
                )
                if protection.get("verified") is not True:
                    raise PositionManagementError(
                        f"Updated Mark Price stop for {key} failed exchange read-back verification"
                    )

        updated["quantity_contracts"] = format(quantity, "f")
        updated["entry_price"] = format(entry, "f")
        working_states[key] = updated
        save_position_states(state_path, working_states)

        item: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "current_roi_percent": current_roi,
            "peak_roi_percent": Decimal(updated["peak_roi_percent"]),
            "stop_roi_percent": Decimal(updated["stop_roi_percent"]),
            "stop_advanced": stop_advanced,
            "protective_stop_preserved": True,
        }

        # The daily loss lock is an entry gate, not an automatic liquidation
        # instruction. Keep each existing exchange-side stop active and continue
        # trailing management; report the lock to the entry workflow.
        item["position_open"] = True
        managed.append(item)


    if limit_hit:
        refreshed = client.get_daily_risk_snapshot(timestamp_ms=int(time.time() * 1000))
        daily = update_daily_snapshot(daily, **refreshed)
        save_daily_state(daily_path, daily)

    # Persist only state for positions this bot can safely manage. This also
    # prunes stale state for positions that are no longer open.
    save_position_states(state_path, working_states)

    result: dict[str, Any] = {
        "position_open": bool(open_positions),
        "open_position_count": len(open_positions),
        "managed_position_count": len(managed),
        "managed_positions": managed,
        "unmanaged_position_count": len(unmanaged_positions),
        "unmanaged_positions": unmanaged_positions,
        "daily_net_pnl_usdt": daily_net_pnl(daily),
        "daily_loss_limit_hit": limit_hit,
        "new_entries_allowed": not limit_hit,
        "controlled_close_required": False,
    }
    # Keep former one-position response fields for existing consumers when
    # every exchange position is tracked and there is exactly one to manage.
    if len(managed) == 1 and not unmanaged_positions:
        result.update(managed[0])
        result["position_open"] = bool(open_positions)
        result["open_position_count"] = len(open_positions)
        result["managed_position_count"] = 1
        result["managed_positions"] = managed
        result["unmanaged_position_count"] = 0
        result["unmanaged_positions"] = []
        result["daily_net_pnl_usdt"] = daily_net_pnl(daily)
        result["daily_loss_limit_hit"] = limit_hit
        result["new_entries_allowed"] = not limit_hit
    return result
