"""Execute one isolated strategy and send a concise Persian Telegram report."""
from __future__ import annotations

import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from toobit.client import ToobitFuturesClient

EXPECTED = {
    "ST_BB": {"user_id": "298058271", "strategy_id": "supertrend_bollinger"},
    "DONCHIAN": {"user_id": "129879917", "strategy_id": "ensemble_trend_following"},
    "B_BALANCED": {"user_id": "56479424", "strategy_id": "b_balanced_3x"},
    "REG_DIVERGENCE": {"user_id": "524026065", "strategy_id": "regression_divergence"},
}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, default=str, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _telegram(message: str) -> dict[str, Any]:
    try:
        from toobit.telegram import notify_telegram_safely
        return notify_telegram_safely(message[:3900])
    except Exception as exc:
        return {"status": "failed", "reason": f"telegram_error:{type(exc).__name__}"}


def _number(value: Any) -> str:
    try:
        return f"{Decimal(str(value)):,.4f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value)


def _balance(client: ToobitFuturesClient) -> dict[str, str]:
    rows = [row for row in client.get_futures_balance() if str(row.get("coin", "")).upper() == "USDT"]
    if len(rows) != 1:
        raise RuntimeError(f"Expected one USDT futures balance row; received {len(rows)}")
    row = rows[0]
    available = row.get("availableBalance")
    total = row.get("balance", row.get("walletBalance", row.get("equity")))
    result = {"available": _number(available)} if available is not None else {}
    if total is not None:
        result["total"] = _number(total)
    return result


def _is_zero_balance(balance: dict[str, str] | None) -> bool:
    if not isinstance(balance, dict) or "available" not in balance:
        return False
    values: list[Decimal] = []
    for key in ("available", "total"):
        if key in balance:
            try:
                values.append(Decimal(str(balance[key]).replace(",", "")))
            except Exception:
                return False
    return bool(values) and all(value <= 0 for value in values)


def _signals(result: dict[str, Any]) -> list[str]:
    signals: list[str] = []
    for item in result.get("active_signals") or result.get("signals") or []:
        if isinstance(item, dict):
            symbol = item.get("symbol", "?")
            side = item.get("side", item.get("signal", item.get("direction", "signal")))
            signals.append(f"{symbol} — {side}")
        else:
            signals.append(str(item))
    single = result.get("signal")
    if isinstance(single, dict) and single.get("signal") in {"LONG", "SHORT"}:
        signals.append(f"{single.get('symbol', '?')} — {single['signal']}")
    for symbol in result.get("active_long_symbols") or []:
        signals.append(f"{symbol} — LONG")
    for event in result.get("events") or []:
        value = str(event)
        if "ENTRY_SIGNAL" in value or "SIGNAL" in value:
            signals.append(value)
    # Preserve order while removing duplicates.
    return list(dict.fromkeys(signals))


def _closed_trade_line(row: dict[str, Any]) -> str:
    symbol = row.get("symbol", "?")
    side = row.get("side", "?")
    pnl = next((row[key] for key in (
        "realized_pnl_usdt", "realizedPnl", "net_pnl", "pnl", "profit"
    ) if row.get(key) is not None), None)
    if pnl is None:
        exchange = row.get("exchange_result") or {}
        if isinstance(exchange, dict):
            pnl = next((exchange[key] for key in (
                "realizedPnl", "realized_pnl", "profit", "pnl"
            ) if exchange.get(key) is not None), None)
    reason = row.get("exit_reason", "خروج از معامله")
    if pnl is None:
        return f"• {symbol} | {side} | دلیل خروج: {reason} | سود/زیان محقق‌شده در پاسخ صرافی موجود نبود"
    amount = Decimal(str(pnl))
    return f"• {symbol} | {side} | سود/زیان: {amount:+.4f} USDT | {reason}"


