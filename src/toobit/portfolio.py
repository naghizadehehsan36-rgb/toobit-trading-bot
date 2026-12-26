"""Live portfolio reconciliation for the daily Supertrend + Bollinger strategy.

The strategy is long-only, 1x, max 20% notional per asset, and max 1x
account-wide gross exposure. There are no fixed TP/SL orders: exits are
submitted when the completed daily signal becomes false.
"""
from __future__ import annotations

import os
import time
import uuid
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any

from .client import ToobitFuturesClient
from .daily_risk import (
    DEFAULT_DAILY_LOSS_LIMIT, daily_loss_limit_hit, daily_net_pnl,
    new_daily_state, update_daily_snapshot, utc_day_key,
)
from .scan import run_scan
from .sizing import contract_quantity_rules
from .strategy_state import load_strategy_state, save_strategy_state
from .position_state import load_position_states, save_position_states

D = Decimal


class OrderCapacityError(ValueError):
    """A deterministic pre-submit sizing rejection; no exchange order was sent."""


MAX_ASSET_WEIGHT = D("0.20")
MAX_GROSS_LEVERAGE = D("1.0")
REBALANCE_BUFFER = D("0.20")
BACKTEST_SLIPPAGE = D("0.00045")
STATE_PATH_DEFAULT = ".state/strategy_state.json"


def _d(value: Any, field: str) -> Decimal:
    try:
        result = D(str(value))
    except Exception as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def _open_positions(client: Any) -> list[dict[str, Any]]:
    rows = client.get_futures_positions()
    if not isinstance(rows, list):
        raise ValueError("positions response is not a list")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("malformed position row")
        qty = abs(_d(row.get("position", "0"), "position quantity"))
        if qty == 0:
            continue
        key = (str(row.get("symbol", "")), str(row.get("side", "")).upper())
        if not key[0] or key[1] not in {"LONG", "SHORT"} or key in seen:
            raise ValueError("invalid or duplicate open position identity")
        seen.add(key)
        result.append(row)
    return result


def _account_metrics(client: Any, positions: list[dict[str, Any]]) -> tuple[Decimal, Decimal]:
    balances = client.get_futures_balance()
    usdt = [row for row in balances if isinstance(row, dict) and row.get("coin") == "USDT"]
    if len(usdt) != 1 or "availableBalance" not in usdt[0]:
        raise ValueError("USDT futures balance is missing or ambiguous")
    available = _d(usdt[0]["availableBalance"], "available USDT balance")
    if available < 0:
        raise ValueError("available USDT balance cannot be negative")
    equity = None
    for field in ("equity", "accountEquity", "totalEquity", "balance", "walletBalance"):
        if usdt[0].get(field) is not None:
            equity = _d(usdt[0][field], field)
            if equity > 0:
                break
            equity = None
    if equity is None:
        used_margin = D("0")
        unrealized = D("0")
        for row in positions:
            if row.get("margin") is None or row.get("unrealizedPnL") is None:
                raise ValueError("balance response lacks equity and position margin/PnL fallback fields")
            used_margin += abs(_d(row["margin"], "position margin"))
            unrealized += _d(row["unrealizedPnL"], "unrealized PnL")
        equity = available + used_margin + unrealized
    if not equity.is_finite() or equity <= 0:
        raise ValueError("account equity must be positive")
    return equity, available


def _position_notional(client: Any, row: dict[str, Any]) -> Decimal:
    value = row.get("positionValue")
    if value is not None:
        notional = abs(_d(value, "position value"))
        if notional > 0:
            return notional
    symbol = str(row["symbol"])
    contract = client.get_contract(symbol)
    mark = _d(client.get_mark_price(symbol), "mark price")
    quantity = abs(_d(row["position"], "position quantity"))
    multiplier = _d(contract["contractMultiplier"], "contract multiplier")
    return quantity * multiplier * mark


def _gross_exposure(client: Any, positions: list[dict[str, Any]]) -> Decimal:
    return sum((_position_notional(client, row) for row in positions), D("0"))


