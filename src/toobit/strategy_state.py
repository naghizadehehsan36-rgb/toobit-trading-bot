"""Persistent state for the daily Supertrend + Bollinger portfolio."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

VERSION = 1


def empty_state() -> dict[str, Any]:
    return {"version": VERSION, "last_processed_session_ms": 0, "positions": {}}


def load_strategy_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    destination = Path(path)
    if not destination.exists():
        return empty_state()
    try:
        payload = json.loads(destination.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != VERSION:
            raise ValueError("unsupported strategy-state version")
        last = int(payload.get("last_processed_session_ms", 0))
        positions = payload.get("positions")
        if last < 0 or not isinstance(positions, dict):
            raise ValueError("malformed strategy-state root")
        normalized = {}
        for key, row in positions.items():
            if not isinstance(row, dict):
                raise ValueError("malformed strategy position")
            symbol = row.get("symbol")
            side = row.get("side")
            if not isinstance(symbol, str) or not symbol or side != "LONG":
                raise ValueError("invalid strategy position identity")
            if key != f"{symbol}|LONG":
                raise ValueError("strategy position key mismatch")
            quantity = float(row["quantity_contracts"])
            entry = float(row["entry_price"])
            if quantity <= 0 or entry <= 0:
                raise ValueError("strategy position quantity/entry must be positive")
            normalized[key] = dict(row)
        return {
            "version": VERSION,
            "last_processed_session_ms": last,
            "positions": normalized,
        }
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
        raise ValueError(f"cannot safely load strategy state: {exc}") from exc


def save_strategy_state(path: str | os.PathLike[str], state: dict[str, Any]) -> None:
    if not isinstance(state, dict) or state.get("version") != VERSION:
        raise ValueError("invalid strategy state")
    last = int(state.get("last_processed_session_ms", 0))
    positions = state.get("positions")
    if last < 0 or not isinstance(positions, dict):
        raise ValueError("invalid strategy-state fields")
    clean = {}
    for key, row in positions.items():
        if not isinstance(row, dict):
            raise ValueError("invalid strategy position")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol or row.get("side") != "LONG":
            raise ValueError("invalid strategy position identity")
        if key != f"{symbol}|LONG":
            raise ValueError("strategy position key mismatch")
        if float(row["quantity_contracts"]) <= 0 or float(row["entry_price"]) <= 0:
            raise ValueError("strategy position quantity/entry must be positive")
        clean[key] = dict(row)
    payload = {
        "version": VERSION,
        "last_processed_session_ms": last,
        "positions": clean,
    }
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, destination)
