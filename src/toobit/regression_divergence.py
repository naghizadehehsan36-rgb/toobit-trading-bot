"""Read-only signal engine for the Binance Regression Divergence system.

The calculations intentionally mirror the checked-in research backtest:
ETH-USDT perpetual versus BTC-USDT daily returns, 50-bar rolling regression,
50-bar divergence normalization, 2-bar smoothing, 30-bar trend breakout,
10-bar simple ATR, 15-calendar-day maximum holding period and 2.5 ATR
four-bar trailing stop. Live order execution is deliberately not enabled
until the dedicated subaccount identity and execution tests are added.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from typing import Any

from .client import ToobitFuturesClient
from .market_data import ToobitMarketData
from .supertrend_bollinger import TWELVE_HOURS_MS, pair_12h_into_daily

STRATEGY_ID = "regression_divergence"
SYMBOL = "ETH-SWAP-USDT"
REFERENCE_SYMBOL = "BTC-SWAP-USDT"
ROC_PERIOD = 1
REGRESSION_PERIOD = 50
DIVERGENCE_LOOKBACK = 50
DIVERGENCE_SMOOTHING = 2
TREND_LOOKBACK = 30
TREND_CORRELATION_THRESHOLD = 0.70
ATR_PERIOD = 10
TRAILING_ATR_MULTIPLIER = 2.5
TRAILING_ANCHOR_BARS = 4
MAX_HOLD_CALENDAR_DAYS = 15
BACKTEST_FEE_PER_SIDE = 0.0006
BACKTEST_SLIPPAGE_PER_SIDE = 0.0005


@dataclass(frozen=True)
class Bar:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _sample_std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    avg = _mean(values)
    return sqrt(sum((v - avg) ** 2 for v in values) / (len(values) - 1))


def _pearson(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or len(a) < 2:
        return float("nan")
    ma, mb = _mean(a), _mean(b)
    da = [v - ma for v in a]
    db = [v - mb for v in b]
    denom = sqrt(sum(v * v for v in da) * sum(v * v for v in db))
    return sum(x * y for x, y in zip(da, db)) / denom if denom else 0.0


def _rolling(values: list[float], period: int, fn) -> list[float]:
    out = [float("nan")] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = fn(values[i - period + 1:i + 1])
    return out


def _sma(values: list[float], period: int) -> list[float]:
    return _rolling(values, period, _mean)


def _trend_correlation(closes: list[float], period: int) -> list[float]:
    x = [float(i) for i in range(period)]
    out = [float("nan")] * len(closes)
    for i in range(period - 1, len(closes)):
        out[i] = _pearson(x, closes[i - period + 1:i + 1])
    return out


def calculate_indicators(
    target_closes: list[float], reference_closes: list[float],
) -> dict[str, list[float]]:
    """Calculate the exact series used by regression_divergence_backtest.py."""
    if len(target_closes) != len(reference_closes):
        raise ValueError("target and reference series must have identical lengths")
    n = len(target_closes)
    if n < max(REGRESSION_PERIOD + DIVERGENCE_LOOKBACK + 2, TREND_LOOKBACK + 1):
        raise ValueError("insufficient daily bars for Regression Divergence warm-up")

    target_roc = [float("nan")] * n
    reference_roc = [float("nan")] * n
    for i in range(ROC_PERIOD, n):
        target_roc[i] = (target_closes[i] / target_closes[i - ROC_PERIOD] - 1) * 100
        reference_roc[i] = (reference_closes[i] / reference_closes[i - ROC_PERIOD] - 1) * 100

    raw = [float("nan")] * n
    for i in range(REGRESSION_PERIOD, n):
        y = target_roc[i - REGRESSION_PERIOD + 1:i + 1]
        x = reference_roc[i - REGRESSION_PERIOD + 1:i + 1]
        if not all(map(lambda z: z == z, y + x)):
            continue
        sx, sy = _sample_std(x), _sample_std(y)
        corr = _pearson(x, y)
        beta = corr * sy / (sx + 0.001)
        alpha = _mean(y) - beta * _mean(x)
        raw[i] = beta * reference_roc[i] + alpha - target_roc[i]

    normalized = [float("nan")] * n
    for i in range(DIVERGENCE_LOOKBACK - 1, n):
        window = raw[i - DIVERGENCE_LOOKBACK + 1:i + 1]
        if not all(v == v for v in window):
            continue
        lo, hi = min(window), max(window)
        # Match the research script: SMA_2(raw - rolling_min) divided by
        # SMA_2(rolling_max - rolling_min), with a 0.01 stabilizer.
        if i < DIVERGENCE_LOOKBACK:
            continue
        prev_window = raw[i - DIVERGENCE_LOOKBACK:i]
        if not all(v == v for v in prev_window):
            continue
        prev_lo, prev_hi = min(prev_window), max(prev_window)
        num = ((raw[i] - lo) + (raw[i - 1] - prev_lo)) / 2
        den = ((hi - lo) + (prev_hi - prev_lo)) / 2
        normalized[i] = num * 100 / (den + 0.01)

    trend_corr = _trend_correlation(target_closes, TREND_LOOKBACK)
    atr = [float("nan")] * n
    true_ranges = []
    for i, bar_close in enumerate(target_closes):
        prev_close = target_closes[i - 1] if i else bar_close
        true_ranges.append(max(
            0.0,  # high/low are supplied by the caller in the live scanner below
            abs(bar_close - prev_close),
        ))
    return {"raw_divergence": raw, "divergence_index": normalized,
            "trend_correlation": trend_corr}


def _build_series(bars: list[Any]) -> list[Bar]:
    result = []
    for row in bars:
        result.append(Bar(
            timestamp_ms=int(row.end_time),
            open=float(row.open), high=float(row.high),
            low=float(row.low), close=float(row.close),
        ))
    return result


def _latest_signal(target: list[Bar], reference: list[Bar]) -> dict[str, Any]:
    if len(target) != len(reference) or len(target) < 110:
        raise ValueError("at least 110 aligned daily ETH/BTC bars are required")
    if [x.timestamp_ms for x in target] != [x.timestamp_ms for x in reference]:
        raise ValueError("ETH and BTC daily sessions are not aligned")

    closes = [x.close for x in target]
    ref_closes = [x.close for x in reference]
    indicators = calculate_indicators(closes, ref_closes)
    raw = indicators["raw_divergence"]
    index = indicators["divergence_index"]
    trend = indicators["trend_correlation"]
    i = len(target) - 1

    def finite(v: float) -> bool:
        return v == v and abs(v) != float("inf")

    if not all(finite(v) for v in (raw[i], raw[i - 1], index[i], index[i - 1],
                                   index[i - 2], trend[i])):
        raise ValueError("latest completed daily bar has incomplete indicator values")

    recent_index = index[max(0, i - 6):i]
    recent_raw = raw[max(0, i - 6):i]
    btc_return_3d = ref_closes[i] / ref_closes[i - 3] - 1
    peak = index[i - 1] > index[i - 2] and index[i] < index[i - 1] and max(recent_index) > 75
    trough = index[i - 1] < index[i - 2] and index[i] > index[i - 1] and min(recent_index) < 20
    long_div = peak and btc_return_3d > 0
    short_div = trough and btc_return_3d < 0

    prior_closes = closes[i - TREND_LOOKBACK:i]
    long_trend = closes[i] > max(prior_closes) and trend[i] >= TREND_CORRELATION_THRESHOLD
    short_trend = closes[i] < min(prior_closes) and trend[i] <= -TREND_CORRELATION_THRESHOLD

    long_signal = long_div or long_trend
    short_signal = short_div or short_trend
    side = "LONG" if long_signal and not short_signal else (
        "SHORT" if short_signal and not long_signal else None
    )

    long_exit = (index[i] < 20 and index[i] > index[i - 1] and raw[i] < 0) or trend[i] < 0
    short_exit = (index[i] > 80 and index[i] < index[i - 1] and raw[i] > 0) or trend[i] > 0

    highs = [x.high for x in target]
    lows = [x.low for x in target]
    true_ranges = []
    for j, bar in enumerate(target):
        prev_close = target[j - 1].close if j else bar.close
        true_ranges.append(max(bar.high - bar.low, abs(bar.high - prev_close),
                               abs(bar.low - prev_close)))
    atr = _sma(true_ranges, ATR_PERIOD)
    ma20 = _sma(closes, 20)
    atr_value = atr[i]
    trailing_stop_long = max(highs[max(0, i - TRAILING_ANCHOR_BARS + 1):i + 1]) - TRAILING_ATR_MULTIPLIER * atr_value if finite(atr_value) else None
    trailing_stop_short = min(lows[max(0, i - TRAILING_ANCHOR_BARS + 1):i + 1]) + TRAILING_ATR_MULTIPLIER * atr_value if finite(atr_value) else None

    return {
        "strategy_id": STRATEGY_ID,
        "symbol": SYMBOL,
        "reference_symbol": REFERENCE_SYMBOL,
        "session_end_ms": target[i].timestamp_ms,
        "signal": side,
        "long_divergence": bool(long_div),
        "short_divergence": bool(short_div),
        "long_trend_breakout": bool(long_trend),
        "short_trend_breakout": bool(short_trend),
        "long_exit_signal": bool(long_exit),
        "short_exit_signal": bool(short_exit),
        "divergence_index": round(index[i], 6),
        "raw_divergence": round(raw[i], 8),
        "trend_correlation": round(trend[i], 6),
        "btc_return_3d": round(btc_return_3d, 8),
        "atr_10": round(atr_value, 8) if finite(atr_value) else None,
        "ma_20": round(ma20[i], 8) if finite(ma20[i]) else None,
        "trailing_stop_long": round(trailing_stop_long, 8) if trailing_stop_long is not None else None,
        "trailing_stop_short": round(trailing_stop_short, 8) if trailing_stop_short is not None else None,
        "max_hold_calendar_days": MAX_HOLD_CALENDAR_DAYS,
        "fee_per_side": BACKTEST_FEE_PER_SIDE,
        "slippage_per_side": BACKTEST_SLIPPAGE_PER_SIDE,
        "execution_mode": "READ_ONLY_PREVIEW",
    }


def execute(
    client: ToobitFuturesClient | None = None,
    *,
    allow_entries: bool = False,
    allow_exits: bool = False,
) -> dict[str, Any]:
    """Fetch completed Toobit daily sessions and report signals; never place orders."""
    if allow_entries or allow_exits:
        raise RuntimeError(
            "Regression Divergence live execution is not enabled. "
            "Connect and verify the dedicated subaccount before enabling orders."
        )
    api = client or ToobitFuturesClient()
    market = ToobitMarketData(api)
    server_time = market.server_time()
    info = api.get_exchange_info()
    available = {row.get("symbol") for row in info.get("contracts", [])
                 if isinstance(row, dict) and row.get("status") == "TRADING"}
    if SYMBOL not in available or REFERENCE_SYMBOL not in available:
        raise RuntimeError("ETH and BTC USDT perpetual contracts must both be active on Toobit")
    start = max(0, server_time - 1000 * TWELVE_HOURS_MS)
    target_rows = market.klines(SYMBOL, interval="12h", limit=1000,
                                start_time_ms=start, end_time_ms=server_time)
    reference_rows = market.klines(REFERENCE_SYMBOL, interval="12h", limit=1000,
                                   start_time_ms=start, end_time_ms=server_time)
    target = _build_series(pair_12h_into_daily(target_rows, server_time_ms=server_time))
    reference = _build_series(pair_12h_into_daily(reference_rows, server_time_ms=server_time))
    target_by_time = {x.timestamp_ms: x for x in target}
    reference_by_time = {x.timestamp_ms: x for x in reference}
    common = sorted(set(target_by_time) & set(reference_by_time))
    if len(common) < 110:
        raise RuntimeError("Insufficient common completed daily sessions for warm-up")
    target = [target_by_time[t] for t in common]
    reference = [reference_by_time[t] for t in common]
    signal = _latest_signal(target, reference)
    signal["bars_available"] = len(common)
    signal["latest_bar_age_ms"] = server_time - signal["session_end_ms"]
    return {
        "strategy_id": STRATEGY_ID,
        "strategy": "Regression Divergence (ETH/BTC)",
        "mode": "PREVIEW_ONLY",
        "live_orders_allowed": False,
        "signal": signal,
        "opened_positions": [],
        "closed_positions": [],
        "reason": "Dedicated account identity and live execution certification are pending.",
    }
