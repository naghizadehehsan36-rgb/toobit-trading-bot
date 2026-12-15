"""Run one strategy against exactly one verified Toobit subaccount (preview only).

This entry point deliberately refuses live mutations. It establishes the
account-to-strategy process boundary before the live executors are certified.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from decimal import Decimal

from toobit.client import ToobitFuturesClient
from toobit.strategies import load_builtin_strategies
from toobit.strategies.registry import get_strategy_executor, list_strategies

EXPECTED = {
    "ST_BB": {"user_id": "298058271", "strategy_id": "supertrend_bollinger"},
    "DONCHIAN": {"user_id": "129879917", "strategy_id": "ensemble_trend_following"},
    "B_BALANCED": {"user_id": "56479424", "strategy_id": "b_balanced_3x"},
    "REG_DIVERGENCE": {
        "user_id": os.environ.get("TOOBIT_REG_DIVERGENCE_USER_ID", "").strip(),
        "strategy_id": "regression_divergence",
    },
}


def encode(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def main() -> int:
    account = os.environ.get("TOOBIT_ACCOUNT_LABEL", "").strip()
    if account not in EXPECTED:
        raise SystemExit("Unknown or missing TOOBIT_ACCOUNT_LABEL")
    expected = EXPECTED[account]
    if not expected["user_id"]:
        raise SystemExit(f"Expected Toobit user ID is not configured for {account}")
    strategy_id = os.environ.get("TOOBIT_STRATEGY_ID", "").strip()
    if strategy_id != expected["strategy_id"]:
        raise SystemExit(f"Account/strategy mismatch: {account} cannot run {strategy_id!r}")
    if not os.environ.get("TOOBIT_API_KEY") or not os.environ.get("TOOBIT_API_SECRET"):
        raise SystemExit(f"Credentials missing for {account}")

    # This runner is intentionally preview-only until each original strategy
    # executor has passed independent account/state/order-ownership certification.
    if os.environ.get("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true":
        raise SystemExit("Live trading is prohibited by the isolated preview runner")

    client = ToobitFuturesClient(
        api_key=os.environ["TOOBIT_API_KEY"],
        api_secret=os.environ["TOOBIT_API_SECRET"],
    )
    identity = client._request("GET", "/api/v2/user/query-api", signed=True)
    if not isinstance(identity, dict) or identity.get("code") != 200:
        raise SystemExit(f"FAIL-CLOSED: {account} identity endpoint returned an invalid response")
    data = identity.get("data")
    actual_user_id = str((data or {}).get("userId", "")).strip() if isinstance(data, dict) else ""
    if actual_user_id != expected["user_id"]:
        raise SystemExit(
            f"FAIL-CLOSED: {account} API identity mismatch; expected configured account "
            f"{expected['user_id']}, received {actual_user_id or 'missing'}"
        )

    report = {
        "account": account,
        "user_id": actual_user_id,
        "strategy_id": strategy_id,
        "mode": "PREVIEW_ONLY",
        "live_orders_allowed": False,
    }
    load_builtin_strategies()
    if strategy_id not in list_strategies():
        report.update({
            "mode": "BLOCKED_NOT_IMPLEMENTED",
            "reason": "No executor is registered for this strategy yet; no market execution was attempted.",
        })
        print(json.dumps(report, sort_keys=True))
        return 0

    state_path = os.environ.get(
        "TOOBIT_STRATEGY_STATE_PATH",
        f".state/{account.lower()}/{strategy_id}.json",
    )
    # B_balanced_3x preview has a separate shadow-state file. It must never
    # be mistaken for live ownership state by a future live executor.
    if strategy_id == "b_balanced_3x":
        state_path = f".state/{account}/preview_b_balanced_3x.json"
    Path(state_path).parent.mkdir(parents=True, exist_ok=True)
    os.environ["TOOBIT_STRATEGY_STATE_PATH"] = state_path
    # Set only this strategy's canonical state path. Never alias another
    # strategy's legacy state namespace to this file: their schemas differ.
    if strategy_id == "supertrend_bollinger":
        os.environ["TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH"] = state_path
        os.environ.pop("TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH", None)
    elif strategy_id == "ensemble_trend_following":
        os.environ["TOOBIT_ENSEMBLE_TREND_FOLLOWING_STATE_PATH"] = state_path
        os.environ.pop("TOOBIT_SUPERTREND_BOLLINGER_STATE_PATH", None)
    elif strategy_id == "regression_divergence":
        os.environ["TOOBIT_REGRESSION_DIVERGENCE_STATE_PATH"] = state_path
    os.environ["TOOBIT_POSITION_STATE_PATH"] = (
        f".state/{account.lower()}/legacy_positions.json"
    )
    if strategy_id == "b_balanced_3x":
        os.environ["TOOBIT_B_BALANCED_EXECUTION_STATE_PATH"] = (
            f".state/{account}/preview_b_balanced_execution.json"
        )

    executor = get_strategy_executor(strategy_id)
    result = executor(client, allow_entries=False, allow_exits=False)
    report["strategy_report"] = result
    report["state_path"] = state_path
    print(json.dumps(report, default=encode, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
