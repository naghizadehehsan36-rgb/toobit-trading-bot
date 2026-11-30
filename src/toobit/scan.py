"""One-shot read-only Toobit USDT-M market scan; no order actions."""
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
    offset = abs(int(time.time() * 1000) - server_time_ms)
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


def run_scan(client: ToobitFuturesClient | None = None, *, random_test_mode: bool = False) -> dict:
    api = client or ToobitFuturesClient()
    market = ToobitMarketData(api)
    first_server_time = market.server_time()
    _check_clock(first_server_time)
    exchange = api.get_exchange_info()
    contracts = {
        row["symbol"]: row for row in exchange.get("contracts", [])
        if isinstance(row, dict) and row.get("status") == "TRADING"
        and row.get("inverse") is False and row.get("quoteAsset") == "USDT"
        and isinstance(row.get("symbol"), str)
    }

    # Manual one-shot test mode deliberately bypasses market-signal, turnover,
    # spread, candle, and order-book selection rules. It only enumerates
    # exchange-listed, currently trading USDT-margined linear contracts.
    if random_test_mode:
        return _json_safe({
            "mode": "RANDOM_TEST_SELECTION",
            "eligible_contracts": len(contracts),
            "random_test_entry_candidates": [{"symbol": symbol} for symbol in sorted(contracts)],
            "entry_orders_sent": 0,
            "note": "Random test selection only; execution/account/risk and exchange validity safeguards are enforced downstream.",
        })
    tickers = market.contract_tickers_24h()
    if contracts and not tickers:
        raise ToobitAPIError("24h ticker feed returned no rows; safe mode")
    ticker_by_symbol = {row["s"]: row for row in tickers if row.get("s") in contracts}
    server_time = market.server_time()
    _check_clock(server_time)
    clock_offset_ms = server_time - int(time.time() * 1000)

    universe = []
    exclusions: Counter[str] = Counter()
    for symbol, ticker in ticker_by_symbol.items():
        try:
            turnover = _decimal(ticker["qv"], "24h quote volume")
            if turnover > Decimal("1000000"):
                universe.append((symbol, turnover))
            else:
                exclusions["24h_quote_volume_not_above_1m_usdt"] += 1
        except (ValueError, KeyError, TypeError):
            exclusions["invalid_24h_quote_volume"] += 1
    universe.sort(key=lambda item: item[1], reverse=True)

    candidates: list[dict] = []
    test_entry_candidates: list[dict] = []
    rejections: Counter[str] = Counter()
    failures = 0
    failure_reasons: Counter[str] = Counter()
    for symbol, turnover in universe:
        try:
            rows5 = market.klines(
                symbol, interval="5m", limit=12,
                start_time_ms=server_time - 12 * 300_000, end_time_ms=server_time,
            )
            depth_started = time.monotonic()
            book = market.depth(symbol, limit=5)
            if (time.monotonic() - depth_started) * 1000 > 2_000:
                raise ValueError("order-book snapshot request took more than 2 seconds")
            if not book["b"] or not book["a"]:
                raise ValueError("empty order book")
            if int(book["t"]) <= 0:
                raise ValueError("invalid order-book matching timestamp")
            bid = _decimal(book["b"][0][0], "best bid")
            ask = _decimal(book["a"][0][0], "best ask")
            symbol_server_time = int(time.time() * 1000) + clock_offset_ms
            book_time_ms = int(book["t"])
            if abs(symbol_server_time - book_time_ms) > 2_000:
                raise ValueError("order-book exchange timestamp is stale")
            candles = parse_candles(rows5, server_time_ms=symbol_server_time)
            found = analyze_symbol(
                symbol=symbol, candles=candles, server_time_ms=symbol_server_time,
                volume_24h_usdt=turnover, best_bid=bid, best_ask=ask,
                book_time_ms=book_time_ms,
                diagnostics={"symbol_filter_rejections": rejections},
            )
            candidates.extend(found)

            # Explicit one-shot test candidates bypass only the +/-10% momentum
            # threshold. Contract status, USDT quote, turnover, closed-candle
            # integrity, spread, book, and all execution/account/risk gates remain.
            spread_pct = (ask - bid) / ((ask + bid) / Decimal("2")) * Decimal("100")
            if len(candles) >= 7 and turnover > Decimal("1000000") and spread_pct <= Decimal("0.15"):
                move_pct = (candles[-1].close / candles[-7].close - Decimal("1")) * Decimal("100")
                if move_pct != 0:
                    test_entry_candidates.append({
                        "symbol": symbol,
                        "side": "LONG" if move_pct > 0 else "SHORT",
                        "score": abs(move_pct),
                        "price_move_30m_pct": move_pct,
                        "volume_24h_usdt": turnover,
                        "spread_pct": spread_pct,
                        "reference_close_30m_ago": candles[-7].close,
                        "latest_closed_price": candles[-1].close,
                        "executable_price": ask if move_pct > 0 else bid,
                        "signal_candle_open_time": candles[-1].open_time,
                        "selection_reason": "one-shot test: direction follows sign of last closed 30m move",
                    })
        except (ValueError, ToobitAPIError, KeyError, TypeError) as exc:
            failures += 1
            failure_reasons[f"{type(exc).__name__}: {str(exc)[:120]}"] += 1

    if universe and Decimal(failures) / Decimal(len(universe)) > Decimal("0.20"):
        raise ToobitAPIError(
            f"More than 20% of eligible contracts lacked valid market data "
            f"({failures}/{len(universe)}); safe mode. "
            f"reasons={dict(failure_reasons.most_common(8))}"
        )
    # Best-effort analytics enrich already-qualified signals. Missing analytics
    # never removes a signal or changes any execution/risk gate.
    if candidates:
        funding_by_symbol: dict[str, dict] = {}
        try:
            funding_by_symbol = {
                row["symbol"]: row for row in market.funding_rates()
                if isinstance(row, dict) and isinstance(row.get("symbol"), str)
            }
        except Exception:
            funding_by_symbol = {}

        for item in candidates:
            context: dict[str, Any] = {
                "funding_rate": None, "funding_period": None,
                "open_interest_size": None, "long_short_ratio": None,
                "long_account_ratio": None, "short_account_ratio": None,
                "analytics_available": [], "analytics_unavailable": [],
            }
            funding = funding_by_symbol.get(item["symbol"])
            if funding is not None:
                try:
                    context["funding_rate"] = _decimal(funding["rate"], "funding rate")
                    context["funding_period"] = str(funding.get("period") or "")
                    context["analytics_available"].append("funding_rate")
                except (KeyError, ValueError, TypeError):
                    context["analytics_unavailable"].append("funding_rate")
            else:
                context["analytics_unavailable"].append("funding_rate")

            try:
                oi = market.open_interest(item["symbol"])
                context["open_interest_size"] = _decimal(oi["size"], "open interest")
                context["analytics_available"].append("open_interest")
            except Exception:
                context["analytics_unavailable"].append("open_interest")

            try:
                ratio = market.long_short_ratio(item["symbol"], period="5m")
                long_share = _decimal(ratio["longAccount"], "long account ratio")
                short_share = _decimal(ratio["shortAccount"], "short account ratio")
                ls_ratio = _decimal(ratio["longShortRatio"], "long/short ratio")
                if not (Decimal("0") <= long_share <= Decimal("1")
                        and Decimal("0") <= short_share <= Decimal("1")
                        and long_share + short_share > 0 and ls_ratio > 0):
                    raise ValueError("invalid long/short ratio values")
                context["long_short_ratio"] = ls_ratio
                context["long_account_ratio"] = long_share
                context["short_account_ratio"] = short_share
                context["analytics_available"].append("long_short_ratio")
            except Exception:
                context["analytics_unavailable"].append("long_short_ratio")

            # Bounded adjustment (maximum +/-5%): momentum remains the
            # qualification rule; context only helps rank close candidates.
            context_score = Decimal("0")
            if context["funding_rate"] is not None:
                signed_funding = context["funding_rate"] if item["side"] == "LONG" else -context["funding_rate"]
                context_score += max(Decimal("-1"), min(Decimal("1"), -signed_funding / Decimal("0.001"))) * Decimal("0.5")
            if context["long_account_ratio"] is not None:
                crowded_share = context["long_account_ratio"] if item["side"] == "LONG" else context["short_account_ratio"]
                context_score += max(Decimal("-1"), min(Decimal("1"), (Decimal("0.5") - crowded_share) / Decimal("0.25"))) * Decimal("0.5")
            context["context_score"] = context_score
            item["analytics"] = context
            item["priority_score"] = item["score"] * (Decimal("1") + context_score * Decimal("0.05"))

    rank_key = lambda r: (r.get("priority_score", r["score"]), r["score"])
    all_longs = sorted((r for r in candidates if r["side"] == "LONG"),
                       key=rank_key, reverse=True)
    all_shorts = sorted((r for r in candidates if r["side"] == "SHORT"),
                        key=lambda r: r["score"], reverse=True)
    ranked_all = sorted(all_longs + all_shorts, key=lambda r: r["score"], reverse=True)
    longs = all_longs[:10]
    shorts = all_shorts[:10]
    return _json_safe({
        "mode": "READ_ONLY",
        "server_time_ms": server_time,
        "eligible_contracts": len(universe),
        "analyzed_contracts": len(universe) - failures,
        "failed_contracts": failures,
        "failure_reasons": dict(failure_reasons),
        "strategy_diagnostics": {
            "universe_exclusions": dict(exclusions),
            "signal_rejections": dict(rejections),
            "selection_rules": [
                "24h quote turnover strictly greater than 1,000,000 USDT",
                "absolute move strictly greater than 10% over the last 30 minutes",
            ],
            "analytics_context": "Best-effort Toobit funding, open-interest, and 5m global long/short data enrich ranking only; unavailable analytics never block a signal.",
        },
        "long_candidates": longs,
        "short_candidates": shorts,
        # Keep every confirmed signal for the execution-cycle audit report.
        # The legacy display lists remain capped at ten per direction and the
        # best_signal selection/entry priority is unchanged.
        "all_signal_candidates": ranked_all,
        "all_signal_candidate_count": len(ranked_all),
        "best_signal": ranked_all[0] if ranked_all else None,
        "test_entry_candidates": _json_safe(sorted(test_entry_candidates, key=lambda r: r["score"], reverse=True)[:10]),
        "entry_orders_sent": 0,
        "note": "Read-only scan. Momentum and turnover remain the only signal qualification rules. Funding, open interest, and long/short ratio are best-effort ranking context only; missing analytics never veto a signal. Existing execution safeguards are unchanged.",
    })


def main() -> None:
    report = run_scan()
    print(json.dumps(report, indent=2, sort_keys=True))
    print("READ_ONLY_SCAN_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
