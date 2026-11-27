"""One-cycle live position manager with Mark Price trailing stops and daily guard.

This module is deliberately not scheduled by the READ_ONLY scanner. Calling
manage_position_once performs authenticated reads and may amend an existing
exchange-side stop only after a higher ROI milestone has been observed.
"""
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
from .position_state import load_position_state, save_position_state, update_position_peak
from .risk import stop_price_from_entry


class PositionManagementError(RuntimeError):
    """Raised when the live position cannot be reconciled safely."""


def manage_position_once(
    client: Any,
    *,
    position_state_path: str | os.PathLike[str] | None = None,
    daily_state_path: str | os.PathLike[str] | None = None,
    timestamp_ms: int | None = None,
    daily_loss_limit_usdt: str | Decimal = "1.25",
) -> dict[str, Any]:
    """Reconcile one isolated position, advance its stop, and evaluate daily loss.

    Daily-limit breach blocks new entries and reports that a controlled close
    is required. It intentionally does NOT call flashClose: Toobit documents
    that flashClose cancels pending position orders before market-closing,
    which could remove the protective stop before flat status is confirmed.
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
    open_positions = []
    for row in positions:
        try:
            quantity = Decimal(str(row.get("position", "0")))
        except Exception as exc:
            raise PositionManagementError("Malformed position quantity; refusing management") from exc
        if not quantity.is_finite() or quantity < 0:
            raise PositionManagementError("Invalid position quantity; refusing management")
        if quantity > 0:
            open_positions.append(row)

    if not open_positions:
        save_position_state(state_path, None)
        return {
            "position_open": False,
            "daily_net_pnl_usdt": daily_net_pnl(daily),
            "daily_loss_limit_hit": limit_hit,
            "new_entries_allowed": not limit_hit,
        }
    if len(open_positions) != 1:
        raise PositionManagementError("More than one open position found; maximum-one-position invariant violated")

    position = open_positions[0]
    symbol = str(position.get("symbol", ""))
    side = str(position.get("side", "")).upper()
    if not symbol or side not in {"LONG", "SHORT"}:
        raise PositionManagementError("Open position identity is malformed")
    if position.get("marginType") != "ISOLATED":
        raise PositionManagementError("Open position is not ISOLATED; refusing trailing-stop management")

    state = load_position_state(state_path)
    if state is None:
        raise PositionManagementError(
            "Open position has no valid persisted peak/stop state; keep exchange stop intact and reconcile manually"
        )
    if state.get("symbol") != symbol or state.get("side") != side:
        raise PositionManagementError("Persisted position identity differs from exchange position")

    try:
        quantity = Decimal(str(position["position"]))
        entry = Decimal(str(position["avgPrice"]))
        position_value = Decimal(str(position["positionValue"]))
        margin = Decimal(str(position["margin"]))
        unrealized = Decimal(str(position["unrealizedPnL"]))
        if any(not value.is_finite() for value in (quantity, entry, position_value, margin, unrealized)):
            raise ValueError("non-finite position metric")
        if quantity <= 0 or entry <= 0 or position_value <= 0 or margin <= 0:
            raise ValueError("non-positive position metric")
        # Use actual allocated isolated margin, not configured nominal leverage.
        effective_leverage = position_value / margin
        if not effective_leverage.is_finite() or effective_leverage < 1:
            raise ValueError("invalid effective leverage derived from position value / margin")
    except (KeyError, ValueError, ArithmeticError) as exc:
        raise PositionManagementError(f"Position ROI inputs are incomplete or invalid: {exc}") from exc

    # Toobit's position margin and unrealized PnL are the account's live
    # isolated-position values; ROI is expressed as a percentage of margin.
    current_roi = unrealized / margin * Decimal("100")
    updated = update_position_peak(state, current_roi)
    stop_advanced = Decimal(updated["stop_roi_percent"]) > Decimal(state["stop_roi_percent"])

    # Verify the effective exchange-side stop on every manager cycle, not only
    # when a new ROI milestone is reached.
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
        raise PositionManagementError("Exactly one active Mark Price protective stop is required")
    active_stop = active_stops[0]
    try:
        active_stop_price = Decimal(str(active_stop["stopPrice"]))
        active_stop_qty = Decimal(str(active_stop.get("origQty", "0")))
    except Exception as exc:
        raise PositionManagementError("Active protective stop price/quantity is malformed") from exc
    if not active_stop_price.is_finite() or active_stop_price <= 0:
        raise PositionManagementError("Active Mark Price stop price is invalid")
    if not active_stop_qty.is_finite() or active_stop_qty < 0:
        raise PositionManagementError("Active Mark Price stop quantity is invalid")
    if active_stop_qty != 0 and active_stop_qty < quantity:
        raise PositionManagementError("Active Mark Price stop does not cover the entire live position")
    current_mark = client.get_mark_price(symbol)
    if not limit_hit and (
        (side == "LONG" and active_stop_price >= current_mark)
        or (side == "SHORT" and active_stop_price <= current_mark)
    ):
        raise PositionManagementError("Active Mark Price stop is on the wrong side of current Mark Price")

    contract = client.get_contract(symbol)
    filters = contract.get("filters", [])
    price_filters = [item for item in filters if item.get("filterType") == "PRICE_FILTER"]
    if len(price_filters) != 1:
        raise PositionManagementError("Missing or ambiguous PRICE_FILTER; protective stop not amended")
    tick = Decimal(str(price_filters[0].get("tickSize", "0")))
    if not tick.is_finite() or tick <= 0:
        raise PositionManagementError("Invalid PRICE_FILTER tick size")
    raw_stop = stop_price_from_entry(entry, effective_leverage, side, updated["stop_roi_percent"])
    rounding = ROUND_CEILING if side == "LONG" else ROUND_FLOOR
    desired_stop = (raw_stop / tick).to_integral_value(rounding=rounding) * tick
    # Never replace a more protective manually/exchange-adjusted stop with a looser one.
    needs_repair = (
        desired_stop > active_stop_price if side == "LONG" else desired_stop < active_stop_price
    )
    if needs_repair:
        if (side == "LONG" and desired_stop >= current_mark) or (
            side == "SHORT" and desired_stop <= current_mark
        ):
            if not limit_hit:
                raise PositionManagementError("Required Mark Price stop is already crossed; manual/urgent reconciliation required")
        else:
            protection = client.set_position_stop_loss(
                symbol, side, desired_stop, trigger_by="MARK_PRICE"
            )
            if protection.get("verified") is not True:
                raise PositionManagementError("Updated Mark Price stop failed exchange read-back verification")
    updated["quantity_contracts"] = format(quantity, "f")
    updated["entry_price"] = format(entry, "f")
    # Persist every new peak, even when it has not crossed the next 64-point rung.
    updated["quantity_contracts"] = format(quantity, "f")
    updated["entry_price"] = format(entry, "f")
    save_position_state(state_path, updated)

    emergency_close = None
    if limit_hit:
        emergency_close = client.close_position_with_ioc_and_preserve_stop(
            symbol, side, allow_live_close=True,
        )
        if emergency_close.get("closed") is not True:
            raise PositionManagementError(
                "Daily loss threshold reached but emergency close was not confirmed; keep protective stop active"
            )
        remaining = [
            row for row in client.get_futures_positions(symbol=symbol, side=side)
            if row.get("symbol") == symbol and row.get("side") == side
            and Decimal(str(row.get("position", "0"))) > 0
        ]
        if remaining:
            raise PositionManagementError(
                "Emergency close reported success but exchange still shows an open position"
            )
        save_position_state(state_path, None)
        refreshed = client.get_daily_risk_snapshot(timestamp_ms=int(time.time() * 1000))
        daily = update_daily_snapshot(daily, **refreshed)
        save_daily_state(daily_path, daily)
        return {
            "position_open": False,
            "symbol": symbol,
            "side": side,
            "daily_net_pnl_usdt": daily_net_pnl(daily),
            "daily_loss_limit_hit": True,
            "new_entries_allowed": False,
            "emergency_close": emergency_close,
            "protective_stop_canceled_after_flat": True,
        }

    return {
        "position_open": True,
        "symbol": symbol,
        "side": side,
        "current_roi_percent": current_roi,
        "peak_roi_percent": Decimal(updated["peak_roi_percent"]),
        "stop_roi_percent": Decimal(updated["stop_roi_percent"]),
        "stop_advanced": stop_advanced,
        "daily_net_pnl_usdt": daily_net_pnl(daily),
        "daily_loss_limit_hit": limit_hit,
        "new_entries_allowed": not limit_hit,
        "controlled_close_required": limit_hit,
        "protective_stop_preserved": True,
    }
