"""One-shot read-only Toobit USDT-M market scan.

Run with: PYTHONPATH=src python -m toobit.scan
This module deliberately contains no order-placement or account-mutation calls.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from decimal import Decimal
from typing import Any

from .client import ToobitFuturesClient, ToobitAPIError
from .market_analysis import analyze_symbol, parse_candles
from .market_data import ToobitMarketData


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def _check_clock(server_time_ms: int) -> None:
    local_ms = int(time.time() * 1000)
    offset = abs(local_ms - server_time_ms)
    if offset > 1_000:
        raise ToobitAPIError(f"Local clock differs from Toobit by {offset} ms; safe mode")
    

def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def run_scan(client: ToobitFuturesClient | None = None) -> dict:
    api = client or ToobitFuturesClient()
    market = ToobitMarketData(api)

    # The server clock must be trustworthy before using any freshness window.
    first_server_time = market.server_time()
    _check_clock(first_server_time)

    exchange = api.get_exchange_info()
    contracts = {
        row["symbol"]: row for row in exchange.get("contracts", [])
        if isinstance(row, dict)
        and row.get("status") == "TRADING"
        and row.get("inverse") is False
        and row.get("quoteAsset") == "USDT"
        and isinstance(row.get("symbol"), str)
    }
    tickers = market.contract_tickers_24h()
    funding_rows = market.funding_rates()
    if contracts and (not tickers or not funding_rows):
        raise ToobitAPIError("One or more required market-data feeds returned no rows; safe mode")

    ticker_by_symbol = {row["s"]: row for row in tickers if row["s"] in contracts}
    funding_by_symbol = {row["symbol"]: row for row in funding_rows}

    # Use a fresh server timestamp after receiving the book ticker snapshot.
    server_time = market.server_time()
    _check_clock(server_time)
    # Reuse the validated exchange/local clock offset during this scan. This
    # avoids one extra time-endpoint request per symbol while preserving a
    # fresh local timestamp for each per-symbol depth snapshot.
    clock_offset_ms = server_time - int(time.time() * 1000)

    universe = []
    for symbol, ticker in ticker_by_symbol.items():
        try:
            turnover = _decimal(ticker["qv"], "24h quote volume")
            if turnover >= Decimal("1000000"):
                universe.append((symbol, turnover))
        except ValueError:
            continue
    universe.sort(key=lambda item: item[1], reverse=True)

    candidates: list[dict] = []
    skipped = 0
    failures = 0
    for symbol, turnover in universe:
        funding = funding_by_symbol.get(symbol)
        if funding is None:
            skipped += 1
            failure_reasons["missing_funding_row"] += 1
            continue
        try:
            rate = _decimal(funding["rate"], "funding rate")
            period = str(funding["period"])
            if not period:
                raise ValueError("missing funding period")
            rows5 = market.klines(
                symbol, interval="5m", limit=100,
                start_time_ms=server_time - 100 * 300_000, end_time_ms=server_time,
            )
            rows15 = market.klines(
                symbol, interval="15m", limit=100,
                start_time_ms=server_time - 100 * 900_000, end_time_ms=server_time,
            )
            rows1h = market.klines(
                symbol, interval="1h", limit=100,
                start_time_ms=server_time - 100 * 3_600_000, end_time_ms=server_time,
            )
            # Fetch a per-symbol order book only after the slower kline requests.\n            # A single bulk book-ticker snapshot becomes stale while hundreds of\n            # symbols are being analyzed, violating the strict 2-second rule.\n            book = market.depth(symbol, limit=5)\n            if not book["b"] or not book["a"]:\n                raise ValueError("empty order book")\n            book_time = int(book["t"])\n            bid = _decimal(book["b"][0][0], "best bid")\n            ask = _decimal(book["a"][0][0], "best ask")\n            # Timestamp the data after receiving the book so its age is measured\n            # against a fresh exchange clock, not the start of the whole scan.\n            symbol_server_time = market.server_time()\n            _check_clock(symbol_server_time)\n            candles5 = parse_candles(rows5, server_time_ms=symbol_server_time)\n            candles15 = parse_candles(rows15, server_time_ms=symbol_server_time, interval_ms=900_000)\n            candles1h = parse_candles(rows1h, server_time_ms=symbol_server_time, interval_ms=3_600_000)\n            found = analyze_symbol(
                symbol=symbol,
                candles=candles5,
                candles_15m=candles15,
                candles_1h=candles1h,
                server_time_ms=server_time,
                volume_24h_usdt=turnover,
                best_bid=bid,
                best_ask=ask,
                book_time_ms=book_time,
                funding_rate=rate,
                funding_period=period,
            )
            for candidate in found:
                candidate["volume_24h_usdt"] = turnover
                candidate["depth_check_pending"] = True
                candidates.append(candidate)
        except (ValueError, ToobitAPIError, KeyError, TypeError):
            failures += 1
            continue

    # Widespread per-symbol failures mean the scan cannot be trusted.
    if universe and Decimal(failures + skipped) / Decimal(len(universe)) > Decimal("0.20"):
        raise ToobitAPIError(
            f"More than 20% of eligible contracts lacked valid market data ({failures + skipped}/{len(universe)}); safe mode"
        )

    longs = sorted(
        (row for row in candidates if row["side"] == "LONG"),
        key=lambda row: row["score"], reverse=True,
    )[:10]
    shorts = sorted(
        (row for row in candidates if row["side"] == "SHORT"),
        key=lambda row: row["score"], reverse=True,
    )[:10]
    all_ranked = sorted(longs + shorts, key=lambda row: row["score"], reverse=True)
    report = {
        "mode": "READ_ONLY",
        "server_time_ms": server_time,
        "eligible_contracts": len(universe),
        "analyzed_contracts": len(universe) - skipped - failures,
        "skipped_contracts": skipped,
        "failed_contracts": failures,
        "long_candidates": longs,
        "short_candidates": shorts,
        "best_signal": all_ranked[0] if all_ranked else None,
        "entry_orders_sent": 0,
        "depth_check_pending": True,
        "note": "Watchlist only. Order-size depth, full execution safeguards, and live trading are not enabled.",
    }
    return _json_safe(report)


def main() -> None:
    report = run_scan()
    print(json.dumps(report, indent=2, sort_keys=True))
    print("READ_ONLY_SCAN_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
