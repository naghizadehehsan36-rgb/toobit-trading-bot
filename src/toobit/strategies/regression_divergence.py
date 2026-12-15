"""Built-in adapter for the read-only Regression Divergence signal engine."""
from ..regression_divergence import execute
from .registry import register_strategy

register_strategy("regression_divergence", execute)
