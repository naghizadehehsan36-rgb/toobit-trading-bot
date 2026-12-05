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
from toobit.market_data import ToobitMarketData
from toobit.scan import run_scan
from toobit.sizing import contract_quantity_rules, calculate_structure_position_plan
from toobit.position_limits import MAX_OPEN_POSITIONS
from toobit.daily_risk import (
    DEFAULT_DAILY_LOSS_LIMIT, daily_loss_limit_hit, daily_net_pnl,
    new_daily_state, update_daily_snapshot, utc_day_key,
)


# All-in loss budget is capped at the allocated isolated margin (1-2 USDT).
RISK_CAP = Decimal("2.00")
MAX_MARGIN_FRACTION = Decimal("0.20")
TARGET_POSITION_MARGIN_USDT = Decimal("2.00")
MAX_POSITION_MARGIN_USDT = Decimal("2.00")
MIN_POSITION_MARGIN_USDT = Decimal("1.00")
FUNDING_PERIODS_RESERVED = 3


def _d(value: Any, name: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"Invalid {name}")
    return result


def opposite_signal_side(side: str) -> str:
    """Return the execution direction opposite to the final market signal."""
    normalized = side.upper() if isinstance(side, str) else ""
    if normalized == "LONG":
        return "SHORT"
    if normalized == "SHORT":
        return "LONG"
    raise ValueError("side must be LONG or SHORT")


def count_open_positions(positions: list[dict[str, Any]]) -> int:
    """Count every non-zero long or short position returned by the account API."""
    return sum(1 for row in positions if abs(_d(row.get("position", "0"), "position")) > 0)


def _record_opportunity_outcomes(
    report: dict[str, Any],
    bucket: str,
    candidates: list[dict[str, Any]],
    *,
    reason_code: str,
    reason: str,
    **details: Any,
) -> None:
    """Append auditable outcomes while preserving each candidate's signal metrics."""
    for candidate in candidates:
        report[bucket].append({
            **candidate,
            "reason_code": reason_code,
            "reason": reason,
            **details,
        })


def _refresh_opportunity_counts(report: dict[str, Any]) -> None:
    report["confirmed_opportunity_count"] = len(report["confirmed_opportunities"])
    report["opened_opportunity_count"] = len(report["opened_opportunities"])
    report["rejected_by_position_capacity_count"] = len(report["rejected_by_position_capacity"])
    report["not_traded_opportunity_count"] = len(report["not_traded_opportunities"])
    report["execution_uncertain_opportunity_count"] = len(report["execution_uncertain_opportunities"])


