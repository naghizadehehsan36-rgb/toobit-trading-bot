"""Event-time-safe 54-column feature builder for Origin/Highlander research.

The schema is an independent, documented approximation until exact upstream
feature names/formulas are verified. No future or partially formed HTF bars are
used. This module has no exchange or production-bot dependencies.
"""
from __future__ import annotations

import math
import pandas as pd
import numpy as np

from strategy_engine import validate_ohlcv, atr
from highlander_levels import run_highlander_levels, level_state_at

CATEGORICAL_FEATURES = [
    "direction", "session", "htf_trend", "btc_trend", "day"
]
NUMERIC_FEATURES = [
    "activation_hour", "activation_minute", "entry_atr", "stop_atr",
    "setup_range_atr", "engulf_body_atr", "engulf_body_ratio",
    "engulf_upper_wick_ratio", "engulf_lower_wick_ratio", "engulf_volume_z",
    "h1_return_1", "h1_return_3", "h1_return_6", "h1_return_12",
    "h1_return_24", "h1_atr_pct", "h1_atr_change", "h1_rsi_14",
    "h1_ema20_distance", "h1_ema50_distance", "h1_ema20_slope",
    "h1_volume_z20", "h1_range_atr", "h1_close_location",
    "h1_body_atr", "h1_gap_atr", "h4_return_1", "h4_return_3",
    "h4_return_6", "h4_atr_pct", "h4_ema20_distance",
    "h4_ema50_distance", "h4_ema20_slope", "h4_range_atr",
    "h4_close_location", "btc_h4_return_1", "btc_h4_return_3",
    "btc_h4_ema20_distance", "btc_h4_rsi_14",
    "nearest_1h_level_distance_atr", "nearest_1h_level_direction",
    "nearest_1h_level_confirmed", "nearest_1h_level_touch_count",
    "nearest_4h_level_distance_atr", "nearest_4h_level_direction",
    "nearest_4h_level_confirmed", "nearest_4h_level_touch_count",
    "level_support_resistance_score",
]
assert len(CATEGORICAL_FEATURES) == 5 and len(NUMERIC_FEATURES) == 49
ALL_FEATURES = CATEGORICAL_FEATURES + NUMERIC_FEATURES


def _last_closed(df: pd.DataFrame, event_time: pd.Timestamp, hours: int) -> pd.DataFrame:
    """Return only bars whose close timestamp is <= event_time."""
    eligible = df.loc[df.index + pd.Timedelta(hours=hours) <= event_time]
    return eligible


def _four_hour_bars(h1: pd.DataFrame, event_time: pd.Timestamp) -> pd.DataFrame:
    """Aggregate only complete, contiguous groups of four closed UTC H1 bars."""
    closed = _last_closed(h1, event_time, 1)
    if closed.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    rows = []
    # UTC epoch-hour alignment; no partial group is emitted.
    for stamp, group in closed.groupby(closed.index.floor("4h")):
        expected = pd.date_range(stamp, periods=4, freq="1h", tz="UTC")
        if len(group) != 4 or not group.index.equals(expected):
            continue
        rows.append((stamp, {
            "open": float(group.open.iloc[0]), "high": float(group.high.max()),
            "low": float(group.low.min()), "close": float(group.close.iloc[-1]),
            "volume": float(group.volume.sum()),
        }))
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    return pd.DataFrame([v for _, v in rows],
                        index=pd.DatetimeIndex([t for t, _ in rows], tz="UTC"))


def _rsi(close: pd.Series, period: int = 14) -> float:
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(period, min_periods=period).mean()
    loss = -delta.clip(upper=0).rolling(period, min_periods=period).mean()
    if len(close) < period + 1 or not np.isfinite(gain.iloc[-1]) or not np.isfinite(loss.iloc[-1]):
        return 50.0
    if loss.iloc[-1] == 0:
        return 100.0 if gain.iloc[-1] > 0 else 50.0
    rs = gain.iloc[-1] / loss.iloc[-1]
    return float(100 - 100 / (1 + rs))


def _trend(df: pd.DataFrame) -> str:
    if len(df) < 20:
        return "unknown"
    ema = df.close.ewm(span=20, adjust=False).mean()
    if ema.iloc[-1] > ema.iloc[-2] and df.close.iloc[-1] > ema.iloc[-1]:
        return "bullish"
    if ema.iloc[-1] < ema.iloc[-2] and df.close.iloc[-1] < ema.iloc[-1]:
        return "bearish"
    return "neutral"


def _zscore(series: pd.Series, window: int = 20) -> float:
    if len(series) < window:
        return 0.0
    sample = series.iloc[-window:]
    sd = sample.std(ddof=0)
    return 0.0 if not np.isfinite(sd) or sd == 0 else float((sample.iloc[-1] - sample.mean()) / sd)


def _safe_ratio(a: float, b: float) -> float:
    return float(a / b) if b and np.isfinite(a) and np.isfinite(b) else 0.0


