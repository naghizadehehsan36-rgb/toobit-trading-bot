"""Notify Telegram about confirmed daily strategy portfolio actions."""
from __future__ import annotations

import json
from pathlib import Path

from toobit.telegram import notify_telegram_safely


def main() -> int:
    report = json.loads(Path("entry-report.json").read_text(encoding="utf-8"))
    opened = report.get("opened_positions") or []
    closed = report.get("closed_positions") or []
    rebalanced = report.get("rebalanced_positions") or []
    if not opened and not closed and not rebalanced:
        print(json.dumps({"telegram_notification": {"status": "skipped", "reason": "no_portfolio_change"}}))
        return 0

    lines = ["📊 Toobit bot: Supertrend + Bollinger portfolio update"]
    for row in opened:
        lines.append(
            f"🟢 LONG opened: {row['symbol']} | qty {row['executed_quantity']} "
            f"| avg {row['average_entry_price']} | 1x isolated"
        )
    for row in rebalanced:
        lines.append(
            f"🔄 Rebalanced: {row['symbol']} | {row['action']} "
            f"| qty {row['executed_quantity']} | 1x isolated"
        )
    for row in closed:
        lines.append(f"⚫ LONG closed: {row['symbol']} | daily signal no longer valid")
    lines.append("Exit rule: close when any daily Supertrend/Bollinger entry condition fails.")
    result = notify_telegram_safely("\n".join(lines))
    print(json.dumps({"telegram_notification": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
