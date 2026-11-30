"""UTC daily loss accounting primitives; no exchange actions are performed."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Any

VERSION = 1
DEFAULT_DAILY_LOSS_LIMIT = Decimal("12.00")


def _d(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def utc_day_key(timestamp_ms: int) -> str:
    if int(timestamp_ms) <= 0:
        raise ValueError("timestamp_ms must be positive")
    return datetime.fromtimestamp(int(timestamp_ms) / 1000, tz=timezone.utc).date().isoformat()


def new_daily_state(day: str) -> dict:
    datetime.strptime(day, "%Y-%m-%d")
    return {
        "version": VERSION, "utc_day": day,
        "realized_pnl_usdt": "0", "unrealized_pnl_usdt": "0",
        "fees_usdt": "0", "funding_paid_usdt": "0",
        "processed_event_ids": [],
    }


def load_daily_state(path: str | os.PathLike[str], *, timestamp_ms: int) -> dict:
    day = utc_day_key(timestamp_ms)
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
        if state.get("version") != VERSION or state.get("utc_day") != day:
            return new_daily_state(day)
        for key in ("realized_pnl_usdt", "unrealized_pnl_usdt", "fees_usdt", "funding_paid_usdt"):
            _d(state[key], key)
        if not isinstance(state.get("processed_event_ids"), list):
            return new_daily_state(day)
        return state
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return new_daily_state(day)


def update_daily_snapshot(
    state: dict, *, realized_pnl_usdt: Any, unrealized_pnl_usdt: Any,
    fees_usdt: Any, funding_paid_usdt: Any,
) -> dict:
    """Replace account-derived daily totals; funding_paid may be negative when received."""
    updated = dict(state)
    updated["realized_pnl_usdt"] = format(_d(realized_pnl_usdt, "realized_pnl"), "f")
    updated["unrealized_pnl_usdt"] = format(_d(unrealized_pnl_usdt, "unrealized_pnl"), "f")
    updated["fees_usdt"] = format(_d(fees_usdt, "fees"), "f")
    updated["funding_paid_usdt"] = format(_d(funding_paid_usdt, "funding_paid"), "f")
    return updated


def daily_net_pnl(state: dict) -> Decimal:
    return (
        _d(state["realized_pnl_usdt"], "realized_pnl")
        + _d(state["unrealized_pnl_usdt"], "unrealized_pnl")
        - _d(state["fees_usdt"], "fees")
        - _d(state["funding_paid_usdt"], "funding_paid")
    )


def daily_loss_limit_hit(
    state: dict, *, limit_usdt: Decimal | str = DEFAULT_DAILY_LOSS_LIMIT
) -> bool:
    limit = _d(limit_usdt, "daily_loss_limit")
    if limit <= 0:
        raise ValueError("daily loss limit must be positive")
    return daily_net_pnl(state) <= -limit


def save_daily_state(path: str | os.PathLike[str], state: dict) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, destination)
