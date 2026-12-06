"""Exact live signal implementation for the Toobit Supertrend + Bollinger research replay.

Daily bars are paired from 12h candles into 12:00–12:00 UTC sessions.
This module is read-only: it never submits orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable

D = Decimal
TWELVE_HOURS_MS = 12 * 60 * 60 * 1000
DAY_MS = 24 * 60 * 60 * 1000
SESSION_OFFSET_MS = TWELVE_HOURS_MS

# The exact 11-symbol Toobit universe used by the completed backtest.
UNIVERSE_UNDERLYINGS = (
    "BTC", "DOGE", "ETH", "HYPE", "LINK", "SOL",
    "SUI", "VVV", "XPL", "XRP", "ZEC",
)


@dataclass(frozen=True, slots=True)
class DailyBar:
    open_time: int
    end_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    quote_volume: Decimal


def _d(value: Any, field: str) -> Decimal:
    try:
        result = D(str(value))
    except Exception as exc:
        raise ValueError(f"invalid {field}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}")
    return result


def pair_12h_into_daily(rows: Iterable[list], *, server_time_ms: int) -> list[DailyBar]:
    """Pair complete noon/midnight 12h bars into the backtest's noon-noon day."""
    by_time: dict[int, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            raise ValueError("malformed 12h kline row")
        try:
            opened = int(row[0])
            values = (
                _d(row[1], "open"), _d(row[2], "high"), _d(row[3], "low"),
                _d(row[4], "close"), _d(row[7], "quote volume"),
            )
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError("invalid 12h kline values") from exc
        op, hi, lo, cl, volume = values
        if opened <= 0 or opened % TWELVE_HOURS_MS:
            raise ValueError("12h candle open time is not UTC-aligned")
        if min(op, hi, lo, cl) <= 0 or volume < 0:
            raise ValueError("non-positive price or negative quote volume")
        if hi < max(op, cl, lo) or lo > min(op, cl, hi):
            raise ValueError("inconsistent 12h candle high/low")
        if opened in by_time:
            raise ValueError("duplicate 12h candle open time")
        if opened + TWELVE_HOURS_MS <= server_time_ms:
            by_time[opened] = values

    daily: list[DailyBar] = []
    for opened in sorted(by_time):
        if opened % DAY_MS != SESSION_OFFSET_MS:
            continue
        second = by_time.get(opened + TWELVE_HOURS_MS)
        if second is None:
            continue
        first = by_time[opened]
        daily.append(DailyBar(
            open_time=opened,
            end_time=opened + DAY_MS,
            open=first[0],
            high=max(first[1], second[1]),
            low=min(first[2], second[2]),
            close=second[3],
            quote_volume=first[4] + second[4],
        ))
    if len(daily) < 30:
        raise ValueError(f"only {len(daily)} complete daily sessions; 30 required for indicator warm-up")
    if any(b.open_time - a.open_time != DAY_MS for a, b in zip(daily, daily[1:])):
        # Keep no partial/gapped history: a missing session changes the recursive Supertrend.
        raise ValueError("missing or irregular paired daily sessions")
    if daily[-1].end_time > server_time_ms:
        raise ValueError("latest daily session is not closed")
    if server_time_ms - daily[-1].end_time > DAY_MS + 5 * 60 * 1000:
        raise ValueError("latest completed daily session is stale")
    return daily


def _sma(values: list[float], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= period:
            running -= values[i - period]
        if i >= period - 1:
            result[i] = running / period
    return result


def _rma(values: list[float], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if len(values) < period:
        return result
    previous = sum(values[:period]) / period
    result[period - 1] = previous
    for i in range(period, len(values)):
        previous = (previous * (period - 1) + values[i]) / period
        result[i] = previous
    return result


def indicator_series(bars: list[DailyBar]) -> dict[str, list[Any]]:
    """Match the research implementation: Supertrend(10,3), BB mid(20), TR SMA ratio."""
    if len(bars) < 30:
        raise ValueError("at least 30 daily bars are required")
    closes = [float(x.close) for x in bars]
    highs = [float(x.high) for x in bars]
    lows = [float(x.low) for x in bars]
    true_range = [highs[0] - lows[0]]
    for i in range(1, len(bars)):
        true_range.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    atr = _rma(true_range, 10)
    tr7 = _sma(true_range, 7)
    tr21 = _sma(true_range, 21)
    middle = _sma(closes, 20)
    upper: list[float | None] = [None] * len(bars)
    lower: list[float | None] = [None] * len(bars)
    direction = [0] * len(bars)
    long_signal = [False] * len(bars)
    volatility_ratio: list[float | None] = [None] * len(bars)

    for i in range(len(bars)):
        if atr[i] is None:
            continue
        basic_upper = (highs[i] + lows[i]) / 2 + 3 * atr[i]
        basic_lower = (highs[i] + lows[i]) / 2 - 3 * atr[i]
        if i == 0 or upper[i - 1] is None:
            upper[i], lower[i], direction[i] = basic_upper, basic_lower, 1
        else:
            previous_close = closes[i - 1]
            upper[i] = basic_upper if basic_upper < upper[i - 1] or previous_close > upper[i - 1] else upper[i - 1]
            lower[i] = basic_lower if basic_lower > lower[i - 1] or previous_close < lower[i - 1] else lower[i - 1]
            direction[i] = (
                (1 if closes[i] > upper[i] else -1)
                if direction[i - 1] < 0
                else (-1 if closes[i] < lower[i] else 1)
            )
        if tr7[i] is not None and tr21[i] not in (None, 0):
            volatility_ratio[i] = tr7[i] / tr21[i]
        long_signal[i] = bool(
            direction[i] > 0
            and middle[i] is not None and closes[i] > middle[i]
            and volatility_ratio[i] is not None and volatility_ratio[i] > 0.85
        )

    return {
        "supertrend_direction": direction,
        "bollinger_middle": middle,
        "volatility_ratio": volatility_ratio,
        "long_signal": long_signal,
    }


def analyze_daily_bars(symbol: str, bars: list[DailyBar]) -> dict[str, Any]:
    series = indicator_series(bars)
    i = len(bars) - 1
    bar = bars[i]
    return {
        "symbol": symbol,
        "side": "LONG" if series["long_signal"][i] else None,
        "long_signal": bool(series["long_signal"][i]),
        "supertrend_direction": series["supertrend_direction"][i],
        "close": bar.close,
        "bollinger_middle": D(str(series["bollinger_middle"][i])) if series["bollinger_middle"][i] is not None else None,
        "true_range_sma_ratio": D(str(series["volatility_ratio"][i])) if series["volatility_ratio"][i] is not None else None,
        "signal_candle_open_time": bar.open_time,
        "signal_session_end_time": bar.end_time,
        "timeframe": "1d_12h_paired_12_to_12_utc",
    }
