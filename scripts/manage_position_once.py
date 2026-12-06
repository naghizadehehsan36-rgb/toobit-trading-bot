"""Run one authenticated daily-signal exit reconciliation cycle."""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

from toobit.client import ToobitFuturesClient
from toobit.portfolio import run_portfolio_cycle
from toobit.telegram import notify_telegram_safely


def encode(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Unsupported result value: {type(value).__name__}")


def main() -> int:
    if os.getenv("TOOBIT_POSITION_MANAGER_ENABLED", "").lower() != "true":
        raise SystemExit("Position manager gate is closed")
    if os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() != "true":
        raise SystemExit("Live mutation gate is closed")
    if not os.getenv("TOOBIT_API_KEY") or not os.getenv("TOOBIT_API_SECRET"):
        raise SystemExit("Toobit API credentials are missing")

    try:
        result = run_portfolio_cycle(
            ToobitFuturesClient(), allow_entries=False, allow_exits=True,
        )
    except Exception as exc:
        notify_telegram_safely(
            "🔴 Toobit bot: dual-strategy exit manager failed.\n"
            f"Error: {type(exc).__name__}: {str(exc)[:180]}"
        )
        raise

    notifications = []
    for position in result.get("closed_positions", []):
        notifications.append(notify_telegram_safely(
            "⚫ Toobit bot: strategy exit confirmed.\n"
            f"Strategy: {position.get('strategy_id', 'unknown')}\n"
            f"Symbol: {position['symbol']} | {position.get('side', 'LONG')}\n"
            f"Reason: {position.get('exit_reason', 'strategy exit signal')}."
        ))
    for error in result.get("strategy_errors", []):
        notifications.append(notify_telegram_safely(
            "🔴 Toobit bot: one strategy failed during the dual-strategy manager cycle.\n"
            f"Error: {str(error)[:220]}"
        ))
    result["telegram_notifications"] = notifications
    print(json.dumps(result, default=encode, sort_keys=True))
    if result.get("fatal_error"):
        raise RuntimeError(result["fatal_error"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
