"""One-shot read-only Toobit USDT-M market scan.

Run with: PYTHONPATH=src python -m toobit.scan
This module deliberately contains no order-placement or account-mutation calls.
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from decimal import Decimal
from typing import Any

from .client import ToobitFuturesClient, ToobitAPIError
from .market_analysis import analyze_symbol, parse_candles
from .market_data import ToobitMarketData
from .oi_history import add_sample, load_history, percentage_change, save_history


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

    # Recheck clock after loading global feeds, then reuse its validated offset
    # for fresh per-symbol timestamps without one extra API call per symbol.
    server_time = market.server_time()
    _check_clock(server_time)
    clock_offset_ms = server_time - int(time.time() * 1000)

    universe = []
    universe_exclusions: Counter[str] = Counter()
    for symbol, ticker in ticker_by_symbol.items():
        try:
            turnover = _decimal(ticker["qv"], "24h quote volume")
            if turnover >= Decimal("1000000"):
                universe.append((symbol, turnover))
            else:
                universe_exclusions["24h_quote_volume_below_1m_usdt"] += 1
        except (ValueError, KeyError, TypeError):
            universe_exclusions["invalid_24h_quote_volume"] += 1
            continue
    universe.sort(key=lambda item: item[1], reverse=True)

    # OI is auxiliary only. Sample a bounded liquid subset to avoid hundreds
    # of extra REST calls per scan; missing history never blocks price signals.
    oi_state_path = os.environ.get("TOOBIT_OI_STATE_PATH", ".state/open_interest.json")
    oi_history = load_history(oi_state_path)
    oi_observations: dict[str, dict] = {}
    oi_sample_failures = 0
    for symbol, _turnover in universe[:20]:
        try:
            oi_row = market.open_interest(symbol)
            oi_size = _decimal(oi_row["size"], "open interest size")
            oi_sample_time_ms = int(time.time() * 1000) + clock_offset_ms
            change_5m = percentage_change(
                oi_history, symbol=symbol, current_size=oi_size,
                now_ms=oi_sample_time_ms, window="5m",
            )
            change_15m = percentage_change(
                oi_history, symbol=symbol, current_size=oi_size,
                now_ms=oi_sample_time_ms, window="15m",
            )
            oi_history = add_sample(
                oi_history, symbol=symbol, size=oi_size,
                timestamp_ms=oi_sample_time_ms, now_ms=oi_sample_time_ms,
            )
            oi_observations[symbol] = {
                "sampled": True,
                "size": oi_size,
                "change_5m_pct": change_5m,
                "change_15m_pct": change_15m,
            }
        except (ValueError, ToobitAPIError, KeyError, TypeError):
            oi_sample_failures += 1
    oi_persistence_error = False
    if universe:
        try:
            save_history(oi_state_path, oi_history)
        except OSError:
            # Persistence is optional telemetry; it must not disable price-based scanning.
            oi_persistence_error = True

    candidates: list[dict] = []
    symbol_rejections: Counter[str] = Counter()
    direction_rejections: Counter[str] = Counter()
    skipped = 0
    failures = 0
    failure_reasons: Counter[str] = Counter()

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

            # A bulk book snapshot goes stale during a long multi-symbol scan.
            # Fetch each symbol's depth after its klines, immediately before use.
            depth_request_started = time.monotonic()
            book = market.depth(symbol, limit=5)
            depth_request_elapsed_ms = (time.monotonic() - depth_request_started) * 1000
            if depth_request_elapsed_ms > 2_000:
                raise ValueError("order-book snapshot request took more than 2 seconds")
            if not book["b"] or not book["a"]:
                raise ValueError("empty order book")
            # Toobit documents depth.t as the last matching time, not the time
            # the snapshot was generated. An unchanged but freshly fetched book
            # can therefore have an old t. Freshness is measured by request
            # round-trip time; keep t only as source metadata, never as snapshot age.
            book_matching_time_ms = int(book["t"])
            if book_matching_time_ms <= 0:
                raise ValueError("invalid order-book matching timestamp")
            bid = _decimal(book["b"][0][0], "best bid")
            ask = _decimal(book["a"][0][0], "best ask")
            symbol_server_time = int(time.time() * 1000) + clock_offset_ms
            book_time = symbol_server_time

            candles5 = parse_candles(rows5, server_time_ms=symbol_server_time)
            candles15 = parse_candles(
                rows15, server_time_ms=symbol_server_time, interval_ms=900_000
            )
            candles1h = parse_candles(
                rows1h, server_time_ms=symbol_server_time, interval_ms=3_600_000
            )
            found = analyze_symbol(
                symbol=symbol,
                candles=candles5,
                candles_15m=candles15,
                candles_1h=candles1h,
                server_time_ms=symbol_server_time,
                volume_24h_usdt=turnover,
                best_bid=bid,
                best_ask=ask,
                book_time_ms=book_time,
                funding_rate=rate,
                funding_period=period,
                diagnostics={
                    "symbol_filter_rejections": symbol_rejections,
                    "direction_filter_rejections": direction_rejections,
                },
            )
            for candidate in found:
                candidate["volume_24h_usdt"] = turnover
                candidate["depth_check_pending"] = True
                candidate["open_interest"] = oi_observations.get(
                    symbol,
                    {"sampled": False, "change_5m_pct": None, "change_15m_pct": None},
                )
                candidates.append(candidate)
        except (ValueError, ToobitAPIError, KeyError, TypeError) as exc:
            failures += 1
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
            failure_reasons[reason] += 1

    # Never weaken this threshold: widespread data failures invalidate a scan.
    if universe and Decimal(failures + skipped) / Decimal(len(universe)) > Decimal("0.20"):
        raise ToobitAPIError(
            f"More than 20% of eligible contracts lacked valid market data "
            f"({failures + skipped}/{len(universe)}); safe mode. "
            f"failures={failures}, skipped={skipped}, "
            f"reasons={dict(failure_reasons.most_common(8))}"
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
        "failure_reasons": dict(failure_reasons),
        "strategy_diagnostics": {
            "universe_exclusions": dict(universe_exclusions),
            "symbol_filter_rejections": dict(symbol_rejections),
            "direction_filter_rejections": dict(direction_rejections),
            "counting_note": "First failing rule per direction; LONG and SHORT are counted separately. These are strategy rejections, not data failures.",
        },
        "long_candidates": longs,
        "short_candidates": shorts,
        "best_signal": all_ranked[0] if all_ranked else None,
        "entry_orders_sent": 0,
        "depth_check_pending": True,
        "open_interest_diagnostics": {
            "sampled_symbols": len(oi_observations),
            "sample_failures": oi_sample_failures,
            "symbols_with_5m_delta": sum(
                1 for row in oi_observations.values() if row["change_5m_pct"] is not None
            ),
            "symbols_with_15m_delta": sum(
                1 for row in oi_observations.values() if row["change_15m_pct"] is not None
            ),
            "ranking_effect": "NONE_PENDING_CALIBRATION",
            "sampling_limit_per_scan": 20,
            "persistence_error": oi_persistence_error,
        },
        "note": "Watchlist only. OI is sampled for up to 20 liquid symbols and is informational only; order-size depth, full execution safeguards, and live trading are not enabled.",
    }
    return _json_safe(report)


def main() -> None:
    report = run_scan()
    print(json.dumps(report, indent=2, sort_keys=True))
    print("READ_ONLY_SCAN_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
