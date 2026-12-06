"""Durable, strategy-owned state for Ensemble Trend Following."""
from __future__ import annotations
import json, os
from pathlib import Path
from typing import Any

VERSION = 1

def empty_state() -> dict[str, Any]:
    return {"version": VERSION, "last_processed_session_ms": 0, "positions": {}}

def _validate(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("version") != VERSION:
        raise ValueError("unsupported Ensemble state version")
    last = int(payload.get("last_processed_session_ms", 0))
    rows = payload.get("positions")
    if last < 0 or not isinstance(rows, dict):
        raise ValueError("malformed Ensemble state")
    clean = {}
    for key, row in rows.items():
        if not isinstance(row, dict):
            raise ValueError("malformed Ensemble position")
        symbol, side = row.get("symbol"), row.get("side")
        if not isinstance(symbol, str) or not symbol or side not in {"LONG", "SHORT"} or key != f"{symbol}|{side}":
            raise ValueError("invalid Ensemble position ownership key")
        qty, entry = float(row["quantity_contracts"]), float(row["entry_price"])
        if not (qty > 0 and entry > 0):
            raise ValueError("invalid Ensemble position quantity or entry")
        clean[key] = dict(row)
    return {"version": VERSION, "last_processed_session_ms": last, "positions": clean}

def load_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    try:
        return _validate(json.loads(Path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return empty_state()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"cannot safely load Ensemble state: {exc}") from exc

def save_state(path: str | os.PathLike[str], state: dict[str, Any]) -> None:
    clean = _validate(state)
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(json.dumps(clean, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, dest)
