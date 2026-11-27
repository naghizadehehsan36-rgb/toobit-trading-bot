"""Read-only candle analysis for the approved Toobit momentum strategy.

This module is pure: it never sends, modifies, or cancels an order.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import Counter
from decimal import Decimal
from typing import Iterable, MutableMapping

from .scoring import calculate_score

D = Decimal
FIVE_MINUTES_MS = 300_000
FIFTEEN_MINUTES_MS = 900_000
ONE_HOUR_MS = 3_600_000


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
    """Validate exchange kline rows and retain only fully closed 5m bars."""
    parsed: list[Candle] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            raise ValueError("malformed kline row")
        try:
            candle = Candle(
                open_time=int(row[0]),
                open=D(str(row[1])),
                high=D(str(row[2])),
                low=D(str(row[3])),
                close=D(str(row[4])),
                quote_volume=D(str(row[7])),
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


def _aggregate(candles: list[Candle], interval_ms: int) -> list[Candle]:
    groups: dict[int, list[Candle]] = {}
    for candle in candles:
        bucket = candle.open_time // interval_ms * interval_ms
        groups.setdefault(bucket, []).append(candle)
    expected = interval_ms // FIVE_MINUTES_MS
    result = []
    for bucket, rows in sorted(groups.items()):
        if len(rows) != expected:
            continue
        if any(row.open_time != bucket + i * FIVE_MINUTES_MS for i, row in enumerate(rows)):
            continue
        result.append(Candle(
            open_time=bucket,
            open=rows[0].open,
            high=max(row.high for row in rows),
            low=min(row.low for row in rows),
            close=rows[-1].close,
            quote_volume=sum((row.quote_volume for row in rows), D("0")),
        ))
    return result


def _atr(candles: list[Candle], period: int = 14) -> Decimal:
    if len(candles) < period + 1:
        raise ValueError("insufficient candles for ATR")
    ranges = []
    for previous, current in zip(candles[-period-1:-1], candles[-period:]):
        ranges.append(max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        ))
    return sum(ranges, D("0")) / D(period)


def _ema(values: list[Decimal], period: int) -> Decimal:
    if len(values) < period:
        raise ValueError("insufficient values for EMA")
    alpha = D("2") / D(period + 1)
    result = sum(values[:period], D("0")) / D(period)
    for value in values[period:]:
        result = value * alpha + result * (D("1") - alpha)
    return result


def analyze_symbol(
    *,
    symbol: str,
    candles: list[Candle],
    server_time_ms: int,
    volume_24h_usdt: Decimal | str | int | float,
    best_bid: Decimal | str | int | float,
    best_ask: Decimal | str | int | float,
    book_time_ms: int,
    funding_rate: Decimal | str | int | float | None = None,
    funding_period: str | None = None,
    minimum_score: Decimal | str = "75",
    candles_15m: list[Candle] | None = None,
    candles_1h: list[Candle] | None = None,
    diagnostics: MutableMapping[str, Counter[str]] | None = None,
) -> list[dict]:
    """Return Long/Short candidates passing hard filters, with component scores.

    The caller must supply fresh validated book data and exchange time. Depth
    relative to the eventual sized order is intentionally a later sizing-stage
    check; this function does not authorize execution.
    """
    def reject(bucket: str, reason: str) -> None:
        if diagnostics is not None:
            diagnostics.setdefault(bucket, Counter())[reason] += 1

    now = int(server_time_ms)
    if abs(now - int(book_time_ms)) > 2_000:
        raise ValueError("order-book data is stale")
    bid, ask = D(str(best_bid)), D(str(best_ask))
    if not bid.is_finite() or not ask.is_finite() or bid <= 0 or ask <= bid:
        raise ValueError("invalid best bid/ask")
    mid = (bid + ask) / D("2")
    spread_pct = (ask - bid) / mid * D("100")
    if spread_pct > D("0.15"):
        reject("symbol_filter_rejections", "spread_above_0.15_percent")
        return []
    if D(str(volume_24h_usdt)) < D("1000000"):
        reject("symbol_filter_rejections", "24h_quote_volume_below_1m_usdt")
        return []
    if len(candles) < 40:
        raise ValueError("at least 40 completed 5m candles are required")

    # Defend against callers accidentally passing an open or stale candle.
    completed = [c for c in candles if c.open_time + FIVE_MINUTES_MS <= now]
    if len(completed) != len(candles):
        raise ValueError("unclosed candle supplied to analyzer")
    if any(b.open_time - a.open_time != FIVE_MINUTES_MS for a, b in zip(candles, candles[1:])):
        raise ValueError("missing or irregular five-minute candles")

    c5 = candles
    c15 = candles_15m if candles_15m is not None else _aggregate(c5, FIFTEEN_MINUTES_MS)
    c1h = candles_1h if candles_1h is not None else _aggregate(c5, ONE_HOUR_MS)
    for series, interval, label in (
        (c15, FIFTEEN_MINUTES_MS, "15m"),
        (c1h, ONE_HOUR_MS, "1h"),
    ):
        if any(row.open_time + interval > now for row in series):
            raise ValueError(f"unclosed {label} candle supplied to analyzer")
        if any(b.open_time - a.open_time != interval for a, b in zip(series, series[1:])):
            raise ValueError(f"missing or irregular {label} candles")
    if len(c15) < 16 or len(c1h) < 50:
        raise ValueError("insufficient complete 15m/1h candles")

    last5 = c5[-1]
    prior12 = c5[-13:-1]
    atr5 = _atr(c5[:-1])
    atr15 = _atr(c15[:-1])
    min5 = max(D("0.8"), atr5 / last5.close * D("100"))
    min15 = max(D("1.5"), atr15 / c15[-1].close * D("100"))
    move5 = (last5.close / c5[-2].close - D("1")) * D("100")
    move15 = (c15[-1].close / c15[-2].close - D("1")) * D("100")
    volume_mean = sum((c.quote_volume for c in c5[-21:-1]), D("0")) / D("20")
    if volume_mean <= 0:
        reject("symbol_filter_rejections", "zero_previous_20_candle_average_volume")
        return []
    volume_ratio = last5.quote_volume / volume_mean
    ema20 = _ema([c.close for c in c1h], 20)
    ema50 = _ema([c.close for c in c1h], 50)
    trend1h = (c1h[-1].close / c1h[-2].close - D("1")) * D("100")
    candle_range = last5.high - last5.low
    if candle_range > D("3") * atr5:
        reject("symbol_filter_rejections", "breakout_candle_range_above_3_atr")
        return []

    candidates = []
    directions = []
    if last5.close > max(c.high for c in prior12):
        directions.append("LONG")
    if last5.close < min(c.low for c in prior12):
        directions.append("SHORT")
    if "LONG" not in directions:
        reject("direction_filter_rejections", "LONG:no_12_candle_breakout")
    if "SHORT" not in directions:
        reject("direction_filter_rejections", "SHORT:no_12_candle_breakout")

    for side in directions:
        sign = D("1") if side == "LONG" else D("-1")
        if move5 * sign < min5:
            reject("direction_filter_rejections", f"{side}:5m_move_below_threshold")
            continue
        if move15 * sign < min15:
            reject("direction_filter_rejections", f"{side}:15m_move_below_threshold")
            continue
        if volume_ratio < D("2"):
            reject("direction_filter_rejections", f"{side}:5m_volume_below_2x_average")
            continue
        if side == "LONG" and not (ema20 > ema50 and trend1h >= D("0.5")):
            reject("direction_filter_rejections", "LONG:1h_trend_or_ema_not_bullish")
            continue
        if side == "SHORT" and not (ema20 < ema50 and trend1h <= D("-0.5")):
            reject("direction_filter_rejections", "SHORT:1h_trend_or_ema_not_bearish")
            continue
        if funding_rate is not None:
            rate = D(str(funding_rate))
            if not rate.is_finite():
                raise ValueError("invalid funding rate")
            if not funding_period:
                raise ValueError("funding period missing")
            if side == "LONG" and rate > D("0.001"):
                reject("direction_filter_rejections", "LONG:extreme_positive_funding")
                continue
            if side == "SHORT" and rate < D("-0.001"):
                reject("direction_filter_rejections", "SHORT:extreme_negative_funding")
                continue
        breakout = max(c.high for c in prior12) if side == "LONG" else min(c.low for c in prior12)
        executable = ask if side == "LONG" else bid
        if abs(executable - breakout) > D("1.5") * atr5:
            reject("direction_filter_rejections", f"{side}:executable_price_more_than_1.5_atr_from_breakout")
            continue
        score = calculate_score(
            move_5m_pct=move5 * sign,
            min_move_5m_pct=min5,
            move_15m_pct=move15 * sign,
            min_move_15m_pct=min15,
            volume_ratio=volume_ratio,
            trend_1h_pct=trend1h * sign,
        )
        if score.total < D(str(minimum_score)):
            reject("direction_filter_rejections", f"{side}:score_below_minimum_{minimum_score}")
            continue
        candidates.append({
            "symbol": symbol,
            "side": side,
            "score": score.total,
            "score_components": {
                "r5": score.r5, "r15": score.r15,
                "volume": score.volume, "trend": score.trend,
            },
            "move_5m_pct": move5,
            "move_15m_pct": move15,
            "trend_1h_pct": trend1h,
            "volume_ratio": volume_ratio,
            "atr5": atr5,
            "atr15": atr15,
            "breakout_price": breakout,
            "executable_price": executable,
            "spread_pct": spread_pct,
            "funding_rate": funding_rate,
            "funding_period": funding_period,
            "signal_candle_open_time": last5.open_time,
        })
    return candidates
