"""Persistent per-position peak ROI state; no exchange actions are performed."""
from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

VERSION = 2
LEGACY_VERSION = 1


def _d(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def position_key(symbol: str, side: str) -> str:
    normalized_side = side.upper() if isinstance(side, str) else ""
    if not isinstance(symbol, str) or not symbol.strip() or normalized_side not in {"LONG", "SHORT"}:
        raise ValueError("invalid position identity")
    return f"{symbol}|{normalized_side}"


def _validate_position_state(state: Any) -> dict:
    if not isinstance(state, dict) or state.get("version") not in {VERSION, LEGACY_VERSION}:
        raise ValueError("unsupported or malformed position state")
    position_key(state.get("symbol"), state.get("side"))
    for field in ("quantity_contracts", "entry_price", "peak_roi_percent", "stop_roi_percent"):
        value = _d(state[field], field)
        if field in {"quantity_contracts", "entry_price"} and value <= 0:
            raise ValueError(f"{field} must be positive")
    if int(state.get("opened_at_ms", 0)) <= 0:
        raise ValueError("opened_at_ms must be positive")
    target_roi = _d(state.get("take_profit_roi_percent", "32"), "take_profit_roi_percent")
    stop_price = _d(state["stop_loss_price"], "stop_loss_price") if state.get("stop_loss_price") is not None else None
    target_price = _d(state["take_profit_price"], "take_profit_price") if state.get("take_profit_price") is not None else None
    if (stop_price is None) != (target_price is None):
        raise ValueError("adaptive stop and target prices must be supplied together")
    if stop_price is not None and (stop_price <= 0 or target_price <= 0):
        raise ValueError("adaptive stop and target prices must be positive")
    if target_roi <= 0:
        raise ValueError("take_profit_roi_percent must be positive")
    normalized = dict(state)
    normalized["version"] = VERSION
    normalized["side"] = state["side"].upper()
    normalized["take_profit_roi_percent"] = format(target_roi, "f")
    normalized["stop_loss_enabled"] = bool(state.get("stop_loss_enabled", True))
    if stop_price is not None:
        normalized["stop_loss_price"] = format(stop_price, "f")
        normalized["take_profit_price"] = format(target_price, "f")
    return normalized


def load_position_states(path: str | os.PathLike[str]) -> dict[str, dict]:
    """Load every position's independent trailing state, migrating legacy v1 in memory."""
    destination = Path(path)
    if not destination.exists():
        return {}
    try:
        payload = json.loads(destination.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("position state root must be an object")
        if payload.get("version") == LEGACY_VERSION:
            legacy = _validate_position_state(payload)
            return {position_key(legacy["symbol"], legacy["side"]): legacy}
        if payload.get("version") != VERSION or not isinstance(payload.get("positions"), dict):
            raise ValueError("unsupported or malformed multi-position state")
        result: dict[str, dict] = {}
        for key, raw_state in payload["positions"].items():
            state = _validate_position_state(raw_state)
            expected_key = position_key(state["symbol"], state["side"])
            if key != expected_key or key in result:
                raise ValueError("position state key/identity mismatch or duplicate")
            result[key] = state
        return result
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
        raise ValueError(f"cannot safely load persisted position states: {exc}") from exc


def load_position_state(path: str | os.PathLike[str]) -> dict | None:
    """Backward-compatible single-position reader; returns None for multi-position files."""
    try:
        states = load_position_states(path)
    except ValueError:
        return None
    return next(iter(states.values())) if len(states) == 1 else None


def create_position_state(
    *, symbol: str, side: str, quantity_contracts: Any,
    entry_price: Any, opened_at_ms: int, initial_peak_roi_percent: Any = "0",
    target_roi_percent: Any = "32", stop_loss_enabled: bool = True,
    stop_loss_price: Any | None = None, take_profit_price: Any | None = None,
) -> dict:
    normalized_side = side.upper() if isinstance(side, str) else ""
    quantity = _d(quantity_contracts, "quantity_contracts")
    entry = _d(entry_price, "entry_price")
    peak = _d(initial_peak_roi_percent, "initial_peak_roi_percent")
    target = _d(target_roi_percent, "target_roi_percent")
    stop_px = _d(stop_loss_price, "stop_loss_price") if stop_loss_price is not None else None
    target_px = _d(take_profit_price, "take_profit_price") if take_profit_price is not None else None
    if (stop_px is None) != (target_px is None):
        raise ValueError("adaptive stop and target prices must be supplied together")
    if stop_px is not None:
        if stop_px <= 0 or target_px <= 0:
            raise ValueError("adaptive stop and target prices must be positive")
        if (normalized_side == "LONG" and not stop_px < entry < target_px) or (
            normalized_side == "SHORT" and not target_px < entry < stop_px
        ):
            raise ValueError("adaptive stop/target do not bracket the entry in the correct direction")
    if target <= 0:
        raise ValueError("take_profit_roi_percent must be positive")
    if not symbol or normalized_side not in {"LONG", "SHORT"} or quantity <= 0 or entry <= 0 or int(opened_at_ms) <= 0:
        raise ValueError("invalid open position identity or values")
    return {
        "version": VERSION, "symbol": symbol, "side": normalized_side,
        "quantity_contracts": format(quantity, "f"),
        "entry_price": format(entry, "f"),
        "opened_at_ms": int(opened_at_ms),
        "peak_roi_percent": format(peak, "f"),
        "stop_roi_percent": "-32" if stop_loss_enabled else "0",
        "stop_loss_enabled": bool(stop_loss_enabled),
        "take_profit_roi_percent": format(target, "f"),
        **({"stop_loss_price": format(stop_px, "f"), "take_profit_price": format(target_px, "f")} if stop_px is not None else {}),
    }

def update_position_peak(state: dict, current_roi_percent: Any) -> dict:
    """Track the historical peak, but advance the stop only from this run's ROI.

    A stop milestone missed because ROI faded before a manager run is not
    retroactively applied. Once advanced, the stop milestone never moves back.
    """
    current = _d(current_roi_percent, "current_roi_percent")
    peak = _d(state["peak_roi_percent"], "peak_roi_percent")
    updated = dict(state)
    if current > peak:
        updated["peak_roi_percent"] = format(current, "f")

    if current < 64:
        target_stop_roi = Decimal("-32")
    else:
        milestones = (current / Decimal("64")).to_integral_value(rounding="ROUND_FLOOR")
        target_stop_roi = (milestones - 1) * Decimal("64")

    existing_stop_roi = _d(state["stop_roi_percent"], "stop_roi_percent")
    # Never loosen an already improved stop, even if current ROI later falls.
    updated["stop_roi_percent"] = format(max(existing_stop_roi, target_stop_roi), "f")
    return updated


def save_position_states(path: str | os.PathLike[str], states: dict[str, dict] | None) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not states:
        if destination.exists():
            destination.unlink()
        return
    normalized: dict[str, dict] = {}
    for key, raw_state in states.items():
        state = _validate_position_state(raw_state)
        expected_key = position_key(state["symbol"], state["side"])
        if key != expected_key or key in normalized:
            raise ValueError("position state key/identity mismatch or duplicate")
        normalized[key] = state
    payload = {"version": VERSION, "positions": normalized}
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, destination)


def save_position_state(path: str | os.PathLike[str], state: dict | None) -> None:
    """Backward-compatible writer; a non-null state upserts without erasing other positions."""
    if state is None:
        save_position_states(path, {})
        return
    normalized = _validate_position_state(state)
    states = load_position_states(path)
    states[position_key(normalized["symbol"], normalized["side"])] = normalized
    save_position_states(path, states)


def remove_position_state(path: str | os.PathLike[str], symbol: str, side: str) -> None:
    states = load_position_states(path)
    states.pop(position_key(symbol, side), None)
    save_position_states(path, states)
