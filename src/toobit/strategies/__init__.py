"""Built-in strategy plugin loader."""
from __future__ import annotations


def load_builtin_strategies() -> None:
    # Imports are intentionally lazy: strategy modules register their own
    # portfolio executor, and importing them does not create an API client.
    from . import supertrend_bollinger  # noqa: F401
