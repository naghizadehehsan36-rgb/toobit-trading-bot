"""Send an alert only after the entry cycle confirms a protected live position."""
from __future__ import annotations

import json
from pathlib import Path

from toobit.telegram import notify_telegram_safely


def main() -> int:
    report = json.loads(Path("entry-report.json").read_text(encoding="utf-8"))
    execution = report.get("execution") or {}
    entry = execution.get("entry_result") or {}
    if entry.get("opened") is not True:
        print(json.dumps({"telegram_notification": {"status": "skipped", "reason": "no_confirmed_entry"}}))
        return 0

    symbol = execution.get("symbol", "unknown")
    side = execution.get("side", "unknown")
    message = (
        "🟢 Toobit bot: protected position opened\n"
        f"Symbol: {symbol}\n"
        f"Side: {side}\n"
        f"Entry: {entry.get('actualEntryPrice', 'n/a')}\n"
        f"Quantity: {entry.get('actualQuantity', 'n/a')}\n"
        f"Initial Mark Price stop: {entry.get('initialStopPrice', 'n/a')}"
    )
    result = notify_telegram_safely(message)
    print(json.dumps({"telegram_notification": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
