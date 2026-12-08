"""Independent, research-only Origin First Touch trade engine.

This is a clean-room implementation of the documented strategy behavior.
It has no exchange client, credentials, order placement, or production imports.
All timestamps are UTC candle-open timestamps; OHLC values become available at
the candle close. Intrabar execution uses 1-minute candles.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Iterable, Optional

import numpy as np
import pandas as pd

ATR_PERIOD = 14
MAX_ACTIVATION_HOURS = 50
MAX_TRADE_HOURS = 200
DEFAULT_COST_R = 0.04
WIN_GROSS_R = 1.618 / 1.5
WIN_NET_R = WIN_GROSS_R - DEFAULT_COST_R
BE_NET_R = -DEFAULT_COST_R
STOP_NET_R = -1.0 - DEFAULT_COST_R

REQUIRED = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class Setup:
    symbol: str
    direction: str
    engulf_open_time: pd.Timestamp
    available_time: pd.Timestamp
    origin: float
    entry: float
    stop: float
    fib_1618: float
    fib_2618: float
    risk: float


@dataclass(frozen=True)
class Trade:
    setup: Setup
    activation_time: pd.Timestamp
    close_time: pd.Timestamp
    outcome: str
    pnl_r: float
    be_triggered: bool


def _utc_index(df: pd.DataFrame, name: str) -> pd.DataFrame:
    if not isinstance(df.index, pd.DatetimeIndex):
        raise TypeError(f"{name} index must be a DatetimeIndex")
    if df.index.tz is None:
        raise ValueError(f"{name} index must be timezone-aware UTC")
    if str(df.index.tz) not in ("UTC", "UTC+00:00"):
        raise ValueError(f"{name} index must be UTC")
    if not df.index.is_monotonic_increasing or not df.index.is_unique:
        raise ValueError(f"{name} index must be strictly increasing and unique")
    return df


def validate_ohlcv(df: pd.DataFrame, name: str = "ohlcv") -> pd.DataFrame:
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"{name} missing columns: {missing}")
    _utc_index(df, name)
    out = df.loc[:, REQUIRED].astype(float).copy()
    if out.empty:
        raise ValueError(f"{name} is empty")
    if not np.isfinite(out.to_numpy()).all():
        raise ValueError(f"{name} contains non-finite OHLCV values")
    if (out["high"] < out[["open", "close", "low"]].max(axis=1)).any():
        raise ValueError(f"{name} has invalid high")
    if (out["low"] > out[["open", "close", "high"]].min(axis=1)).any():
        raise ValueError(f"{name} has invalid low")
    if (out["volume"] < 0).any():
        raise ValueError(f"{name} has negative volume")
    return out


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    return pd.concat(
        [(df["high"] - df["low"]).abs(),
         (df["high"] - prev).abs(),
         (df["low"] - prev).abs()], axis=1
    ).max(axis=1)


def atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    return true_range(df).rolling(period, min_periods=period).mean()


def detect_engulf_setups(
    hourly: pd.DataFrame, symbol: str, tick_size: float = 1e-8
) -> list[Setup]:
    """Detect closed 1H engulf bars; the setup is available at bar open + 1h."""
    df = validate_ohlcv(hourly, "hourly")
    if tick_size <= 0:
        raise ValueError("tick_size must be positive")
    result: list[Setup] = []
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    atr_values = atr(df).to_numpy()
    for i in range(1, len(df)):
        bull = c[i-1] < o[i-1] and c[i] > o[i] and c[i] > h[i-1]
        bear = c[i-1] > o[i-1] and c[i] < o[i] and c[i] < l[i-1]
        if not (bull or bear):
            continue
        rng = h[i-1] - l[i-1]
        if rng <= tick_size or not np.isfinite(atr_values[i]) or atr_values[i] <= 0:
            continue
        is_long = bool(bull)
        direction = "LONG" if is_long else "SHORT"
        sign = 1.0 if is_long else -1.0
        origin = float(l[i-1] if is_long else h[i-1])
        entry = float(h[i-1] if is_long else l[i-1])
        stop = origin - 0.5 * rng * sign
        fib1618 = origin + 1.618 * rng * sign
        fib2618 = origin + 2.618 * rng * sign
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        opened = df.index[i]
        result.append(Setup(
            symbol=symbol, direction=direction,
            engulf_open_time=opened,
            available_time=opened + pd.Timedelta(hours=1),
            origin=origin, entry=entry, stop=stop,
            fib_1618=fib1618, fib_2618=fib2618, risk=risk,
        ))
    return result


def _resolve_minute_path(
    minute: pd.DataFrame, start: int, setup: Setup,
    cost_r: float, max_trade_minutes: int,
) -> Optional[Trade]:
    """Resolve stop/BE/target on 1m bars.

    If one 1m candle touches both a protective stop and a favorable level, the
    next minute open is used to disambiguate, matching the documented upstream
    convention. If next-minute data is absent, adverse stop wins.
    """
    long = setup.direction == "LONG"
    end = min(start + max_trade_minutes, len(minute))
    be = False
    current_stop = setup.stop

    for i in range(start, end):
        row = minute.iloc[i]
        hi, lo = float(row.high), float(row.low)
        hit_tp = lo <= setup.fib_2618 if not long else hi >= setup.fib_2618
        hit_be = lo <= setup.fib_1618 if not long else hi >= setup.fib_1618
        hit_stop = hi >= current_stop if not long else lo <= current_stop
        next_open = float(minute.iloc[i+1].open) if i+1 < len(minute) else None

        if hit_tp:
            if hit_stop and next_open is not None:
                tp_closer = abs(next_open - setup.fib_2618) < abs(next_open - current_stop)
                outcome = "win" if tp_closer else ("be_stop" if be else "full_stop")
            else:
                outcome = "win" if not hit_stop else ("be_stop" if be else "full_stop")
            pnl = WIN_GROSS_R - cost_r if outcome == "win" else (-cost_r if outcome == "be_stop" else -1.0-cost_r)
            return Trade(setup, minute.index[start], minute.index[i], outcome, pnl, be)

        if hit_be and not be:
            if hit_stop:
                if next_open is None:
                    return Trade(setup, minute.index[start], minute.index[i], "full_stop", -1.0-cost_r, False)
                favorable = next_open > setup.entry if long else next_open < setup.entry
                if not favorable:
                    return Trade(setup, minute.index[start], minute.index[i], "full_stop", -1.0-cost_r, False)
            be = True
            current_stop = setup.entry
            continue

        if hit_stop:
            outcome = "be_stop" if be else "full_stop"
            pnl = -cost_r if be else -1.0-cost_r
            return Trade(setup, minute.index[start], minute.index[i], outcome, pnl, be)

    return None


def build_trades_1m(
    hourly: pd.DataFrame,
    minute: pd.DataFrame,
    symbol: str,
    tick_size: float = 1e-8,
    cost_r: float = DEFAULT_COST_R,
) -> list[Trade]:
    """Build setups from closed 1H bars and resolve activation/outcome on 1m."""
    h1 = validate_ohlcv(hourly, "hourly")
    m1 = validate_ohlcv(minute, "minute")
    if cost_r < 0:
        raise ValueError("cost_r cannot be negative")
    setups = detect_engulf_setups(h1, symbol, tick_size)
    trades: list[Trade] = []
    max_act = pd.Timedelta(hours=MAX_ACTIVATION_HOURS)
    max_trade_minutes = MAX_TRADE_HOURS * 60

    for setup in setups:
        # Entry is eligible only after the engulf candle has fully closed.
        first = int(m1.index.searchsorted(setup.available_time, side="left"))
        if first >= len(m1):
            continue
        expiry = setup.available_time + max_act
        last = int(m1.index.searchsorted(expiry, side="left"))
        last = min(last, len(m1))
        activation = None
        for j in range(first, last):
            row = m1.iloc[j]
            touched = float(row.low) <= setup.entry if setup.direction == "LONG" else float(row.high) >= setup.entry
            if touched:
                activation = j
                break
        if activation is None:
            continue
        trade = _resolve_minute_path(m1, activation, setup, cost_r, max_trade_minutes)
        if trade is not None:
            trades.append(trade)
    return trades


def trades_frame(trades: Iterable[Trade]) -> pd.DataFrame:
    rows = []
    for t in trades:
        rows.append({
            "symbol": t.setup.symbol,
            "direction": t.setup.direction,
            "engulf_time": t.setup.engulf_open_time,
            "setup_available_time": t.setup.available_time,
            "activation_time": t.activation_time,
            "close_time": t.close_time,
            "origin": t.setup.origin,
            "entry": t.setup.entry,
            "stop": t.setup.stop,
            "fib_1618": t.setup.fib_1618,
            "fib_2618": t.setup.fib_2618,
            "outcome": t.outcome,
            "pnl_r": t.pnl_r,
            "be_triggered": t.be_triggered,
        })
    return pd.DataFrame(rows)