def _bot_managed_positions(positions, *, supertrend_state=None, ensemble_state=None):
    """Return only positions owned by the active strategy/account.

    The legacy dual-account mode may explicitly request both states. In the
    isolated three-subaccount runner, TOOBIT_STRATEGY_ID selects exactly one
    owner namespace; the other strategy's state is never loaded or counted.
    """
    active_strategy = os.getenv("TOOBIT_STRATEGY_ID", "").strip()
    if active_strategy == "supertrend_bollinger":
        if supertrend_state is None:
            super_path = (
                os.getenv("TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH")
                or os.getenv("TOOBIT_STRATEGY_STATE_PATH")
                or STATE_PATH_DEFAULT
            )
            supertrend_state = load_strategy_state(super_path)
        owned_keys = set(supertrend_state.get("positions", {}))
    elif active_strategy == "ensemble_trend_following":
        if ensemble_state is None:
            from .ensemble_state import load_state as load_ensemble_state
            ensemble_path = (
                os.getenv("TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH")
                or os.getenv("TOOBIT_STRATEGY_STATE_PATH")
                or ".state/strategies/ensemble_trend_following.json"
            )
            ensemble_state = load_ensemble_state(ensemble_path)
        owned_keys = set(ensemble_state.get("positions", {}))
    else:
        if supertrend_state is None:
            super_path = (
                os.getenv("TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH")
                or os.getenv("TOOBIT_STRATEGY_STATE_PATH")
                or STATE_PATH_DEFAULT
            )
            supertrend_state = load_strategy_state(super_path)
        if ensemble_state is None:
            from .ensemble_state import load_state as load_ensemble_state
            ensemble_path = (
                os.getenv("TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH")
                or ".state/strategies/ensemble_trend_following.json"
            )
            ensemble_state = load_ensemble_state(ensemble_path)
        owned_keys = set(supertrend_state.get("positions", {}))
        owned_keys.update(ensemble_state.get("positions", {}))
    return [
        row for row in positions
        if str(row["symbol"]) + "|" + str(row["side"]).upper() in owned_keys
    ]

def _bot_gross_exposure(client, positions, *, supertrend_state=None, ensemble_state=None):
    """Gross notional for bot-owned positions only."""
    owned = _bot_managed_positions(positions, supertrend_state=supertrend_state, ensemble_state=ensemble_state)
    return _gross_exposure(client, owned)

def _ensure_isolated_1x(client: Any, symbol: str) -> dict[str, Any]:
    account = client.get_account_leverage(symbol)
    if account.get("marginType") != "ISOLATED":
        client.ensure_isolated_margin(symbol)
        account = client.get_account_leverage(symbol)
    if account.get("marginType") != "ISOLATED":
        raise RuntimeError(f"{symbol} isolated margin could not be verified")
    leverage = int(account.get("leverage", 0))
    if leverage != 1:
        client._assert_no_open_contract_activity(symbol)
        client.set_leverage(symbol, 1)
        account = client.get_account_leverage(symbol)
    if account.get("marginType") != "ISOLATED" or int(account.get("leverage", 0)) != 1:
        raise RuntimeError(f"{symbol} 1x isolated leverage could not be verified")
    return account


def _quantity_for_notional(
    client: Any, symbol: str, notional: Decimal, price: Decimal,
    *, max_notional: Decimal | None = None,
) -> Decimal:
    """Round down normally; upsize to exchange minimum only inside explicit capacity."""
    contract = client.get_contract(symbol)
    minimum, step = contract_quantity_rules(contract)
    multiplier = _d(contract["contractMultiplier"], "contract multiplier")
    minimum_valid = (minimum / step).to_integral_value(rounding="ROUND_CEILING") * step
    minimum_notional = minimum_valid * price * multiplier
    allowed_notional = notional if max_notional is None else max_notional
    raw = notional / (price * multiplier)
    quantity = (raw / step).to_integral_value(rounding=ROUND_DOWN) * step
    if quantity < minimum_valid:
        if minimum_notional > allowed_notional:
            raise OrderCapacityError(
                f"{symbol} minimum order needs {minimum_notional} USDT, "
                f"but only {allowed_notional} USDT fits remaining gross/margin capacity"
            )
        quantity = minimum_valid
    return quantity


def _find_position(positions: list[dict[str, Any]], symbol: str) -> dict[str, Any] | None:
    matches = [row for row in positions if row.get("symbol") == symbol]
    if len(matches) > 1:
        raise ValueError(f"multiple open position sides found for {symbol}; portfolio is ambiguous")
    return matches[0] if matches else None


def _persist_open_position(client: Any, state: dict[str, Any], symbol: str) -> dict[str, Any]:
    rows = _open_positions(client)
    matching = [row for row in rows if row.get("symbol") == symbol and row.get("side") == "LONG"]
    if len(matching) != 1:
        raise RuntimeError(
            f"IOC fill may exist for {symbol}, but exactly one LONG position could not be reconciled; do not retry"
        )
    row = matching[0]
    qty = abs(_d(row["position"], "filled position quantity"))
    entry = _d(row["avgPrice"], "average entry price")
    leverage = _d(row.get("leverage", "0"), "confirmed position leverage")
    if qty <= 0 or entry <= 0:
        raise RuntimeError(f"invalid reconciled position values for {symbol}")
    if row.get("marginType") != "ISOLATED" or leverage != D("1"):
        try:
            client.flash_close_position(symbol, "LONG")
            client.cancel_position_exit_orders(symbol, "LONG")
        except Exception as close_error:
            raise RuntimeError(
                f"CRITICAL: {symbol} opened without confirmed 1x isolated margin and automatic close failed: {close_error}"
            ) from close_error
        raise RuntimeError(f"{symbol} entry was closed because 1x ISOLATED position settings were not confirmed")
    key = f"{symbol}|LONG"
    previous = state["positions"].get(key, {})
    state["positions"][key] = {
        "symbol": symbol,
        "side": "LONG",
        "quantity_contracts": format(qty, "f"),
        "entry_price": format(entry, "f"),
        "opened_at_ms": int(previous.get("opened_at_ms") or time.time() * 1000),
    }
    save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
    return row


