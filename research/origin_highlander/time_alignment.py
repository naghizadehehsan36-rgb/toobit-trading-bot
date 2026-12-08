"""Leakage-safe timestamp alignment helpers for isolated strategy research.

A source candle is available only at its close timestamp. This module deliberately
uses the Python standard library so its boundary behavior can be tested without
market data or optional numerical dependencies.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from typing import Sequence


def _require_aware_utc(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be expressed in UTC")


def last_closed_bar_index(
    bar_open_times: Sequence[datetime],
    duration: timedelta,
    event_time: datetime,
) -> int | None:
    """Return latest bar index whose close is <= event_time, else None.

    bar_open_times must be sorted ascending, unique, timezone-aware UTC
    timestamps. A bar opened at 00:00 with duration 4h is not available until
    04:00. At exactly 04:00 it becomes available.
    """
    if duration <= timedelta(0):
        raise ValueError("duration must be positive")
    _require_aware_utc(event_time, "event_time")
    previous: datetime | None = None
    close_times: list[datetime] = []
    for open_time in bar_open_times:
        _require_aware_utc(open_time, "bar_open_time")
        if previous is not None and open_time <= previous:
            raise ValueError("bar_open_times must be strictly increasing")
        previous = open_time
        close_times.append(open_time + duration)
    idx = bisect_right(close_times, event_time) - 1
    return idx if idx >= 0 else None


def utc_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