def run_cycle(client: ToobitFuturesClient | None = None) -> dict:
    api = client or ToobitFuturesClient()
    one_shot_test_requested = os.getenv("TOOBIT_ONE_SHOT_TEST_ENTRY", "").lower() == "true"
    scan_report = run_scan(api, random_test_mode=one_shot_test_requested)

    # The scanner now provides every qualifying signal, not only the top ten
    # display candidates. Keep best_signal as the sole normal entry selection.
    confirmed_opportunities = [] if one_shot_test_requested else list(
        scan_report.get("all_signal_candidates") or []
    )
    candidate = scan_report.get("best_signal")
    if not one_shot_test_requested and not confirmed_opportunities and candidate:
        # Compatibility with older scanner output and isolated unit-test fixtures.
        confirmed_opportunities = [candidate]
    if not one_shot_test_requested and candidate is None and confirmed_opportunities:
        candidate = confirmed_opportunities[0]

    if one_shot_test_requested:
        random_candidates = scan_report.get("random_test_entry_candidates") or []
        if random_candidates:
            selected = secrets.choice(random_candidates)
            candidate = {
                "symbol": selected["symbol"],
                "side": secrets.choice(["LONG", "SHORT"]),
                "selection_reason": "uniform random selection from active USDT-M contracts; direction independently randomized",
            }
        else:
            candidate = None

    opportunity_report: dict[str, Any] = {
        "scan_completed": True,
        "confirmed_opportunities": confirmed_opportunities,
        "confirmed_opportunity_count": len(confirmed_opportunities),
        "opened_opportunities": [],
        "opened_opportunity_count": 0,
        "rejected_by_position_capacity": [],
        "rejected_by_position_capacity_count": 0,
        "not_traded_opportunities": [],
        "not_traded_opportunity_count": 0,
        "execution_uncertain_opportunities": [],
        "execution_uncertain_opportunity_count": 0,
        "entry_policy": "At most the highest-ranked signal is submitted per execution cycle.",
    }

    def finish() -> dict:
        _refresh_opportunity_counts(opportunity_report)
        return result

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
        "opportunity_report": opportunity_report,
    }

    if not candidate:
        result["reason"] = (
            "No valid, liquid, sufficiently tight-spread contract with a non-zero closed-candle direction; no test order sent"
            if one_shot_test_requested else
            ("No qualifying signal; live gates and credentials are ready, waiting for a signal"
             if live_ready else
             "No qualifying signal; live execution is not fully enabled or credentials are unavailable")
        )
        return finish()

    if not live_enabled:
        result["reason"] = "Automatic entry gates are disabled; signal/test candidate is preview only"
        if confirmed_opportunities:
            disabled = []
            if not auto_entry_enabled:
                disabled.append("TOOBIT_AUTO_ENTRY_ENABLED is false")
            if not live_trading_enabled:
                disabled.append("TOOBIT_LIVE_TRADING_ENABLED is false")
            _record_opportunity_outcomes(
                opportunity_report, "not_traded_opportunities", confirmed_opportunities,
                reason_code="LIVE_ENTRY_GATES_DISABLED",
                reason="; ".join(disabled),
            )
        return finish()

    if not credentials_available:
        result["mode"] = "LIVE_NOT_READY"
        result["reason"] = "Live entry gates are enabled but API credentials are unavailable"
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", confirmed_opportunities,
            reason_code="API_CREDENTIALS_UNAVAILABLE",
            reason=result["reason"],
        )
        return finish()

    # Reconcile the UTC-day loss limit before any live entry attempt. Fail closed
    # and report the confirmed signals if the risk check cannot be completed.
    now_ms = int(time.time() * 1000)
    try:
        daily_snapshot = api.get_daily_risk_snapshot(timestamp_ms=now_ms)
        daily_state = update_daily_snapshot(
            new_daily_state(utc_day_key(now_ms)), **daily_snapshot,
        )
        current_daily_pnl = daily_net_pnl(daily_state)
    except Exception as exc:
        result["mode"] = "DAILY_RISK_CHECK_FAILED"
        result["reason"] = "Daily risk snapshot could not be verified; all new entries remain blocked"
        result["execution_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        result["fatal_error"] = result["reason"]
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", confirmed_opportunities,
            reason_code="DAILY_RISK_CHECK_FAILED",
            reason=result["reason"],
        )
        return finish()

    if daily_loss_limit_hit(daily_state, limit_usdt=DEFAULT_DAILY_LOSS_LIMIT):
        result["mode"] = "DAILY_RISK_LOCKED"
        result["reason"] = "Daily loss limit reached; new entries are blocked"
        result["daily_net_pnl_usdt"] = str(current_daily_pnl)
        result["daily_loss_limit_usdt"] = str(DEFAULT_DAILY_LOSS_LIMIT)
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", confirmed_opportunities,
            reason_code="DAILY_LOSS_LIMIT",
            reason=result["reason"],
        )
        return finish()

    symbol = str(candidate["symbol"])
    signal_side = str(candidate["side"]).upper()
    if signal_side not in {"LONG", "SHORT"}:
        result["mode"] = "INVALID_SIGNAL"
        result["reason"] = "Selected signal has an invalid direction"
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", [candidate],
            reason_code="INVALID_SIGNAL_DIRECTION", reason=result["reason"],
        )
        remaining = [
            item for item in confirmed_opportunities
            if (item.get("symbol"), item.get("side")) != (candidate.get("symbol"), candidate.get("side"))
        ]
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", remaining,
            reason_code="NOT_SELECTED_BEST_SIGNAL",
            reason="A higher-ranked signal was selected for this cycle.",
            selected_symbol=symbol,
        )
        return finish()

    # Execute in the strategy direction; no legacy direction inversion.
    side = signal_side
    result["signal_side"] = signal_side
    result["execution_side"] = side
    result["direction_reversed"] = False

    if not one_shot_test_requested:
        signal_time = int(candidate["signal_candle_open_time"])
        if now_ms - signal_time > 120_000:
            result["mode"] = "SIGNAL_TOO_OLD"
            result["reason"] = "Selected 1m entry confirmation is older than 120 seconds"
            _record_opportunity_outcomes(
                opportunity_report, "not_traded_opportunities", [candidate],
                reason_code="SIGNAL_TOO_OLD", reason=result["reason"],
            )
            remaining = [
                item for item in confirmed_opportunities
                if (item.get("symbol"), item.get("side")) != (candidate.get("symbol"), candidate.get("side"))
            ]
            _record_opportunity_outcomes(
                opportunity_report, "not_traded_opportunities", remaining,
                reason_code="NOT_SELECTED_BEST_SIGNAL",
                reason="The existing entry policy does not fall back to a lower-ranked signal.",
                selected_symbol=symbol,
            )
            return finish()

    # Recheck the account-wide open-position cap before sizing/configuration.
    try:
        positions = api.get_futures_positions()
        open_count = count_open_positions(positions)
    except Exception as exc:
        result["mode"] = "OPEN_POSITION_CHECK_FAILED"
        result["reason"] = "Open positions could not be reconciled; new entries remain blocked"
        result["execution_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        result["fatal_error"] = result["reason"]
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", confirmed_opportunities,
            reason_code="OPEN_POSITION_CHECK_FAILED", reason=result["reason"],
        )
        return finish()

    result["open_positions"] = open_count
    result["max_open_positions"] = MAX_OPEN_POSITIONS
    if open_count >= MAX_OPEN_POSITIONS:
        result["mode"] = "MAX_POSITION_CAP_REACHED"
        result["reason"] = (
            f"Account already has the maximum {MAX_OPEN_POSITIONS} open positions; "
            "new entries are blocked"
        )
        _record_opportunity_outcomes(
            opportunity_report, "rejected_by_position_capacity", confirmed_opportunities,
            reason_code="MAX_OPEN_POSITIONS",
            reason=result["reason"],
            open_positions=open_count,
            max_open_positions=MAX_OPEN_POSITIONS,
        )
        return finish()

    # Record every lower-ranked signal too: current strategy deliberately submits
    # only best_signal per cycle, even when spare capacity remains.
    lower_ranked = [
        item for item in confirmed_opportunities
        if (item.get("symbol"), item.get("side")) != (candidate.get("symbol"), candidate.get("side"))
    ]
    _record_opportunity_outcomes(
        opportunity_report, "not_traded_opportunities", lower_ranked,
        reason_code="NOT_SELECTED_BEST_SIGNAL",
        reason="A higher-ranked signal was selected; the current strategy submits at most one entry per cycle.",
        selected_symbol=symbol,
    )

    # Sizing, contract rules, funding, and leverage are all pre-entry checks.
    # If one fails, record the selected opportunity explicitly and fail the job
    # after printing its structured report.
    try:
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

        entry_reference = _d(candidate["entry_reference_price"], "strategy entry reference")
        structural_stop = _d(candidate["stop_loss_price"], "structural stop")
        structural_target = _d(candidate["take_profit_price"], "structural target")
        if (side == "LONG" and not structural_stop < entry_reference < structural_target) or (
            side == "SHORT" and not structural_target < entry_reference < structural_stop
        ):
            raise ValueError("Strategy stop/target do not bracket the intended entry")
        plan = calculate_structure_position_plan(
            symbol=symbol, risk_budget_usdt=RISK_CAP,
            available_margin_usdt=available, max_margin_fraction=MAX_MARGIN_FRACTION,
            target_margin_usdt=TARGET_POSITION_MARGIN_USDT,
            max_position_margin_usdt=MAX_POSITION_MARGIN_USDT,
            entry_price=entry_reference, stop_price=structural_stop,
            contract_multiplier=contract["contractMultiplier"],
            quantity_step=step, minimum_quantity=minimum, leverage_tiers=tiers,
            entry_fee_rate=rates["openTakerFee"], exit_fee_rate=rates["closeTakerFee"],
            slippage_rate_per_leg="0.003", funding_rate_per_period=rate,
            funding_periods_reserved=FUNDING_PERIODS_RESERVED,
        )
        if plan.position.margin_usdt < MIN_POSITION_MARGIN_USDT:
            raise ValueError("Exchange-valid size is below the 1 USDT isolated-margin floor")
        gross_reward = abs(structural_target-entry_reference) * plan.position.quantity_contracts * _d(contract["contractMultiplier"], "contract multiplier")
        net_reward = gross_reward - plan.costs.total_reserved_costs_usdt
        net_risk = plan.position.planned_stop_loss_usdt + plan.costs.total_reserved_costs_usdt
        if net_reward <= 0 or net_risk <= 0 or net_reward / net_risk < Decimal("1.5"):
            raise ValueError("Net reward/risk after estimated fees, slippage and funding is below 1.5")
        result["execution"] = {
            "symbol": symbol, "signal_side": signal_side, "side": side,
            "entry_reference_price": str(entry_reference),
            "stop_loss_price": str(structural_stop),
            "take_profit_price": str(structural_target),
            "gross_reward_risk": str(candidate.get("gross_reward_risk")),
            "net_reward_risk": str(net_reward/net_risk),
            "quantity_contracts": str(plan.position.quantity_contracts),
            "leverage": plan.position.leverage,
            "notional_usdt": str(plan.position.notional_usdt),
            "margin_usdt": str(plan.position.margin_usdt),
            "planned_stop_loss_usdt": str(plan.position.planned_stop_loss_usdt),
            "reserved_costs_usdt": str(plan.costs.total_reserved_costs_usdt),
            "total_planned_risk_usdt": str(plan.total_planned_risk_usdt),
            "funding_period": period, "funding_periods_reserved": FUNDING_PERIODS_RESERVED,
        }
    except Exception as exc:
        result["mode"] = "ENTRY_PREFLIGHT_BLOCKED"
        result["reason"] = "Selected opportunity passed signal checks but failed an account/contract/risk preflight"
        result["execution_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        result["fatal_error"] = result["reason"]
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", [candidate],
            reason_code="EXECUTION_PREFLIGHT_FAILED",
            reason=result["reason"],
            error=result["execution_error"],
        )
        return finish()

    # Set leverage only after all read-only validations and only in explicitly
    # enabled live mode. Then entry wrapper installs/read-backs MARK_PRICE SL.
    try:
        api.configure_leverage_for_plan(symbol, plan.position)
    except Exception as exc:
        result["mode"] = "LEVERAGE_CONFIGURATION_FAILED"
        result["reason"] = "Selected opportunity passed sizing but the exchange leverage configuration failed"
        result["execution_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        result["fatal_error"] = result["reason"]
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", [candidate],
            reason_code="LEVERAGE_CONFIGURATION_FAILED",
            reason=result["reason"],
            error=result["execution_error"],
        )
        return finish()

    try:
        entry = api.place_ioc_entry_and_protect(
            symbol=symbol,
            side=side,
            quantity_contracts=plan.position.quantity_contracts,
            planned_total_risk_usdt=plan.total_planned_risk_usdt,
            stop_loss_price=structural_stop,
            take_profit_price=structural_target,
            planned_stop_loss_usdt=plan.position.planned_stop_loss_usdt,
            reserved_costs_usdt=plan.costs.total_reserved_costs_usdt,
            allow_live_order=True,
        )
    except Exception as exc:
        result["mode"] = "ENTRY_SUBMISSION_UNCERTAIN"
        result["reason"] = "Entry submission raised an error; exchange position/order state must be reconciled before retrying"
        result["execution_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        result["fatal_error"] = result["reason"]
        _record_opportunity_outcomes(
            opportunity_report, "execution_uncertain_opportunities", [candidate],
            reason_code="ENTRY_SUBMISSION_UNCERTAIN",
            reason=result["reason"],
            error=result["execution_error"],
        )
        return finish()

    result["mode"] = "LIVE_TEST_ENTRY_ATTEMPTED" if one_shot_test_requested else "LIVE_ENTRY_ATTEMPTED"
    result["execution"]["entry_result"] = entry
    result["entry_orders_sent"] = 1 if entry.get("opened") else 0
    if entry.get("opened"):
        opportunity_report["opened_opportunities"].append({
            **candidate,
            "entry_price": entry.get("actualEntryPrice"),
            "quantity": entry.get("actualQuantity"),
            "stop_loss_price": entry.get("stopLossPrice"),
            "take_profit_price": entry.get("takeProfitPrice"),
            "signal_side": signal_side,
            "execution_side": side,
        })
    else:
        entry_status = entry.get("entry", {}).get("status")
        _record_opportunity_outcomes(
            opportunity_report, "not_traded_opportunities", [candidate],
            reason_code="ENTRY_NOT_OPENED",
            reason="The entry wrapper did not confirm that a protected position was opened.",
            entry_status=entry_status,
        )
    return finish()


def main() -> None:
    try:
        result = run_cycle()
    except Exception as exc:
        # A scan-level/safe-mode failure means the opportunity list is incomplete;
        # make that explicit rather than looking like a completed zero-signal scan.
        result = {
            "mode": "CYCLE_FAILED",
            "entry_orders_sent": 0,
            "opportunity_report": {
                "scan_completed": False,
                "confirmed_opportunities": [],
                "confirmed_opportunity_count": 0,
                "opened_opportunities": [],
                "opened_opportunity_count": 0,
                "rejected_by_position_capacity": [],
                "rejected_by_position_capacity_count": 0,
                "not_traded_opportunities": [],
                "not_traded_opportunity_count": 0,
                "execution_uncertain_opportunities": [],
                "execution_uncertain_opportunity_count": 0,
                "incomplete_reason": "The scan/execution cycle failed before a complete opportunity report could be produced.",
            },
            "execution_error": f"{type(exc).__name__}: {str(exc)[:240]}",
        }
        print(json.dumps(result, indent=2, default=str, sort_keys=True))
        raise

    print(json.dumps(result, indent=2, default=str, sort_keys=True))
    if result.get("fatal_error"):
        raise RuntimeError(result["fatal_error"])
    if result["mode"] == "WAITING_FOR_SIGNAL":
        print("ENTRY_WAITING_FOR_SIGNAL: no orders were sent.")
    elif result["mode"] == "PREVIEW_ONLY":
        print("ENTRY_PREVIEW_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
