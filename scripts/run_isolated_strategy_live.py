"""Execute exactly one verified strategy on exactly one Toobit subaccount.

Live state is isolated from preview state and bound to an account/strategy
manifest. A closed live gate performs identity-only checks and never mutates
strategy state or sends exchange orders.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from toobit.client import ToobitFuturesClient

EXPECTED = {
    "ST_BB": {"user_id": "298058271", "strategy_id": "supertrend_bollinger"},
    "DONCHIAN": {"user_id": "129879917", "strategy_id": "ensemble_trend_following"},
    "B_BALANCED": {"user_id": "56479424", "strategy_id": "b_balanced_3x"},
}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, default=str, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _notify(account: str, strategy_id: str, report: dict[str, Any]) -> dict[str, Any]:
    try:
        from toobit.telegram import notify_telegram_safely
        message = (
            f"Toobit LIVE | {account} | {strategy_id}\n"
            + json.dumps(report, default=str, ensure_ascii=False, sort_keys=True)[:3300]
        )
        return notify_telegram_safely(message)
    except Exception as exc:
        # Reporting must never interfere with exchange risk management.
        return {"status": "failed", "reason": f"telegram_import_or_send_error:{type(exc).__name__}"}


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
        raise SystemExit(f"Credentials missing for {account}")

    state_dir = Path(os.environ.get("TOOBIT_ACCOUNT_STATE_DIR", f".state/{account}"))
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = state_dir / "ownership.json"
    state_path = state_dir / f"{strategy_id}.json"
    report_path = Path(os.environ.get("TOOBIT_LIVE_REPORT_PATH", f"reports/live-{account.lower()}.json"))

    client = ToobitFuturesClient(api_key=key, api_secret=secret)
    identity = client._request("GET", "/api/v2/user/query-api", signed=True)
    data = identity.get("data") if isinstance(identity, dict) else None
    actual_user_id = str(data.get("userId", "")).strip() if isinstance(data, dict) else ""
    if not isinstance(identity, dict) or identity.get("code") != 200 or actual_user_id != cfg["user_id"]:
        raise SystemExit(
            f"FAIL-CLOSED identity mismatch for {account}: expected {cfg['user_id']}, "
            f"received {actual_user_id or 'missing'}"
        )

    manifest = {
        "version": 1,
        "account": account,
        "user_id": actual_user_id,
        "strategy_id": strategy_id,
    }
    if manifest_path.exists():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        if existing != manifest:
            raise SystemExit(f"FAIL-CLOSED state ownership manifest mismatch for {account}")
    else:
        existing_state = [p for p in state_dir.glob("*.json") if p.name != "ownership.json"]
        if existing_state:
            raise SystemExit(
                f"FAIL-CLOSED {account} has strategy state but no ownership manifest; "
                "manual reconciliation required"
            )
        _write_json(manifest_path, manifest)

    live_enabled = os.environ.get("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true"
    report: dict[str, Any] = {
        "account": account,
        "user_id": actual_user_id,
        "strategy_id": strategy_id,
        "mode": "LIVE" if live_enabled else "LIVE_GATE_CLOSED",
        "live_orders_allowed": live_enabled,
        "orders_submitted": 0,
        "positions_opened": [],
        "positions_closed": [],
        "not_traded_opportunities": [],
        "state_dir": str(state_dir),
        "state_file": str(state_path),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    if not live_enabled:
        report["reason"] = (
            "Repository variable TOOBIT_LIVE_TRADING_ENABLED is not true; "
            "identity was verified, but no strategy state or exchange orders were touched."
        )
        _write_json(report_path, report)
        report["telegram"] = _notify(account, strategy_id, report)
        _write_json(report_path, report)
        print(json.dumps(report, default=str, sort_keys=True))
        return 0

    # Every account owns its own complete state namespace. Never reuse Preview
    # artifacts or the legacy shared parent-account state paths.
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
        os.environ.pop("TOOBIT_AUTO_ENTRY_ENABLED", None)
    else:
        os.environ["TOOBIT_B_BALANCED_EXECUTION_STATE_PATH"] = str(
            state_dir / "b_balanced_execution.json"
        )
        os.environ.pop("TOOBIT_AUTO_ENTRY_ENABLED", None)

    try:
        from toobit.strategies import load_builtin_strategies
        from toobit.strategies.registry import get_strategy_executor, list_strategies

        load_builtin_strategies()
        if strategy_id not in list_strategies():
            raise RuntimeError(f"No live executor registered for {strategy_id}")
        executor = get_strategy_executor(strategy_id)
        result = executor(client, allow_entries=True, allow_exits=True)
        report["strategy_report"] = result
        report["orders_submitted"] = int(
            result.get("entry_orders_sent", len(result.get("opened_positions") or []))
        )
        report["positions_opened"] = (
            result.get("opened_positions")
            or result.get("opened_position")
            or []
        )
        report["positions_closed"] = (
            result.get("closed_positions")
            or result.get("closed_position")
            or []
        )
        report["not_traded_opportunities"] = (
            result.get("not_traded_opportunities")
            or result.get("skipped_opportunities")
            or []
        )
        report["mode"] = result.get("mode", "LIVE_CYCLE_COMPLETE")
        report["completed"] = True
        _write_json(report_path, report)
        report["telegram"] = _notify(account, strategy_id, report)
        _write_json(report_path, report)
        print(json.dumps(report, default=str, sort_keys=True))
        return 0
    except Exception as exc:
        report.update({
            "mode": "LIVE_CYCLE_ERROR",
            "completed": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:1200],
            "fail_closed": True,
        })
        _write_json(report_path, report)
        report["telegram"] = _notify(account, strategy_id, report)
        print(json.dumps(report, default=str, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
