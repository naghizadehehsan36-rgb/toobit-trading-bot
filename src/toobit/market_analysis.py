"""Read-only 30-minute momentum signal analysis for Toobit USDT-M contracts."""
from __future__ import annotations

from dataclasses import dataclass
from collections import Counter
from decimal import Decimal
from typing import Iterable, MutableMapping

D = Decimal
FIVE_MINUTES_MS = 300_000
THIRTY_MINUTES_MS = 1_800_000


@dataclass(frozen=True)
class Candle:
    open_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    quote_volume: Decimal


def parse_candles(
    rows: Iterable[list], *, server_time_ms: int, interval_ms: int = FIVE_MINUTES_MS
) -> list[Candle]:
    """Validate kline rows and retain only fully closed bars."""
    parsed: list[Candle] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            raise ValueError("malformed kline row")
        try:
            candle = Candle(
                open_time=int(row[0]), open=D(str(row[1])), high=D(str(row[2])),
                low=D(str(row[3])), close=D(str(row[4])), quote_volume=D(str(row[7])),
            )
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise ValueError("invalid numeric kline data") from exc
        values = (candle.open, candle.high, candle.low, candle.close, candle.quote_volume)
        if any(not value.is_finite() for value in values):
            raise ValueError("non-finite kline data")
        if candle.open_time in seen:
            raise ValueError("duplicate kline open time")
        seen.add(candle.open_time)
        if min(candle.open, candle.high, candle.low, candle.close) <= 0 or candle.quote_volume < 0:
            raise ValueError("non-positive price or negative volume in kline")
        if candle.high < max(candle.open, candle.close, candle.low):
            raise ValueError("inconsistent kline high")
        if candle.low > min(candle.open, candle.close, candle.high):
            raise ValueError("inconsistent kline low")
        if candle.open_time % interval_ms != 0:
            raise ValueError("candle open time is not aligned to its interval")
        if candle.open_time + interval_ms <= server_time_ms:
            parsed.append(candle)
    parsed.sort(key=lambda candle: candle.open_time)
    if any(b.open_time - a.open_time != interval_ms for a, b in zip(parsed, parsed[1:])):
        raise ValueError("missing or irregular candles")
    if parsed and server_time_ms - (parsed[-1].open_time + interval_ms) > interval_ms:
        raise ValueError("candle series is stale")
    return parsed


def analyze_symbol(
    *,
    symbol: str,
    candles: list[Candle],
    server_time_ms: int,
    volume_24h_usdt: Decimal | str | int | float,
    best_bid: Decimal | str | int | float,
    best_ask: Decimal | str | int | float,
    book_time_ms: int,
    diagnostics: MutableMapping[str, Counter[str]] | None = None,
) -> list[dict]:
    """Signal only when the last closed 5m close moved >10% over 30 minutes.

    The 24h quote turnover must be strictly greater than 1,000,000 USDT.
    Data-integrity and execution-quality checks are retained as safety controls,
    not additional momentum-selection indicators.
    """
    def reject(reason: str) -> None:
        if diagnostics is not None:
            diagnostics.setdefault("symbol_filter_rejections", Counter())[reason] += 1

    now = int(server_time_ms)
    if abs(now - int(book_time_ms)) > 2_000:
        raise ValueError("order-book data is stale")
    bid, ask = D(str(best_bid)), D(str(best_ask))
    if not bid.is_finite() or not ask.is_finite() or bid <= 0 or ask <= bid:
        raise ValueError("invalid best bid/ask")
    mid = (bid + ask) / D("2")
    spread_pct = (ask - bid) / mid * D("100")
    if spread_pct > D("0.15"):
        reject("spread_above_0.15_percent_execution_safety")
        return []
    turnover = D(str(volume_24h_usdt))
    if not turnover.is_finite() or turnover <= D("1000000"):
        reject("24h_quote_volume_not_above_1m_usdt")
        return []
    if len(candles) < 7:
        raise ValueError("at least seven closed 5m candles are required for a 30m comparison")
    if any(c.open_time + FIVE_MINUTES_MS > now for c in candles):
        raise ValueError("unclosed candle supplied to analyzer")
    if any(b.open_time - a.open_time != FIVE_MINUTES_MS for a, b in zip(candles, candles[1:])):
        raise ValueError("missing or irregular five-minute candles")

    latest = candles[-1]
    reference = candles[-7]
    move_pct = (latest.close / reference.close - D("1")) * D("100")
    if move_pct > D("10"):
        side = "LONG"
    elif move_pct < D("-10"):
        side = "SHORT"
    else:
        reject("30m_move_not_beyond_plus_or_minus_10_percent")
        return []

    executable = ask if side == "LONG" else bid
    return [{
        "symbol": symbol,
        "side": side,
        "score": abs(move_pct),
        "price_move_30m_pct": move_pct,
        "volume_24h_usdt": turnover,
        "spread_pct": spread_pct,
        "reference_close_30m_ago": reference.close,
        "latest_closed_price": latest.close,
        "executable_price": executable,
        "signal_candle_open_time": latest.open_time,
    }]
