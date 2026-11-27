"""Persistent open-position peak ROI state; no exchange actions are performed."""
from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

VERSION = 1


def _d(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def load_position_state(path: str | os.PathLike[str]) -> dict | None:
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
        if state.get("version") != VERSION:
            return None
        if state.get("side") not in {"LONG", "SHORT"} or not isinstance(state.get("symbol"), str):
            return None
        for field in ("quantity_contracts", "entry_price", "peak_roi_percent"):
            if _d(state[field], field) <= 0 and field != "peak_roi_percent":
                return None
            _d(state[field], field)
        return state
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def create_position_state(
    *, symbol: str, side: str, quantity_contracts: Any,
    entry_price: Any, opened_at_ms: int, initial_peak_roi_percent: Any = "0",
) -> dict:
    normalized_side = side.upper() if isinstance(side, str) else ""
    quantity = _d(quantity_contracts, "quantity_contracts")
    entry = _d(entry_price, "entry_price")
    peak = _d(initial_peak_roi_percent, "initial_peak_roi_percent")
    if not symbol or normalized_side not in {"LONG", "SHORT"} or quantity <= 0 or entry <= 0 or int(opened_at_ms) <= 0:
        raise ValueError("invalid open position identity or values")
    return {
        "version": VERSION, "symbol": symbol, "side": normalized_side,
        "quantity_contracts": format(quantity, "f"),
        "entry_price": format(entry, "f"),
        "opened_at_ms": int(opened_at_ms),
        "peak_roi_percent": format(peak, "f"),
        "stop_roi_percent": "-32",
    }


def update_position_peak(state: dict, current_roi_percent: Any) -> dict:
    current = _d(current_roi_percent, "current_roi_percent")
    peak = _d(state["peak_roi_percent"], "peak_roi_percent")
    if current <= peak:
        return dict(state)
    updated = dict(state)
    updated["peak_roi_percent"] = format(current, "f")
    if current < 64:
        stop_roi = Decimal("-32")
    else:
        milestones = (current / Decimal("64")).to_integral_value(rounding="ROUND_FLOOR")
        stop_roi = (milestones - 1) * Decimal("64")
    updated["stop_roi_percent"] = format(stop_roi, "f")
    return updated


def save_position_state(path: str | os.PathLike[str], state: dict | None) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    if state is None:
        if destination.exists():
            destination.unlink()
        return
    temporary.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, destination)
