"""Clean-room, sequential Highlander-style level state machine.

Only completed bars are processed. Each emitted event is timestamped at the
close of the bar that caused it, so downstream features can enforce availability.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import pandas as pd

BREAK = 0
ORIGIN = 1
BROKEN = 2
BREAK_TOUCHED = 3
UP = 1
DOWN = -1


@dataclass
class Level:
    level_id: int
    price: float
    direction: int
    created_bar: int
    state: int = BREAK
    confirmed: bool = False
    gap1: bool = False
    gap2: bool = False
    touched_once: bool = False
    origin_bar: int | None = None
    deleted_bar: int | None = None
    touches: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class LevelEvent:
    level_id: int
    bar: int
    available_time: pd.Timestamp
    event: str
    price: float
    direction: int
    state: int
    confirmed: bool
    touch_count: int


def run_highlander_levels(
    hourly: pd.DataFrame,
    tick_size: float,
    min_range_ticks: float = 3.0,
) -> tuple[list[Level], list[LevelEvent]]:
    """Run the level state machine sequentially over UTC hourly OHLC data."""
    required = {"open", "high", "low", "close"}
    if not required.issubset(hourly.columns):
        raise ValueError(f"missing columns: {sorted(required - set(hourly.columns))}")
    if not isinstance(hourly.index, pd.DatetimeIndex) or hourly.index.tz is None:
        raise ValueError("hourly index must be timezone-aware UTC")
    if str(hourly.index.tz) != "UTC":
        raise ValueError("hourly index must be UTC")
    if not hourly.index.is_monotonic_increasing or not hourly.index.is_unique:
        raise ValueError("hourly index must be sorted and unique")
    if tick_size <= 0 or min_range_ticks <= 0:
        raise ValueError("tick_size and min_range_ticks must be positive")

    df = hourly[["open", "high", "low", "close"]].astype(float)
    if df.isna().any().any():
        raise ValueError("OHLC contains NaN")
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    minimum = tick_size * min_range_ticks
    levels: list[Level] = []
    events: list[LevelEvent] = []
    next_id = 0

    def emit(level: Level, i: int, name: str, state: int | None = None):
        events.append(LevelEvent(
            level_id=level.level_id, bar=i,
            available_time=df.index[i] + pd.Timedelta(hours=1),
            event=name, price=level.price, direction=level.direction,
            state=level.state if state is None else state,
            confirmed=level.confirmed, touch_count=len(level.touches),
        ))

    for i in range(2, len(df)):
        red, green = c[i] < o[i], c[i] > o[i]
        prev_red, prev_green = c[i-1] < o[i-1], c[i-1] > o[i-1]
        prev2_red, prev2_green = c[i-2] < o[i-2], c[i-2] > o[i-2]

        # A new level is formed by the first candle of a two-candle colour run.
        if red and prev_red and not prev2_red and h[i-1] - l[i-1] >= minimum:
            lv = Level(next_id, float(h[i-1]), DOWN, i)
            levels.append(lv); next_id += 1
            emit(lv, i, "level_created")
        if green and prev_green and not prev2_green and h[i-1] - l[i-1] >= minimum:
            lv = Level(next_id, float(l[i-1]), UP, i)
            levels.append(lv); next_id += 1
            emit(lv, i, "level_created")

        for lv in levels:
            if lv.deleted_bar is not None:
                continue
            p, d = lv.price, lv.direction
            touched = h[i] >= p and l[i] <= p
            rejected = touched and (c[i] < p if d == DOWN else c[i] > p)
            closed_beyond = c[i] > p if d == DOWN else c[i] < p
            retested_broken = (l[i] <= p if d == DOWN else h[i] >= p) if lv.state == BROKEN else False

            if lv.state == BREAK and not lv.touched_once and not touched:
                lv.gap1 = True
            if lv.state == BREAK and not lv.touched_once and lv.gap1 and touched:
                lv.touched_once = True
                lv.state = BREAK_TOUCHED
                lv.touches.append(i)
                emit(lv, i, "first_touch")

            if lv.state == BREAK_TOUCHED and not touched:
                lv.gap2 = True
            if lv.state == BREAK_TOUCHED and lv.gap2 and rejected:
                lv.state = ORIGIN
                lv.confirmed = False
                lv.origin_bar = i
                lv.touches.append(i)
                emit(lv, i, "origin_confirmed")

            if lv.state == ORIGIN and not lv.confirmed:
                same_colour = (c[i] < o[i] and c[i-1] < o[i-1]) if d == DOWN else (c[i] > o[i] and c[i-1] > o[i-1])
                if same_colour:
                    lv.confirmed = True
                    emit(lv, i, "origin_confirmed_state")

            if lv.state == ORIGIN and lv.origin_bar is not None and i > lv.origin_bar and touched:
                if not lv.touches or lv.touches[-1] != i:
                    lv.touches.append(i)
                name = "origin_first_touch" if sum(x > lv.origin_bar for x in lv.touches) == 1 else "origin_touch"
                emit(lv, i, name)

            if lv.state in (BREAK, BREAK_TOUCHED):
                body_through = touched and closed_beyond
                wick_through = (h[i] > p and c[i] <= p) if d == DOWN else (l[i] < p and c[i] >= p)
                if body_through:
                    emit(lv, i, "break_body")
                elif wick_through and touched:
                    emit(lv, i, "break_wick")

            hard_close_beyond = closed_beyond and ((l[i] > p) if d == DOWN else (h[i] < p))
            if lv.state in (BREAK, BREAK_TOUCHED, ORIGIN) and hard_close_beyond:
                lv.state = BROKEN
                lv.confirmed = False
                emit(lv, i, "level_broken")
            elif lv.state == BROKEN and retested_broken:
                lv.deleted_bar = i
                emit(lv, i, "level_deleted", state=-1)

    return levels, events


def level_state_at(events: list[LevelEvent], level_id: int, event_time: pd.Timestamp) -> dict | None:
    """Return a level snapshot using only events available by event_time."""
    history = [e for e in events if e.level_id == level_id and e.available_time <= event_time]
    if not history:
        return None
    last = history[-1]
    alive = not any(e.event == "level_deleted" for e in history)
    return {
        "level_id": level_id, "price": last.price, "direction": last.direction,
        "state": last.state, "confirmed": last.confirmed, "alive": alive,
        "last_event": last.event, "touch_count": last.touch_count,
    }