def _level_features(df: pd.DataFrame, event_time: pd.Timestamp, price: float,
                    direction: str, tick_size: float) -> tuple[float, float, float, float]:
    if len(df) < 3:
        return 999.0, 0.0, 0.0, 0.0
    _, events = run_highlander_levels(df, tick_size=tick_size)
    ids = sorted({e.level_id for e in events})
    snapshots = [level_state_at(events, i, event_time) for i in ids]
    snapshots = [s for s in snapshots if s and s["alive"]]
    if not snapshots:
        return 999.0, 0.0, 0.0, 0.0
    nearest = min(snapshots, key=lambda s: abs(s["price"] - price))
    sign = 1.0 if nearest["price"] >= price else -1.0
    aligned = 1.0 if ((direction == "LONG" and nearest["price"] < price) or
                      (direction == "SHORT" and nearest["price"] > price)) else -1.0
    scale = float(atr(df).iloc[-1]) if len(df) >= 14 and np.isfinite(atr(df).iloc[-1]) else 0.0
    dist = abs(nearest["price"] - price) / scale if scale > 0 else 999.0
    return float(dist), float(sign), float(nearest["confirmed"]), float(nearest["touch_count"])


def build_feature_row(
    hourly: pd.DataFrame, btc_hourly: pd.DataFrame, activation_time: pd.Timestamp,
    direction: str, entry: float, origin: float, stop: float,
    engulf_open_time: pd.Timestamp, tick_size: float,
) -> dict:
    """Build exactly 54 columns from data available no later than activation_time."""
    if activation_time.tz is None or str(activation_time.tz) != "UTC":
        raise ValueError("activation_time must be UTC-aware")
    if direction not in ("LONG", "SHORT") or tick_size <= 0 or entry <= 0:
        raise ValueError("invalid direction, tick_size, or entry")
    h1_all = validate_ohlcv(hourly, "hourly")
    btc_all = validate_ohlcv(btc_hourly, "btc_hourly")
    h1 = _last_closed(h1_all, activation_time, 1)
    btc4 = _four_hour_bars(btc_all, activation_time)
    h4 = _four_hour_bars(h1_all, activation_time)
    if h1.empty:
        raise ValueError("no completed H1 candle is available at activation")
    if h4.empty:
        raise ValueError("no complete H4 candle is available at activation")
    if btc4.empty:
        btc_trend = "unknown"
    else:
        btc_trend = _trend(btc4)

    last = h1.iloc[-1]
    prev = h1.iloc[-2] if len(h1) > 1 else last
    rng = max(float(last.high - last.low), tick_size)
    body = abs(float(last.close - last.open))
    upper = float(last.high - max(last.open, last.close))
    lower = float(min(last.open, last.close) - last.low)
    h1_atr = float(atr(h1).iloc[-1]) if len(h1) >= 14 and np.isfinite(atr(h1).iloc[-1]) else rng
    h4_atr_series = atr(h4)
    h4_atr = float(h4_atr_series.iloc[-1]) if len(h4) >= 14 and np.isfinite(h4_atr_series.iloc[-1]) else max(float(h4.high.iloc[-1]-h4.low.iloc[-1]), tick_size)
    c = h1.close
    ema20 = c.ewm(span=20, adjust=False).mean()
    ema50 = c.ewm(span=50, adjust=False).mean()
    c4 = h4.close
    ema20_4 = c4.ewm(span=20, adjust=False).mean()
    ema50_4 = c4.ewm(span=50, adjust=False).mean()
    cbtc = btc4.close if not btc4.empty else pd.Series(dtype=float)
    ema20_btc = cbtc.ewm(span=20, adjust=False).mean() if len(cbtc) else cbtc
    returns = lambda s, n: _safe_ratio(float(s.iloc[-1]), float(s.iloc[-1-n])) - 1 if len(s) > n and s.iloc[-1-n] else 0.0
    day = activation_time.strftime("%A").lower()
    hour = activation_time.hour
    session = "asia" if 0 <= hour < 8 else "europe" if 8 <= hour < 16 else "us"
    sign = 1 if direction == "LONG" else -1
    setup_rng = abs(entry-origin)
    volz = _zscore(h1.volume)
    h4_last = h4.iloc[-1]
    btc_rsi = _rsi(cbtc) if len(cbtc) else 50.0
    l1 = _level_features(h1, activation_time, entry, direction, tick_size)
    l4 = _level_features(h4, activation_time, entry, direction, tick_size)
    n = {
        "activation_hour": hour, "activation_minute": activation_time.minute,
        "entry_atr": _safe_ratio(abs(entry-float(last.close)), h1_atr),
        "stop_atr": _safe_ratio(abs(entry-stop), h1_atr),
        "setup_range_atr": _safe_ratio(setup_rng, h1_atr),
        "engulf_body_atr": _safe_ratio(body, h1_atr),
        "engulf_body_ratio": _safe_ratio(body, rng),
        "engulf_upper_wick_ratio": _safe_ratio(upper, rng),
        "engulf_lower_wick_ratio": _safe_ratio(lower, rng),
        "engulf_volume_z": volz,
        "h1_return_1": sign*returns(c,1), "h1_return_3": sign*returns(c,3),
        "h1_return_6": sign*returns(c,6), "h1_return_12": sign*returns(c,12),
        "h1_return_24": sign*returns(c,24),
        "h1_atr_pct": _safe_ratio(h1_atr, float(last.close)),
        "h1_atr_change": _safe_ratio(h1_atr, float(atr(h1).iloc[-2]))-1 if len(h1)>=15 and atr(h1).iloc[-2] else 0.0,
        "h1_rsi_14": _rsi(c), "h1_ema20_distance": sign*_safe_ratio(float(last.close-ema20.iloc[-1]), float(last.close)),
        "h1_ema50_distance": sign*_safe_ratio(float(last.close-ema50.iloc[-1]), float(last.close)),
        "h1_ema20_slope": sign*_safe_ratio(float(ema20.iloc[-1]-ema20.iloc[-2]), float(last.close)) if len(ema20)>1 else 0.0,
        "h1_volume_z20": volz, "h1_range_atr": _safe_ratio(rng,h1_atr),
        "h1_close_location": _safe_ratio(float(last.close-last.low),rng),
        "h1_body_atr": _safe_ratio(body,h1_atr),
        "h1_gap_atr": _safe_ratio(float(last.open-prev.close),h1_atr),
        "h4_return_1": sign*returns(c4,1), "h4_return_3": sign*returns(c4,3),
        "h4_return_6": sign*returns(c4,6), "h4_atr_pct": _safe_ratio(h4_atr,float(h4_last.close)),
        "h4_ema20_distance": sign*_safe_ratio(float(h4_last.close-ema20_4.iloc[-1]),float(h4_last.close)),
        "h4_ema50_distance": sign*_safe_ratio(float(h4_last.close-ema50_4.iloc[-1]),float(h4_last.close)),
        "h4_ema20_slope": sign*_safe_ratio(float(ema20_4.iloc[-1]-ema20_4.iloc[-2]),float(h4_last.close)) if len(ema20_4)>1 else 0.0,
        "h4_range_atr": _safe_ratio(float(h4_last.high-h4_last.low),h4_atr),
        "h4_close_location": _safe_ratio(float(h4_last.close-h4_last.low),max(float(h4_last.high-h4_last.low),tick_size)),
        "btc_h4_return_1": returns(cbtc,1), "btc_h4_return_3": returns(cbtc,3),
        "btc_h4_ema20_distance": _safe_ratio(float(cbtc.iloc[-1]-ema20_btc.iloc[-1]),float(cbtc.iloc[-1])) if len(cbtc) else 0.0,
        "btc_h4_rsi_14": btc_rsi,
        "nearest_1h_level_distance_atr": l1[0], "nearest_1h_level_direction": l1[1],
        "nearest_1h_level_confirmed": l1[2], "nearest_1h_level_touch_count": l1[3],
        "nearest_4h_level_distance_atr": l4[0], "nearest_4h_level_direction": l4[1],
        "nearest_4h_level_confirmed": l4[2], "nearest_4h_level_touch_count": l4[3],
        "level_support_resistance_score": (l1[2]*l1[1] + l4[2]*l4[1]) * sign,
    }
    # Correctly select the engulf candle only if it is closed by activation.
    if engulf_open_time + pd.Timedelta(hours=1) > activation_time:
        raise ValueError("engulf candle was not closed at activation_time")
    engulf = h1_all.loc[h1_all.index == engulf_open_time]
    if not engulf.empty:
        e = engulf.iloc[0]
        erng = max(float(e.high-e.low), tick_size)
        n["engulf_body_atr"] = _safe_ratio(abs(float(e.close-e.open)), h1_atr)
        n["engulf_body_ratio"] = _safe_ratio(abs(float(e.close-e.open)), erng)
        n["engulf_upper_wick_ratio"] = _safe_ratio(float(e.high-max(e.open,e.close)),erng)
        n["engulf_lower_wick_ratio"] = _safe_ratio(float(min(e.open,e.close)-e.low),erng)
        n["engulf_volume_z"] = _zscore(h1_all.loc[h1_all.index <= engulf_open_time].volume)
    cats = {
        "direction": direction, "session": session, "htf_trend": _trend(h4),
        "btc_trend": btc_trend, "day": day,
    }
    result = {**cats, **n}
    if set(result) != set(ALL_FEATURES) or len(result) != 54:
        raise AssertionError("feature schema mismatch")
    if not all(np.isfinite(float(result[k])) for k in NUMERIC_FEATURES):
        raise ValueError("non-finite numeric feature")
    return result
