"""Notify Telegram about confirmed strategy portfolio changes."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from toobit.telegram import notify_telegram_safely


def _read_report(path: str = "entry-report.json") -> dict[str, Any]:
    """Read the report JSON, including pretty-printed multi-line output.

    The entry workflow tees the strategy's indented JSON to this file. Prefer
    parsing the complete document; retain a line-oriented fallback for older
    reports that contain harmless console output around a one-line JSON object.
    """
    content = Path(path).read_text(encoding="utf-8").strip()
    if not content:
        raise ValueError("entry-report.json is empty")

    try:
        report = json.loads(content)
    except json.JSONDecodeError:
        report = None

    if isinstance(report, dict):
        return report

    # Backward compatibility for historical files with log lines surrounding
    # a compact one-line JSON report.
    for line in reversed(content.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("entry-report.json contains no valid JSON report")


def build_message(report: dict[str, Any]) -> str | None:
    opened = report.get("opened_positions") or []
    closed = report.get("closed_positions") or []
    rebalanced = report.get("rebalanced_positions") or []
    errors = report.get("strategy_errors") or []
    rejected = report.get("not_traded_opportunities") or []
    if not opened and not closed and not rebalanced and not errors and not rejected:
        return None

    strategy = report.get("strategy_id") or report.get("strategy") or "Dual-strategy cycle"
    lines = [f"📊 Toobit bot: {strategy} portfolio update"]
    if rejected:
        lines.append(f"⚠️ Rejected/untradable opportunities: {len(rejected)}")
        for item in rejected[:5]:
            lines.append(f"• {item.get('symbol', '?')} {item.get('side', '')}: {item.get('reason', 'not traded')}")
    for error in errors[:5]:
        lines.append(f"🔴 Strategy error: {error}")
    for row in opened:
        lines.append(
            f"🟢 NEW POSITION CONFIRMED: {row['symbol']} | {row.get('side', 'LONG')} | "
            f"filled qty {row['executed_quantity']} | average price {row['average_entry_price']} | 1x isolated | strategy {row.get('strategy_id', strategy)}"
        )
    for row in rebalanced:
        lines.append(
            f"🔄 Position adjusted: {row['symbol']} | {row.get('side', 'LONG')} | {row['action']} | strategy {row.get('strategy_id', strategy)} "
            f"| filled qty {row['executed_quantity']} | 1x isolated"
        )
    for row in closed:
        lines.append(f"⚫ Position closed: {row['symbol']} | {row.get('side', 'LONG')} | strategy {row.get('strategy_id', strategy)} | {row.get('exit_reason', 'signal exit')}")
    return "\\n".join(lines).replace("\\\\n", "\\n")


def main() -> int:
    report = _read_report()
    message = build_message(report)
    if message is None:
        print(json.dumps({"telegram_notification": {"status": "skipped", "reason": "no_portfolio_change"}}))
        return 0

    result = notify_telegram_safely(message)
    print(json.dumps({"telegram_notification": result}, sort_keys=True))
    if result.get("status") != "sent":
        # Do not stop portfolio/risk management because Telegram is unavailable,
        # but make a skipped/failed delivery highly visible in the Actions log.
        print(f"::warning::Telegram notification was not confirmed: {result.get('reason', 'unknown reason')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
