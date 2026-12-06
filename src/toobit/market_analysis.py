"""Compatibility exports for the current daily Supertrend + Bollinger strategy.

The former 30-minute momentum analyzer has been retired.
"""
from .supertrend_bollinger import (
    DailyBar,
    analyze_daily_bars,
    indicator_series,
    pair_12h_into_daily,
)

__all__ = [
    "DailyBar",
    "analyze_daily_bars",
    "indicator_series",
    "pair_12h_into_daily",
]
