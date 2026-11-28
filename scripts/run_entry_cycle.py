"""One-cycle signal-to-entry execution pipeline.

Default mode is preview-only. Live execution requires two repository variables
and two code/environment gates; no credentials are printed.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from decimal import Decimal
from typing import Any

from toobit.client import ToobitFuturesClient
from toobit.leverage import tiers_from_risk_limits
from toobit.market_data import ToobitMarketData
from toobit.scan import run_scan
from toobit.sizing import contract_quantity_rules, calculate_cost_aware_position_plan
from toobit.daily_risk import (
    DEFAULT_DAILY_LOSS_LIMIT, daily_loss_limit_hit, daily_net_pnl,
    new_daily_state, update_daily_snapshot, utc_day_key,
)


# $6.00 all-in per-trade risk ceiling; the independent initial-stop amount remains capped at $0.64.
RISK_CAP = Decimal("6.00")
MAX_MARGIN_FRACTION = Decimal("0.20")
TARGET_POSITION_MARGIN_USDT = Decimal("2.00")
MAX_POSITION_MARGIN_USDT = Decimal("2.00")
MAX_STOP_LOSS_USDT = Decimal("0.64")
MAX_OPEN_POSITIONS = 2
FUNDING_PERIODS_RESERVED = 3


def _d(value: Any, name: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"Invalid {name}")
    return result


def count_open_positions(positions: list[dict[str, Any]]) -> int:
    """Count every non-zero long or short position returned by the account API."""
    return sum(1 for row in positions if abs(_d(row.get("position", "0"), "position")) > 0)


def run_cycle(client: ToobitFuturesClient | None = None) -> dict:
    api = client or ToobitFuturesClient()
    one_shot_test_requested = os.getenv("TOOBIT_ONE_SHOT_TEST_ENTRY", "").lower() == "true"
    report = run_scan(api, random_test_mode=one_shot_test_requested)
    candidate = report.get("best_signal")
    if one_shot_test_requested:
        random_candidates = report.get("random_test_entry_candidates") or []
        if random_candidates:
            selected = secrets.choice(random_candidates)
            candidate = {
                "symbol": selected["symbol"],
                "side": secrets.choice(["LONG", "SHORT"]),
                "selection_reason": "uniform random selection from active USDT-M contracts; direction independently randomized",
            }
        else:
            candidate = None
    # Live mode requires both explicit repository gates and both API credentials.
    auto_entry_enabled = os.getenv("TOOBIT_AUTO_ENTRY_ENABLED", "").lower() == "true"
    live_trading_enabled = os.getenv("TOOBIT_LIVE_TRADING_ENABLED", "").lower() == "true"
    credentials_available = bool(api.api_key and api.api_secret)
    live_enabled = auto_entry_enabled and live_trading_enabled
    live_ready = live_enabled and credentials_available
    result: dict[str, Any] = {
        "mode": "WAITING_FOR_SIGNAL" if not candidate else "PREVIEW_ONLY",
        "live_readiness": "LIVE_READY" if live_ready else "PREVIEW_ONLY",
        "readiness_checks": {
            "auto_entry_enabled": auto_entry_enabled,
            "live_trading_enabled": live_trading_enabled,
            "api_credentials_available": credentials_available,
        },
        "entry_orders_sent": 0,
        "selected_signal": candidate,
        "one_shot_test_entry_requested": one_shot_test_requested,
        "execution": None,
    }
    if not candidate:
        result["reason"] = (
            "No valid, liquid, sufficiently tight-spread contract with a non-zero closed-candle direction; no test order sent"
            if one_shot_test_requested else
            ("No qualifying signal; live gates and credentials are ready, waiting for a signal"
             if live_ready else
             "No qualifying signal; live execution is not fully enabled or credentials are unavailable")
        )
        return result
    if not live_enabled:
        result["reason"] = "Automatic entry gates are disabled; signal/test candidate is preview only"
        return result

    if not credentials_available:
        raise RuntimeError("Live entry enabled but API credentials are unavailable")

    # Reconcile the UTC-day loss limit before any live entry attempt. Fail closed
    # if account PnL cannot be fetched or validated.
    now_ms = int(time.time() * 1000)
    daily_snapshot = api.get_daily_risk_snapshot(timestamp_ms=now_ms)
    daily_state = update_daily_snapshot(
        new_daily_state(utc_day_key(now_ms)), **daily_snapshot,
    )
    current_daily_pnl = daily_net_pnl(daily_state)
    if daily_loss_limit_hit(daily_state, limit_usdt=DEFAULT_DAILY_LOSS_LIMIT):
        result["mode"] = "DAILY_RISK_LOCKED"
        result["reason"] = "Daily loss limit reached; new entries are blocked"
        result["daily_net_pnl_usdt"] = str(current_daily_pnl)
        result["daily_loss_limit_usdt"] = str(DEFAULT_DAILY_LOSS_LIMIT)
        return result

    symbol = str(candidate["symbol"])
    side = str(candidate["side"]).upper()
    if side not in {"LONG", "SHORT"}:
        raise RuntimeError("Invalid signal direction")
    if not one_shot_test_requested:
        signal_time = int(candidate["signal_candle_open_time"])
        if now_ms - signal_time > 600_000:
            raise RuntimeError("Signal is older than the permitted one-candle freshness window")

    # Recheck the account-wide open-position cap before sizing/configuration.
    positions = api.get_futures_positions()
    open_count = count_open_positions(positions)
    result["open_positions"] = open_count
    result["max_open_positions"] = MAX_OPEN_POSITIONS
    if open_count >= MAX_OPEN_POSITIONS:
        result["reason"] = "Account already has the maximum two open positions; new entries are blocked"
        return result

    contract = api.get_contract(symbol)
    mark = api.get_mark_price(symbol)
    balances = api.get_futures_balance()
    usdt = [row for row in balances if row.get("coin") == "USDT"]
    if len(usdt) != 1:
        raise RuntimeError("USDT Futures balance missing or ambiguous")
    available = _d(usdt[0].get("availableBalance"), "available balance")
    minimum, step = contract_quantity_rules(contract)
    tiers = api.get_leverage_tiers(symbol, mark)
    rates = api.get_commission_rates(symbol)
    market = ToobitMarketData(api)
    funding_rows = market.funding_rates()
    funding = [row for row in funding_rows if row.get("symbol") == symbol]
    if len(funding) != 1:
        raise RuntimeError("Funding rate missing or ambiguous for selected contract")
    rate = _d(funding[0]["rate"], "funding rate")
    period = str(funding[0]["period"])
    if not period:
        raise RuntimeError("Funding period is missing")

    plan = calculate_cost_aware_position_plan(
        symbol=symbol,
        risk_budget_usdt=RISK_CAP,
        available_margin_usdt=available,
        max_margin_fraction=MAX_MARGIN_FRACTION,
        target_margin_usdt=TARGET_POSITION_MARGIN_USDT,
        max_position_margin_usdt=MAX_POSITION_MARGIN_USDT,
        max_stop_loss_usdt=MAX_STOP_LOSS_USDT,
        entry_price=mark,
        contract_multiplier=contract["contractMultiplier"],
        quantity_step=step,
        minimum_quantity=minimum,
        leverage_tiers=tiers,
        entry_fee_rate=rates["openTakerFee"],
        exit_fee_rate=rates["closeTakerFee"],
        slippage_rate_per_leg="0.003",
        funding_rate_per_period=rate,
        funding_periods_reserved=FUNDING_PERIODS_RESERVED,
        initial_stop_roi_percent="-32",
    )
    result["execution"] = {
        "symbol": symbol,
        "side": side,
        "quantity_contracts": str(plan.position.quantity_contracts),
        "leverage": plan.position.leverage,
        "notional_usdt": str(plan.position.notional_usdt),
        "margin_usdt": str(plan.position.margin_usdt),
        "planned_stop_loss_usdt": str(plan.position.planned_stop_loss_usdt),
        "reserved_costs_usdt": str(plan.costs.total_reserved_costs_usdt),
        "total_planned_risk_usdt": str(plan.total_planned_risk_usdt),
        "funding_period": period,
        "funding_periods_reserved": FUNDING_PERIODS_RESERVED,
    }

    # Set leverage only after all read-only validations and only in explicitly
    # enabled live mode. Then entry wrapper installs/read-backs MARK_PRICE SL.
    api.configure_leverage_for_plan(symbol, plan.position)
    entry = api.place_ioc_entry_and_protect(
        symbol=symbol,
        side=side,
        quantity_contracts=plan.position.quantity_contracts,
        planned_total_risk_usdt=plan.total_planned_risk_usdt,
        allow_live_order=True,
    )
    result["mode"] = "LIVE_TEST_ENTRY_ATTEMPTED" if one_shot_test_requested else "LIVE_ENTRY_ATTEMPTED"
    result["execution"]["entry_result"] = entry
    result["entry_orders_sent"] = 1 if entry.get("opened") else 0
    return result


def main() -> None:
    result = run_cycle()
    print(json.dumps(result, indent=2, default=str, sort_keys=True))
    if result["mode"] == "WAITING_FOR_SIGNAL":
        print("ENTRY_WAITING_FOR_SIGNAL: no orders were sent.")
    elif result["mode"] == "PREVIEW_ONLY":
        print("ENTRY_PREVIEW_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
