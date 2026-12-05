"""One-shot read-only Toobit USDT-M market scan; no order actions."""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from decimal import Decimal
from typing import Any

from .client import ToobitFuturesClient, ToobitAPIError
from .market_analysis import parse_candles
from .strategy_engine import analyze_strategy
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


def _clamp(value: Decimal, low: Decimal = Decimal("-1"), high: Decimal = Decimal("1")) -> Decimal:
    return max(low, min(high, value))


def _trade_flow_imbalance(rows: list[dict[str, Any]]) -> tuple[Decimal, Decimal, Decimal]:
    """Return signed taker-flow imbalance and quote-notional buy/sell totals."""
    buy = Decimal("0")
    sell = Decimal("0")
    for row in rows:
        notional = _decimal(row["p"], "trade price") * _decimal(row["q"], "trade quantity")
        if _decimal(row["p"], "trade price") <= 0 or _decimal(row["q"], "trade quantity") <= 0 or notional <= 0:
            raise ValueError("trade price and quantity must be positive")
        # Toobit ibm=True means buyer was maker, so the aggressive taker was a seller.
        if row["ibm"]:
            sell += notional
        else:
            buy += notional
    total = buy + sell
    if total <= 0:
        raise ValueError("recent trades contain no positive quote volume")
    imbalance = (buy - sell) / total
    return imbalance, buy, sell


