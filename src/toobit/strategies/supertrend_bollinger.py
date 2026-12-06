"""Built-in adapter for the exact backtested Supertrend + Bollinger strategy."""
from __future__ import annotations

from typing import Any

from ..client import ToobitFuturesClient
from ..portfolio import _run_supertrend_bollinger_cycle
from .registry import register_strategy


def execute(
    client: ToobitFuturesClient | None = None,
    *,
    allow_entries: bool = True,
    allow_exits: bool = True,
) -> dict[str, Any]:
    return _run_supertrend_bollinger_cycle(
        client, allow_entries=allow_entries, allow_exits=allow_exits,
    )


register_strategy("supertrend_bollinger", execute)
