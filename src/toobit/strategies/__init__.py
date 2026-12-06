"""Built-in strategy plugin loader."""
from __future__ import annotations

def load_builtin_strategies() -> None:
    # Imports register strategy executors without creating API clients.
    from . import supertrend_bollinger  # noqa: F401
    from . import ensemble_trend_following  # noqa: F401
