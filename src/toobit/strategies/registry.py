"""Registry contract for independently deployable strategy portfolio engines."""
from __future__ import annotations

from collections.abc import Callable
from threading import RLock
from typing import Any

StrategyExecutor = Callable[..., dict[str, Any]]
_EXECUTORS: dict[str, StrategyExecutor] = {}
_LOCK = RLock()


def register_strategy(strategy_id: str, executor: StrategyExecutor) -> None:
    """Register one strategy executor; duplicate IDs fail closed."""
    key = strategy_id.strip() if isinstance(strategy_id, str) else ""
    if not key or not key.replace("_", "").isalnum():
        raise ValueError("strategy_id must contain only letters, digits, and underscores")
    if not callable(executor):
        raise TypeError("strategy executor must be callable")
    with _LOCK:
        existing = _EXECUTORS.get(key)
        if existing is not None and existing is not executor:
            raise ValueError(f"strategy_id already registered: {key}")
        _EXECUTORS[key] = executor


def get_strategy_executor(strategy_id: str) -> StrategyExecutor:
    with _LOCK:
        executor = _EXECUTORS.get(strategy_id)
    if executor is None:
        available = ", ".join(sorted(list_strategies())) or "none"
        raise ValueError(f"unknown strategy_id '{strategy_id}'; registered strategies: {available}")
    return executor


def list_strategies() -> tuple[str, ...]:
    with _LOCK:
        return tuple(sorted(_EXECUTORS))
