"""Read-only preflight for exchange minimum quantity vs each live strategy's sizing budget.

This module only reads account/market data. It never submits, cancels, or edits orders,
positions, margin mode, leverage, or strategy state.
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING
from pathlib import Path
from typing import Any

from toobit.client import ToobitFuturesClient
from toobit.sizing import contract_quantity_rules
from toobit.portfolio import _account_metrics, _open_positions, _gross_exposure
from toobit.scan import run_scan as run_stbb_scan
from toobit.ensemble_trend_following import run_scan as run_donchian_scan, _target_weights
from toobit.supertrend_bollinger import UNIVERSE_UNDERLYINGS

D = Decimal
EXPECTED = {
    "ST_BB": ("298058271", "supertrend_bollinger"),
    "DONCHIAN": ("129879917", "ensemble_trend_following"),
    "B_BALANCED": ("56479424", "b_balanced_3x"),
}
SYMBOL = "BTC-SWAP-USDT"


def _identity(client: ToobitFuturesClient, expected_user: str) -> None:
    data = client._request("GET", "/api/v2/user/query-api", signed=True)
    payload = data.get("data") if isinstance(data, dict) else None
    actual = str(payload.get("userId", "")) if isinstance(payload, dict) else ""
    if not isinstance(data, dict) or data.get("code") != 200 or actual != expected_user:
        raise RuntimeError(f"Account identity mismatch: expected {expected_user}, received {actual or 'missing'}")


def _account(client: ToobitFuturesClient) -> tuple[Decimal, Decimal, list[dict[str, Any]]]:
    positions = _open_positions(client)
    equity, available = _account_metrics(client, positions)
    return equity, available, positions


def _check_symbol(client: ToobitFuturesClient, symbol: str, budget: Decimal,
                  *, signal_active: bool, sizing_rule: str) -> dict[str, Any]:
    contract = client.get_contract(symbol)
    mark = D(str(client.get_mark_price(symbol)))
    minimum, step = contract_quantity_rules(contract)
    multiplier = D(str(contract["contractMultiplier"]))
    min_valid = (minimum / step).to_integral_value(rounding=ROUND_CEILING) * step
    min_notional = min_valid * multiplier * mark
    raw_qty = budget / (mark * multiplier) if budget > 0 else D("0")
    planned_qty = (raw_qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    passes = budget > 0 and planned_qty >= min_valid
    return {
        "symbol": symbol, "signal_active": signal_active, "sizing_rule": sizing_rule,
        "budget_usdt": str(budget), "mark_price": str(mark),
        "contract_multiplier": str(multiplier), "min_quantity_contracts": str(min_valid),
        "quantity_step_contracts": str(step), "minimum_order_notional_usdt": str(min_notional),
        "planned_quantity_contracts": str(planned_qty),
        "planned_notional_usdt": str(planned_qty * multiplier * mark),
        "status": "PASS" if passes else "BLOCKED_MINIMUM_SIZE",
        "reason": "" if passes else (
            f"budget {budget} USDT cannot produce step-valid quantity {min_valid}; "
            f"minimum notional is {min_notional} USDT"
        ),
    }


def run_preflight(account: str) -> dict[str, Any]:
    if account not in EXPECTED:
        raise ValueError(f"Unsupported account: {account}")
    expected_user, strategy_id = EXPECTED[account]
    if os.getenv("TOOBIT_STRATEGY_ID") != strategy_id:
        raise RuntimeError("Account/strategy environment mismatch")
    key, secret = os.getenv("TOOBIT_API_KEY", "").strip(), os.getenv("TOOBIT_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Dedicated account API credentials are missing")
    client = ToobitFuturesClient(api_key=key, api_secret=secret)
    _identity(client, expected_user)
    exchange = client.get_exchange_info()
    trading = {
        str(row.get("symbol")): row for row in exchange.get("contracts", [])
        if isinstance(row, dict) and row.get("status") == "TRADING"
        and row.get("inverse") is False and row.get("quoteAsset") == "USDT"
    }
    equity, available, positions = _account(client)
    checks: list[dict[str, Any]] = []
    scenarios: list[dict[str, Any]] = []

    if account == "ST_BB":
        scan = run_stbb_scan(client)
        active = {x["symbol"] for x in scan["all_signal_candidates"]}
        active_count = len(active)
        for underlying in UNIVERSE_UNDERLYINGS:
            contract = next((r for r in trading.values()
                             if (r.get("underlying") or str(r.get("symbol", "")).split("-", 1)[0]).upper() == underlying), None)
            if not contract:
                scenarios.append({"underlying": underlying, "status": "BLOCKED_METADATA", "reason": "No TRADING linear USDT contract"})
                continue
            symbol = str(contract["symbol"])
            if active_count:
                budget = min(equity * min(D("0.20"), D("1") / D(active_count)), available * D("0.95"))
                current = symbol in active
                if current:
                    checks.append(_check_symbol(client, symbol, budget, signal_active=True, sizing_rule="equal-weight active portfolio"))
            else:
                budget = min(equity / D(len(UNIVERSE_UNDERLYINGS)), available * D("0.95"))
                scenarios.append(_check_symbol(client, symbol, budget, signal_active=False, sizing_rule="all-11-symbols-active conservative scenario"))
        checks.extend(scenarios)
        signal_context = {"active_signal_count": active_count, "active_symbols": sorted(active)}
    elif account == "DONCHIAN":
        scan = run_donchian_scan(client)
        active = scan["active"]
        weights = _target_weights(active)
        owned = {f"{p['symbol']}|{p['side']}" for p in positions}
        gross = _gross_exposure(client, [p for p in positions if f"{p['symbol']}|{p['side']}" in owned])
        capacity = max(D("0"), equity - gross)
        for row in active:
            symbol = row["symbol"]
            budget = min(equity * weights.get(symbol, D("0")), capacity, available)
            checks.append(_check_symbol(client, symbol, budget, signal_active=True, sizing_rule="live ATR weight / gross capacity / available balance"))
        if not active:
            for underlying in UNIVERSE_UNDERLYINGS:
                contract = next((r for r in trading.values()
                                 if (r.get("underlying") or str(r.get("symbol", "")).split("-", 1)[0]).upper() == underlying), None)
                if not contract:
                    scenarios.append({"underlying": underlying, "status": "BLOCKED_METADATA", "reason": "No TRADING linear USDT contract"})
                    continue
                symbol = str(contract["symbol"])
                budget = min(equity * D("0.20"), available)
                scenarios.append(_check_symbol(client, symbol, budget, signal_active=False, sizing_rule="maximum 20% per-symbol capacity scenario; actual ATR weight may be lower"))
        checks.extend(scenarios)
        signal_context = {"active_signal_count": len(active), "active_symbols": [x["symbol"] for x in active]}
    else:
        contract = trading.get(SYMBOL)
        if not contract:
            raise RuntimeError(f"{SYMBOL} is not a TRADING linear USDT contract")
        budget = available * D("2")
        checks.append(_check_symbol(client, SYMBOL, budget, signal_active=False, sizing_rule="B_BALANCED exact live notional = availableBalance × 2"))
        signal_context = {"signal_checked": False, "note": "Sizing capacity checked; strategy candle/state signal is not evaluated by this preflight"}

    blocked = [x for x in checks if x.get("status") != "PASS"]
    return {
        "account": account, "strategy_id": strategy_id, "mode": "READ_ONLY_PREFLIGHT",
        "orders_submitted": 0, "account_equity_usdt": str(equity),
        "available_balance_usdt": str(available), "signal_context": signal_context,
        "checks": checks, "passed": len(checks) - len(blocked), "blocked": len(blocked),
        "overall_status": "PASS" if not blocked else "BLOCKED",
        "read_only_guarantee": "No order, position, margin, leverage, or strategy-state mutations are performed.",
    }


def main() -> int:
    account = os.getenv("TOOBIT_ACCOUNT_LABEL", "").strip()
    report = run_preflight(account)
    output = Path(os.getenv("TOOBIT_PREFLIGHT_REPORT_PATH", f"reports/preflight-{account}.json"))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["overall_status"] == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
