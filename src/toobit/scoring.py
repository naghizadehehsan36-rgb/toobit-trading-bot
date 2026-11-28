"""Pure scoring helpers for the read-only Toobit market scanner."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable


def _decimal(value: Decimal | str | int | float) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("score inputs must be finite")
    return result


def linear_score(value: Decimal | str | int | float,
                 minimum: Decimal | str | int | float,
                 maximum: Decimal | str | int | float) -> Decimal:
    """Map [minimum, maximum] to [0, 100], clamping outside the range."""
    value, minimum, maximum = map(_decimal, (value, minimum, maximum))
    if minimum < 0 or maximum <= minimum:
        raise ValueError("score bounds must satisfy 0 <= minimum < maximum")
    if value <= minimum:
        return Decimal("0")
    if value >= maximum:
        return Decimal("100")
    return (value - minimum) * Decimal("100") / (maximum - minimum)


@dataclass(frozen=True)
class ScoreBreakdown:
    r5: Decimal
    r15: Decimal
    volume: Decimal
    trend: Decimal
    total: Decimal


def calculate_score(
    *,
    move_5m_pct: Decimal | str | int | float,
    min_move_5m_pct: Decimal | str | int | float,
    move_15m_pct: Decimal | str | int | float,
    min_move_15m_pct: Decimal | str | int | float,
    volume_ratio: Decimal | str | int | float,
    trend_1h_pct: Decimal | str | int | float,
) -> ScoreBreakdown:
    """Score a direction-specific candidate after hard filters have passed.

    5m/15m movement scores rise from the configured minimum to 3x minimum.
    Volume score rises from 1.5x to 4.5x the prior-20-candle mean.
    1h trend score rises from 0.3% to 1.5% in the candidate direction.
    """
    m5 = _decimal(min_move_5m_pct)
    m15 = _decimal(min_move_15m_pct)
    if m5 <= 0 or m15 <= 0:
        raise ValueError("minimum movement thresholds must be positive")
    r5 = linear_score(abs(_decimal(move_5m_pct)), m5, m5 * 3)
    r15 = linear_score(abs(_decimal(move_15m_pct)), m15, m15 * 3)
    volume = linear_score(volume_ratio, Decimal("1.5"), Decimal("4.5"))
    trend = linear_score(abs(_decimal(trend_1h_pct)), Decimal("0.3"), Decimal("1.5"))
    total = (
        r5 * Decimal("0.30")
        + r15 * Decimal("0.30")
        + volume * Decimal("0.25")
        + trend * Decimal("0.15")
    )
    return ScoreBreakdown(r5=r5, r15=r15, volume=volume, trend=trend, total=total)


def rank_candidates(candidates: Iterable[dict], *, limit: int = 10,
                    minimum_score: Decimal | str | int | float = "75") -> list[dict]:
    """Return eligible candidates sorted by score, strongest first."""
    if limit < 1:
        raise ValueError("limit must be positive")
    threshold = _decimal(minimum_score)
    eligible = [
        candidate for candidate in candidates
        if _decimal(candidate["score"]) >= threshold
    ]
    return sorted(eligible, key=lambda item: _decimal(item["score"]), reverse=True)[:limit]