def _oi_change_score(change_5m: Decimal | None, change_15m: Decimal | None) -> Decimal | None:
    available = []
    if change_5m is not None:
        available.append(_clamp(change_5m / Decimal("1")))
    if change_15m is not None:
        available.append(_clamp(change_15m / Decimal("2")))
    return sum(available, Decimal("0")) / Decimal(len(available)) if available else None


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

    # Manual one-shot test mode bypasses momentum, spread, candle and book
    # selection, but it must still respect the minimum 24h quote turnover.
    if random_test_mode:
        return _json_safe({
            "mode": "RANDOM_TEST_SELECTION",
            "eligible_contracts": len(universe),
            "random_test_entry_candidates": [
                {"symbol": symbol, "volume_24h_usdt": turnover}
                for symbol, turnover in universe
            ],
            "entry_orders_sent": 0,
            "note": "Random test selection enforces the 1,000,000 USDT minimum 24h turnover; other signal-selection rules are bypassed, while execution/account/risk safeguards remain enforced downstream.",
        })

    candidates: list[dict] = []
    test_entry_candidates: list[dict] = []
    rejections: Counter[str] = Counter()
    failures = 0
    stale_order_book_contracts = 0
    failure_reasons: Counter[str] = Counter()
    non_fatal_failure_reasons: Counter[str] = Counter()
    for symbol, turnover in universe:
        try:
            rows15 = market.klines(
                symbol, interval="15m", limit=60,
                start_time_ms=server_time - 60 * 900_000, end_time_ms=server_time,
            )
            rows5 = market.klines(
                symbol, interval="5m", limit=60,
                start_time_ms=server_time - 60 * 300_000, end_time_ms=server_time,
            )
            rows1 = market.klines(
                symbol, interval="1m", limit=40,
                start_time_ms=server_time - 40 * 60_000, end_time_ms=server_time,
            )
            book = market.depth(symbol, limit=100)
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
            found = analyze_strategy(
                symbol=symbol, rows15=rows15, rows5=rows5, rows1=rows1,
                now_ms=symbol_server_time, turnover=turnover,
                bids=book["b"], asks=book["a"],
            )
            candidates.extend(found)

            # Explicit one-shot test candidates bypass only the +/-4% momentum
            # threshold. Contract status, USDT quote, turnover, closed-candle
            # integrity, spread, book, and all execution/account/risk gates remain.
            spread_pct = (ask - bid) / ((ask + bid) / Decimal("2")) * Decimal("100")
            if len(candles) >= 7 and turnover >= Decimal("1000000") and spread_pct <= Decimal("0.15"):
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
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
            failure_reasons[reason] += 1
            if "order-book exchange timestamp is stale" in str(exc) or "order-book data is stale" in str(exc):
                # An unchanged book timestamp on a quiet contract is a
                # symbol-level data-quality rejection, not a market-wide outage.
                stale_order_book_contracts += 1
                non_fatal_failure_reasons["stale_order_book_timestamp_symbol_skipped"] += 1
            else:
                failures += 1

    if universe and Decimal(failures) / Decimal(len(universe)) > Decimal("0.20"):
        raise ToobitAPIError(
            f"More than 20% of eligible contracts lacked valid market data "
            f"({failures}/{len(universe)}); safe mode. "
            f"reasons={dict(failure_reasons.most_common(8))}"
        )
    # Best-effort analytics enrich already-qualified signals. Missing analytics
    # never removes a signal or changes any execution/risk gate.
    oi_state_path = os.getenv("TOOBIT_OI_STATE_PATH", "").strip()
    oi_history = load_history(oi_state_path) if oi_state_path else []
    oi_history_updated = False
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
                "open_interest_size": None, "open_interest_change_5m_pct": None,
                "open_interest_change_15m_pct": None, "open_interest_momentum_score": None,
                "long_short_ratio": None, "long_account_ratio": None, "short_account_ratio": None,
                "taker_buy_quote_volume": None, "taker_sell_quote_volume": None,
                "taker_flow_imbalance": None,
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
                change_5m = percentage_change(
                    oi_history, symbol=item["symbol"], current_size=context["open_interest_size"],
                    now_ms=server_time, window="5m",
                )
                change_15m = percentage_change(
                    oi_history, symbol=item["symbol"], current_size=context["open_interest_size"],
                    now_ms=server_time, window="15m",
                )
                context["open_interest_change_5m_pct"] = change_5m
                context["open_interest_change_15m_pct"] = change_15m
                context["open_interest_momentum_score"] = _oi_change_score(change_5m, change_15m)
                oi_history = add_sample(
                    oi_history, symbol=item["symbol"], size=context["open_interest_size"],
                    timestamp_ms=server_time, now_ms=server_time,
                )
                oi_history_updated = True
                if context["open_interest_momentum_score"] is not None:
                    context["analytics_available"].append("open_interest_change")
                else:
                    context["analytics_unavailable"].append("open_interest_change_warmup")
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

            try:
                trades = market.recent_trades(item["symbol"], limit=60)
                imbalance, buy_quote, sell_quote = _trade_flow_imbalance(trades)
                context["taker_flow_imbalance"] = imbalance
                context["taker_buy_quote_volume"] = buy_quote
                context["taker_sell_quote_volume"] = sell_quote
                context["analytics_available"].append("recent_taker_flow")
            except Exception:
                context["analytics_unavailable"].append("recent_taker_flow")

            # Four equally weighted context components; total adjustment is capped at +/-5%.
            context_components = []
            if context["funding_rate"] is not None:
                signed_funding = context["funding_rate"] if item["side"] == "LONG" else -context["funding_rate"]
                context_components.append(_clamp(-signed_funding / Decimal("0.001")) * Decimal("0.25"))
            if context["long_account_ratio"] is not None:
                crowded_share = context["long_account_ratio"] if item["side"] == "LONG" else context["short_account_ratio"]
                context_components.append(_clamp((Decimal("0.5") - crowded_share) / Decimal("0.25")) * Decimal("0.25"))
            if context["taker_flow_imbalance"] is not None:
                directional_flow = context["taker_flow_imbalance"] if item["side"] == "LONG" else -context["taker_flow_imbalance"]
                context_components.append(_clamp(directional_flow) * Decimal("0.25"))
            if context["open_interest_momentum_score"] is not None:
                context_components.append(_clamp(context["open_interest_momentum_score"]) * Decimal("0.25"))
            context_score = sum(context_components, Decimal("0"))
            context["context_score"] = context_score
            context["context_components_available"] = len(context_components)
            item["analytics"] = context
            item["priority_score"] = item["score"] * (Decimal("1") + context_score * Decimal("0.05"))

    oi_history_persistence_warning = None
    if oi_state_path and oi_history_updated:
        try:
            save_history(oi_state_path, oi_history)
        except Exception as exc:
            # Persistence is ranking context only; never turn an analytics
            # artifact write failure into a missed otherwise-valid signal.
            oi_history_persistence_warning = f"{type(exc).__name__}: {str(exc)[:160]}"

    rank_key = lambda r: (r.get("priority_score", r["score"]), r["score"])
    all_longs = sorted((r for r in candidates if r["side"] == "LONG"), key=rank_key, reverse=True)
    all_shorts = sorted((r for r in candidates if r["side"] == "SHORT"), key=rank_key, reverse=True)
    ranked_all = sorted(candidates, key=rank_key, reverse=True)
    longs = all_longs[:10]
    shorts = all_shorts[:10]
    return _json_safe({
        "mode": "READ_ONLY",
        "server_time_ms": server_time,
        "eligible_contracts": len(universe),
        "analyzed_contracts": len(universe) - failures - stale_order_book_contracts,
        "failed_contracts": failures + stale_order_book_contracts,
        "systemic_market_data_failures": failures,
        "stale_order_book_contracts": stale_order_book_contracts,
        "non_fatal_failure_reasons": dict(non_fatal_failure_reasons),
        "failure_reasons": dict(failure_reasons),
        "strategy_diagnostics": {
            "universe_exclusions": dict(exclusions),
            "signal_rejections": dict(rejections),
            "selection_rules": [
                "24h quote turnover at least 1,000,000 USDT",
                "15m channel structure + 5m ADX/ATR regime and breakout validation + 1m entry confirmation",
            ],
            "analytics_context": "Best-effort Toobit funding, 5m global long/short ratio, recent taker buy/sell flow, and sampled 5m/15m open-interest changes enrich ranking only; unavailable analytics never block a signal.",
            "oi_history_persistence_warning": oi_history_persistence_warning,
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
        "note": "Read-only scan. Adaptive channel strategy v1: 15m structure, 5m ADX/ATR phase and strong-breakout veto, 1m entry confirmation, minimum 3 channel touches, BLSH in ranges, trend-following pullbacks, and minimum gross RR 1.5. 24h quote turnover must exceed 1,000,000 USDT.",
    })


def main() -> None:
    report = run_scan()
    print(json.dumps(report, indent=2, sort_keys=True))
    print("READ_ONLY_SCAN_COMPLETE: no orders were sent.")


if __name__ == "__main__":
    main()