def _build_message(
    account: str, strategy_id: str, balance: dict[str, str] | None,
    result: dict[str, Any] | None, errors: list[str], timestamp: str,
) -> str:
    lines = [f"📊 گزارش ربات Toobit | {account}", f"استراتژی: {strategy_id}", f"زمان (UTC): {timestamp}"]
    if balance:
        if "total" in balance:
            lines.append(f"💰 موجودی کل: {balance['total']} USDT")
        if "available" in balance:
            lines.append(f"💵 موجودی قابل استفاده: {balance['available']} USDT")
    else:
        lines.append("💰 موجودی حساب: دریافت نشد")

    report = (result or {}).get("strategy_report") or result or {}
    mode = (result or {}).get("mode") or report.get("mode")
    if mode:
        lines.append(f"وضعیت چرخه: {mode}")
    reason = report.get("reason") or report.get("fatal_error") or (result or {}).get("diagnostic_note")
    if reason:
        lines.append(f"توضیح: {str(reason)[:500]}")
    if _is_zero_balance(balance):
        lines.append(
            "⚠️ موجودی USDT حساب صفر است؛ ورود جدید تا تأمین موجودی ممکن نیست. "
            "کلاینت معاملاتی این ربات مسیر برداشت یا انتقال وجه ندارد."
        )
    signals = _signals(report)
    lines.append("\n📡 سیگنال‌های خرید و فروش:")
    if signals:
        lines.extend(f"• {item}" for item in signals[:12])
    else:
        lines.append("• در این اجرا سیگنال خرید یا فروش جدیدی ثبت نشد.")

    opened = (result or {}).get("positions_opened") or report.get("opened_positions") or []
    lines.append("\n🟢 معاملات جدید بازشده:")
    if opened:
        for row in opened[:8]:
            if isinstance(row, dict):
                lines.append(
                    f"• {row.get('symbol', '?')} | {row.get('side', '?')} | "
                    f"حجم: {row.get('quantity', row.get('executed_quantity', '?'))} | "
                    f"قیمت ورود: {row.get('entry_price', row.get('average_entry_price', '?'))}"
                )
            else:
                lines.append(f"• {row}")
    else:
        lines.append("• معامله جدیدی باز نشد.")

    closed = (result or {}).get("positions_closed") or report.get("closed_positions") or []
    lines.append("\n⚫ معاملات بسته‌شده و سود/زیان:")
    if closed:
        lines.extend(_closed_trade_line(row) if isinstance(row, dict) else f"• {row}" for row in closed[:8])
    else:
        lines.append("• معامله‌ای بسته نشد.")

    skipped = report.get("not_traded_opportunities") or report.get("skipped_opportunities") or []
    if skipped:
        lines.append("\n⏭️ فرصت‌های اجرا‌نشده:")
        for item in skipped[:8]:
            if isinstance(item, dict):
                lines.append(f"• {item.get('symbol', '?')} | {item.get('reason', item)}")
            else:
                lines.append(f"• {str(item)[:350]}")

    diagnostic_note = (result or {}).get("diagnostic_note")
    if diagnostic_note and diagnostic_note != reason:
        lines.append(f"یادداشت تشخیصی: {diagnostic_note}")

    lines.append("\n🚨 خطاهای اتصال یا سفارش:")
    if errors:
        lines.extend(f"• {error[:350]}" for error in errors[:5])
    else:
        lines.append("• خطای ثبت‌شده‌ای وجود ندارد.")
    return "\n".join(lines)


def _notify(account: str, strategy_id: str, report: dict[str, Any]) -> dict[str, Any]:
    """Compatibility entry point used by the runner tests; sends the readable report."""
    return _telegram(_build_message(
        account, strategy_id, report.get("balance"),
        report, report.get("errors") or [],
        report.get("timestamp_utc") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    ))


