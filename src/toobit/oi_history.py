"""Validated persistence and comparison helpers for sampled Open Interest data."""
from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

D = Decimal
HISTORY_VERSION = 1
RETENTION_MS = 30 * 60 * 1000
TARGET_WINDOWS_MS = {"5m": 5 * 60 * 1000, "15m": 15 * 60 * 1000}


def _positive_decimal(value: Any) -> Decimal:
    try:
        result = D(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("invalid open-interest size") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError("open-interest size must be finite and positive")
    return result


def load_history(path: str | os.PathLike[str]) -> list[dict]:
    """Load history; missing/corrupt state is a warm-up, never a trading failure."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if payload.get("version") != HISTORY_VERSION or not isinstance(payload.get("samples"), list):
            return []
        valid = []
        for row in payload["samples"]:
            if not isinstance(row, dict):
                continue
            try:
                symbol = row["symbol"]
                timestamp = int(row["timestamp_ms"])
                size = _positive_decimal(row["size"])
                if not isinstance(symbol, str) or not symbol.strip() or timestamp <= 0:
                    continue
                valid.append({"symbol": symbol, "timestamp_ms": timestamp, "size": format(size, "f")})
            except (KeyError, TypeError, ValueError):
                continue
        return valid
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def add_sample(
    history: list[dict], *, symbol: str, size: Any, timestamp_ms: int,
    now_ms: int | None = None,
) -> list[dict]:
    """Append a validated sample, de-duplicate, and retain only the recent window."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol is required")
    timestamp = int(timestamp_ms)
    if timestamp <= 0:
        raise ValueError("sample timestamp must be positive")
    quantity = _positive_decimal(size)
    cutoff = (int(now_ms) if now_ms is not None else timestamp) - RETENTION_MS
    rows = [
        row for row in history
        if isinstance(row, dict)
        and int(row.get("timestamp_ms", 0)) >= cutoff
        and not (row.get("symbol") == symbol and int(row.get("timestamp_ms", 0)) == timestamp)
    ]
    rows.append({"symbol": symbol, "timestamp_ms": timestamp, "size": format(quantity, "f")})
    rows.sort(key=lambda row: (row["symbol"], row["timestamp_ms"]))
    return rows


def percentage_change(
    history: list[dict], *, symbol: str, current_size: Any, now_ms: int,
    window: str, tolerance_ms: int = 120_000,
) -> Decimal | None:
    """Compare with the closest prior sample around the requested 5m/15m time."""
    if window not in TARGET_WINDOWS_MS:
        raise ValueError("unsupported Open Interest comparison window")
    current = _positive_decimal(current_size)
    target = int(now_ms) - TARGET_WINDOWS_MS[window]
    eligible = []
    for row in history:
        if row.get("symbol") != symbol:
            continue
        try:
            stamp = int(row["timestamp_ms"])
            old = _positive_decimal(row["size"])
        except (KeyError, TypeError, ValueError):
            continue
        age = int(now_ms) - stamp
        if stamp < int(now_ms) and abs(stamp - target) <= tolerance_ms:
            eligible.append((abs(stamp - target), old))
    if not eligible:
        return None
    previous = min(eligible, key=lambda item: item[0])[1]
    return (current / previous - D("1")) * D("100")


def save_history(path: str | os.PathLike[str], history: list[dict]) -> None:
    """Atomically persist a compact JSON snapshot for the next workflow run."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": HISTORY_VERSION, "samples": history}
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.replace(temporary, destination)
