"""Built-in adapter for the Ensemble Donchian Trend Following strategy."""
from ..ensemble_trend_following import execute
from .registry import register_strategy
register_strategy("ensemble_trend_following", execute)