def main() -> int:
    account = os.environ.get("TOOBIT_ACCOUNT_LABEL", "").strip()
    if account not in EXPECTED:
        raise SystemExit("Unknown or missing TOOBIT_ACCOUNT_LABEL")
    cfg = EXPECTED[account]
    strategy_id = os.environ.get("TOOBIT_STRATEGY_ID", "").strip()
    if strategy_id != cfg["strategy_id"]:
        raise SystemExit(f"Account/strategy mismatch: {account} cannot run {strategy_id!r}")
    key = os.environ.get("TOOBIT_API_KEY", "").strip()
    secret = os.environ.get("TOOBIT_API_SECRET", "").strip()
    if not key or not secret:
        missing_report = {
            "balance": None, "errors": ["کلید API یا Secret تنظیم نشده است."],
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _notify(account, strategy_id, missing_report)
        raise SystemExit(f"Credentials missing for {account}")

    state_dir = Path(os.environ.get("TOOBIT_ACCOUNT_STATE_DIR", f".state/{account}"))
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = state_dir / "ownership.json"
    state_path = state_dir / f"{strategy_id}.json"
    report_path = Path(os.environ.get("TOOBIT_LIVE_REPORT_PATH", f"reports/live-{account.lower()}.json"))
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report: dict[str, Any] = {
        "account": account, "strategy_id": strategy_id, "timestamp_utc": timestamp,
        "completed": False, "positions_opened": [], "positions_closed": [],
        "workflow_context": {
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "event": os.environ.get("GITHUB_EVENT_NAME"),
            "schedule": os.environ.get("GITHUB_EVENT_SCHEDULE"),
        },
    }
    errors: list[str] = []
    balance: dict[str, str] | None = None

    try:
        client = ToobitFuturesClient(api_key=key, api_secret=secret)
        identity = client._request("GET", "/api/v2/user/query-api", signed=True)
        data = identity.get("data") if isinstance(identity, dict) else None
        actual_user_id = str(data.get("userId", "")).strip() if isinstance(data, dict) else ""
        if not isinstance(identity, dict) or identity.get("code") != 200 or actual_user_id != cfg["user_id"]:
            raise SystemExit(
                f"FAIL-CLOSED identity mismatch for {account}: expected {cfg['user_id']}, "
                f"received {actual_user_id or 'missing'}"
            )
        report["user_id"] = actual_user_id

        manifest = {"version": 1, "account": account, "user_id": actual_user_id, "strategy_id": strategy_id}
        if manifest_path.exists():
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if existing != manifest:
                raise SystemExit(f"FAIL-CLOSED state ownership manifest mismatch for {account}")
        else:
            existing_state = [p for p in state_dir.glob("*.json") if p.name != "ownership.json"]
            if existing_state:
                raise RuntimeError(f"برای {account} فایل وضعیت وجود دارد اما manifest مالکیت موجود نیست؛ تطبیق دستی لازم است.")
            _write_json(manifest_path, manifest)

        try:
            balance = _balance(client)
            if _is_zero_balance(balance):
                report["balance_status"] = "ZERO_USDT_BALANCE"
        except Exception as exc:
            errors.append(f"خطا در دریافت موجودی: {type(exc).__name__}: {str(exc)[:220]}")

        live_enabled = os.environ.get("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true"
        report.update({
            "mode": "LIVE" if live_enabled else "LIVE_GATE_CLOSED",
            "live_orders_allowed": live_enabled, "orders_submitted": 0,
            "state_dir": str(state_dir), "state_file": str(state_path),
        })
        if not live_enabled:
            report["reason"] = "متغیر TOOBIT_LIVE_TRADING_ENABLED فعال نیست؛ هیچ سفارش معاملاتی ارسال نشد."
            report["completed"] = True
        else:
            os.environ["TOOBIT_STRATEGY_STATE_PATH"] = str(state_path)
            os.environ["TOOBIT_POSITION_STATE_PATH"] = str(state_dir / "legacy_positions.json")
            os.environ["TOOBIT_LIVE_TRADING_ENABLED"] = "true"
            if strategy_id == "supertrend_bollinger":
                os.environ["TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH"] = str(state_path)
                os.environ.pop("TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH", None)
                os.environ["TOOBIT_AUTO_ENTRY_ENABLED"] = "true"
            elif strategy_id == "ensemble_trend_following":
                os.environ["TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH"] = str(state_path)
                os.environ.pop("TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH", None)
                os.environ["TOOBIT_AUTO_ENTRY_ENABLED"] = "true"
            elif strategy_id == "b_balanced_3x":
                os.environ["TOOBIT_B_BALANCED_EXECUTION_STATE_PATH"] = str(state_dir / "b_balanced_execution.json")
                os.environ.pop("TOOBIT_AUTO_ENTRY_ENABLED", None)
            elif strategy_id == "regression_divergence":
                os.environ["TOOBIT_REGRESSION_DIVERGENCE_STATE_PATH"] = str(
                    state_dir / "regression_divergence.json"
                )
                os.environ.pop("TOOBIT_AUTO_ENTRY_ENABLED", None)
            else:
                raise RuntimeError(f"No live runner configuration for {strategy_id}")

            from toobit.strategies import load_builtin_strategies
            from toobit.strategies.registry import get_strategy_executor, list_strategies
            load_builtin_strategies()
            if strategy_id not in list_strategies():
                raise RuntimeError(f"No live executor registered for {strategy_id}")
            strategy_report = get_strategy_executor(strategy_id)(client, allow_entries=True, allow_exits=True)
            report["strategy_report"] = strategy_report
            report["orders_submitted"] = int(strategy_report.get("entry_orders_sent", len(strategy_report.get("opened_positions") or [])))
            report["positions_opened"] = strategy_report.get("opened_positions") or strategy_report.get("opened_position") or []
            report["positions_closed"] = strategy_report.get("closed_positions") or strategy_report.get("closed_position") or []
            strategy_mode = str(strategy_report.get("mode", "LIVE_CYCLE_COMPLETE"))
            fatal_error = strategy_report.get("fatal_error")
            if fatal_error or "HALTED" in strategy_mode.upper():
                halt_reason = str(fatal_error or strategy_mode)
                errors.append(f"Strategy execution halted: {halt_reason[:450]}")
                report.update({
                    "completed": False, "mode": strategy_mode,
                    "fail_closed": True, "fatal_error": halt_reason[:1200],
                })
            else:
                report["completed"] = True
                report["mode"] = strategy_mode
    except SystemExit as exc:
        errors.append(f"{str(exc)[:500]}")
        report.update({"mode": "LIVE_CYCLE_ERROR", "completed": False, "fail_closed": True})
        report["balance"] = balance
        report["errors"] = errors
        _write_json(report_path, report)
        _notify(account, strategy_id, report)
        raise
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {str(exc)[:500]}")
        report.update({
            "mode": "LIVE_CYCLE_ERROR", "completed": False,
            "error_type": type(exc).__name__, "error": str(exc)[:1200],
            "fail_closed": True,
        })
        if _is_zero_balance(balance) and "account equity must be positive" in str(exc).lower():
            report["failure_category"] = "ZERO_USDT_EQUITY"
            report["diagnostic_note"] = (
                "The exchange returned zero total and available USDT. The strategy failed closed; "
                "this is an unfunded/withdrawn-account condition, not a bot withdrawal operation."
            )

    report["balance"] = balance
    report["errors"] = errors
    _write_json(report_path, report)
    telegram_result = _notify(account, strategy_id, report)
    report["telegram"] = telegram_result
    _write_json(report_path, report)
    print(json.dumps(report, default=str, sort_keys=True))
    return 0 if report.get("completed") else 1


if __name__ == "__main__":
    sys.exit(main())
