"""Strategy-based position manager; no fixed TP/SL or trailing-stop logic."""
from __future__ import annotations

from typing import Any

from .portfolio import run_portfolio_cycle


class PositionManagementError(RuntimeError):
    """Raised when daily strategy exit reconciliation cannot be completed."""


def manage_position_once(
    client: Any,
    *,
    position_state_path: str | None = None,
    daily_state_path: str | None = None,
    timestamp_ms: int | None = None,
    daily_loss_limit_usdt: str = "12.00",
) -> dict[str, Any]:
    """Close strategy-owned longs when the completed daily signal turns false.

    The exact research strategy has no fixed stop-loss or take-profit. Existing
    legacy positions are not adopted unless they are present in strategy_state.
    """
    try:
        return run_portfolio_cycle(client, allow_entries=False, allow_exits=True)
    except Exception as exc:
        raise PositionManagementError(str(exc)) from exc