def _recover_pending_strategy_orders(client: Any, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Recover strategy-owned IOC entries after an interrupted process.

    A pending intent is never resubmitted. The exchange order is queried by
    its persisted clientOrderId; unresolved lookups fail closed.
    """
    recovered: list[dict[str, Any]] = []
    for client_id, pending in list(state.get("pending_orders", {}).items()):
        order = client.get_regular_order(client_order_id=client_id)
        if (order.get("clientOrderId") != client_id
                or order.get("symbol") != pending["symbol"]
                or order.get("positionSide") != "LONG"
                or order.get("side") != "BUY"):
            raise RuntimeError(f"Pending Supertrend order identity mismatch: {client_id}")
        status = order.get("status")
        if status not in {"FILLED", "CANCELED", "REJECTED"}:
            client.cancel_regular_order(client_order_id=client_id)
            order = client.get_regular_order(client_order_id=client_id)
            if order.get("clientOrderId") != client_id or order.get("status") not in {"FILLED", "CANCELED", "REJECTED"}:
                raise RuntimeError(f"Pending Supertrend order remains ambiguous: {client_id}")
            status = order.get("status")
        if order.get("type") != "LIMIT" or order.get("timeInForce") != "IOC":
            raise RuntimeError(f"Pending Supertrend order type mismatch: {client_id}")
        original = _d(order.get("origQty", "0"), "recovered original quantity")
        executed = _d(order.get("executedQty", "0"), "recovered executed quantity")
        expected = _d(pending.get("quantity_contracts", "0"), "pending quantity")
        if original != expected or executed < 0 or executed > original:
            raise RuntimeError(f"Pending Supertrend order quantity mismatch: {client_id}")
        if status == "FILLED" and executed != original:
            raise RuntimeError(f"Filled Supertrend order quantity is inconsistent: {client_id}")
        if executed > 0 and _d(order.get("avgPrice", "0"), "recovered average price") <= 0:
            raise RuntimeError(f"Pending Supertrend order fill price is invalid: {client_id}")
        if executed > 0:
            rows = _open_positions(client)
            matches = [row for row in rows if row.get("symbol") == pending["symbol"] and row.get("side") == "LONG"]
            if len(matches) != 1:
                raise RuntimeError(f"Filled Supertrend order has no unique exchange position: {client_id}")
            row = matches[0]
            key = f"{pending['symbol']}|LONG"
            state["positions"][key] = {
                "symbol": pending["symbol"], "side": "LONG",
                "quantity_contracts": format(_d(row["position"], "recovered position quantity"), "f"),
                "entry_price": format(_d(row["avgPrice"], "recovered average entry"), "f"),
                "opened_at_ms": int(pending.get("created_at_ms", time.time() * 1000)),
            }
        state["pending_orders"].pop(client_id, None)
        save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
        recovered.append({"client_order_id": client_id, "symbol": pending["symbol"],
                          "status": order.get("status"), "executed_quantity": executed})
    return recovered


def _submit_strategy_order(
    client: Any, state: dict[str, Any], symbol: str, notional: Decimal,
    *, is_add: bool = False, max_notional: Decimal | None = None,
) -> dict[str, Any]:
    if notional <= 0:
        raise ValueError("strategy order notional must be positive")
    rows = _open_positions(client)
    existing = _find_position(rows, symbol)
    if existing is not None and existing.get("side") != "LONG":
        raise RuntimeError(f"cannot add a LONG strategy order while {symbol} has an opposite-side position")
    if existing is not None:
        leverage = _d(existing.get("leverage", "0"), "position leverage")
        if leverage > D("1.02"):
            raise RuntimeError(f"{symbol} existing strategy position is not 1x; it must be closed before adding")
    mark = _d(client.get_mark_price(symbol), "mark price")
    quantity = _quantity_for_notional(client, symbol, notional, mark, max_notional=max_notional)
    # Do not mutate exchange margin/leverage settings for an order that cannot
    # satisfy the exchange minimum inside the strategy's remaining 1x capacity.
    if existing is None:
        _ensure_isolated_1x(client, symbol)
    client_id = "stbb-" + uuid.uuid4().hex[:24]
    state.setdefault("pending_orders", {})[client_id] = {
        "client_order_id": client_id, "symbol": symbol, "side": "LONG",
        "quantity_contracts": format(quantity, "f"),
        "notional_usdt": format(notional, "f"),
        "action": "ADD" if is_add else "ENTRY",
        "created_at_ms": int(time.time() * 1000),
    }
    save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
    order = client.place_ioc_limit_order(
        symbol=symbol,
        side="LONG",
        quantity_contracts=quantity,
        planned_total_risk_usdt=None,
        allow_live_order=True,
        max_slippage=BACKTEST_SLIPPAGE,
        enforce_daily_loss_limit=False,
        require_isolated_margin=True,
        client_order_id=client_id,
    )
    executed = _d(order.get("executedQuantity", "0"), "executed IOC quantity")
    if executed > 0:
        row = _persist_open_position(client, state, symbol)
        state["pending_orders"].pop(client_id, None)
        save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
        return {
            "symbol": symbol, "action": "ADD" if is_add else "ENTRY",
            "requested_notional_usdt": notional,
            "executed_quantity": executed,
            "average_entry_price": _d(order.get("averageFillPrice"), "average fill price"),
            "position_quantity": _d(row["position"], "position quantity"),
            "position_entry_price": _d(row["avgPrice"], "position average entry"),
            "order_status": order.get("status"),
        }
    state["pending_orders"].pop(client_id, None)
    save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
    return {
        "symbol": symbol, "action": "NOT_FILLED",
        "requested_notional_usdt": notional,
        "executed_quantity": D("0"),
        "order_status": order.get("status"),
    }


def _close_strategy_position(client: Any, state: dict[str, Any], symbol: str) -> dict[str, Any]:
    rows = _open_positions(client)
    row = _find_position(rows, symbol)
    if row is None:
        state["positions"].pop(f"{symbol}|LONG", None)
        save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
        return {"symbol": symbol, "closed": True, "already_flat": True}
    if row.get("side") != "LONG":
        raise RuntimeError(f"strategy-managed position {symbol} is not LONG")
    close = client.close_position_with_ioc_and_preserve_stop(
        symbol, "LONG", allow_live_close=True, require_stop=False,
        require_isolated=True, max_slippage=BACKTEST_SLIPPAGE,
    )
    if close.get("closed") is not True:
        raise RuntimeError(f"exchange did not confirm strategy exit for {symbol}")
    # Remove legacy protective orders only after exchange-confirmed flat state.
    client.cancel_position_exit_orders(symbol, "LONG")
    state["positions"].pop(f"{symbol}|LONG", None)
    save_strategy_state(os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT), state)
    return {"symbol": symbol, "closed": True, "exchange_result": close}


def _reconcile_legacy_positions(
    client: Any, positions: list[dict[str, Any]], strategy_state: dict[str, Any],
) -> list[dict[str, Any]]:
    """Do not silently adopt old momentum positions into the new strategy."""
    legacy_path = os.getenv("TOOBIT_POSITION_STATE_PATH", ".state/open_position.json")
    legacy_states = load_position_states(legacy_path)
    strategy_keys = set(strategy_state["positions"])
    still_open: list[dict[str, Any]] = []
    changed = False
    for key, legacy in list(legacy_states.items()):
        if key in strategy_keys:
            continue
        symbol = str(legacy["symbol"])
        side = str(legacy["side"]).upper()
        row = _find_position(positions, symbol)
        if row is not None:
            still_open.append({
                "symbol": symbol,
                "side": side,
                "reason": "legacy momentum position; not auto-adopted into the daily long-only strategy",
            })
            continue
        # The old position is confirmed flat. Only now clean up its stale exits/state.
        client.cancel_position_exit_orders(symbol, side)
        legacy_states.pop(key, None)
        changed = True
    if changed:
        save_position_states(legacy_path, legacy_states)
    return still_open


def _daily_loss_locked(client: Any, now_ms: int) -> tuple[bool, Decimal]:
    snapshot = client.get_daily_risk_snapshot(timestamp_ms=now_ms)
    daily = update_daily_snapshot(new_daily_state(utc_day_key(now_ms)), **snapshot)
    pnl = daily_net_pnl(daily)
    return daily_loss_limit_hit(daily, limit_usdt=DEFAULT_DAILY_LOSS_LIMIT), pnl


def _run_supertrend_bollinger_cycle(
    client: ToobitFuturesClient | None = None,
    *,
    allow_entries: bool = True,
    allow_exits: bool = True,
) -> dict[str, Any]:
    """Reconcile the entire backtested long-only portfolio against the latest daily close."""
    api = client or ToobitFuturesClient()
    scan = run_scan(api)
    session_end = int(scan["daily_session_end_ms"])
    state_path = os.getenv("TOOBIT_STRATEGY_STATE_PATH", STATE_PATH_DEFAULT)
    state = load_strategy_state(state_path)
    signals = {row["symbol"]: row for row in scan["all_symbol_signals"]}
    active_symbols = {row["symbol"] for row in scan["all_signal_candidates"]}
    result: dict[str, Any] = {
        "mode": "STRATEGY_SCAN_COMPLETE",
        "strategy": scan["strategy"],
        "daily_session_end_ms": session_end,
        "analyzed_contracts": scan["analyzed_contracts"],
        "active_long_symbols": sorted(active_symbols),
        "active_long_count": len(active_symbols),
        "opened_positions": [],
        "closed_positions": [],
        "rebalanced_positions": [],
        "not_traded_opportunities": [],
        "external_positions": [],
        "entry_orders_sent": 0,
        "last_processed_session_ms": state["last_processed_session_ms"],
        "strategy_state_path": state_path,
        "portfolio_rules": scan["strategy_rules"]["portfolio"],
    }

    live = os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true"
    if not live:
        result["mode"] = "PREVIEW_ONLY"
        result["reason"] = "Live trading gate is closed; no exchange mutations were attempted"
        return result

    recovered_orders = _recover_pending_strategy_orders(api, state)
    result["recovered_orders"] = recovered_orders

    # Exit checks always run before considering new entries. Only positions
    # explicitly recorded in strategy_state.json are bot-managed by this strategy.
    positions = _open_positions(api)
    legacy_positions = _reconcile_legacy_positions(api, positions, state)
    result["legacy_positions_requiring_reconciliation"] = legacy_positions
    for key, position_state in list(state["positions"].items()):
        symbol = str(position_state["symbol"])
        signal = signals.get(symbol)
        position = _find_position(positions, symbol)
        if position is None:
            state["positions"].pop(key, None)
            # If a legacy exchange-side TP/SL survived a manual/triggered close,
            # remove it only after the exchange has confirmed the position is flat.
            api.cancel_position_exit_orders(symbol, "LONG")
            save_strategy_state(state_path, state)
            continue
        if not allow_exits:
            continue
        if position.get("side") != "LONG" or signal is None or not signal["long_signal"]:
            closed = _close_strategy_position(api, state, symbol)
            result["closed_positions"].append({
                **closed,
                "exit_reason": "daily Supertrend/Bollinger entry condition no longer holds",
            })
            positions = _open_positions(api)

    # A position-manager-only run never opens or rebalances. It only enforces
    # signal exits and returns after the reconciliation above.
    if not allow_entries:
        result["mode"] = "STRATEGY_EXIT_RECONCILIATION"
        result["open_position_count"] = len(_open_positions(api))
        result["strategy_managed_position_count"] = len(state["positions"])
        return result

    if legacy_positions:
        result["mode"] = "LEGACY_POSITIONS_BLOCKING_STRATEGY"
        result["reason"] = (
            "Existing positions from the previous momentum strategy must be closed or explicitly reconciled "
            "before the new strategy can open positions. They are left untouched."
        )
        result["open_position_count"] = len(_open_positions(api))
        return result

    auto_entry = os.getenv("TOOBIT_AUTO_ENTRY_ENABLED", "").lower() == "true"
    if not auto_entry:
        result["mode"] = "PREVIEW_ONLY"
        result["reason"] = "TOOBIT_AUTO_ENTRY_ENABLED is false; new entries/rebalances are disabled"
        result["open_position_count"] = len(_open_positions(api))
        return result

    if session_end <= int(state["last_processed_session_ms"]):
        result["mode"] = "NO_NEW_DAILY_SESSION"
        result["reason"] = "The latest completed daily session has already been processed"
        result["open_position_count"] = len(_open_positions(api))
        return result

    # No user-global daily-loss lock is applied here. This account runs only
    # Supertrend + Bollinger; its portfolio constraints come from its own
    # strategy specification (1x, 20% per asset, 100% gross, no fixed SL/TP).
    result["daily_loss_gate"] = "NOT_APPLIED"
    # The bot's 1x allocation counts only positions owned by either strategy.
    # Manual positions still consume available account margin but do not
    # consume bot-owned gross allocation and are never modified.
    positions = _open_positions(api)
    equity, available = _account_metrics(api, positions)
    gross = _bot_gross_exposure(api, positions, supertrend_state=state)
    result["account_equity_usdt"] = equity
    result["available_balance_usdt"] = available
    result["gross_exposure_before_usdt"] = gross
    result["gross_exposure_before_multiple"] = gross / equity
    result["account_total_gross_exposure_before_usdt"] = _gross_exposure(api, positions)

    for row in positions:
        key = f"{row['symbol']}|LONG"
        if key not in state["positions"]:
            result["external_positions"].append({
                "symbol": row["symbol"], "side": row["side"],
                "notional_usdt": _position_notional(api, row),
                "reason": "Untracked/manual position is excluded from bot-owned gross allocation and will not be modified",
            })

    # Hard bot-owned 1x ceiling takes precedence over the per-asset
    # rebalance buffer. If market movement has pushed gross exposure above
    # equity, reduce bot-managed positions first; unmanaged positions are
    # counted but never modified.
    if gross > equity:
        managed_rows = [
            row for row in positions
            if f"{row['symbol']}|LONG" in state["positions"] and row.get("side") == "LONG"
        ]
        managed_rows.sort(key=lambda row: _position_notional(api, row), reverse=True)
        for row in managed_rows:
            if gross <= equity:
                break
            closed = _close_strategy_position(api, state, str(row["symbol"]))
            result["closed_positions"].append({
                **closed, "exit_reason": "hard account-wide gross exposure exceeded 1x equity",
            })
            positions = _open_positions(api)
            gross = _bot_gross_exposure(api, positions, supertrend_state=state)

    target_weight = min(MAX_ASSET_WEIGHT, D("1") / D(len(active_symbols))) if active_symbols else D("0")
    result["target_weight_per_active_symbol"] = target_weight

    for symbol in sorted(active_symbols):
        positions = _open_positions(api)
        current = _find_position(positions, symbol)
        key = f"{symbol}|LONG"
        managed = key in state["positions"]
        if current is not None and not managed:
            result["not_traded_opportunities"].append({
                "symbol": symbol, "reason": "An untracked/manual position already exists; no duplicate exposure opened",
            })
            continue

        if current is not None and current.get("side") != "LONG":
            if managed:
                closed = _close_strategy_position(api, state, symbol)
                result["closed_positions"].append({
                    **closed, "exit_reason": "strategy is long-only; opposite-side position closed",
                })
            else:
                result["not_traded_opportunities"].append({
                    "symbol": symbol, "reason": "Opposite-side external position prevents strategy entry",
                })
                continue
            current = None

        equity, available = _account_metrics(api, positions)
        gross = _bot_gross_exposure(api, positions, supertrend_state=state)
        target_notional = equity * target_weight
        if current is not None:
            current_leverage = _d(current.get("leverage", "0"), "position leverage")
            if current_leverage > D("1.02"):
                _close_strategy_position(api, state, symbol)
                result["closed_positions"].append({
                    "symbol": symbol, "closed": True,
                    "exit_reason": "strategy requires 1x leverage; existing position exceeded 1x",
                })
                current = None
                positions = _open_positions(api)
                equity, available = _account_metrics(api, positions)
                gross = _bot_gross_exposure(api, positions, supertrend_state=state)
        if current is not None:
            current_notional = _position_notional(api, current)
            current_weight = current_notional / equity
            if current_weight > target_weight * (D("1") + REBALANCE_BUFFER):
                # The research replay moves an overweight name to the lower
                # 20% buffer edge. Close/reopen is used because Toobit's
                # verified bot API does not expose a safe partial-reduce helper.
                _close_strategy_position(api, state, symbol)
                positions = _open_positions(api)
                equity, available = _account_metrics(api, positions)
                gross = _bot_gross_exposure(api, positions, supertrend_state=state)
                reduced_target = min(MAX_ASSET_WEIGHT, target_weight * (D("1") - REBALANCE_BUFFER)) * equity
                desired = min(reduced_target, max(D("0"), equity * MAX_GROSS_LEVERAGE - gross),
                               available * D("0.95"))
                if desired > 0:
                    try:
                        opened = _submit_strategy_order(api, state, symbol, desired)
                    except OrderCapacityError as exc:
                        result["not_traded_opportunities"].append({
                            "symbol": symbol, "reason": str(exc),
                            "action": "REBALANCE_REENTRY_SKIPPED",
                        })
                    else:
                        if opened["executed_quantity"] > 0:
                            result["rebalanced_positions"].append(opened)
                            result["entry_orders_sent"] += 1
                        else:
                            result["not_traded_opportunities"].append({
                                "symbol": symbol, "reason": "IOC rebalance order was not filled",
                            })
                else:
                    result["not_traded_opportunities"].append({
                        "symbol": symbol, "reason": "No remaining 1x gross/available-margin capacity after reducing position",
                    })
            elif current_weight < target_weight * (D("1") - REBALANCE_BUFFER):
                increased_target = min(MAX_ASSET_WEIGHT, target_weight * (D("1") + REBALANCE_BUFFER)) * equity
                delta = min(
                    max(D("0"), increased_target - current_notional),
                    max(D("0"), equity * MAX_GROSS_LEVERAGE - gross),
                    available * D("0.95"),
                )
                if delta > 0:
                    try:
                        added = _submit_strategy_order(api, state, symbol, delta, is_add=True)
                    except OrderCapacityError as exc:
                        result["not_traded_opportunities"].append({
                            "symbol": symbol, "reason": str(exc), "action": "ADD_SKIPPED",
                        })
                    else:
                        if added["executed_quantity"] > 0:
                            result["rebalanced_positions"].append(added)
                            result["entry_orders_sent"] += 1
                        else:
                            result["not_traded_opportunities"].append({
                                "symbol": symbol, "reason": "IOC add/rebalance order was not filled",
                            })
            continue

        # New position: target the exact equal-weight portfolio allocation,
        # capped by 20% per coin, remaining gross exposure, and free margin.
        notional = min(
            target_notional,
            max(D("0"), equity * MAX_GROSS_LEVERAGE - gross),
            available * D("0.95"),
        )
        if notional <= 0:
            result["not_traded_opportunities"].append({
                "symbol": symbol, "reason": "No remaining bot-owned 1x allocation or available account margin",
            })
            continue
        try:
            opened = _submit_strategy_order(
                api, state, symbol, notional,
                max_notional=min(max(D("0"), equity * MAX_GROSS_LEVERAGE - gross), available * D("0.95")),
            )
            if opened["executed_quantity"] > 0:
                result["opened_positions"].append(opened)
                result["entry_orders_sent"] += 1
            else:
                result["not_traded_opportunities"].append({
                    "symbol": symbol, "reason": "IOC entry was not filled",
                })
        except OrderCapacityError as exc:
            # This rejection is raised before an exchange order is submitted:
            # skip only this symbol and continue with other valid candidates.
            result["not_traded_opportunities"].append({
                "symbol": symbol, "reason": str(exc), "action": "ENTRY_SKIPPED",
            })
            continue
        except Exception as exc:
            result["not_traded_opportunities"].append({
                "symbol": symbol,
                "reason": f"{type(exc).__name__}: {str(exc)[:180]}",
            })
            # Exchange/API/ambiguous failures still halt the cycle because
            # order outcome or account state may be uncertain.
            result["mode"] = "STRATEGY_EXECUTION_HALTED"
            result["fatal_error"] = f"Execution halted after {symbol}: {type(exc).__name__}: {str(exc)[:180]}"
            save_strategy_state(state_path, state)
            return result

    state["last_processed_session_ms"] = session_end
    save_strategy_state(state_path, state)
    result["last_processed_session_ms"] = session_end
    result["open_position_count"] = len(_open_positions(api))
    result["strategy_managed_position_count"] = len(state["positions"])
    final_positions = _open_positions(api)
    result["gross_exposure_after_usdt"] = _bot_gross_exposure(api, final_positions, supertrend_state=state)
    result["account_total_gross_exposure_after_usdt"] = _gross_exposure(api, final_positions)
    result["gross_exposure_after_multiple"] = (
        result["gross_exposure_after_usdt"] / result.get("account_equity_usdt", D("1"))
        if result.get("account_equity_usdt") else None
    )
    result["mode"] = result.get("mode") or "STRATEGY_PORTFOLIO_RECONCILED"
    if result["mode"] == "STRATEGY_SCAN_COMPLETE":
        result["mode"] = "STRATEGY_PORTFOLIO_RECONCILED"
    return result


# Every scheduled cycle runs both strategy engines. Calls are deliberately sequential:
# Toobit account state is shared, so this avoids races while preserving independent
# signal/state/position ownership. Workflow-level concurrency also serializes jobs.
from threading import RLock
_CYCLE_LOCK = RLock()
STRATEGY_ORDER = ("supertrend_bollinger", "ensemble_trend_following")

def _shared_risk_assessment(client: Any) -> dict[str, Any]:
    """Shared gate: gross allocation is bot-owned; free margin is account-wide."""
    now_ms = int(time.time() * 1000)
    positions = _open_positions(client)
    equity, available = _account_metrics(client, positions)
    owned_positions = _bot_managed_positions(positions)
    gross = _gross_exposure(client, owned_positions)
    account_gross = _gross_exposure(client, positions)
    locked, pnl = _daily_loss_locked(client, now_ms)
    capacity = max(D("0"), equity * MAX_GROSS_LEVERAGE - gross)
    return {
        "entries_allowed": not locked,
        "daily_loss_locked": locked,
        "daily_net_pnl_usdt": pnl,
        "account_equity_usdt": equity,
        "available_balance_usdt": available,
        "gross_exposure_usdt": gross,
        "gross_exposure_multiple": gross / equity,
        "account_total_gross_exposure_usdt": account_gross,
        "account_total_gross_exposure_multiple": account_gross / equity,
        "manual_or_untracked_position_count": len(positions) - len(owned_positions),
        "gross_capacity_usdt": capacity,
        "new_risk_capacity_available": capacity > 0 and available > 0,
        "max_gross_exposure_multiple": MAX_GROSS_LEVERAGE,
    }
def run_portfolio_cycle(
    client: ToobitFuturesClient | None = None,
    *,
    allow_entries: bool = True,
    allow_exits: bool = True,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """Run both strategies on every cycle under one sequential shared risk gate.

    Passing strategy_id explicitly retains a single-strategy compatibility path
    for tests and controlled maintenance; scheduled workflows omit it.
    """
    from .strategies import load_builtin_strategies
    from .strategies.registry import get_strategy_executor

    api = client or ToobitFuturesClient()
    load_builtin_strategies()
    dual_enabled = strategy_id is None and os.getenv("TOOBIT_DUAL_STRATEGY_ENABLED", "").lower() == "true"
    if not dual_enabled:
        # Backward-compatible single-strategy path for tests and controlled maintenance.
        selected = (strategy_id or os.getenv("TOOBIT_STRATEGY_ID") or "supertrend_bollinger").strip()
        executor = get_strategy_executor(selected)
        state_env = "TOOBIT_STRATEGY_STATE_PATH"
        previous_state_path = os.environ.get(state_env)
        if selected == "supertrend_bollinger":
            selected_path = previous_state_path or STATE_PATH_DEFAULT
        else:
            selected_path = (os.getenv(f"TOOBIT_{selected.upper()}_STATE_PATH")
                             or f".state/strategies/{selected}.json")
        os.environ[state_env] = selected_path
        try:
            result = executor(api, allow_entries=allow_entries, allow_exits=allow_exits)
        finally:
            if previous_state_path is None:
                os.environ.pop(state_env, None)
            else:
                os.environ[state_env] = previous_state_path
        result.setdefault("strategy_id", selected)
        result.setdefault("strategy_state_path", selected_path)
        return result

    selected_ids = STRATEGY_ORDER
    combined: dict[str, Any] = {
        "mode": "DUAL_STRATEGY_CYCLE_COMPLETE",
        "strategies": [],
        "opened_positions": [],
        "closed_positions": [],
        "rebalanced_positions": [],
        "not_traded_opportunities": [],
        "entry_orders_sent": 0,
        "strategy_errors": [],
        "shared_risk_checks": [],
    }
    state_env = "TOOBIT_STRATEGY_STATE_PATH"
    previous_state_path = os.environ.get(state_env)
    super_owner_env = "TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH"
    ensemble_owner_env = "TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH"
    previous_super_owner_path = os.environ.get(super_owner_env)
    previous_ensemble_owner_path = os.environ.get(ensemble_owner_env)
    os.environ[super_owner_env] = previous_state_path or previous_super_owner_path or STATE_PATH_DEFAULT
    os.environ[ensemble_owner_env] = (previous_ensemble_owner_path or
                                      ".state/strategies/ensemble_trend_following.json")

    with _CYCLE_LOCK:
        for selected in selected_ids:
            # Assess the same live account after the preceding strategy has
            # finished. A failed/missing risk snapshot blocks entries, not exits.
            try:
                risk = _shared_risk_assessment(api)
                combined["shared_risk_checks"].append({"before_strategy": selected, **risk})
                strategy_entries = allow_entries and risk["entries_allowed"]
            except Exception as exc:
                risk = {"entries_allowed": False,
                        "error": f"{type(exc).__name__}: {str(exc)[:180]}"}
                combined["shared_risk_checks"].append({"before_strategy": selected, **risk})
                strategy_entries = False

            if selected == "supertrend_bollinger":
                selected_path = previous_state_path or STATE_PATH_DEFAULT
            else:
                selected_path = (
                    os.getenv(f"TOOBIT_{selected.upper()}_STATE_PATH")
                    or f".state/strategies/{selected}.json"
                )
            os.environ[state_env] = selected_path
            try:
                executor = get_strategy_executor(selected)
                result = executor(api, allow_entries=strategy_entries, allow_exits=allow_exits)
                if not isinstance(result, dict):
                    raise TypeError(f"{selected} executor returned a non-dict result")
                result.setdefault("strategy_id", selected)
                result.setdefault("strategy_state_path", selected_path)
            except Exception as exc:
                result = {
                    "strategy_id": selected,
                    "mode": "STRATEGY_ERROR",
                    "fatal_error": f"{type(exc).__name__}: {str(exc)[:220]}",
                }
                combined["strategy_errors"].append(result["fatal_error"])
            finally:
                if previous_state_path is None:
                    os.environ.pop(state_env, None)
                else:
                    os.environ[state_env] = previous_state_path

            combined["strategies"].append(result)
            for field in ("opened_positions", "closed_positions",
                          "rebalanced_positions", "not_traded_opportunities"):
                rows = result.get(field) or []
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, dict):
                            tagged = dict(row)
                            tagged.setdefault("strategy_id", selected)
                            combined[field].append(tagged)
            combined["entry_orders_sent"] += int(result.get("entry_orders_sent", 0) or 0)
            if result.get("fatal_error") and result["fatal_error"] not in combined["strategy_errors"]:
                combined["strategy_errors"].append(result["fatal_error"])

        # Final independent read-back gives one account-wide exposure report.
        try:
            combined["shared_risk_after_cycle"] = _shared_risk_assessment(api)
            combined["open_position_count"] = len(_open_positions(api))
        except Exception as exc:
            combined["shared_risk_after_cycle"] = {
                "entries_allowed": False,
                "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            }
            combined["strategy_errors"].append("Final shared-risk reconciliation failed")

    if previous_super_owner_path is None:
        os.environ.pop(super_owner_env, None)
    else:
        os.environ[super_owner_env] = previous_super_owner_path
    if previous_ensemble_owner_path is None:
        os.environ.pop(ensemble_owner_env, None)
    else:
        os.environ[ensemble_owner_env] = previous_ensemble_owner_path

    if combined["strategy_errors"]:
        combined["mode"] = "DUAL_STRATEGY_COMPLETED_WITH_ERRORS"
        combined["fatal_error"] = "; ".join(combined["strategy_errors"])
    return combined
