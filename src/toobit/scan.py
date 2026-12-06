"""Read-only daily Supertrend + Bollinger scan across the backtested Toobit universe."""
from __future__ import annotations

import json
import time
from typing import Any

from .client import ToobitFuturesClient, ToobitAPIError
from .market_data import ToobitMarketData
from .supertrend_bollinger import (
    DAY_MS, TWELVE_HOURS_MS, UNIVERSE_UNDERLYINGS,
    analyze_daily_bars, pair_12h_into_daily,
)


def _check_clock(server_time_ms: int) -> None:
    offset = abs(int(time.time() * 1000) - server_time_ms)
    if offset > 1_000:
        raise ToobitAPIError(f"Local clock differs from Toobit by {offset} ms; safe mode")


def _underlying(contract: dict[str, Any]) -> str:
    value = contract.get("underlying")
    if isinstance(value, str) and value.strip():
        return value.upper()
    symbol = contract.get("symbol")
    if isinstance(symbol, str) and symbol:
        return symbol.split("-", 1)[0].upper()
    return ""


def run_scan(client: ToobitFuturesClient | None = None) -> dict[str, Any]:
    """Fetch complete daily sessions and return one long-only signal per active symbol."""
    api = client or ToobitFuturesClient()
    market = ToobitMarketData(api)
    server_time = market.server_time()
    _check_clock(server_time)
    exchange = api.get_exchange_info()
    requested = set(UNIVERSE_UNDERLYINGS)
    contracts: dict[str, dict[str, Any]] = {}
    for row in exchange.get("contracts", []):
        if not isinstance(row, dict):
            continue
        if (
            row.get("status") == "TRADING"
            and row.get("inverse") is False
            and row.get("quoteAsset") == "USDT"
            and _underlying(row) in requested
        ):
            contracts[_underlying(row)] = row

    missing_contracts = sorted(requested - set(contracts))
    symbol_signals: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    session_ends: set[int] = set()
    for underlying in UNIVERSE_UNDERLYINGS:
        contract = contracts.get(underlying)
        if contract is None:
            continue
        symbol = str(contract["symbol"])
        try:
            rows = market.klines(
                symbol, interval="12h", limit=1000,
                start_time_ms=max(0, server_time - 1000 * TWELVE_HOURS_MS),
                end_time_ms=server_time,
            )
            bars = pair_12h_into_daily(rows, server_time_ms=server_time)
            signal = analyze_daily_bars(symbol, bars)
            signal["underlying"] = underlying
            signal["daily_bars_available"] = len(bars)
            symbol_signals.append(signal)
            session_ends.add(int(signal["signal_session_end_time"]))
        except Exception as exc:
            errors[symbol] = f"{type(exc).__name__}: {str(exc)[:180]}"

    # A portfolio decision is only valid when every currently listed member of
    # the backtested universe has complete data from the same daily session.
    if errors:
        raise ToobitAPIError(
            "Supertrend/Bollinger scan incomplete; portfolio changes blocked. "
            + json.dumps({"symbol_errors": errors, "missing_contracts": missing_contracts}, sort_keys=True)
        )
    if not symbol_signals:
        raise ToobitAPIError("No active symbols from the backtested Supertrend/Bollinger universe")
    if len(session_ends) != 1:
        raise ToobitAPIError(
            f"Daily session mismatch across symbols: {sorted(session_ends)}; portfolio changes blocked"
        )
    session_end = next(iter(session_ends))
    if session_end > server_time or server_time - session_end > DAY_MS + 5 * 60 * 1000:
        raise ToobitAPIError("Latest common daily session is not fresh and closed")

    active = [x for x in symbol_signals if x["long_signal"]]
    return {
        "mode": "READ_ONLY",
        "strategy": "Supertrend + Bollinger exact Toobit backtest",
        "server_time_ms": server_time,
        "daily_session_end_ms": session_end,
        "timeframe": "daily bars from paired 12h candles, 12:00–12:00 UTC",
        "universe_requested": list(UNIVERSE_UNDERLYINGS),
        "universe_loaded": [x["underlying"] for x in symbol_signals],
        "missing_contracts": missing_contracts,
        "analyzed_contracts": len(symbol_signals),
        "active_long_count": len(active),
        "all_symbol_signals": symbol_signals,
        "all_signal_candidates": active,
        "best_signal": active[0] if active else None,
        "entry_orders_sent": 0,
        "strategy_rules": {
            "long": "Supertrend(10,3) bullish AND close above Bollinger middle SMA(20) AND SMA(TR,7)/SMA(TR,21)>0.85",
            "exit": "Close when any long-entry condition fails",
            "shorts": "disabled",
            "portfolio": "equal weight active symbols; max 20% per symbol; aggregate gross exposure <=1x; no leverage",
            "rebalance": "20% relative buffer; target nearest buffer edge",
        },
        "note": "Read-only scan; no orders sent. All currently trading members of the 11-symbol backtest universe must provide a complete, common daily session or the live portfolio cycle fails closed.",
    }


def main() -> None:
    report = run_scan()
    print(json.dumps(report, indent=2, default=str, sort_keys=True))
    print("READ_ONLY_SUPERTREND_BOLLINGER_SCAN_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
