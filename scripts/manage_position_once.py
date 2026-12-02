"""Run one authenticated position-manager cycle from GitHub Actions."""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from toobit.client import ToobitFuturesClient
from toobit.position_manager import manage_position_once
from toobit.position_state import load_position_states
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

    state_path = Path(os.getenv("TOOBIT_POSITION_STATE_PATH", ".state/open_position.json"))
    client = ToobitFuturesClient()
    before_states = load_position_states(state_path)
    try:
        result = manage_position_once(client)
    except Exception as exc:
        notification = notify_telegram_safely(
            "🔴 Toobit bot: position manager encountered an error.\n"
            f"Error: {type(exc).__name__}: {str(exc)[:180]}"
        )
        print(json.dumps({"telegram_error_notification": notification}, sort_keys=True))
        raise

    notifications = []
    after_states = load_position_states(state_path)
    for key, state in before_states.items():
        if key not in after_states:
            notifications.append(notify_telegram_safely(
                "⚫ Toobit bot: position no longer appears open on the exchange.\n"
                f"Symbol: {state['symbol']}\n"
                f"Side: {state['side']}\n"
                "The bot's persisted exit-management state has been cleared."
            ))

    for position in result.get("managed_positions", []):
        if position.get("take_profit_updated") or position.get("stop_loss_removed"):
            notifications.append(notify_telegram_safely(
                "🎯 Toobit bot: +32% ROI take-profit verified; no stop-loss is active.\n"
                f"Symbol: {position['symbol']}\n"
                f"Side: {position['side']}\n"
                f"Current ROI: {position['current_roi_percent']}%\n"
                f"Take-profit ROI: {position['take_profit_roi_percent']}%\n"
                f"Trigger price: {position['take_profit_price']}\n"
                f"Removed stop-loss orders: {len(position.get('stop_loss_removed', []))}"
            ))

    result["telegram_notifications"] = notifications
    print(json.dumps(result, default=encode, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
